"""Track the HTTP call that is generating a reply so Stop can close it.

Each agent run gets its own ticket. Stopping one cloud request closes that
socket and leaves another run's request alone. A kill closes every ticket.
"""

from contextvars import ContextVar
import logging
import socket
import threading
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# Set by AgentLoop for the worker that is inside run_task.
model_run_id: ContextVar[Optional[str]] = ContextVar("eidos_model_run_id", default=None)


class InflightRequest:
    """One in-flight model HTTP call.

    Stop sets the cancel flag and closes the live session or response so a
    blocked read returns instead of waiting for the model to finish.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._session: Any = None
        self._response: Any = None
        self._cancelled = threading.Event()

    def reset(self) -> None:
        """Allow the next task to start a fresh request."""
        self._cancelled.clear()

    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def arm(self, session: Any) -> None:
        """Remember a session so Stop can close it before the response exists."""
        with self._lock:
            self._session = session
            cancel = self._cancelled.is_set()
        if cancel:
            self._close(session)

    def bind(self, response: Any) -> None:
        """Remember a streaming response so Stop can close the socket."""
        with self._lock:
            self._response = response
            cancel = self._cancelled.is_set()
        if cancel:
            self._close(response)

    def release(self, *, session: Any = None, response: Any = None) -> None:
        with self._lock:
            if session is not None and self._session is session:
                self._session = None
            if response is not None and self._response is response:
                self._response = None

    def abort(self) -> None:
        """Mark this call cancelled and interrupt whatever is currently open."""
        self._cancelled.set()
        with self._lock:
            session = self._session
            response = self._response
        self._close(response)
        self._close(session)

    @staticmethod
    def _find_socket(obj: Any) -> Optional[socket.socket]:
        """Locate the live socket under a requests/urllib3 response, if any."""
        seen = set()
        stack = [obj]
        while stack and len(seen) < 100:
            cur = stack.pop()
            if cur is None or id(cur) in seen:
                continue
            seen.add(id(cur))
            if isinstance(cur, socket.socket):
                return cur
            for attr in ("raw", "_original_response", "_connection", "connection", "fp", "_fp", "sock", "_sock"):
                try:
                    nxt = getattr(cur, attr, None)
                except Exception:
                    continue
                if nxt is not None and not isinstance(nxt, (str, bytes, int, float, bool)):
                    stack.append(nxt)
        return None

    @classmethod
    def _close(cls, obj: Optional[Any]) -> None:
        """Interrupt a blocked read without ever stalling the calling thread.

        ``Response.close()`` from another thread blocks behind the in-progress
        buffered read (it waits on the reader's lock), which froze the pill UI
        thread and the gateway event loop on Stop. Shutting down the underlying
        socket first wakes the reader with EOF; when no socket is reachable,
        the close runs on a daemon thread so abort() always returns promptly.
        """
        if obj is None:
            return
        sock = cls._find_socket(obj)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            cls._close_quietly(obj)
            return
        thread = threading.Thread(
            target=cls._close_quietly, args=(obj,), name="InflightClose", daemon=True
        )
        thread.start()

    @staticmethod
    def _close_quietly(obj: Any) -> None:
        try:
            obj.close()
        except Exception:
            logger.debug("Failed to close in-flight model request", exc_info=True)


class InflightBoard:
    """Cancel tickets keyed by agent run.

    Cloud clients use one board so two API calls do not share a socket.
    ``abort(None)`` closes every ticket. ``abort(run_id)`` closes one.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tickets: Dict[str, InflightRequest] = {}

    def _key(self, run_id: Optional[str]) -> str:
        if run_id is not None:
            return run_id
        return model_run_id.get() or ""

    def current(self, run_id: Optional[str] = None) -> InflightRequest:
        key = self._key(run_id)
        with self._lock:
            ticket = self._tickets.get(key)
            if ticket is None:
                ticket = InflightRequest()
                self._tickets[key] = ticket
            return ticket

    def reset(self, run_id: Optional[str] = None) -> None:
        """Replace this run's ticket. Other runs keep theirs."""
        key = self._key(run_id)
        with self._lock:
            self._tickets[key] = InflightRequest()

    def abort(self, run_id: Optional[str] = None) -> None:
        if run_id is None:
            self.abort_all()
            return
        with self._lock:
            ticket = self._tickets.get(run_id)
        if ticket is not None:
            ticket.abort()

    def abort_all(self) -> None:
        with self._lock:
            tickets = list(self._tickets.values())
        for ticket in tickets:
            ticket.abort()

    def drop(self, run_id: str) -> None:
        with self._lock:
            self._tickets.pop(run_id, None)
