from typing import Any, Literal

from flask import request
from flask_jwt_extended import get_jwt_identity, jwt_required
from flask_openapi3 import APIBlueprint
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from musix.events import events
from musix.serializers.track import serialize_tracks
from musix.store.connect import connect_registry
from musix.store.tracks import TrackStore

api = APIBlueprint("connect", __name__, url_prefix="/connect")

DeviceId = str
DEVICE_PATTERN = r"^[a-zA-Z0-9._:-]{1,128}$"
Action = Literal["play_pause", "play", "pause", "next", "prev", "seek", "set_volume",
                 "set_repeat", "shuffle", "play_tracks", "play_next", "add_to_queue",
                 "queue_play_index", "queue_remove_index", "queue_toggle_repeat", "queue_clear"]


class ConnectModel(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="ignore")


class DeviceBody(ConnectModel):
    device_id: DeviceId = Field(pattern=DEVICE_PATTERN)
    name: str = Field(min_length=1, max_length=80)
    device_type: Literal["desktop", "tablet", "phone", "web"] = "web"
    platform: str = Field(default="web", max_length=40)


class Playback(ConnectModel):
    trackhashes: list[str] = Field(default_factory=list, max_length=5000)
    current_index: int = Field(default=0, ge=0)
    source_label: str = Field(default="", max_length=300)
    playing: bool = False
    position: float = Field(default=0, ge=0)
    volume: float = Field(default=1, ge=0, le=1)
    muted: bool = False
    repeat: int | bool = False


class StateBody(Playback):
    from_device_id: DeviceId = Field(pattern=DEVICE_PATTERN)
    claim_active: bool = False
    expected_revision: int | None = Field(default=None, ge=0)


class TransferBody(ConnectModel):
    target_device_id: DeviceId = Field(pattern=DEVICE_PATTERN)
    play: bool = True
    snapshot: Playback | None = None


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
        events.dispatch_to_device(userid, previous, "connect:pause_local", {})
    events.dispatch_to_user(userid, "connect:state", snapshot, exclude)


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
        snapshot, previous = connect_registry.transfer(userid, body.target_device_id, body.play, data)
    except KeyError:
        return {"error": "Device is offline"}, 409
    hashes = (snapshot["playback_state"] or {}).get("trackhashes", [])
    tracks = serialize_tracks(TrackStore.get_tracks_by_trackhashes(hashes))
    if previous:
        events.dispatch_to_device(userid, previous, "connect:pause_local", {})
    events.dispatch_to_device(userid, body.target_device_id, "connect:transfer",
                              {**snapshot, "tracks": tracks, "play": body.play})
    events.dispatch_to_user(userid, "connect:devices", snapshot["devices"])
    events.dispatch_to_user(userid, "connect:state", snapshot)
    return snapshot


@api.post("/state")
@jwt_required()
def post_state():
    body = parse(StateBody)
    if body is None:
        return {"error": "Invalid state"}, 400
    userid = user_id()
    try:
        snapshot, previous = connect_registry.update_state(
            userid, body.from_device_id, playback_data(body), body.claim_active, body.expected_revision
        )
    except (KeyError, ValueError):
        return {"error": "Device is unavailable"}, 409
    announce_state(userid, snapshot, previous, body.from_device_id)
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
    if body.action in {"play_tracks", "play_next", "add_to_queue"} and "trackhashes" in payload:
        hashes = payload["trackhashes"]
        if not isinstance(hashes, list) or len(hashes) > 5000 or not all(isinstance(h, str) for h in hashes):
            return {"error": "Invalid tracks"}, 400
        payload["tracks"] = serialize_tracks(TrackStore.get_tracks_by_trackhashes(hashes))
    events.dispatch_to_device(userid, target, "connect:command", {"action": body.action, "payload": payload})
    return {"ok": True}
