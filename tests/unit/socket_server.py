"""A scripted local HTTP/1.1 server on a real socket, for timeout and cancellation tests.

``respx`` replaces the transport, so it cannot model time: a stalled header, a
body that stops halfway or a client hanging up. This server runs one handler per
connection in a thread; the handler reads the request and then writes exactly
the bytes (and pauses) the scenario needs. Stalls are not sleeps:
:meth:`Conn.wait_closed` blocks until the client closes the socket, which is
also how the tests observe that a timeout, a cancel or a consumer ``close()``
released the connection.
"""

from __future__ import annotations

import contextlib
import json
import socket
import threading
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

STALL_LIMIT = 10.0
"""Upper bound on any stall, so a broken test fails instead of hanging the suite."""

_POLL = 0.05


class Conn:
    """One accepted connection, as seen by a scenario handler."""

    def __init__(self, server: ScriptedServer, sock: socket.socket) -> None:
        self.server = server
        self.sock = sock

    def read_request(self) -> bytes:
        """Read one request (headers and a ``Content-Length`` body); return the body."""
        self.sock.settimeout(STALL_LIMIT)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.sock.recv(65536)
            if not chunk:
                return b""
            data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value.strip())
        while len(body) < length:
            chunk = self.sock.recv(65536)
            if not chunk:
                break
            body += chunk
        self.server.bodies.append(body)
        self.server.request_seen.set()
        return body

    def send(self, data: bytes | str) -> None:
        self.sock.sendall(data.encode() if isinstance(data, str) else data)

    def send_head(self, status: int = 200, headers: dict[str, str] | None = None) -> None:
        reason = {200: "OK", 504: "Gateway Timeout"}.get(status, "Status")
        lines = [f"HTTP/1.1 {status} {reason}"]
        lines += [f"{name}: {value}" for name, value in (headers or {}).items()]
        self.send("\r\n".join(lines) + "\r\n\r\n")

    def send_json(self, status: int, payload: Any, headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload).encode()
        self.send_head(
            status,
            {"Content-Type": "application/json", "Content-Length": str(len(body)), **(headers or {})},
        )
        self.send(body)

    def wait_closed(self, limit: float = STALL_LIMIT) -> bool:
        """Block until the client closes the connection (or ``limit`` passes); record when.

        Polls in short steps so :meth:`ScriptedServer.close` ends it promptly:
        another thread's ``shutdown()`` does not wake a blocked ``recv()`` on
        every platform.
        """
        self.sock.settimeout(_POLL)
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline and not self.server.closed:
            try:
                if not self.sock.recv(65536):
                    break
            except TimeoutError:
                continue
            except OSError:
                break
        else:
            return False
        self.server.mark_disconnected()
        return True

    def pause(self, seconds: float) -> None:
        """Wait ``seconds`` (a slow, not stalled, server), ending early if the server closes."""
        self.server._closed.wait(seconds)


class ScriptedServer:
    """Serve every connection with ``handler`` until closed."""

    def __init__(self, handler: Callable[[Conn], None]) -> None:
        self._handler = handler
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.bodies: list[bytes] = []
        self.connections = 0
        self.request_seen = threading.Event()
        self.disconnected = threading.Event()
        self.disconnected_at: float | None = None
        self._closed = threading.Event()
        self._socks: list[socket.socket] = []
        self._threads: list[threading.Thread] = []
        self._accept = threading.Thread(target=self._serve, daemon=True)
        self._accept.start()

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def mark_disconnected(self) -> None:
        if self.disconnected_at is None:
            self.disconnected_at = time.monotonic()
        self.disconnected.set()

    def _serve(self) -> None:
        # Poll: closing a listener does not wake a blocked accept() on every platform.
        self._listener.settimeout(0.05)
        while not self._closed.is_set():
            try:
                sock, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            sock.settimeout(None)
            self.connections += 1
            self._socks.append(sock)
            thread = threading.Thread(target=self._run, args=(sock,), daemon=True)
            self._threads.append(thread)
            thread.start()

    def _run(self, sock: socket.socket) -> None:
        with contextlib.suppress(OSError), sock:
            self._handler(Conn(self, sock))

    def close(self) -> None:
        """Stop accepting and hang up on every connection. Safe to call more than once."""
        self._closed.set()
        self._accept.join(2)
        self._listener.close()
        for sock in self._socks:
            # shutdown() wakes a handler blocked in recv(); close() alone may not.
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                sock.close()
        for thread in self._threads:
            thread.join(2)


# -- Scenario handlers (spec section 4 fixtures) --------------------------------

SSE_HEADERS = {"Content-Type": "text/event-stream", "Otari-Request-ID": "req-deadline-1"}


def chat_event(content: str | None = "Hi", finish_reason: str | None = None) -> str:
    delta = {} if content is None else {"content": content}
    chunk = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(chunk)}\n\n"


EMBEDDING_RESPONSE: dict[str, Any] = {
    "object": "list",
    "model": "openai:text-embedding-3-small",
    "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
    "usage": {"prompt_tokens": 1, "total_tokens": 1},
}


def slow_headers(conn: Conn) -> None:
    """F2: read the request, never answer; record when the client gives up."""
    conn.read_request()
    conn.wait_closed()


def stalled_body(conn: Conn) -> None:
    """F3: headers with ``Content-Length`` and half of the body, then stall."""
    conn.read_request()
    body = json.dumps(EMBEDDING_RESPONSE).encode()
    conn.send_head(200, {"Content-Type": "application/json", "Content-Length": str(len(body))})
    conn.send(body[: len(body) // 2])
    conn.wait_closed()


def stream_stall(conn: Conn) -> None:
    """F4: SSE headers and one event, then stall."""
    conn.read_request()
    conn.send_head(200, SSE_HEADERS)
    conn.send(chat_event("Hi"))
    conn.wait_closed()


def gateway_504(conn: Conn) -> None:
    """F8: the gateway answers 504."""
    conn.read_request()
    conn.send_json(504, {"detail": "upstream timed out"})
    conn.wait_closed()


def tls_stall(conn: Conn) -> None:
    """Accept TCP, never answer the TLS ClientHello: the connect phase stalls locally."""
    conn.sock.settimeout(STALL_LIMIT)
    with contextlib.suppress(OSError):
        conn.sock.recv(65536)
    conn.wait_closed()


def delayed_json(delay: float, payload: Any) -> Callable[[Conn], None]:
    """Answer after ``delay`` seconds (a server that is slow but not stalled)."""

    def handler(conn: Conn) -> None:
        conn.read_request()
        conn.pause(delay)
        conn.send_json(200, payload)
        conn.wait_closed()

    return handler


def sse_paced(frames: list[str], interval: float, *, delay: float = 0.0) -> Callable[[Conn], None]:
    """F5/F6: after ``delay``, send SSE headers and ``frames`` one every ``interval`` seconds, then close."""

    def handler(conn: Conn) -> None:
        conn.read_request()
        conn.pause(delay)
        conn.send_head(200, SSE_HEADERS)
        for frame in frames:
            conn.pause(interval)
            conn.send(frame)

    return handler
