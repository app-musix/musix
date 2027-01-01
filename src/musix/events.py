import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Generator
from uuid import uuid4


@dataclass
class Event:
    id: str
    type: str
    data: Any
    timestamp: float


@dataclass
class Listener:
    queue: queue.Queue
    userid: int | None
    device_id: str | None
    connection_id: str | None = None
    closed: threading.Event = field(default_factory=threading.Event)


_CLOSED = object()


class Events:
    def __init__(self):
        self._listeners: dict[str, Listener] = {}
        self._lock = threading.Lock()
        self._message_counter = 0

    @staticmethod
    def _close(listener: Listener):
        listener.closed.set()
        # Wake a blocked generator and discard events for the old connection.
        while True:
            try:
                listener.queue.get_nowait()
            except queue.Empty:
                break
        listener.queue.put_nowait(_CLOSED)

    def _dispatch(self, event_type: str, data: Any, matches: Callable[[Listener], bool]):
        with self._lock:
            event = Event(str(self._message_counter), event_type, data, time.time())
            self._message_counter += 1
            for listener_id, listener in list(self._listeners.items()):
                if not matches(listener):
                    continue
                try:
                    listener.queue.put_nowait(event)
                except queue.Full:
                    self._close(listener)
                    del self._listeners[listener_id]

    def dispatch(self, event_type: str, data: Any = None):
        """Broadcast legacy events. Connect events must be addressed explicitly."""
        if event_type.startswith("connect:"):
            raise ValueError("Connect events require an authenticated recipient")
        self._dispatch(event_type, data, lambda _: True)

    def dispatch_to_user(self, userid: int, event_type: str, data: Any = None,
                         exclude_device_id: str | None = None):
        self._dispatch(event_type, data, lambda listener: (
            listener.userid == userid and listener.device_id is not None
            and listener.device_id != exclude_device_id
        ))

    def dispatch_to_device(self, userid: int, device_id: str, event_type: str, data: Any = None):
        self._dispatch(event_type, data, lambda listener: (
            listener.userid == userid and listener.device_id == device_id
            and device_id is not None
        ))

    def listen(self, timeout: float | None = 5, userid: int | None = None,
               device_id: str | None = None, on_heartbeat: Callable | None = None,
               on_open: Callable | None = None, connection_id: str | None = None) -> Generator[tuple[str, Any], None, None]:
        listener_id = str(uuid4())
        listener = Listener(queue.Queue(maxsize=100), userid, device_id, connection_id)
        with self._lock:
            matching = [(key, old) for key, old in self._listeners.items()
                        if userid is not None and device_id and (old.userid, old.device_id) == (userid, device_id)]
            duplicate = any(not connection_id or old.connection_id != connection_id for _, old in matching)
            if not duplicate:
                for key, old in matching:
                    self._close(old)
                    del self._listeners[key]
                self._listeners[listener_id] = listener
        if duplicate:
            yield ("collision", {"type": "connect:collision", "data": {}, "timestamp": time.time()})
            return
        try:
            if on_open:
                initial = on_open()
                if initial is not None:
                    yield ("init", {"type": "connect:init", "data": initial, "timestamp": time.time()})
            while True:
                try:
                    event = listener.queue.get(timeout=timeout)
                    if event is _CLOSED or listener.closed.is_set():
                        return
                    if on_heartbeat and on_heartbeat() is False:
                        return
                except queue.Empty:
                    if on_heartbeat and on_heartbeat() is False:
                        return
                    event = Event("heartbeat", "heartbeat", None, time.time())
                yield (event.id, {"type": event.type, "data": event.data, "timestamp": event.timestamp})
        finally:
            with self._lock:
                self._listeners.pop(listener_id, None)

    def get_listener_count(self) -> int:
        with self._lock:
            return len(self._listeners)

    def clear_listeners(self):
        with self._lock:
            for listener in self._listeners.values():
                self._close(listener)
            self._listeners.clear()


events = Events()
