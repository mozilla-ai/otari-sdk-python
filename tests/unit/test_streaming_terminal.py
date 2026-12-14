"""Terminal rules of the SSE streaming shim: how each stream kind ends or fails.

Bodies are in-memory byte streams served through ``respx``. Each one records how
many of its chunks were read and whether it was closed, so the tests can assert
that the shim stops reading at a terminator or an error and always releases the
HTTP response.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import respx

from otari import AsyncOtariStream, OtariStream, StreamingError
from otari._client.models.chat_completion_chunk import ChatCompletionChunk
from otari._streaming import TRUNCATED_MESSAGE
from otari.async_client import AsyncOtariClient
from otari.client import OtariClient
from otari.response_metadata import CostNotReported, CostReported

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

BASE = "http://localhost:8000"
REQUEST_ID = "req-stream-1"
SECRET = "PRIVATE-PROMPT-TEXT"  # noqa: S105 - a marker that must never leak

ENDPOINTS: dict[str, tuple[str, str, dict[str, Any]]] = {
    "chat": (
        "/chat/completions",
        "completion",
        {"model": "openai:gpt-4o-mini", "messages": [{"role": "user", "content": "Hi"}]},
    ),
    "responses": ("/responses", "response", {"model": "openai:gpt-4o-mini", "input": "Hi"}),
    "messages": (
        "/messages",
        "message",
        {
            "model": "anthropic:claude-3-5-sonnet",
            "messages": [{"role": "user", "content": "Hi"}],
            "max_tokens": 64,
        },
    ),
}

USAGE = {"cost_usd": "0.012400", "pricing_source": "deployment"}
REPORTED = CostReported(cost_usd="0.012400", pricing_source="deployment")


def _chat(content: str | None = "Hi", finish_reason: str | None = None, **extra: Any) -> str:
    delta = {} if content is None else {"content": content}
    return json.dumps(
        {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "m",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
            **extra,
        }
    )


CHAT_DELTA = _chat()
CHAT_FINISH = _chat(None, "stop", usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2, **USAGE})
RESP_CREATED = '{"type":"response.created"}'
RESP_COMPLETED = json.dumps(
    {
        "type": "response.completed",
        "response": {"id": "r1", "usage": {"total_tokens": 2, **USAGE}},
    }
)
RESP_FAILED = '{"type":"response.failed","response":{"id":"r1","error":{"message":"bad"}}}'
MSG_START = '{"type":"message_start"}'
MSG_DELTA = json.dumps({"type": "message_delta", "usage": {"output_tokens": 1, **USAGE}})
MSG_STOP = '{"type":"message_stop"}'


def data(payload: str) -> bytes:
    return f"data: {payload}\n\n".encode()


def named(event: str, payload: str) -> bytes:
    return f"event: {event}\ndata: {payload}\n\n".encode()


DONE = data("[DONE]")


class TrackedBody(httpx.SyncByteStream, httpx.AsyncByteStream):
    """A response body that records reads and closure, optionally failing mid-body."""

    def __init__(self, *chunks: bytes, fail_with: Exception | None = None) -> None:
        self.chunks = chunks
        self.fail_with = fail_with
        self.read = 0
        self.closed = False

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self.chunks:
            self.read += 1
            yield chunk
        if self.fail_with is not None:
            raise self.fail_with

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.read += 1
            yield chunk
        if self.fail_with is not None:
            raise self.fail_with

    def close(self) -> None:
        self.closed = True

    async def aclose(self) -> None:
        self.closed = True


def _mock(endpoint: str, body: TrackedBody) -> None:
    respx.post(f"{BASE}/api/v1{ENDPOINTS[endpoint][0]}").mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "Otari-Request-ID": REQUEST_ID},
            stream=body,
        )
    )


def _open_sync(endpoint: str) -> OtariStream[Any]:
    _, method, kwargs = ENDPOINTS[endpoint]
    client = OtariClient(api_base=BASE, api_key="vk")
    return getattr(client.with_response_metadata, method)(**kwargs, stream=True)  # type: ignore[no-any-return]


async def _open_async(endpoint: str) -> AsyncOtariStream[Any]:
    _, method, kwargs = ENDPOINTS[endpoint]
    client = AsyncOtariClient(api_base=BASE, api_key="vk")
    return await getattr(client.with_response_metadata, method)(**kwargs, stream=True)  # type: ignore[no-any-return]


async def _run(
    mode: str, endpoint: str, body: TrackedBody
) -> tuple[list[Any], StreamingError | None, OtariStream[Any] | AsyncOtariStream[Any]]:
    """Drain one stream; return its events, the StreamingError it raised (if any), and it."""
    _mock(endpoint, body)
    events: list[Any] = []
    error: StreamingError | None = None
    if mode == "sync":
        sync_stream = _open_sync(endpoint)
        try:
            for event in sync_stream:
                events.append(event)  # noqa: PERF402 - keep events yielded before an error
        except StreamingError as exc:
            error = exc
        return events, error, sync_stream
    async_stream = await _open_async(endpoint)
    try:
        async for event in async_stream:
            events.append(event)  # noqa: PERF401 - keep events yielded before an error
    except StreamingError as exc:
        error = exc
    return events, error, async_stream


MODES = pytest.mark.parametrize("mode", ["sync", "async"])


class TestLegitimateEndings:
    @MODES
    @respx.mock
    async def test_chat_done(self, mode: str) -> None:
        body = TrackedBody(data(CHAT_DELTA), data(CHAT_FINISH), DONE)
        events, error, stream = await _run(mode, "chat", body)
        assert error is None
        assert len(events) == 2
        assert all(isinstance(e, ChatCompletionChunk) for e in events)
        assert stream.metadata.cost == REPORTED
        assert body.closed

    @MODES
    @respx.mock
    async def test_chat_eof_after_finish_reason(self, mode: str) -> None:
        body = TrackedBody(data(CHAT_DELTA), data(CHAT_FINISH))
        events, error, stream = await _run(mode, "chat", body)
        assert error is None
        assert len(events) == 2
        assert stream.metadata.cost == REPORTED
        assert body.closed

    @MODES
    @respx.mock
    async def test_responses_done(self, mode: str) -> None:
        body = TrackedBody(data(RESP_CREATED), data(RESP_COMPLETED), DONE)
        events, error, stream = await _run(mode, "responses", body)
        assert error is None
        assert [e["type"] for e in events] == ["response.created", "response.completed"]
        assert stream.metadata.cost == REPORTED

    @MODES
    @respx.mock
    async def test_responses_eof_after_completed(self, mode: str) -> None:
        body = TrackedBody(named("response.created", RESP_CREATED), named("response.completed", RESP_COMPLETED))
        events, error, stream = await _run(mode, "responses", body)
        assert error is None
        assert len(events) == 2
        assert stream.metadata.cost == REPORTED
        assert body.closed

    @MODES
    @respx.mock
    async def test_response_failed_is_yielded_not_raised(self, mode: str) -> None:
        body = TrackedBody(data(RESP_CREATED), named("response.failed", RESP_FAILED))
        events, error, _ = await _run(mode, "responses", body)
        assert error is None
        assert events[-1] == json.loads(RESP_FAILED)

    @MODES
    @respx.mock
    async def test_messages_message_stop_ends_without_reading_further(self, mode: str) -> None:
        trailing = data('{"type":"content_block_delta"}')
        body = TrackedBody(
            named("message_start", MSG_START),
            named("message_delta", MSG_DELTA),
            named("message_stop", MSG_STOP),
            trailing,
        )
        events, error, stream = await _run(mode, "messages", body)
        assert error is None
        assert [e["type"] for e in events] == ["message_start", "message_delta", "message_stop"]
        assert stream.metadata.cost == REPORTED
        assert body.read == 3
        assert body.closed

    @MODES
    @respx.mock
    async def test_ping_events_and_comments_are_ignored(self, mode: str) -> None:
        body = TrackedBody(
            b": keepalive\n\n",
            named("message_start", MSG_START),
            named("ping", '{"type": "ping"}'),
            b": keepalive\n\n",
            named("message_stop", MSG_STOP),
        )
        events, error, _ = await _run(mode, "messages", body)
        assert error is None
        assert [e["type"] for e in events] == ["message_start", "message_stop"]

    @respx.mock
    async def test_multi_line_data_is_joined(self) -> None:
        body = TrackedBody(b'data: {"type":\ndata: "message_stop"}\n\n')
        events, error, _ = await _run("sync", "messages", body)
        assert error is None
        assert events == [{"type": "message_stop"}]


class TestErrorEvents:
    @MODES
    @respx.mock
    async def test_chat_error_then_done_raises_once_and_stops(self, mode: str) -> None:
        error_frame = json.dumps(
            {
                "error": {
                    "message": "provider failed",
                    "type": "server_error",
                    "code": "provider_error",
                    "provider_failure": {"detail": SECRET},
                }
            }
        )
        body = TrackedBody(data(CHAT_DELTA), data(error_frame), DONE, data(CHAT_DELTA))
        events, error, stream = await _run(mode, "chat", body)
        assert len(events) == 1
        assert isinstance(error, StreamingError)
        assert error.message == "provider failed"
        assert str(error) == "provider failed"
        assert error.code == "provider_error"
        assert error.request_id == REQUEST_ID
        assert error.status_code is None
        assert SECRET not in str(error)
        assert body.read == 2
        assert body.closed
        assert isinstance(stream.metadata.cost, CostNotReported)
        assert stream.metadata.request_id == REQUEST_ID

    @MODES
    @respx.mock
    async def test_chat_error_after_usage_does_not_report_cost(self, mode: str) -> None:
        error_frame = '{"error":{"message":"late failure","type":"server_error"}}'
        body = TrackedBody(data(CHAT_DELTA), data(CHAT_FINISH), data(error_frame), DONE)
        _, error, stream = await _run(mode, "chat", body)
        assert isinstance(error, StreamingError)
        assert isinstance(stream.metadata.cost, CostNotReported)

    @MODES
    @respx.mock
    async def test_responses_event_error_raises(self, mode: str) -> None:
        body = TrackedBody(
            named("response.created", RESP_CREATED),
            named("error", '{"error":{"message":"upstream gone","type":"server_error"}}'),
        )
        events, error, _ = await _run(mode, "responses", body)
        assert len(events) == 1
        assert isinstance(error, StreamingError)
        assert error.message == "upstream gone"
        assert error.code is None
        assert body.closed

    @respx.mock
    async def test_responses_passthrough_type_error_raises(self) -> None:
        body = TrackedBody(data('{"type":"error","code":"rate_limit_exceeded","message":"slow down"}'), DONE)
        _, error, _ = await _run("sync", "responses", body)
        assert isinstance(error, StreamingError)
        assert error.message == "slow down"
        assert error.code == "rate_limit_exceeded"

    @MODES
    @respx.mock
    async def test_messages_event_error_raises(self, mode: str) -> None:
        body = TrackedBody(
            named("message_start", MSG_START),
            named("error", '{"type":"error","error":{"type":"api_error","message":"overloaded"}}'),
            named("message_stop", MSG_STOP),
        )
        events, error, _ = await _run(mode, "messages", body)
        assert len(events) == 1
        assert isinstance(error, StreamingError)
        assert error.message == "overloaded"
        assert body.read == 2

    @respx.mock
    async def test_malformed_code_is_dropped_and_missing_message_is_fixed(self) -> None:
        body = TrackedBody(data(json.dumps({"error": {"code": "Not A Code", "detail": SECRET}})))
        _, error, _ = await _run("sync", "chat", body)
        assert isinstance(error, StreamingError)
        assert error.code is None
        assert error.message == "the gateway reported an error during the stream"
        assert SECRET not in str(error)


class TestTruncation:
    @pytest.mark.parametrize(
        ("endpoint", "chunks"),
        [
            ("chat", (data(CHAT_DELTA),)),
            ("chat", ()),
            ("responses", (data(RESP_CREATED),)),
            ("messages", (named("message_start", MSG_START), named("message_delta", MSG_DELTA))),
        ],
    )
    @MODES
    @respx.mock
    async def test_early_eof_raises(self, mode: str, endpoint: str, chunks: tuple[bytes, ...]) -> None:
        body = TrackedBody(*chunks)
        events, error, stream = await _run(mode, endpoint, body)
        assert len(events) == len(chunks)
        assert isinstance(error, StreamingError)
        assert error.message == TRUNCATED_MESSAGE
        assert error.request_id == REQUEST_ID
        assert isinstance(stream.metadata.cost, CostNotReported)
        assert body.closed

    @MODES
    @respx.mock
    async def test_timeout_mid_body_surfaces(self, mode: str) -> None:
        timeout = httpx.ReadTimeout("timed out")
        body = TrackedBody(data(CHAT_DELTA), fail_with=timeout)
        events, error, _ = await _run(mode, "chat", body)
        assert len(events) == 1
        assert isinstance(error, StreamingError)
        assert error.__cause__ is timeout
        assert error.original_error is timeout
        assert error.message == "the stream timed out before completion"
        assert body.closed

    @respx.mock
    async def test_transport_error_mid_body_surfaces(self) -> None:
        body = TrackedBody(data(RESP_CREATED), fail_with=httpx.RemoteProtocolError("peer closed"))
        _, error, _ = await _run("sync", "responses", body)
        assert isinstance(error, StreamingError)
        assert isinstance(error.__cause__, httpx.RemoteProtocolError)


class TestSafeErrors:
    @MODES
    @respx.mock
    async def test_invalid_json_does_not_leak_payload(self, mode: str) -> None:
        body = TrackedBody(data(f'{{"text": "{SECRET}"'), DONE)
        _, error, _ = await _run(mode, "responses", body)
        assert isinstance(error, StreamingError)
        assert SECRET not in str(error)
        assert error.__cause__ is None
        assert "not valid JSON" in error.message
        assert body.closed

    @MODES
    @respx.mock
    async def test_invalid_chat_chunk_does_not_leak_payload(self, mode: str) -> None:
        bad = json.dumps({"id": "c1", "choices": [{"delta": {"content": SECRET}}], "created": "x"})
        body = TrackedBody(data(bad), DONE)
        _, error, _ = await _run(mode, "chat", body)
        assert isinstance(error, StreamingError)
        assert SECRET not in str(error)
        assert error.__cause__ is None
        assert error.__suppress_context__
        assert body.closed


class TestCleanup:
    @respx.mock
    def test_context_manager_closes_response(self) -> None:
        body = TrackedBody(data(CHAT_DELTA), data(CHAT_DELTA), data(CHAT_FINISH), DONE)
        _mock("chat", body)
        with _open_sync("chat") as stream:
            next(stream)
        assert body.closed
        assert body.read < 4
        assert isinstance(stream.metadata.cost, CostNotReported)

    @respx.mock
    async def test_async_context_manager_closes_response(self) -> None:
        body = TrackedBody(data(CHAT_DELTA), data(CHAT_DELTA), data(CHAT_FINISH), DONE)
        _mock("chat", body)
        async with await _open_async("chat") as stream:
            await stream.__anext__()
        assert body.closed
        assert isinstance(stream.metadata.cost, CostNotReported)

    @respx.mock
    def test_early_break_closes_response(self) -> None:
        body = TrackedBody(data(CHAT_DELTA), data(CHAT_DELTA), DONE)
        _mock("chat", body)
        client = OtariClient(api_base=BASE, api_key="vk")
        for _ in client.completion(**ENDPOINTS["chat"][2], stream=True):
            break
        assert body.closed

    @respx.mock
    async def test_async_aclose_after_break_closes_response(self) -> None:
        body = TrackedBody(data(CHAT_DELTA), data(CHAT_DELTA), DONE)
        _mock("chat", body)
        stream = await _open_async("chat")
        async for _ in stream:
            break
        await stream.aclose()
        assert body.closed

    @respx.mock
    def test_close_before_iteration_and_twice_is_safe(self) -> None:
        stream = _open_sync("chat")
        stream.close()
        stream.close()
        with pytest.raises(StopIteration):
            next(stream)
