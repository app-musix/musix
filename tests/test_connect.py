import time

import pytest
from flask import Flask
from flask_jwt_extended import JWTManager, create_access_token
from flask_openapi3 import OpenAPI

from musix.api import connect, sse
from musix.events import Events, events
from musix.store.connect import ConnectRegistry, STALE_AFTER, connect_registry


@pytest.fixture
def http():
    app = OpenAPI(__name__)
    app.config.update(JWT_SECRET_KEY="test-only-connect-key", JWT_VERIFY_SUB=False,
                      JWT_TOKEN_LOCATION=["headers"], TESTING=True)
    JWTManager(app)
    app.register_api(connect.api)
    app.register_api(sse.api)
    with app.app_context():
        headers = {
            user: {"Authorization": "Bearer " + create_access_token(identity={"id": user})}
            for user in (1, 2)
        }
    yield app.test_client(), headers
    events.clear_listeners()
    for session in connect_registry._users.values():
        for timer in session.timers.values():
            timer.cancel()
    connect_registry._users.clear()


def open_stream(client, headers, device):
    return client.get(f"/events/stream?device_id={device}&name={device}&device_type=desktop",
                      headers=headers, buffered=False)


def next_message(response):
    import json
    parts = []
    for chunk in response.response:
        parts.append(chunk.decode() if isinstance(chunk, bytes) else chunk)
        if "".join(parts).endswith("\n\n"):
            break
    data = next(line[6:] for line in "".join(parts).splitlines() if line.startswith("data: "))
    return json.loads(data)


def test_presence_is_scoped_to_jwt_user(http):
    client, headers = http
    one = open_stream(client, headers[1], "pc")
    two = open_stream(client, headers[2], "tablet")
    assert next_message(one)["event"] == "connect:init"
    assert next_message(two)["event"] == "connect:init"
    assert [d["device_id"] for d in client.get("/connect/state", headers=headers[1]).json["devices"]] == ["pc"]
    assert client.post("/connect/transfer", headers=headers[1],
                       json={"target_device_id": "tablet"}).status_code == 409
    assert client.get("/connect/state").status_code == 401
    one.close()
    two.close()


def test_transfer_commands_and_revision(http):
    client, headers = http
    pc = open_stream(client, headers[1], "pc")
    next_message(pc)
    tablet = open_stream(client, headers[1], "tablet")
    next_message(tablet)
    assert next_message(pc)["event"] == "connect:devices"
    result = client.post("/connect/state", headers=headers[1],
                         json={"from_device_id": "pc", "claim_active": True, "playing": True})
    first = result.json["playback_state"]["revision"]
    assert next_message(tablet)["event"] == "connect:state"
    result = client.post("/connect/transfer", headers=headers[1],
                         json={"target_device_id": "tablet", "play": True})
    assert result.json["playback_state"]["revision"] > first
    assert next_message(pc)["event"] == "connect:pause_local"
    assert next_message(tablet)["event"] == "connect:transfer"
    result = client.post("/connect/command", headers=headers[1],
                         json={"from_device_id": "pc", "action": "seek", "payload": {"position": 20}})
    assert result.status_code == 200
    # Transfer also broadcasts devices and state to each listener.
    assert next_message(tablet)["event"] == "connect:devices"
    assert next_message(tablet)["event"] == "connect:state"
    assert next_message(tablet)["data"]["action"] == "seek"
    pc.close()
    tablet.close()


def test_anonymous_stream_cannot_receive_connect(http, monkeypatch):
    client, headers = http
    original = events.listen

    def fast_listen(**kwargs):
        kwargs["timeout"] = 0.01
        return original(**kwargs)

    monkeypatch.setattr(events, "listen", fast_listen)
    anonymous = open_stream(client, {}, "anonymous")
    assert next_message(anonymous)["type"] == "heartbeat"
    events.dispatch_to_user(1, "connect:state", {"secret": True})
    events.dispatch("legacy", {"ok": True})
    assert next_message(anonymous)["event"] == "legacy"
    assert client.get("/connect/state", headers=headers[1]).json["devices"] == []
    anonymous.close()


def test_reconnect_replaces_listener_and_disconnect_pauses(http):
    client, headers = http
    old = open_stream(client, headers[1], "pc")
    next_message(old)
    client.post("/connect/state", headers=headers[1],
                json={"from_device_id": "pc", "claim_active": True, "playing": True})
    new = open_stream(client, headers[1], "pc")
    next_message(new)
    old.close()
    assert connect_registry.online(1, "pc")
    token = connect_registry._users[1].connections["pc"]
    new.close()
    connect_registry._remove(1, "pc", token)
    state = connect_registry.state(1)
    assert state["devices"] == []
    assert state["active_device_id"] is None
    assert state["playback_state"]["playing"] is False


def test_heartbeat_is_local_and_global_connect_is_rejected():
    bus = Events()
    listener = bus.listen(timeout=0.001)
    assert next(listener)[1]["type"] == "heartbeat"
    with pytest.raises(ValueError):
        bus.dispatch("connect:state", {})
    listener.close()


def test_stale_revision_cannot_overwrite_current_playback(http):
    client, headers = http
    stream = open_stream(client, headers[1], "pc")
    next_message(stream)
    claimed = client.post("/connect/state", headers=headers[1],
                          json={"from_device_id": "pc", "claim_active": True, "playing": True})
    revision = claimed.json["playback_state"]["revision"]
    accepted = client.post("/connect/state", headers=headers[1],
                           json={"from_device_id": "pc", "expected_revision": revision, "position": 12})
    assert accepted.status_code == 200
    stale = client.post("/connect/state", headers=headers[1],
                        json={"from_device_id": "pc", "expected_revision": revision, "position": 1})
    assert stale.status_code == 409
    assert client.get("/connect/state", headers=headers[1]).json["playback_state"]["position"] == 12
    stream.close()


def test_stale_devices_without_disconnect_timer_are_removed(monkeypatch):
    registry = ConnectRegistry()
    sent = []
    monkeypatch.setattr(events, "dispatch_to_user", lambda *args: sent.append(args))
    registry.connect(1, "old", "Old", "desktop", "web")
    registry.connect(1, "current", "Current", "phone", "web")
    registry.update_state(1, "old", {"playing": True}, True)
    registry._users[1].devices["old"].last_seen = time.time() - STALE_AFTER - 1

    snapshot = registry.state(1)
    assert [d["device_id"] for d in snapshot["devices"]] == ["current"]
    assert snapshot["active_device_id"] is None
    assert snapshot["playback_state"]["playing"] is False
    assert not registry.online(1, "old")
    assert [event[1] for event in sent] == ["connect:devices", "connect:state"]
