"""Explicit timeout knobs and native cancellation on the async client.

Same local socket fixtures and bounds as ``test_deadlines.py``. The async
client adds the caller's own controls: task cancellation and
``asyncio.timeout``. Those must surface natively (``CancelledError``, the
caller's ``TimeoutError``) and never as :class:`RequestTimeoutError`.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from otari import (
    AsyncOtariClient,
    GatewayTimeoutError,
    MCPError,
    MCPOutcomeUnknownError,
    RequestOptions,
    RequestTimeoutError,
    StreamIdleTimeoutError,
    StreamingError,
    Timeouts,
)
from tests.unit.socket_server import (
    EMBEDDING_RESPONSE,
    Conn,
    ScriptedServer,
    chat_event,
    delayed_json,
    gateway_504,
    slow_headers,
    sse_paced,
    stalled_body,
    stream_stall,
    tls_stall,
)
from tests.unit.test_deadlines import CHAT, EMBED, KEEPALIVE_FRAMES, MCP_EXECUTE, SLACK, T

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    Start = Callable[[Callable[[Conn], None]], ScriptedServer]


def _client(server: ScriptedServer, timeout: float | Timeouts | None = None, **kwargs: Any) -> AsyncOtariClient:
    return AsyncOtariClient(api_base=kwargs.pop("api_base", server.url), api_key="vk", timeout=timeout, **kwargs)


def _assert_elapsed(started: float, budget: float) -> None:
    elapsed = time.monotonic() - started
    assert 0.8 * budget <= elapsed < budget + SLACK, elapsed


async def _released(server: ScriptedServer) -> bool:
    return await asyncio.to_thread(server.disconnected.wait, SLACK)


async def _request_seen(server: ScriptedServer) -> bool:
    return await asyncio.to_thread(server.request_seen.wait, SLACK)


# -- Generated core (worker thread) -----------------------------------------------------


class TestGeneratedCore:
    async def test_total_on_slow_headers(self, scripted_server: Start) -> None:
        """B1 (F2), and the abandoned worker thread is bounded too."""
        server = scripted_server(slow_headers)
        async with _client(server, Timeouts(total=T)) as client:
            started = time.monotonic()
            with pytest.raises(RequestTimeoutError) as caught:
                await client.embedding(**EMBED)
            _assert_elapsed(started, T)
            assert (caught.value.phase, caught.value.timeout) == ("total", T)
            assert not isinstance(caught.value, GatewayTimeoutError)
            assert await _released(server)

    async def test_total_on_stalled_body(self, scripted_server: Start) -> None:
        server = scripted_server(stalled_body)
        async with _client(server, Timeouts(total=T)) as client:
            started = time.monotonic()
            with pytest.raises(RequestTimeoutError):
                await client.embedding(**EMBED)
            _assert_elapsed(started, T)

    async def test_gateway_504_is_not_a_request_timeout(self, scripted_server: Start) -> None:
        """B2 (F8)."""
        server = scripted_server(gateway_504)
        async with _client(server, Timeouts(total=5)) as client:
            with pytest.raises(GatewayTimeoutError) as caught:
                await client.embedding(**EMBED)
        assert not isinstance(caught.value, RequestTimeoutError)

    async def test_connect_phase(self, scripted_server: Start) -> None:
        server = scripted_server(tls_stall)
        https = f"https://127.0.0.1:{server.port}"
        async with _client(server, Timeouts(connect=T), api_base=https) as client:
            with pytest.raises(RequestTimeoutError) as caught:
                await client.embedding(**EMBED)
        assert (caught.value.phase, caught.value.timeout) == ("connect", T)

    async def test_task_cancel_is_native_and_prompt(self, scripted_server: Start) -> None:
        """B3: CancelledError, returned at once (the worker thread is abandoned; see README)."""
        server = scripted_server(slow_headers)
        async with _client(server) as client:
            task = asyncio.create_task(client.embedding(**EMBED))
            assert await _request_seen(server)
            started = time.monotonic()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert time.monotonic() - started < SLACK
            # Release the abandoned worker thread so the loop can shut down.
            server.close()

    async def test_cancelled_call_thread_is_bounded_by_total(self, scripted_server: Start) -> None:
        """With an explicit total the abandoned worker thread ends on its own."""
        server = scripted_server(slow_headers)
        async with _client(server, Timeouts(total=T)) as client:
            task = asyncio.create_task(client.embedding(**EMBED))
            assert await _request_seen(server)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await _released(server)

    async def test_caller_deadline_shorter_than_sdk_is_native(self, scripted_server: Start) -> None:
        """B4: the caller's asyncio.timeout fires first: their TimeoutError, not ours."""
        server = scripted_server(slow_headers)
        async with _client(server, Timeouts(total=5)) as client:
            started = time.monotonic()
            with pytest.raises(TimeoutError) as caught:
                async with asyncio.timeout(T):
                    await client.embedding(**EMBED)
            _assert_elapsed(started, T)
            assert not isinstance(caught.value, RequestTimeoutError)
            server.close()

    async def test_sdk_deadline_shorter_than_caller(self, scripted_server: Start) -> None:
        """B5."""
        server = scripted_server(slow_headers)
        async with _client(server, Timeouts(total=T)) as client:
            with pytest.raises(RequestTimeoutError) as caught:
                async with asyncio.timeout(30):
                    await client.embedding(**EMBED)
        assert caught.value.phase == "total"

    async def test_per_call_override_and_disable(self, scripted_server: Start) -> None:
        """B12/B13."""
        server = scripted_server(delayed_json(2.5 * T, EMBEDDING_RESPONSE))
        async with _client(server, Timeouts(total=30)) as client:
            with pytest.raises(RequestTimeoutError) as caught:
                await client.embedding(**EMBED, request_options=RequestOptions(timeout=Timeouts(total=T)))
            assert caught.value.timeout == T
            result = await client.embedding(**EMBED, request_options=RequestOptions(timeout=None))
            assert result.data[0].embedding == [0.1, 0.2]

    async def test_legacy_timeout_does_not_bound_the_generated_core(self, scripted_server: Start) -> None:
        """B14."""
        server = scripted_server(delayed_json(3 * T, EMBEDDING_RESPONSE))
        async with _client(server, T) as client:
            result = await client.embedding(**EMBED)
        assert result.data[0].embedding == [0.1, 0.2]


# -- Streams ----------------------------------------------------------------------------------


async def _first(stream: AsyncIterator[Any]) -> Any:
    return await anext(stream)


class TestStreams:
    async def test_headers_phase(self, scripted_server: Start) -> None:
        """B6 (F2)."""
        server = scripted_server(slow_headers)
        async with _client(server, Timeouts(headers=T)) as client:
            stream = await client.completion(**CHAT, stream=True)
            started = time.monotonic()
            with pytest.raises(RequestTimeoutError) as caught:
                await _first(stream)
            _assert_elapsed(started, T)
            assert caught.value.phase == "headers"
            assert await _released(server)

    async def test_connect_phase(self, scripted_server: Start) -> None:
        server = scripted_server(tls_stall)
        https = f"https://127.0.0.1:{server.port}"
        async with _client(server, Timeouts(connect=T, headers=30), api_base=https) as client:
            stream = await client.completion(**CHAT, stream=True)
            with pytest.raises(RequestTimeoutError) as caught:
                await _first(stream)
        assert (caught.value.phase, caught.value.timeout) == ("connect", T)

    async def test_idle_after_first_event_is_never_a_clean_end(self, scripted_server: Start) -> None:
        """B7 (F4)."""
        server = scripted_server(stream_stall)
        async with _client(server, Timeouts(idle=T)) as client:
            stream = await client.with_response_metadata.completion(**CHAT, stream=True)
            first = await anext(stream)
            started = time.monotonic()
            with pytest.raises(StreamIdleTimeoutError) as caught:
                await anext(stream)
            _assert_elapsed(started, T)
            assert first.choices[0].delta.content == "Hi"
            assert isinstance(caught.value, StreamingError)
            assert caught.value.request_id == "req-deadline-1"
            assert await _released(server)

    async def test_keepalive_resets_idle(self, scripted_server: Start) -> None:
        """B8 (F5)."""
        frames = [": keepalive\n\n"] * KEEPALIVE_FRAMES
        frames += [chat_event("Hi"), chat_event(None, "stop"), "data: [DONE]\n\n"]
        server = scripted_server(sse_paced(frames, 0.05))
        async with _client(server, Timeouts(idle=T)) as client:
            chunks = [chunk async for chunk in await client.completion(**CHAT, stream=True)]
        assert len(chunks) == 2

    async def test_total_never_bounds_a_stream_body(self, scripted_server: Start) -> None:
        """B9 (F6)."""
        frames = [chat_event(str(i)) for i in range(12)] + [chat_event(None, "stop"), "data: [DONE]\n\n"]
        server = scripted_server(sse_paced(frames, 0.05))
        async with _client(server, Timeouts(total=T)) as client:
            chunks = [chunk async for chunk in await client.completion(**CHAT, stream=True)]
        assert len(chunks) == 13

    @pytest.mark.parametrize("how", ["aclose", "async with"])
    async def test_consumer_close_is_silent_and_releases_the_socket(self, scripted_server: Start, how: str) -> None:
        """B10."""
        server = scripted_server(stream_stall)
        async with _client(server, Timeouts(idle=30)) as client:
            stream = await client.with_response_metadata.completion(**CHAT, stream=True)
            if how == "async with":
                async with stream:
                    await anext(stream)
            else:
                await anext(stream)
                await stream.aclose()
            assert await _released(server)

    async def test_task_cancel_mid_stream_is_native(self, scripted_server: Start) -> None:
        """B11: CancelledError reaches the consumer and the socket is closed."""
        server = scripted_server(stream_stall)
        first = asyncio.Event()

        async def consume(client: AsyncOtariClient) -> None:
            async for _ in await client.completion(**CHAT, stream=True):
                first.set()

        async with _client(server, Timeouts(idle=30)) as client:
            task = asyncio.create_task(consume(client))
            await asyncio.wait_for(first.wait(), SLACK)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert await _released(server)

    async def test_caller_timeout_mid_stream_is_native(self, scripted_server: Start) -> None:
        server = scripted_server(stream_stall)
        async with _client(server, Timeouts(idle=30)) as client:
            stream = await client.completion(**CHAT, stream=True)
            await anext(stream)
            with pytest.raises(TimeoutError) as caught:
                async with asyncio.timeout(T):
                    await anext(stream)
            assert not isinstance(caught.value, RequestTimeoutError)
            assert await _released(server)

    async def test_legacy_timeout_keeps_raw_httpx_and_streaming_errors(self, scripted_server: Start) -> None:
        """B14: the legacy float still bounds streams, with the same exceptions as before."""
        headers_server = scripted_server(slow_headers)
        async with _client(headers_server, T) as client:
            with pytest.raises(httpx.ReadTimeout):
                await _first(await client.completion(**CHAT, stream=True))
        body_server = scripted_server(stream_stall)
        async with _client(body_server, T) as client:
            stream = await client.completion(**CHAT, stream=True)
            await anext(stream)
            with pytest.raises(StreamingError) as caught:
                await anext(stream)
        assert not isinstance(caught.value, RequestTimeoutError)


# -- Raw requests and MCP -----------------------------------------------------------------------------


class TestRawRequests:
    async def test_total_is_a_wall_clock(self, scripted_server: Start) -> None:
        """The async raw path bounds the whole request, so a trickling body cannot overrun."""
        server = scripted_server(stalled_body)
        async with _client(server, Timeouts(total=T)) as client:
            started = time.monotonic()
            with pytest.raises(RequestTimeoutError) as caught:
                await client.speech(model="openai:tts-1", input="hi", voice="alloy")
            _assert_elapsed(started, T)
        assert caught.value.phase == "total"

    async def test_mcp_execute_stays_outcome_unknown(self, scripted_server: Start) -> None:
        """B15."""
        server = scripted_server(slow_headers)
        async with _client(server, Timeouts(total=T)) as client:
            with pytest.raises(MCPOutcomeUnknownError) as caught:
                await client.mcp.execute(**MCP_EXECUTE)
        assert isinstance(caught.value.__cause__, RequestTimeoutError)

    async def test_mcp_list_tools_stays_not_started(self, scripted_server: Start) -> None:
        server = scripted_server(slow_headers)
        async with _client(server, Timeouts(total=T)) as client:
            with pytest.raises(MCPError) as caught:
                await client.mcp.list_tools(MCP_EXECUTE["mcp_server_id"])
        assert caught.value.execution_state == "not_started"
        assert isinstance(caught.value.__cause__, RequestTimeoutError)


class TestHttpcorePin:
    async def test_read_timeout_is_read_again_when_the_body_starts(self, scripted_server: Start) -> None:
        server = scripted_server(stream_stall)
        async with (
            httpx.AsyncClient(timeout=httpx.Timeout(5.0)) as client,
            client.stream("POST", server.url) as response,
        ):
            response.request.extensions["timeout"]["read"] = T
            started = time.monotonic()
            with pytest.raises(httpx.ReadTimeout):
                async for _ in response.aiter_raw():
                    pass
            _assert_elapsed(started, T)
