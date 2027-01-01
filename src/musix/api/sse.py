import json
import re

from flask import Response, request
from flask_jwt_extended import get_jwt_identity, verify_jwt_in_request
from flask_jwt_extended.exceptions import JWTExtendedException
from flask_openapi3 import APIBlueprint
from jwt.exceptions import PyJWTError
from werkzeug.exceptions import Unauthorized

from musix.connect_security import connect_origin_allowed

from musix.events import events
from musix.store.connect import connect_registry

api = APIBlueprint("sse", __name__, url_prefix="/events")
DEVICE_ID = re.compile(r"^[a-zA-Z0-9._:-]{1,128}$")


def authenticated_user_id():
    try:
        verify_jwt_in_request(optional=True)
        identity = get_jwt_identity()
        if isinstance(identity, dict) and isinstance(identity.get("id"), int):
            return identity["id"]
    except (JWTExtendedException, PyJWTError, Unauthorized):
        pass
    return None


@api.route("/stream")
def stream_events():
    origin = request.headers.get("Origin")
    if request.args.get("device_id") and not connect_origin_allowed():
        return {"error": "Origin is not allowed"}, 403
    userid = authenticated_user_id()
    device_id = request.args.get("device_id", "")
    if userid is None or not DEVICE_ID.fullmatch(device_id):
        device_id = None
    name = (request.args.get("name") or "Device")[:80]
    device_type = request.args.get("device_type", "web")
    if device_type not in {"desktop", "tablet", "phone", "web"}:
        device_type = "web"
    platform = request.args.get("platform", "web")[:40]

    def event_stream():
        token = None

        def on_open():
            nonlocal token
            token = connect_registry.connect(userid, device_id, name, device_type, platform)
            snapshot = connect_registry.state(userid)
            events.dispatch_to_user(userid, "connect:devices", snapshot["devices"], device_id)
            return snapshot

        def heartbeat():
            if token:
                connect_registry.heartbeat(userid, device_id, token)

        try:
            for message_id, message in events.listen(
                timeout=5, userid=userid if device_id else None, device_id=device_id,
                on_open=on_open if device_id else None, on_heartbeat=heartbeat if device_id else None,
            ):
                yield f"id: {message_id}\n"
                if message["type"] == "heartbeat":
                    yield "event: heartbeat\n"
                    yield f"data: {json.dumps(message)}\n\n"
                else:
                    data = {"event": message["type"], "data": message["data"],
                            "timestamp": message["timestamp"]}
                    yield f"data: {json.dumps(data)}\n\n"
        finally:
            if token:
                connect_registry.disconnect(userid, device_id, token)

    headers = {"Cache-Control": "no-cache", "Access-Control-Allow-Credentials": "true",
               "Access-Control-Allow-Headers": "Cache-Control"}
    if origin:
        headers["Access-Control-Allow-Origin"] = origin
    return Response(event_stream(), mimetype="text/event-stream", headers=headers)


@api.route("/status")
def get_stats():
    return {"active_listeners": events.get_listener_count()}
