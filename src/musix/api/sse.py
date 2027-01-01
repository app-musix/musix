import json
import re
import time

from flask import Response, copy_current_request_context, request
from flask_jwt_extended import get_jwt, get_jwt_identity, verify_jwt_in_request
from flask_jwt_extended.exceptions import JWTExtendedException
from flask_openapi3 import APIBlueprint
from jwt.exceptions import PyJWTError
from werkzeug.exceptions import Unauthorized

from musix.connect_security import connect_origin_allowed

from musix.events import events
from musix.store.connect import connect_registry

api = APIBlueprint("sse", __name__, url_prefix="/events")
DEVICE_ID = re.compile(r"^[a-zA-Z0-9._:-]{1,128}$")
AUTH_RECHECK_INTERVAL = 5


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
    if request.args.get("device_id") and not connect_origin_allowed(require_cookie_origin=True):
        return {"error": "Origin is not allowed"}, 403
    userid = authenticated_user_id()
    expires = get_jwt().get("exp") if userid is not None else None
    device_id = request.args.get("device_id", "")
    if device_id and userid is None:
        return {"error": "Authentication required"}, 401
    if device_id and not DEVICE_ID.fullmatch(device_id):
        return {"error": "Invalid device"}, 400
    connection_id = request.args.get("connection_id") or None
    if connection_id and not DEVICE_ID.fullmatch(connection_id):
        return {"error": "Invalid connection"}, 400
    if userid is None or not DEVICE_ID.fullmatch(device_id):
        device_id = None
    name = (request.args.get("name") or "Device")[:80]
    device_type = request.args.get("device_type", "web")
    if device_type not in {"desktop", "tablet", "phone", "web"}:
        device_type = "web"
    platform = request.args.get("platform", "web")[:40]

    @copy_current_request_context
    def still_authenticated():
        return authenticated_user_id() == userid

    def event_stream():
        token = None
        checked_at = time.monotonic()

        def on_open():
            nonlocal token
            token = connect_registry.connect(userid, device_id, name, device_type, platform)
            snapshot = connect_registry.state(userid)
            events.dispatch_to_user(userid, "connect:devices", snapshot["devices"], device_id)
            return snapshot

        def heartbeat():
            nonlocal checked_at
            if expires is not None and time.time() >= expires:
                return False
            now = time.monotonic()
            if now - checked_at >= AUTH_RECHECK_INTERVAL:
                if not still_authenticated():
                    return False
                checked_at = now
            if token:
                connect_registry.heartbeat(userid, device_id, token)

        try:
            for message_id, message in events.listen(
                timeout=5, userid=userid if device_id else None, device_id=device_id,
                connection_id=connection_id,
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
