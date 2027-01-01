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
        if session.pending:
            session.pending.timer.cancel()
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
                         json={"target_device_id": "tablet", "play": True, "snapshot": {"position": 1}})
    assert result.status_code == 202
    assert result.json["playback_state"]["revision"] > first
    assert result.json["active_device_id"] == "pc"
    pause = next_message(pc)
    assert pause["event"] == "connect:pause_local"
    assert next_message(tablet)["event"] == "connect:state"
    ack = {"from_device_id": "pc", "handoff_id": pause["data"]["handoff_id"], "ack_token": pause["data"]["ack_token"],
           "snapshot": {"position": 23, "current_index": 1}}
    assert "ack_token" not in result.json
    assert client.post("/connect/pause_ack", headers=headers[1],
                       json={**ack, "ack_token": "x" * 43}).status_code == 409
    assert client.post("/connect/pause_ack", headers=headers[1],
                       json={**ack, "from_device_id": "tablet"}).status_code == 409
    acknowledged = client.post("/connect/pause_ack", headers=headers[1], json=ack)
    assert acknowledged.status_code == 200
    assert acknowledged.json["playback_state"]["position"] == 23
    assert acknowledged.json["playback_state"]["current_index"] == 1
    assert client.post("/connect/pause_ack", headers=headers[1], json=ack).status_code == 409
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
    assert open_stream(client, {}, "anonymous").status_code == 401
    anonymous = client.get("/events/stream", buffered=False)
    assert next_message(anonymous)["type"] == "heartbeat"
    events.dispatch_to_user(1, "connect:state", {"secret": True})
    events.dispatch("legacy", {"ok": True})
    assert next_message(anonymous)["event"] == "legacy"
    assert client.get("/connect/state", headers=headers[1]).json["devices"] == []
    anonymous.close()


def test_duplicate_device_is_rejected_and_reconnect_preserves_playback(http):
    client, headers = http
    old = open_stream(client, headers[1], "pc")
    next_message(old)
    client.post("/connect/state", headers=headers[1],
                json={"from_device_id": "pc", "claim_active": True, "playing": True})
    duplicate = open_stream(client, headers[1], "pc")
    assert next_message(duplicate)["event"] == "connect:collision"
    duplicate.close()
    assert connect_registry.online(1, "pc")
    old.close()
    new = open_stream(client, headers[1], "pc")
    assert next_message(new)["event"] == "connect:init"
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


def test_connect_rejects_untrusted_origins_and_cookie_writes_without_origin(http):
    client, headers = http
    client.application.config["JWT_TOKEN_LOCATION"] = ["cookies", "headers"]
    client.application.config["JWT_COOKIE_CSRF_PROTECT"] = False
    client.set_cookie("access_token_cookie", headers[1]["Authorization"].removeprefix("Bearer "))
    hostile = {"Origin": "https://untrusted.example"}
    assert client.get("/events/stream?device_id=bad", headers=hostile).status_code == 403
    assert client.get("/connect/state", headers=hostile).status_code == 403
    for path, body in (
        ("/connect/register", {"device_id": "bad", "name": "Bad"}),
        ("/connect/transfer", {"target_device_id": "bad"}),
        ("/connect/state", {"from_device_id": "bad"}),
        ("/connect/command", {"from_device_id": "bad", "action": "next"}),
    ):
        assert client.post(path, json=body, headers=hostile).status_code == 403
        assert client.post(path, json=body).status_code == 403
    assert client.get("/connect/state", headers={"Origin": "http://localhost"}).status_code == 200
    assert client.get("/connect/state", headers={"Origin": "null"}).status_code == 403
    client.application.config["CONNECT_ALLOWED_ORIGINS"] = ("https://client.example",)
    assert client.get("/connect/state", headers={"Origin": "https://client.example"}).status_code == 200
    assert client.post("/connect/register", json={"device_id": "pc", "name": "PC"},
                       headers={"Referer": "http://localhost/player"}).status_code == 200


def test_connect_accepts_public_https_origin_behind_tls_proxy(http):
    client, headers = http
    client.application.config["JWT_TOKEN_LOCATION"] = ["cookies", "headers"]
    client.application.config["JWT_COOKIE_CSRF_PROTECT"] = False
    client.set_cookie("access_token_cookie", headers[1]["Authorization"].removeprefix("Bearer "),
                      domain="musix.example")
    proxy = {"Sec-Fetch-Site": "same-origin", "Origin": "https://musix.example"}
    base = "http://musix.example"
    assert client.get("/connect/state", base_url=base, headers=proxy).status_code == 200
    assert client.post("/connect/register", base_url=base, headers=proxy,
                       json={"device_id": "pc", "name": "PC"}).status_code == 200
    assert client.post("/connect/register", base_url=base,
                       headers={"Sec-Fetch-Site": "same-origin", "Referer": "https://musix.example/player"},
                       json={"device_id": "pc", "name": "PC"}).status_code == 200
    stream = client.get("/events/stream?device_id=pc", base_url=base, headers=proxy, buffered=False)
    assert stream.status_code == 200
    stream.close()
    for origin in ("https://evil.example", "null"):
        forged = {**proxy, "Origin": origin, "X-Forwarded-Host": "evil.example"}
        assert client.get("/connect/state", base_url=base, headers=forged).status_code == 403
    # Older WebViews do not send Fetch Metadata.
    assert client.get("/connect/state", base_url=base,
                      headers={"Origin": "https://musix.example"}).status_code == 200
    assert client.get("/connect/state", base_url=base, headers={
        "Origin": "https://evil.example", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "evil.example",
    }).status_code == 403
    assert client.get("/connect/state", base_url=base, headers={
        "Origin": "http://musix.example", "Sec-Fetch-Site": "cross-site",
    }).status_code == 403
    assert client.get("/connect/state", base_url=base, headers={
        "Origin": "http://musix.example", "X-Forwarded-Proto": "https",
    }).status_code == 403
    for site in ("cross-site", "same-site", "none"):
        assert client.get("/events/stream?device_id=pc", base_url=base,
                          headers={"Sec-Fetch-Site": site}).status_code == 403
    assert client.get("/events/stream?device_id=pc", base_url=base).status_code == 403
    assert client.get("/events/stream?device_id=pc", base_url=base,
                      headers={"Referer": "https://evil.example/"}).status_code == 403
    stream = client.get("/events/stream?device_id=pc", base_url=base,
                        headers={"Referer": "https://musix.example/player"}, buffered=False)
    assert stream.status_code == 200
    stream.close()


def test_transitions_publish_in_revision_order():
    import threading

    registry = ConnectRegistry()
    for device in ("a", "b", "c"):
        registry.connect(1, device, device, "desktop", "web")
    registry.update_state(1, "a", {"playing": True}, True)
    entered, release, second_done = threading.Event(), threading.Event(), threading.Event()
    revisions = []

    def first_notification(snapshot, previous):
        entered.set()
        assert release.wait(5)
        revisions.append(snapshot["playback_state"]["revision"])

    def second():
        registry.transfer(1, "c", True, None,
                          on_change=lambda snapshot, previous: revisions.append(snapshot["playback_state"]["revision"]))
        second_done.set()

    first = threading.Thread(target=lambda: registry.transfer(1, "b", True, None, on_change=first_notification))
    next_transfer = threading.Thread(target=second)
    first.start()
    assert entered.wait(5)
    next_transfer.start()
    try:
        assert not second_done.wait(0.05)
    finally:
        release.set()
        first.join(5)
        next_transfer.join(5)
    assert revisions == [2, 3]
    assert registry.state(1)["active_device_id"] == "c"


def test_stale_claim_cannot_take_over_newer_playback():
    registry = ConnectRegistry()
    registry.connect(1, "a", "A", "desktop", "web")
    registry.connect(1, "b", "B", "desktop", "web")
    registry.update_state(1, "b", {"playing": True}, True, expected_revision=0)
    with pytest.raises(ValueError):
        registry.update_state(1, "a", {"playing": True}, True, expected_revision=0)
    assert registry.state(1)["active_device_id"] == "b"


def test_claim_requires_a_handoff_and_timeout_keeps_previous_device():
    registry = ConnectRegistry()
    for device in ("a", "b"):
        registry.connect(1, device, device, "desktop", "web")
    registry.update_state(1, "a", {"playing": True}, True)
    with pytest.raises(ValueError):
        registry.update_state(1, "b", {"playing": True}, True)
    pending, cancelled = [], []
    snapshot, waiting = registry.begin_transfer(
        1, "b", True, None, lambda _, device, key, token: pending.append((device, key)),
        lambda _, device, key: cancelled.append((device, key)), lambda *_: None,
    )
    assert waiting and snapshot["active_device_id"] == "a"
    device, key = pending[0]
    assert snapshot["handoff_id"] == key
    registry._expire_transfer(1, key)
    assert cancelled == [(device, key)]
    assert registry.state(1)["active_device_id"] == "a"
    assert registry.state(1)["handoff_id"] is None
    with pytest.raises(ValueError):
        registry.acknowledge_pause(1, "a", key, "invalid", {}, lambda *_: None)


def test_same_document_reconnect_replaces_stream_but_clone_collides(http):
    client, headers = http
    path = "/events/stream?device_id=pc&connection_id=document-one"
    old = client.get(path, headers=headers[1], buffered=False)
    next_message(old)
    client.post("/connect/state", headers=headers[1],
                json={"from_device_id": "pc", "claim_active": True, "playing": True})
    new = client.get(path, headers=headers[1], buffered=False)
    assert next_message(new)["event"] == "connect:init"
    old.close()
    assert client.get("/connect/state", headers=headers[1]).json["active_device_id"] == "pc"
    clone = client.get(path.replace("document-one", "document-two"), headers=headers[1], buffered=False)
    assert next_message(clone)["event"] == "connect:collision"
    clone.close()
    new.close()


def test_stream_stops_when_authentication_is_revoked(http, monkeypatch):
    client, headers = http
    original = events.listen

    def fast_listen(**kwargs):
        kwargs["timeout"] = 0.01
        return original(**kwargs)

    monkeypatch.setattr(events, "listen", fast_listen)
    monkeypatch.setattr(sse, "AUTH_RECHECK_INTERVAL", 0)
    stream = open_stream(client, headers[1], "pc")
    next_message(stream)
    monkeypatch.setattr(sse, "authenticated_user_id", lambda: None)
    assert list(stream.response) == []
    stream.close()


def test_large_queue_is_accepted(http, monkeypatch):
    client, headers = http
    monkeypatch.setattr(connect.TrackStore, "get_tracks_by_trackhashes", lambda _: [])
    stream = open_stream(client, headers[1], "pc")
    next_message(stream)
    hashes = [f"track-{i}" for i in range(5001)]
    response = client.post("/connect/state", headers=headers[1], json={
        "from_device_id": "pc", "claim_active": True, "trackhashes": hashes,
    })
    assert response.status_code == 200
    assert len(response.json["playback_state"]["trackhashes"]) == len(hashes)
    stream.close()


def test_queue_repeat_metadata_and_group_commands(http):
    client, headers = http
    stream = open_stream(client, headers[1], "pc")
    next_message(stream)
    group = {"id": "album-1", "type": "album", "name": "Album", "albumhash": "hash"}
    state = client.post("/connect/state", headers=headers[1], json={
        "from_device_id": "pc", "claim_active": True, "trackhashes": ["a", "b"],
        "repeat_indices": [1], "groups": {"album-1": group},
        "track_groups": ["album-1", "album-1"], "repeat_groups": ["album-1"],
    })
    assert state.status_code == 200
    assert state.json["playback_state"]["repeat_indices"] == [1]
    assert state.json["playback_state"]["groups"]["album-1"]["name"] == "Album"
    body = {"from_device_id": "pc", "action": "queue_group_repeat", "payload": {"id": "album-1"}}
    assert client.post("/connect/command", headers=headers[1], json=body).status_code == 200
    assert next_message(stream)["data"]["action"] == "queue_group_repeat"
    assert client.post("/connect/command", headers=headers[1],
                       json={**body, "payload": {"id": ""}}).status_code == 400
    stream.close()


def test_remote_queue_move_validates_indices(http):
    client, headers = http
    stream = open_stream(client, headers[1], "pc")
    next_message(stream)
    body = {"from_device_id": "pc", "target_device_id": "pc", "action": "queue_move"}
    assert client.post("/connect/command", headers=headers[1],
                       json={**body, "payload": {"from_index": -1, "to_index": 1}}).status_code == 400
    assert client.post("/connect/command", headers=headers[1],
                       json={**body, "payload": {"from_index": 0, "to_index": 1}}).status_code == 200
    message = next_message(stream)
    assert message["data"] == {"action": "queue_move", "payload": {"from_index": 0, "to_index": 1}}
    stream.close()
