"""Server-Sent-Events (SSE) streaming shim for the otari gateway clients.

The OpenAPI-generated core in :mod:`otari._client` buffers the full HTTP
response before deserializing, so it *cannot* stream. (This is a known upstream
OpenAPI Generator limitation.) For ``stream=True`` on chat, responses, and
messages, the SDK hand-writes the stream here: a raw streaming POST via
``httpx`` that parses ``text/event-stream`` framing and yields typed chunks.

Wire format (gateway emits the OpenAI / Anthropic SSE convention):

    event: <name>\\n          (optional; responses and messages use it)
    data: {"id": "...", ...}\\n
    \\n

``data:`` lines accumulate until a blank line dispatches the event; ``:``
comment lines and ``id:``/``retry:`` fields are ignored.

How each stream ends:

- chat: ``data: [DONE]``, or end of body after a choice reported a
  ``finish_reason`` (OpenAI-compatible servers that omit ``[DONE]``).
- responses: ``data: [DONE]``, or end of body after ``response.completed``,
  ``response.incomplete`` or ``response.failed``. ``response.failed`` is a
  protocol event: it is yielded like any other event, not raised.
- messages: ``message_stop`` (nothing after it is read), or ``[DONE]``.

An error event (a top-level ``error`` object, ``type == "error"`` or an
``event: error`` frame) raises :class:`otari.errors.StreamingError` carrying
only the gateway's ``error.message``; nothing after it is read, so a trailing
``[DONE]`` cannot turn it into success. A body that ends before its stream's
terminator raises :class:`~otari.errors.StreamingError` (truncation), and so do
transport failures and timeouts while reading the body. When the explicit
``idle`` knob (:class:`otari.Timeouts`) is the timer that fired, the error is
:class:`~otari.errors.StreamIdleTimeoutError`, which is both a
``StreamingError`` and a ``RequestTimeoutError``. Exception messages never
contain raw event payloads.

``parse_chunk`` decides the yielded type per endpoint:

- chat -> typed :class:`otari._client.models.ChatCompletionChunk`
- responses / messages -> the parsed JSON ``dict`` (no single typed chunk model
  exists for these provider-shaped event streams; callers get the raw event).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Literal

import httpx
from pydantic import ValidationError

from otari._base import REQUEST_ID_HEADER_NAME, _header_get, _valid_code, _valid_header_id
from otari._client.models.chat_completion_chunk import ChatCompletionChunk
from otari.errors import StreamIdleTimeoutError, StreamingError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

    from otari._timeouts import Budget

StreamKind = Literal["chat", "responses", "messages"]

_DONE = "[DONE]"

TRUNCATED_MESSAGE = "stream ended before completion; the response was truncated"
ERROR_EVENT_MESSAGE = "the gateway reported an error during the stream"
INVALID_CHUNK_MESSAGE = "received a chat completion chunk that does not match the expected shape"

_RESPONSES_TERMINAL_TYPES = frozenset({"response.completed", "response.incomplete", "response.failed"})


def parse_chunk(kind: StreamKind, payload: str, request_id: str | None = None) -> Any:
    """Parse one SSE ``data:`` payload into the chunk type for ``kind``.

    Chat yields a typed :class:`ChatCompletionChunk`; responses/messages yield
    the parsed JSON ``dict`` (their event streams have no single typed model).
    Raises :class:`StreamingError` (without the payload) when it cannot parse.
    """
    return _to_chunk(kind, _decode(payload, request_id), request_id)


def _decode(payload: str, request_id: str | None) -> Any:
    try:
        return json.loads(payload)
    except json.JSONDecodeError as exc:
        # Only the decoder's structural error: never the payload itself.
        msg = f"received a stream event that is not valid JSON ({exc.msg} at char {exc.pos})"
        raise StreamingError(msg, request_id=request_id) from None


def _to_chunk(kind: StreamKind, event: Any, request_id: str | None) -> Any:
    if kind != "chat":
        return event
    try:
        chunk = ChatCompletionChunk.from_dict(event)
    except (ValidationError, TypeError, ValueError, KeyError):
        # Pydantic's message embeds the offending input; keep it out.
        raise StreamingError(INVALID_CHUNK_MESSAGE, request_id=request_id) from None
    if chunk is None:
        raise StreamingError(INVALID_CHUNK_MESSAGE, request_id=request_id)
    return chunk


def _error_from_event(event_name: str | None, event: Any, request_id: str | None) -> StreamingError | None:
    """Return the error an event reports, or ``None`` when it is not an error event."""
    is_dict = isinstance(event, dict)
    nested = event.get("error") if is_dict else None
    if isinstance(nested, dict):
        message: Any = nested.get("message")
        code = _valid_code(nested.get("code")) or _valid_code(event.get("code"))
    elif is_dict and event.get("type") == "error":
        # Upstream Responses passthrough: {"type": "error", "code": ..., "message": ...}.
        message = event.get("message")
        code = _valid_code(event.get("code"))
    elif event_name == "error":
        message = None
        code = None
    else:
        return None
    text = message.strip() if isinstance(message, str) else ""
    return StreamingError(text or ERROR_EVENT_MESSAGE, code=code, request_id=request_id)


class _SSEState:
    """Kind-aware SSE event assembly and termination tracking (I/O free)."""

    def __init__(
        self,
        kind: StreamKind,
        on_payload: Callable[[str], None] | None,
        request_id: str | None,
    ) -> None:
        self.kind = kind
        self.on_payload = on_payload
        self.request_id = request_id
        self.done = False
        self._terminal_seen = False
        self._event_name: str | None = None
        self._data: list[str] = []

    def feed(self, line: str) -> list[Any]:
        """Consume one line; return the chunks it completes (usually none or one)."""
        line = line.rstrip("\r\n")
        if not line:
            return self._dispatch()
        if line.startswith(":"):
            return []
        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._data.append(value)
        elif field == "event":
            self._event_name = value.strip() or None
        return []

    def finish(self) -> list[Any]:
        """Handle end of body: dispatch a pending event, then require a terminator."""
        chunks = self._dispatch()
        if not self.done:
            if not self._terminal_seen:
                raise self._error(TRUNCATED_MESSAGE)
            self.done = True
        return chunks

    def _error(self, message: str) -> StreamingError:
        return StreamingError(message, request_id=self.request_id)

    def _dispatch(self) -> list[Any]:
        event_name, self._event_name = self._event_name, None
        data, self._data = self._data, []
        if not data:
            return []
        payload = "\n".join(data).strip()
        if payload == _DONE:
            self.done = True
            return []
        if event_name == "ping":
            return []
        event = _decode(payload, self.request_id)
        error = _error_from_event(event_name, event, self.request_id)
        if error is not None:
            raise error
        if not isinstance(event, dict):
            raise self._error("received a stream event that is not a JSON object")
        event_type = event.get("type")
        if self.kind == "messages" and event_type == "ping":
            return []
        chunk = _to_chunk(self.kind, event, self.request_id)
        if self.on_payload is not None:
            self.on_payload(payload)
        if self.kind == "chat":
            choices = event.get("choices")
            if isinstance(choices, list) and any(
                isinstance(choice, dict) and choice.get("finish_reason") is not None for choice in choices
            ):
                self._terminal_seen = True
        elif self.kind == "responses":
            if event_type in _RESPONSES_TERMINAL_TYPES:
                self._terminal_seen = True
        elif event_type == "message_stop":
            # Messages has no [DONE]: message_stop ends the stream.
            self.done = True
        return [chunk]


def _transport_error(
    exc: httpx.RequestError, request_id: str | None, idle: Budget | None = None
) -> StreamingError:
    if isinstance(exc, httpx.ReadTimeout) and idle is not None and idle.armed:
        # The explicit idle knob fired: a RequestTimeoutError that is also a StreamingError.
        return StreamIdleTimeoutError(
            idle.message, phase="idle", timeout=idle.value, original_error=exc, request_id=request_id
        )
    if isinstance(exc, httpx.TimeoutException):
        message = "the stream timed out before completion"
    else:
        message = "the stream failed before completion (transport error)"
    return StreamingError(message, original_error=exc, request_id=request_id)


def _stream_request_id(response: httpx.Response) -> str | None:
    return _valid_header_id(_header_get(response.headers, REQUEST_ID_HEADER_NAME))


def iter_sse(
    response: httpx.Response,
    kind: StreamKind,
    on_payload: Callable[[str], None] | None = None,
    *,
    on_complete: Callable[[], None] | None = None,
    idle: Budget | None = None,
) -> Iterator[Any]:
    """Yield parsed chunks from a *synchronous* streaming httpx response.

    Returns when the stream reaches its terminator (see the module docstring)
    and raises :class:`StreamingError` on an error event, a truncated body, an
    unparseable event or a transport failure. Stops reading the body at the
    terminator or the error. ``on_payload`` sees each yielded event's raw
    ``data:`` payload; ``on_complete`` runs once the stream ended legitimately.
    ``idle`` is the body's read timeout when an explicit knob set it: a read
    timeout then raises :class:`~otari.errors.StreamIdleTimeoutError` instead
    of a plain :class:`StreamingError`. The caller owns the response and must
    close it.
    """
    request_id = _stream_request_id(response)
    state = _SSEState(kind, on_payload, request_id)
    lines = response.iter_lines()
    try:
        while not state.done:
            try:
                line = next(lines, None)
            except httpx.RequestError as exc:
                raise _transport_error(exc, request_id, idle) from exc
            chunks = state.finish() if line is None else state.feed(line)
            yield from chunks
            if line is None:
                break
    finally:
        close = getattr(lines, "close", None)
        if close is not None:
            close()
    if on_complete is not None:
        on_complete()


async def aiter_sse(
    response: httpx.Response,
    kind: StreamKind,
    on_payload: Callable[[str], None] | None = None,
    *,
    on_complete: Callable[[], None] | None = None,
    idle: Budget | None = None,
) -> AsyncIterator[Any]:
    """Yield parsed chunks from an *asynchronous* streaming httpx response.

    Same termination, error and callback rules as :func:`iter_sse`.
    """
    request_id = _stream_request_id(response)
    state = _SSEState(kind, on_payload, request_id)
    lines = response.aiter_lines()
    try:
        while not state.done:
            try:
                line: str | None = await anext(lines, None)
            except httpx.RequestError as exc:
                raise _transport_error(exc, request_id, idle) from exc
            chunks = state.finish() if line is None else state.feed(line)
            for chunk in chunks:
                yield chunk
            if line is None:
                break
    finally:
        aclose = getattr(lines, "aclose", None)
        if aclose is not None:
            await aclose()
    if on_complete is not None:
        on_complete()
