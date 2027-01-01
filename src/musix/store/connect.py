import copy
import secrets
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Callable
from uuid import uuid4

from musix.events import events

DISCONNECT_GRACE = 4.0
STALE_AFTER = 35.0
HANDOFF_TIMEOUT = 8.0


@dataclass
class DeviceInfo:
    device_id: str
    name: str
    device_type: str
    platform: str
    last_seen: float
    connected_at: float


@dataclass
class PendingTransfer:
    handoff_id: str
    ack_token: str = field(repr=False)
    previous: str
    target: str
    play: bool
    timer: threading.Timer
    on_cancel: Callable


@dataclass
class UserSession:
    devices: dict[str, DeviceInfo] = field(default_factory=dict)
    connections: dict[str, str] = field(default_factory=dict)
    timers: dict[str, threading.Timer] = field(default_factory=dict)
    active_device_id: str | None = None
    playback_state: dict | None = None
    revision: int = 0
    pending: PendingTransfer | None = None


class ConnectRegistry:
    """Ephemeral, account-scoped presence and playback state."""

    def __init__(self):
        self._lock = threading.RLock()
        self._users: dict[int, UserSession] = {}

    def _session(self, userid: int) -> UserSession:
        return self._users.setdefault(userid, UserSession())

    def _prune(self, userid: int, session: UserSession):
        now = time.time()
        removed = False
        active_removed = False
        for device_id, device in list(session.devices.items()):
            if now - device.last_seen > STALE_AFTER:
                timer = session.timers.pop(device_id, None)
                if timer:
                    timer.cancel()
                removed = True
                if session.pending and device_id in (session.pending.previous, session.pending.target):
                    self._cancel_pending(userid, session)
                session.devices.pop(device_id, None)
                session.connections.pop(device_id, None)
                if session.active_device_id == device_id:
                    active_removed = True
                    session.active_device_id = None
                    if session.playback_state:
                        session.revision += 1
                        session.playback_state.update(playing=False, revision=session.revision,
                                                      position_updated_at=now)
        if removed:
            snapshot = self._snapshot_unpruned(session)
            events.dispatch_to_user(userid, "connect:devices", snapshot["devices"])
            if active_removed:
                events.dispatch_to_user(userid, "connect:state", snapshot)

    def _snapshot_unpruned(self, session: UserSession) -> dict:
        return {
            "devices": [asdict(d) for d in session.devices.values()
                        if d.device_id in session.connections],
            "active_device_id": session.active_device_id,
            "playback_state": copy.deepcopy(session.playback_state),
            "handoff_id": session.pending.handoff_id if session.pending else None,
            "server_time": time.time(),
        }

    def _snapshot(self, userid: int, session: UserSession) -> dict:
        self._prune(userid, session)
        return self._snapshot_unpruned(session)

    def state(self, userid: int) -> dict:
        with self._lock:
            return self._snapshot(userid, self._session(userid))

    def online(self, userid: int, device_id: str | None) -> bool:
        with self._lock:
            session = self._session(userid)
            self._prune(userid, session)
            return device_id is not None and device_id in session.connections

    def connect(self, userid: int, device_id: str, name: str, device_type: str, platform: str) -> str:
        with self._lock:
            session = self._session(userid)
            timer = session.timers.pop(device_id, None)
            if timer:
                timer.cancel()
            now = time.time()
            previous = session.devices.get(device_id)
            connected_at = previous.connected_at if previous else now
            session.devices[device_id] = DeviceInfo(device_id, name, device_type, platform, now, connected_at)
            token = str(uuid4())
            session.connections[device_id] = token
            return token

    def register(self, userid: int, device_id: str, name: str, device_type: str, platform: str):
        with self._lock:
            session = self._session(userid)
            device = session.devices.get(device_id)
            if device:
                device.name, device.device_type, device.platform = name, device_type, platform
            else:
                session.devices[device_id] = DeviceInfo(device_id, name, device_type, platform, time.time(), time.time())
            return self._snapshot(userid, session)

    def heartbeat(self, userid: int, device_id: str, token: str):
        with self._lock:
            session = self._session(userid)
            if session.connections.get(device_id) == token and device_id in session.devices:
                session.devices[device_id].last_seen = time.time()

    def disconnect(self, userid: int, device_id: str, token: str):
        with self._lock:
            session = self._session(userid)
            if session.connections.get(device_id) != token:
                return
            old = session.timers.pop(device_id, None)
            if old:
                old.cancel()
            timer = threading.Timer(DISCONNECT_GRACE, self._remove, args=(userid, device_id, token))
            timer.daemon = True
            session.timers[device_id] = timer
            timer.start()

    def _remove(self, userid: int, device_id: str, token: str):
        with self._lock:
            session = self._session(userid)
            if session.connections.get(device_id) != token:
                return
            session.timers.pop(device_id, None)
            if session.pending and device_id in (session.pending.previous, session.pending.target):
                self._cancel_pending(userid, session)
            session.connections.pop(device_id, None)
            session.devices.pop(device_id, None)
            active = session.active_device_id == device_id
            if active:
                session.active_device_id = None
                if session.playback_state:
                    session.revision += 1
                    session.playback_state.update(playing=False, revision=session.revision,
                                                  position_updated_at=time.time())
            snapshot = self._snapshot(userid, session)
        events.dispatch_to_user(userid, "connect:devices", snapshot["devices"])
        if active:
            events.dispatch_to_user(userid, "connect:state", snapshot)

    def update_state(self, userid: int, device_id: str, state: dict, claim_active: bool,
                     expected_revision: int | None = None,
                     on_change: Callable | None = None) -> tuple[dict, str | None]:
        with self._lock:
            session = self._session(userid)
            self._prune(userid, session)
            if device_id not in session.connections:
                raise KeyError("Device is offline")
            if expected_revision is not None and expected_revision != session.revision:
                raise ValueError("Playback revision changed")
            if session.pending:
                raise ValueError("Transfer in progress")
            previous = session.active_device_id
            if claim_active:
                if previous not in (None, device_id):
                    raise ValueError("Transfer required")
                session.active_device_id = device_id
            elif previous != device_id:
                raise ValueError("Device is not active")
            session.revision += 1
            session.playback_state = {
                **(session.playback_state or {}), **state,
                "revision": session.revision, "position_updated_at": time.time(),
            }
            snapshot = self._snapshot(userid, session)
            previous = previous if previous != device_id else None
            if on_change:
                on_change(snapshot, previous)
            return snapshot, previous

    def _cancel_pending(self, userid: int, session: UserSession):
        pending = session.pending
        if not pending:
            return
        pending.timer.cancel()
        session.pending = None
        session.revision += 1
        if session.playback_state:
            session.playback_state["revision"] = session.revision
        pending.on_cancel(self._snapshot_unpruned(session), pending.previous, pending.handoff_id)

    def _expire_transfer(self, userid: int, handoff_id: str):
        with self._lock:
            session = self._session(userid)
            if session.pending and session.pending.handoff_id == handoff_id:
                self._cancel_pending(userid, session)

    def begin_transfer(self, userid: int, target: str, play: bool, state: dict | None,
                       on_pending: Callable, on_cancel: Callable, on_change: Callable) -> tuple[dict, bool]:
        with self._lock:
            session = self._session(userid)
            self._prune(userid, session)
            if target not in session.connections:
                raise KeyError("Device is offline")
            if session.pending:
                raise ValueError("Transfer in progress")
            previous = session.active_device_id
            if previous is None or previous == target:
                snapshot, _ = self.transfer(userid, target, play, state, on_change)
                return snapshot, False
            handoff_id = str(uuid4())
            ack_token = secrets.token_urlsafe(32)
            timer = threading.Timer(HANDOFF_TIMEOUT, self._expire_transfer, args=(userid, handoff_id))
            timer.daemon = True
            session.pending = PendingTransfer(handoff_id, ack_token, previous, target, play, timer, on_cancel)
            session.revision += 1
            if session.playback_state:
                session.playback_state["revision"] = session.revision
            snapshot = self._snapshot_unpruned(session)
            on_pending(snapshot, previous, handoff_id, ack_token)
            timer.start()
            return snapshot, True

    def acknowledge_pause(self, userid: int, device_id: str, handoff_id: str, ack_token: str, state: dict,
                          on_change: Callable) -> dict:
        with self._lock:
            session = self._session(userid)
            self._prune(userid, session)
            pending = session.pending
            if (not pending or pending.previous != device_id or pending.handoff_id != handoff_id
                    or not secrets.compare_digest(pending.ack_token, ack_token)):
                raise ValueError("Transfer is unavailable")
            if pending.target not in session.connections:
                self._cancel_pending(userid, session)
                raise KeyError("Device is offline")
            pending.timer.cancel()
            session.pending = None
            result, _ = self.transfer(userid, pending.target, pending.play, state,
                                      lambda snapshot, _: on_change(snapshot, None))
            return result

    def transfer(self, userid: int, target: str, play: bool, snapshot: dict | None,
                 on_change: Callable | None = None):
        with self._lock:
            session = self._session(userid)
            self._prune(userid, session)
            if target not in session.connections:
                raise KeyError("Device is offline")
            previous = session.active_device_id
            session.active_device_id = target
            session.revision += 1
            session.playback_state = {
                **(session.playback_state or {}), **(snapshot or {}), "playing": play,
                "revision": session.revision, "position_updated_at": time.time(),
            }
            result = self._snapshot(userid, session)
            previous = previous if previous != target else None
            if on_change:
                on_change(result, previous)
            return result, previous


connect_registry = ConnectRegistry()
