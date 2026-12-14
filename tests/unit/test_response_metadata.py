"""Tests for per-call response metadata (served-by headers and inline cost).

Buffered calls are mocked at the generated transport (``RESTClientObject.request``);
streams are mocked with ``respx`` over httpx. No live gateway is needed.
"""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

import httpx
import pytest
import respx

from otari import (
    AsyncOtariStream,
    CostNotReported,
    CostReported,
    OtariStream,
    ResponseMetadata,
)
from otari._client.models.chat_completion import ChatCompletion
from otari._client.models.chat_completion_chunk import ChatCompletionChunk
from otari._client.rest import RESTClientObject, RESTResponse
from otari.async_client import AsyncOtariClient
from otari.client import OtariClient
from otari.errors import OtariError, StreamingError
from otari.response_metadata import cost_from_body, cost_from_usage, metadata_from_headers
from tests.unit.conftest import _Urllib3Like
from tests.unit.test_client import CHAT_RESPONSE, MESSAGE_RESPONSE, RESPONSES_RESPONSE

BASE = "http://localhost:8000"

SERVED_BY_HEADERS: dict[str, str] = {
    "Otari-Request-ID": "req-1",
    "Otari-Provider": "azure-eu",
    "Otari-Model": "gpt-4o-mini",
    "Otari-Attempt-Count": "2",
    "Otari-Fallback": "true",
    "Otari-Deployment-Paid": "false",
    "Otari-Response-Duration-Ms": "153",
}

REPORTED_USAGE: dict[str, Any] = {
    "cost_usd": "0.012400",
    "pricing_source": "deployment",
    "tool_cost_usd": "0.000000",
}

REPORTED = CostReported(cost_usd="0.012400", pricing_source="deployment", tool_cost_usd="0.000000")

EXPECTED_SERVED_BY = ResponseMetadata(
    request_id="req-1",
    provider="azure-eu",
    model="gpt-4o-mini",
    attempt_count=2,
    fallback=True,
    deployment_paid=False,
    duration_ms=153,
)

CHAT_USAGE = {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
MESSAGE_USAGE = {"input_tokens": 1, "output_tokens": 1}


def _with_usage(body: dict[str, Any], usage: dict[str, Any] | None) -> dict[str, Any]:
    if usage is None:
        return dict(body)
    return {**body, "usage": usage}


def _sse(*events: str) -> bytes:
    body = "".join(f"data: {e}\n\n" for e in events)
    return (body + "data: [DONE]\n\n").encode()


def _client() -> OtariClient:
    return OtariClient(api_base=BASE, api_key="vk")


def _async_client() -> AsyncOtariClient:
    return AsyncOtariClient(api_base=BASE, api_key="vk")


# Each buffered endpoint: (method name, call kwargs, body without cost, base usage).
BUFFERED = {
    "chat": (
        "completion",
        {"model": "openai:gpt-4o-mini", "messages": [{"role": "user", "content": "Hi"}]},
        CHAT_RESPONSE,
        CHAT_USAGE,
    ),
    "messages": (
        "message",
        {
            "model": "anthropic:claude-3-5-sonnet",
            "messages": [{"role": "user", "content": "Hi"}],
            "max_tokens": 64,
        },
        MESSAGE_RESPONSE,
        MESSAGE_USAGE,
    ),
    "responses": (
        "response",
        {"model": "openai:gpt-4o-mini", "input": "Hi"},
        RESPONSES_RESPONSE,
        {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    ),
}


def _call_sync(endpoint: str) -> Any:
    method, kwargs, _, _ = BUFFERED[endpoint]
    return getattr(_client().with_response_metadata, method)(**kwargs)


async def _call_async(endpoint: str) -> Any:
    method, kwargs, _, _ = BUFFERED[endpoint]
    return await getattr(_async_client().with_response_metadata, method)(**kwargs)


# ---------------------------------------------------------------------------
# Pure parsing helpers
# ---------------------------------------------------------------------------


class TestParsing:
    def test_header_lookup_is_case_insensitive(self) -> None:
        lowered = {k.lower(): v for k, v in SERVED_BY_HEADERS.items()}
        assert metadata_from_headers(lowered) == EXPECTED_SERVED_BY

    def test_no_headers_means_every_field_absent(self) -> None:
        assert metadata_from_headers({}) == ResponseMetadata()
        assert metadata_from_headers(None) == ResponseMetadata()

    @pytest.mark.parametrize(
        ("header", "value", "field"),
        [
            ("Otari-Attempt-Count", "x", "attempt_count"),
            ("Otari-Attempt-Count", "-1", "attempt_count"),
            ("Otari-Attempt-Count", "1.5", "attempt_count"),
            ("Otari-Response-Duration-Ms", "fast", "duration_ms"),
            ("Otari-Fallback", "yes", "fallback"),
            ("Otari-Fallback", "1", "fallback"),
            ("Otari-Deployment-Paid", "TRUEISH", "deployment_paid"),
        ],
    )
    def test_malformed_value_only_drops_that_field(
        self, header: str, value: str, field: str
    ) -> None:
        metadata = metadata_from_headers({**SERVED_BY_HEADERS, header: value})
        assert getattr(metadata, field) is None
        for other in ("request_id", "provider", "model", "attempt_count", "fallback",
                      "deployment_paid", "duration_ms"):
            if other != field:
                assert getattr(metadata, other) == getattr(EXPECTED_SERVED_BY, other)

    def test_reported_cost_keeps_exact_strings(self) -> None:
        assert cost_from_usage(REPORTED_USAGE) == CostReported(
            cost_usd="0.012400", pricing_source="deployment", tool_cost_usd="0.000000"
        )

    def test_zero_cost_is_reported(self) -> None:
        cost = cost_from_usage({"cost_usd": "0.000000", "pricing_source": "defaults"})
        assert cost == CostReported(cost_usd="0.000000", pricing_source="defaults")

    @pytest.mark.parametrize(
        "usage",
        [
            None,
            {},
            {"cost_usd": "0.012400"},
            {"pricing_source": "deployment"},
            {"cost_usd": 0.0124, "pricing_source": "deployment"},
            {"cost_usd": "0.0124", "pricing_source": "deployment"},
            {"cost_usd": "abc", "pricing_source": "deployment"},
            {"cost_usd": "0.012400", "pricing_source": None},
            "not a dict",
        ],
    )
    def test_incomplete_or_malformed_cost_is_not_reported(self, usage: Any) -> None:
        assert isinstance(cost_from_usage(usage), CostNotReported)

    def test_malformed_tool_cost_is_absent(self) -> None:
        cost = cost_from_usage({**REPORTED_USAGE, "tool_cost_usd": 3})
        assert cost == CostReported(cost_usd="0.012400", pricing_source="deployment")

    @pytest.mark.parametrize("raw", [b"", b"not json", b"[]", b"null", None])
    def test_unreadable_body_is_not_reported(self, raw: bytes | None) -> None:
        assert isinstance(cost_from_body(raw), CostNotReported)


# ---------------------------------------------------------------------------
# Buffered Chat / Messages / Responses (sync + async)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("endpoint", list(BUFFERED))
class TestBufferedMetadata:
    def test_all_headers_and_reported_cost(self, mock_rest: Any, endpoint: str) -> None:
        _, _, body, usage = BUFFERED[endpoint]
        mock_rest(
            status=200,
            body=_with_usage(body, {**usage, **REPORTED_USAGE}),
            headers=SERVED_BY_HEADERS,
        )
        result = _call_sync(endpoint)
        assert result.request_id == "req-1"
        assert result.metadata == replace(EXPECTED_SERVED_BY, cost=REPORTED)

    async def test_async_all_headers_and_reported_cost(
        self, mock_rest: Any, endpoint: str
    ) -> None:
        _, _, body, usage = BUFFERED[endpoint]
        mock_rest(
            status=200,
            body=_with_usage(body, {**usage, **REPORTED_USAGE}),
            headers=SERVED_BY_HEADERS,
        )
        result = await _call_async(endpoint)
        assert result.request_id == "req-1"
        assert result.metadata.provider == "azure-eu"
        assert result.metadata.attempt_count == 2
        assert result.metadata.fallback is True
        assert result.metadata.duration_ms == 153
        assert result.metadata.cost == REPORTED

    def test_no_otari_headers_and_no_cost(self, mock_rest: Any, endpoint: str) -> None:
        _, _, body, _ = BUFFERED[endpoint]
        mock_rest(status=200, body=body)
        result = _call_sync(endpoint)
        assert result.request_id is None
        assert result.metadata == ResponseMetadata()
        assert isinstance(result.metadata.cost, CostNotReported)

    async def test_async_no_otari_headers_and_no_cost(
        self, mock_rest: Any, endpoint: str
    ) -> None:
        _, _, body, _ = BUFFERED[endpoint]
        mock_rest(status=200, body=body)
        result = await _call_async(endpoint)
        assert result.metadata == ResponseMetadata()

    def test_zero_cost_is_reported(self, mock_rest: Any, endpoint: str) -> None:
        _, _, body, usage = BUFFERED[endpoint]
        mock_rest(
            status=200,
            body=_with_usage(body, {**usage, "cost_usd": "0.000000", "pricing_source": "defaults"}),
        )
        result = _call_sync(endpoint)
        assert result.metadata.cost == CostReported(cost_usd="0.000000", pricing_source="defaults")

    @pytest.mark.parametrize(
        "extra",
        [{"cost_usd": "0.012400"}, {"pricing_source": "deployment"}, {}],
    )
    def test_partial_cost_is_not_reported(
        self, mock_rest: Any, endpoint: str, extra: dict[str, Any]
    ) -> None:
        _, _, body, usage = BUFFERED[endpoint]
        mock_rest(status=200, body=_with_usage(body, {**usage, **extra}))
        result = _call_sync(endpoint)
        assert isinstance(result.metadata.cost, CostNotReported)

    def test_model_absent_is_not_inferred_from_body(self, mock_rest: Any, endpoint: str) -> None:
        _, _, body, _ = BUFFERED[endpoint]
        headers = {k: v for k, v in SERVED_BY_HEADERS.items() if k != "Otari-Model"}
        mock_rest(status=200, body=body, headers=headers)
        result = _call_sync(endpoint)
        assert result.metadata.provider == "azure-eu"
        assert result.metadata.model is None

    def test_malformed_headers_drop_only_those_fields(
        self, mock_rest: Any, endpoint: str
    ) -> None:
        _, _, body, _ = BUFFERED[endpoint]
        headers = {**SERVED_BY_HEADERS, "Otari-Attempt-Count": "x", "Otari-Fallback": "yes"}
        mock_rest(status=200, body=body, headers=headers)
        result = _call_sync(endpoint)
        assert result.metadata.attempt_count is None
        assert result.metadata.fallback is None
        assert result.metadata.deployment_paid is False
        assert result.metadata.duration_ms == 153


class TestBufferedDataUnchanged:
    def test_chat_data_and_plain_method_unchanged(self, mock_rest: Any) -> None:
        body = _with_usage(CHAT_RESPONSE, {**CHAT_USAGE, **REPORTED_USAGE})
        mock_rest(status=200, body=body, headers=SERVED_BY_HEADERS)
        client = _client()
        kwargs = BUFFERED["chat"][1]
        plain = client.completion(**kwargs)
        wrapped = client.with_response_metadata.completion(**kwargs)
        assert isinstance(wrapped.data, ChatCompletion)
        assert wrapped.data == plain


class TestParallelCalls:
    """Two concurrent calls on one client each see their own metadata."""

    @staticmethod
    def _install(monkeypatch: pytest.MonkeyPatch) -> threading.Barrier:
        barrier = threading.Barrier(2, timeout=5)

        def request(
            _self: Any,
            method: str,  # noqa: ARG001
            url: str,  # noqa: ARG001
            headers: dict[str, Any] | None = None,  # noqa: ARG001
            body: Any = None,
            post_params: Any = None,  # noqa: ARG001
            _request_timeout: Any = None,
        ) -> RESTResponse:
            payload = body if isinstance(body, dict) else json.loads(body)
            tag = payload["messages"][0]["content"]
            barrier.wait()
            cost = "0.000001" if tag == "a" else "0.000002"
            response = _with_usage(
                CHAT_RESPONSE, {**CHAT_USAGE, "cost_usd": cost, "pricing_source": "defaults"}
            )
            return RESTResponse(
                _Urllib3Like(
                    status=200,
                    data=json.dumps(response).encode(),
                    headers={"Otari-Request-ID": f"req-{tag}", "Otari-Provider": f"p-{tag}"},
                )
            )

        monkeypatch.setattr(RESTClientObject, "request", request)
        return barrier

    def test_sync_threads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._install(monkeypatch)
        client = _client()

        def call(tag: str) -> Any:
            return client.with_response_metadata.completion(
                model="m", messages=[{"role": "user", "content": tag}]
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.map(call, ["a", "b"])
        assert (a.request_id, a.metadata.provider) == ("req-a", "p-a")
        assert (b.request_id, b.metadata.provider) == ("req-b", "p-b")
        assert a.metadata.cost == CostReported(cost_usd="0.000001", pricing_source="defaults")
        assert b.metadata.cost == CostReported(cost_usd="0.000002", pricing_source="defaults")

    async def test_async_gather(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._install(monkeypatch)
        client = _async_client()
        a, b = await asyncio.gather(
            client.with_response_metadata.completion(
                model="m", messages=[{"role": "user", "content": "a"}]
            ),
            client.with_response_metadata.completion(
                model="m", messages=[{"role": "user", "content": "b"}]
            ),
        )
        assert (a.metadata.request_id, a.metadata.provider) == ("req-a", "p-a")
        assert (b.metadata.request_id, b.metadata.provider) == ("req-b", "p-b")


# ---------------------------------------------------------------------------
# Streams (sync + async)
# ---------------------------------------------------------------------------

CHAT_DELTA = json.dumps({
    "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m",
    "choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": None}],
})
CHAT_FINISH_WITH_USAGE = json.dumps({
    "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m",
    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    "usage": {**CHAT_USAGE, **REPORTED_USAGE},
})
CHAT_USAGE_ONLY = json.dumps({
    "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m",
    "choices": [],
    "usage": {**CHAT_USAGE, "cost_usd": "0.000000", "pricing_source": "organization"},
})
CHAT_MID_STREAM_USAGE = json.dumps({
    "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "m",
    "choices": [{"index": 0, "delta": {"content": "x"}, "finish_reason": None}],
    "usage": {**CHAT_USAGE, **REPORTED_USAGE},
})
MESSAGE_DELTA = json.dumps({
    "type": "message_delta",
    "delta": {"stop_reason": "end_turn"},
    "usage": {"output_tokens": 1, **REPORTED_USAGE},
})
RESPONSE_COMPLETED = json.dumps({
    "type": "response.completed",
    "response": {"id": "resp-1", "usage": {"total_tokens": 2, **REPORTED_USAGE}},
})

STREAMS = {
    "chat": ("/chat/completions", "completion", BUFFERED["chat"][1]),
    "messages": ("/messages", "message", BUFFERED["messages"][1]),
    "responses": ("/responses", "response", BUFFERED["responses"][1]),
}


def _mock_stream(path: str, content: bytes, headers: dict[str, str] | None = None) -> None:
    respx.post(f"{BASE}/api/v1{path}").mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/event-stream", **(headers or {})},
            content=content,
        )
    )


def _open_sync(endpoint: str) -> OtariStream[Any]:
    _, method, kwargs = STREAMS[endpoint]
    return getattr(_client().with_response_metadata, method)(**kwargs, stream=True)  # type: ignore[no-any-return]


async def _open_async(endpoint: str) -> AsyncOtariStream[Any]:
    _, method, kwargs = STREAMS[endpoint]
    return await getattr(_async_client().with_response_metadata, method)(**kwargs, stream=True)  # type: ignore[no-any-return]


TERMINAL_EVENTS = {
    "chat": [CHAT_DELTA, CHAT_FINISH_WITH_USAGE],
    "messages": ['{"type":"message_start"}', MESSAGE_DELTA, '{"type":"message_stop"}'],
    "responses": ['{"type":"response.created"}', RESPONSE_COMPLETED],
}


class TestStreamMetadata:
    @respx.mock
    def test_chat_headers_before_first_item_and_cost_after_terminal(self) -> None:
        _mock_stream("/chat/completions", _sse(CHAT_DELTA, CHAT_FINISH_WITH_USAGE),
                     SERVED_BY_HEADERS)
        stream = _open_sync("chat")
        assert stream.metadata == ResponseMetadata()

        first = next(stream)
        assert isinstance(first, ChatCompletionChunk)
        assert stream.metadata.request_id == "req-1"
        assert stream.metadata.provider == "azure-eu"
        assert stream.metadata.attempt_count == 2
        assert stream.metadata.duration_ms == 153
        assert isinstance(stream.metadata.cost, CostNotReported)

        rest = list(stream)
        assert len(rest) == 1
        assert stream.metadata.cost == REPORTED
        assert stream.request_id == "req-1"

    @pytest.mark.parametrize("endpoint", list(STREAMS))
    @respx.mock
    def test_terminal_cost_location_sync(self, endpoint: str) -> None:
        _mock_stream(STREAMS[endpoint][0], _sse(*TERMINAL_EVENTS[endpoint]), SERVED_BY_HEADERS)
        stream = _open_sync(endpoint)
        events = list(stream)
        assert len(events) == len(TERMINAL_EVENTS[endpoint])
        assert stream.metadata.cost == REPORTED
        assert stream.metadata.provider == "azure-eu"

    @pytest.mark.parametrize("endpoint", list(STREAMS))
    @respx.mock
    async def test_terminal_cost_location_async(self, endpoint: str) -> None:
        _mock_stream(STREAMS[endpoint][0], _sse(*TERMINAL_EVENTS[endpoint]), SERVED_BY_HEADERS)
        stream = await _open_async(endpoint)
        assert stream.metadata == ResponseMetadata()
        first = await stream.__anext__()
        assert first is not None
        assert stream.metadata.request_id == "req-1"
        assert isinstance(stream.metadata.cost, CostNotReported)
        rest = [event async for event in stream]
        assert len(rest) == len(TERMINAL_EVENTS[endpoint]) - 1
        assert stream.metadata.cost == REPORTED
        assert stream.metadata.fallback is True

    @respx.mock
    def test_chat_usage_only_chunk_reports_zero(self) -> None:
        _mock_stream("/chat/completions", _sse(CHAT_DELTA, CHAT_USAGE_ONLY))
        stream = _open_sync("chat")
        list(stream)
        assert stream.metadata.cost == CostReported(
            cost_usd="0.000000", pricing_source="organization"
        )

    @respx.mock
    def test_chat_mid_stream_usage_is_not_terminal(self) -> None:
        _mock_stream("/chat/completions", _sse(CHAT_MID_STREAM_USAGE))
        stream = _open_sync("chat")
        list(stream)
        assert isinstance(stream.metadata.cost, CostNotReported)

    @respx.mock
    def test_events_and_plain_stream_unchanged(self) -> None:
        events = TERMINAL_EVENTS["messages"]
        _mock_stream("/messages", _sse(*events), SERVED_BY_HEADERS)
        _, _, kwargs = STREAMS["messages"]
        client = _client()
        plain = list(client.message(**kwargs, stream=True))
        wrapped = list(client.with_response_metadata.message(**kwargs, stream=True))
        assert plain == wrapped == [json.loads(e) for e in events]

    @respx.mock
    def test_no_headers_and_no_terminal_usage(self) -> None:
        _mock_stream("/messages", _sse('{"type":"message_stop"}'))
        stream = _open_sync("messages")
        list(stream)
        assert stream.metadata == ResponseMetadata()
        assert stream.request_id is None

    @respx.mock
    def test_error_event_stream_stays_not_reported(self) -> None:
        _mock_stream(
            "/responses",
            _sse('{"type":"response.created"}', '{"type":"error","error":{"message":"boom"}}'),
            SERVED_BY_HEADERS,
        )
        stream = _open_sync("responses")
        with pytest.raises(StreamingError, match=r"^boom$"):
            list(stream)
        assert isinstance(stream.metadata.cost, CostNotReported)
        assert stream.metadata.request_id == "req-1"

    @respx.mock
    def test_early_close_stays_not_reported(self) -> None:
        _mock_stream("/chat/completions", _sse(CHAT_DELTA, CHAT_FINISH_WITH_USAGE),
                     SERVED_BY_HEADERS)
        stream = _open_sync("chat")
        next(stream)
        stream.close()
        assert isinstance(stream.metadata.cost, CostNotReported)
        assert stream.metadata.provider == "azure-eu"

    @respx.mock
    async def test_async_early_close_stays_not_reported(self) -> None:
        _mock_stream("/chat/completions", _sse(CHAT_DELTA, CHAT_FINISH_WITH_USAGE),
                     SERVED_BY_HEADERS)
        stream = await _open_async("chat")
        await stream.__anext__()
        await stream.aclose()
        assert isinstance(stream.metadata.cost, CostNotReported)

    @respx.mock
    def test_http_error_raises_and_metadata_stays_empty(self) -> None:
        respx.post(f"{BASE}/api/v1/chat/completions").mock(
            return_value=httpx.Response(500, json={"detail": "boom"})
        )
        stream = _open_sync("chat")
        with pytest.raises(OtariError):
            list(stream)
        assert stream.metadata == ResponseMetadata()

    @respx.mock
    def test_parallel_streams_keep_their_own_metadata(self) -> None:
        route = respx.post(f"{BASE}/api/v1/chat/completions")
        route.side_effect = [
            httpx.Response(
                200,
                headers={"content-type": "text/event-stream", "Otari-Request-ID": "req-a"},
                content=_sse(CHAT_DELTA, CHAT_FINISH_WITH_USAGE),
            ),
            httpx.Response(
                200,
                headers={"content-type": "text/event-stream", "Otari-Request-ID": "req-b"},
                content=_sse(CHAT_DELTA),
            ),
        ]
        client = _client()
        kwargs = STREAMS["chat"][2]
        a = client.with_response_metadata.completion(**kwargs, stream=True)
        b = client.with_response_metadata.completion(**kwargs, stream=True)
        next(a)
        next(b)
        list(a)
        list(b)
        assert (a.request_id, a.metadata.cost) == ("req-a", REPORTED)
        assert b.request_id == "req-b"
        assert isinstance(b.metadata.cost, CostNotReported)
