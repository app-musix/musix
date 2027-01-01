from typing import Annotated, Any, Literal

from flask import request
from flask_jwt_extended import get_jwt_identity, jwt_required
from flask_openapi3 import APIBlueprint
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from musix.connect_security import connect_origin_allowed

from musix.events import events
from musix.serializers.track import serialize_tracks
from musix.store.connect import connect_registry
from musix.store.tracks import TrackStore

api = APIBlueprint("connect", __name__, url_prefix="/connect")

DeviceId = str
DEVICE_PATTERN = r"^[a-zA-Z0-9._:-]{1,128}$"
Action = Literal["play_pause", "play", "pause", "next", "prev", "seek", "set_volume",
                 "set_repeat", "shuffle", "play_tracks", "play_next", "add_to_queue",
                 "queue_play_index", "queue_remove_index", "queue_toggle_repeat", "queue_clear", "queue_move",
                 "queue_group_repeat", "queue_group_shuffle", "queue_group_remove", "queue_group_move"]


@api.before_request
def check_connect_origin():
    if not connect_origin_allowed(require_cookie_origin=request.method != "GET"):
        return {"error": "Origin is not allowed"}, 403
    if request.content_length and request.content_length > 8 * 1024 * 1024:
        return {"error": "Request is too large"}, 413


class ConnectModel(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="ignore")


class DeviceBody(ConnectModel):
    device_id: DeviceId = Field(pattern=DEVICE_PATTERN)
    name: str = Field(min_length=1, max_length=80)
    device_type: Literal["desktop", "tablet", "phone", "web"] = "web"
    platform: str = Field(default="web", max_length=40)


class QueueGroupBody(ConnectModel):
    id: str = Field(min_length=1, max_length=128)
    type: Literal["album", "playlist"]
    name: str = Field(max_length=300)
    albumhash: str | None = Field(default=None, max_length=256)
    pid: int | None = None


class Playback(ConnectModel):
    trackhashes: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(default_factory=list)
    current_index: int = Field(default=0, ge=0)
    source_label: str = Field(default="", max_length=300)
    playing: bool = False
    position: float = Field(default=0, ge=0)
    volume: float = Field(default=1, ge=0, le=1)
    muted: bool = False
    repeat: int | bool = False
    repeat_indices: list[Annotated[int, Field(ge=0)]] = Field(default_factory=list)
    groups: dict[str, QueueGroupBody] = Field(default_factory=dict)
    track_groups: list[str | None] = Field(default_factory=list)
    repeat_groups: list[str] = Field(default_factory=list)


class StateBody(Playback):
    from_device_id: DeviceId = Field(pattern=DEVICE_PATTERN)
    claim_active: bool = False
    expected_revision: int | None = Field(default=None, ge=0)


class TransferBody(ConnectModel):
    target_device_id: DeviceId = Field(pattern=DEVICE_PATTERN)
    play: bool = True
    snapshot: Playback | None = None


class PauseAckBody(ConnectModel):
    from_device_id: DeviceId = Field(pattern=DEVICE_PATTERN)
    handoff_id: str = Field(pattern=r"^[a-f0-9-]{36}$")
    ack_token: str = Field(min_length=32, max_length=128, pattern=r"^[a-zA-Z0-9_-]+$")
    snapshot: Playback


class CommandBody(ConnectModel):
    from_device_id: DeviceId = Field(pattern=DEVICE_PATTERN)
    target_device_id: DeviceId | None = Field(default=None, pattern=DEVICE_PATTERN)
    action: Action
    payload: dict[str, Any] = Field(default_factory=dict, max_length=32)


def user_id() -> int:
    return int(get_jwt_identity()["id"])


def parse(model):
    try:
        return model.model_validate(request.get_json(silent=True))
    except ValidationError:
        return None


def playback_data(body: Playback) -> dict:
    data = body.model_dump(exclude_unset=True, include=set(Playback.model_fields))
    hashes = data.get("trackhashes", [])
    if hashes:
        tracks = TrackStore.get_tracks_by_trackhashes(hashes)
        by_hash = {track.trackhash: track for track in tracks}
        index = data.get("current_index", 0)
        track = by_hash.get(hashes[index]) if index < len(hashes) else None
        data["current_track"] = serialize_tracks([track])[0] if track else None
    elif "trackhashes" in data:
        data["current_track"] = None
    return data


def announce_state(userid: int, snapshot: dict, previous: str | None, exclude: str | None = None):
    if previous:
        events.dispatch_to_device(userid, previous, "connect:pause_local",
                                  {"revision": snapshot["playback_state"]["revision"]})
    events.dispatch_to_user(userid, "connect:state", snapshot, exclude)


def announce_transfer(userid: int, target: str, play: bool, snapshot: dict, previous: str | None):
    hashes = (snapshot["playback_state"] or {}).get("trackhashes", [])
    tracks = serialize_tracks(TrackStore.get_tracks_by_trackhashes(hashes))
    if previous:
        events.dispatch_to_device(userid, previous, "connect:pause_local",
                                  {"revision": snapshot["playback_state"]["revision"]})
    events.dispatch_to_device(userid, target, "connect:transfer", {**snapshot, "tracks": tracks, "play": play})
    events.dispatch_to_user(userid, "connect:devices", snapshot["devices"])
    events.dispatch_to_user(userid, "connect:state", snapshot)


@api.get("/state")
@jwt_required()
def get_state():
    snapshot = connect_registry.state(user_id())
    if request.args.get("hydrate") == "1":
        hashes = (snapshot["playback_state"] or {}).get("trackhashes", [])
        snapshot["tracks"] = serialize_tracks(TrackStore.get_tracks_by_trackhashes(hashes))
    return snapshot


@api.post("/register")
@jwt_required()
def register():
    body = parse(DeviceBody)
    if body is None:
        return {"error": "Invalid device"}, 400
    userid = user_id()
    snapshot = connect_registry.register(userid, **body.model_dump())
    events.dispatch_to_user(userid, "connect:devices", snapshot["devices"])
    return snapshot


@api.post("/transfer")
@jwt_required()
def transfer():
    body = parse(TransferBody)
    if body is None:
        return {"error": "Invalid transfer"}, 400
    userid = user_id()
    data = playback_data(body.snapshot) if body.snapshot else None
    try:
        def pending(snapshot, previous, handoff_id, ack_token):
            events.dispatch_to_device(userid, previous, "connect:pause_local", {
                "revision": snapshot["playback_state"]["revision"], "handoff_id": handoff_id, "ack_token": ack_token,
            })
            events.dispatch_to_user(userid, "connect:state", snapshot)

        def cancel(snapshot, previous, handoff_id):
            events.dispatch_to_device(userid, previous, "connect:handoff_cancel", {"handoff_id": handoff_id})
            events.dispatch_to_user(userid, "connect:state", snapshot)

        snapshot, pending = connect_registry.begin_transfer(
            userid, body.target_device_id, body.play, data,
            on_pending=pending, on_cancel=cancel,
            on_change=lambda snapshot, previous: announce_transfer(userid, body.target_device_id, body.play, snapshot, previous),
        )
    except (KeyError, ValueError):
        return {"error": "Transfer unavailable"}, 409
    return snapshot, 202 if pending else 200


@api.post("/pause_ack")
@jwt_required()
def pause_ack():
    body = parse(PauseAckBody)
    if body is None:
        return {"error": "Invalid acknowledgement"}, 400
    userid = user_id()
    try:
        snapshot = connect_registry.acknowledge_pause(
            userid, body.from_device_id, body.handoff_id, body.ack_token, playback_data(body.snapshot),
            lambda snapshot, _: announce_transfer(userid, snapshot["active_device_id"],
                                                   snapshot["playback_state"]["playing"], snapshot, None),
        )
    except (KeyError, ValueError):
        return {"error": "Transfer unavailable"}, 409
    return snapshot


@api.post("/state")
@jwt_required()
def post_state():
    body = parse(StateBody)
    if body is None:
        return {"error": "Invalid state"}, 400
    userid = user_id()
    try:
        snapshot, _ = connect_registry.update_state(
            userid, body.from_device_id, playback_data(body), body.claim_active, body.expected_revision,
            on_change=lambda snapshot, previous: announce_state(userid, snapshot, previous, body.from_device_id),
        )
    except (KeyError, ValueError):
        return {"error": "Device is unavailable"}, 409
    return snapshot


@api.post("/command")
@jwt_required()
def command():
    body = parse(CommandBody)
    if body is None:
        return {"error": "Invalid command"}, 400
    userid = user_id()
    snapshot = connect_registry.state(userid)
    target = body.target_device_id or snapshot["active_device_id"]
    if not connect_registry.online(userid, body.from_device_id) or not connect_registry.online(userid, target):
        return {"error": "Device is unavailable"}, 409
    payload = dict(body.payload)
    if body.action == "queue_move":
        indices = (payload.get("from_index"), payload.get("to_index"))
        if not all(type(index) is int and index >= 0 for index in indices):
            return {"error": "Invalid queue indices"}, 400
    if body.action in {"queue_group_repeat", "queue_group_shuffle", "queue_group_remove", "queue_group_move"}:
        group_id = payload.get("id")
        if not isinstance(group_id, str) or not 0 < len(group_id) <= 128:
            return {"error": "Invalid queue group"}, 400
        if body.action == "queue_group_move" and (type(payload.get("slot")) is not int or payload["slot"] < 0):
            return {"error": "Invalid queue slot"}, 400
    if body.action in {"play_tracks", "play_next", "add_to_queue"} and "trackhashes" in payload:
        hashes = payload["trackhashes"]
        if not isinstance(hashes, list) or not all(isinstance(h, str) and 0 < len(h) <= 256 for h in hashes):
            return {"error": "Invalid tracks"}, 400
        payload["tracks"] = serialize_tracks(TrackStore.get_tracks_by_trackhashes(hashes))
    events.dispatch_to_device(userid, target, "connect:command", {"action": body.action, "payload": payload})
    return {"ok": True}
