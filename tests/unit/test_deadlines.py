"""Explicit timeout knobs (``Timeouts``/``RequestOptions``) on the sync client.

Every scenario runs against a real local socket (:mod:`tests.unit.socket_server`)
with durations of a few hundred milliseconds. Lower bounds are loose
(``>= 0.8 * t``) and upper bounds generous (``< t + 1.5 s``) so CI does not
flake. Scenario ids (B1, F2, ...) refer to the cross-SDK deadline spec.
"""

from __future__ import annotations

import json
import socket
import time
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import urllib3

from otari import (
    GatewayTimeoutError,
    MCPError,
    MCPOutcomeUnknownError,
    OtariClient,
    RequestOptions,
    RequestTimeoutError,
    StreamIdleTimeoutError,
    StreamingError,
    Timeouts,
)
from otari._client.rest import RESTClientObject, RESTResponse
from otari._timeouts import UNBOUNDED_READ, UNSET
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

if TYPE_CHECKING:
    from collections.abc import Callable

    Start = Callable[[Callable[[Conn], None]], ScriptedServer]

T = 0.2
SLACK = 1.5
CHAT = {"model": "openai:gpt-4o-mini", "messages": [{"role": "user", "content": "Hi"}]}
EMBED = {"model": "openai:text-embedding-3-small", "input": "hello"}
MCP_EXECUTE = {
    "mcp_server_id": "00000000-0000-0000-0000-000000000001",
    "tool_name": "search",
    "arguments": {"q": "secret"},
    "server_revision": "rev-1",
    "client_execution_id": "00000000-0000-0000-0000-000000000002",
}
KEEPALIVE_FRAMES = 12  # one every 50 ms: three times the 200 ms idle timeout


def _client(server: ScriptedServer, timeout: float | Timeouts | None = None, **kwargs: Any) -> OtariClient:
    return OtariClient(api_base=kwargs.pop("api_base", server.url), api_key="vk", timeout=timeout, **kwargs)


def _assert_elapsed(started: float, budget: float) -> None:
    elapsed = time.monotonic() - started
    assert 0.8 * budget <= elapsed < budget + SLACK, elapsed


def _assert_released(server: ScriptedServer) -> None:
    """The client closed the socket (F7) within a second or so."""
    assert server.disconnected.wait(SLACK)


# -- Option objects ----------------------------------------------------------------


class TestTimeoutsValidation:
    @pytest.mark.parametrize("value", [0, -1, 0.0, float("inf"), float("nan")])
    def test_rejects_non_positive_or_non_finite(self, value: float) -> None:
        with pytest.raises(ValueError, match="positive"):
            Timeouts(total=value)

    @pytest.mark.parametrize("value", [True, "1", [1]])
    def test_rejects_non_numbers(self, value: Any) -> None:
        with pytest.raises(TypeError):
            Timeouts(idle=value)

    def test_defaults_are_unset_and_none_disables(self) -> None:
        knobs = Timeouts(total=5, idle=None)
        assert knobs.connect is UNSET
        assert knobs.headers is UNSET
        assert knobs.total == 5
        assert knobs.idle is None
        assert Timeouts().is_unset
        assert repr(knobs) == "Timeouts(total=5, idle=None)"

    def test_fields_are_keyword_only(self) -> None:
        with pytest.raises(TypeError):
            Timeouts(1.0)  # type: ignore[misc]

    def test_merge_is_field_wise(self) -> None:
        merged = Timeouts(connect=1, total=10).merged(Timeouts(total=None, idle=3))
        assert merged == Timeouts(connect=1, total=None, idle=3)

    def test_request_options_rejects_a_bare_number(self) -> None:
        with pytest.raises(TypeError, match=r"RequestOptions\.timeout"):
            RequestOptions(timeout=5)  # type: ignore[arg-type]

    def test_request_options_must_be_request_options(self) -> None:
        client = OtariClient(api_base="http://127.0.0.1:9", api_key="vk")
        with pytest.raises(TypeError, match="request_options"):
            client.completion(**CHAT, request_options={"timeout": 1})  # type: ignore[call-overload]
        with pytest.raises(TypeError, match="request_options"):
            client.completion(**CHAT, stream=True, request_options=Timeouts(total=1))  # type: ignore[call-overload]
        client.close()

    def test_error_identity(self) -> None:
        error = StreamIdleTimeoutError("x", phase="idle", timeout=1.0)
        assert isinstance(error, RequestTimeoutError)
        assert isinstance(error, StreamingError)
        assert isinstance(error, TimeoutError)
        assert not isinstance(error, GatewayTimeoutError)
        assert not issubclass(GatewayTimeoutError, RequestTimeoutError)


# -- What reaches the transport ---------------------------------------------------


class _Spy:
    def __init__(self) -> None:
        self.timeouts: list[Any] = []
        self.bodies: list[Any] = []

    def request(self, method: str, url: str, headers: Any = None, body: Any = None, post_params: Any = None,
                _request_timeout: Any = None) -> RESTResponse:  # fmt: skip
        del method, url, headers, post_params
        self.timeouts.append(_request_timeout)
        self.bodies.append(body)

        class _Raw:
            status = 200
            reason = "OK"
            data = json.dumps(EMBEDDING_RESPONSE).encode()
            headers: dict[str, str] = {}  # noqa: RUF012

        return RESTResponse(_Raw())


class TestGeneratedCoreTimeoutArgument:
    """Which ``_request_timeout`` the generated core receives (never 0)."""

    @pytest.fixture
    def spy(self, monkeypatch: pytest.MonkeyPatch) -> _Spy:
        spy = _Spy()
        monkeypatch.setattr(RESTClientObject, "request", spy.request)
        return spy

    @pytest.mark.parametrize(
        ("client_timeout", "options", "expected"),
        [
            (None, None, None),
            (30.0, None, None),  # legacy timeout= never reaches the generated core
            (Timeouts(total=2), None, 2),
            (Timeouts(connect=0.5, total=2), None, (0.5, 2)),
            (Timeouts(connect=0.5), None, (0.5, UNBOUNDED_READ)),
            (Timeouts(headers=1, idle=1), None, None),  # streaming-only knobs
            (Timeouts(total=2), RequestOptions(timeout=Timeouts(total=7)), 7),
            (Timeouts(total=2), RequestOptions(timeout=Timeouts(idle=7)), 2),
            (Timeouts(total=2), RequestOptions(timeout=Timeouts(total=None)), None),
            (Timeouts(connect=1, total=2), RequestOptions(timeout=None), None),
            (30.0, RequestOptions(timeout=Timeouts(total=3)), 3),
        ],
    )
    def test_request_timeout(self, spy: _Spy, client_timeout: Any, options: Any, expected: Any) -> None:
        client = OtariClient(api_base="http://127.0.0.1:9", api_key="vk", timeout=client_timeout)
        client.embedding(**EMBED, request_options=options)
        assert spy.timeouts == [expected]
        client.close()

    def test_request_options_never_reach_the_body(self, spy: _Spy) -> None:
        client = OtariClient(api_base="http://127.0.0.1:9", api_key="vk")
        client.embedding(**EMBED, request_options=RequestOptions(timeout=Timeouts(total=1)))
        assert "request_options" not in json.dumps(spy.bodies[0])
        client.close()


# -- Generated core (urllib3) ----------------------------------------------------------


class TestGeneratedCore:
    def test_total_on_slow_headers(self, scripted_server: Start) -> None:
        """B1 (F2) and B16: a typed RequestTimeoutError, never a raw urllib3 exception."""
        server = scripted_server(slow_headers)
        with _client(server, Timeouts(total=T)) as client:
            started = time.monotonic()
            with pytest.raises(RequestTimeoutError) as caught:
                client.embedding(**EMBED)
            _assert_elapsed(started, T)
        assert caught.value.phase == "total"
        assert caught.value.timeout == T
        assert isinstance(caught.value, TimeoutError)
        assert not isinstance(caught.value, GatewayTimeoutError)
        assert isinstance(caught.value.__cause__, urllib3.exceptions.HTTPError)
        _assert_released(server)

    def test_total_on_stalled_body(self, scripted_server: Start) -> None:
        """B1 (F3): the body stops halfway; urllib3 applies the budget per read."""
        server = scripted_server(stalled_body)
        with _client(server, Timeouts(total=T)) as client:
            started = time.monotonic()
            with pytest.raises(RequestTimeoutError) as caught:
                client.embedding(**EMBED)
            _assert_elapsed(started, T)
        assert caught.value.phase == "total"
        _assert_released(server)

    def test_gateway_504_is_not_a_request_timeout(self, scripted_server: Start) -> None:
        """B2 (F8)."""
        server = scripted_server(gateway_504)
        with _client(server, Timeouts(total=5)) as client, pytest.raises(GatewayTimeoutError) as caught:
            client.embedding(**EMBED)
        assert not isinstance(caught.value, RequestTimeoutError)

    def test_connect_phase(self, scripted_server: Start) -> None:
        """B16: a stalled TLS handshake (local, no egress) is the connect phase."""
        server = scripted_server(tls_stall)
        https = f"https://127.0.0.1:{server.port}"
        with _client(server, Timeouts(connect=T), api_base=https) as client:
            started = time.monotonic()
            with pytest.raises(RequestTimeoutError) as caught:
                client.embedding(**EMBED)
            _assert_elapsed(started, T)
        assert caught.value.phase == "connect"
        assert caught.value.timeout == T

    def test_other_transport_errors_are_unchanged(self) -> None:
        """A refused connection is not a timeout: urllib3's error propagates as before."""
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        client = OtariClient(api_base=f"http://127.0.0.1:{port}", api_key="vk", timeout=Timeouts(total=5))
        with client, pytest.raises(urllib3.exceptions.MaxRetryError) as caught:
            client.embedding(**EMBED)
        assert not isinstance(caught.value, RequestTimeoutError)
        assert isinstance(caught.value.reason, urllib3.exceptions.NewConnectionError)

    def test_per_call_override(self, scripted_server: Start) -> None:
        """B12/B13: a per-call total beats the client's."""
        server = scripted_server(slow_headers)
        with _client(server, Timeouts(total=30)) as client:
            started = time.monotonic()
            with pytest.raises(RequestTimeoutError) as caught:
                client.embedding(**EMBED, request_options=RequestOptions(timeout=Timeouts(total=T)))
            _assert_elapsed(started, T)
        assert caught.value.timeout == T

    def test_unset_field_inherits(self, scripted_server: Start) -> None:
        server = scripted_server(slow_headers)
        with _client(server, Timeouts(total=T)) as client, pytest.raises(RequestTimeoutError) as caught:
            client.embedding(**EMBED, request_options=RequestOptions(timeout=Timeouts(idle=30)))
        assert caught.value.timeout == T

    @pytest.mark.parametrize("override", [Timeouts(total=None), None])
    def test_explicit_disable(self, scripted_server: Start, override: Timeouts | None) -> None:
        server = scripted_server(delayed_json(2.5 * T, EMBEDDING_RESPONSE))
        with _client(server, Timeouts(total=T)) as client:
            result = client.embedding(**EMBED, request_options=RequestOptions(timeout=override))
        assert result.data[0].embedding == [0.1, 0.2]

    def test_streaming_knobs_do_not_bound_buffered_calls(self, scripted_server: Start) -> None:
        server = scripted_server(delayed_json(2.5 * T, EMBEDDING_RESPONSE))
        with _client(server, Timeouts(headers=T, idle=T)) as client:
            assert client.embedding(**EMBED).data[0].embedding == [0.1, 0.2]


class TestLegacyTimeout:
    """B14: ``timeout=<float>`` keeps exactly its earlier scope."""

    def test_generated_core_is_not_bounded(self, scripted_server: Start) -> None:
        server = scripted_server(delayed_json(3 * T, EMBEDDING_RESPONSE))
        with _client(server, T) as client:
            assert client.embedding(**EMBED).data[0].embedding == [0.1, 0.2]

    def test_stream_headers_raise_the_raw_httpx_timeout(self, scripted_server: Start) -> None:
        server = scripted_server(slow_headers)
        with _client(server, T) as client:
            started = time.monotonic()
            with pytest.raises(httpx.ReadTimeout):
                next(iter(client.completion(**CHAT, stream=True)))
            _assert_elapsed(started, T)

    def test_mid_stream_stays_a_plain_streaming_error(self, scripted_server: Start) -> None:
        server = scripted_server(stream_stall)
        with _client(server, T) as client:
            stream = client.completion(**CHAT, stream=True)
            assert next(stream).choices[0].delta.content == "Hi"
            with pytest.raises(StreamingError) as caught:
                next(stream)
        assert not isinstance(caught.value, RequestTimeoutError)
        assert isinstance(caught.value.original_error, httpx.ReadTimeout)

    def test_raw_request_raises_the_raw_httpx_timeout(self, scripted_server: Start) -> None:
        server = scripted_server(slow_headers)
        with _client(server, T) as client, pytest.raises(httpx.ReadTimeout):
            client.speech(model="openai:tts-1", input="hi", voice="alloy")

    def test_mcp_timeout_keeps_its_error_without_a_cause(self, scripted_server: Start) -> None:
        server = scripted_server(slow_headers)
        with _client(server, T) as client, pytest.raises(MCPOutcomeUnknownError) as caught:
            client.mcp.execute(**MCP_EXECUTE)
        assert caught.value.__cause__ is None

    def test_per_call_none_disables_the_legacy_timeout(self, scripted_server: Start) -> None:
        server = scripted_server(sse_paced([chat_event(None, "stop"), "data: [DONE]\n\n"], 0, delay=2.5 * T))
        with _client(server, T) as client:
            chunks = list(client.completion(**CHAT, stream=True, request_options=RequestOptions(timeout=None)))
        assert len(chunks) == 1


# -- Raw httpx: streams -----------------------------------------------------------------


class TestStreams:
    def test_headers_phase(self, scripted_server: Start) -> None:
        """B6 (F2)."""
        server = scripted_server(slow_headers)
        with _client(server, Timeouts(headers=T)) as client:
            stream = client.completion(**CHAT, stream=True)
            started = time.monotonic()
            with pytest.raises(RequestTimeoutError) as caught:
                next(stream)
            _assert_elapsed(started, T)
        assert caught.value.phase == "headers"
        assert not isinstance(caught.value, StreamingError)
        _assert_released(server)

    def test_headers_fall_back_to_total(self, scripted_server: Start) -> None:
        server = scripted_server(slow_headers)
        with _client(server, Timeouts(total=T)) as client, pytest.raises(RequestTimeoutError) as caught:
            next(client.completion(**CHAT, stream=True))
        assert (caught.value.phase, caught.value.timeout) == ("headers", T)

    def test_connect_phase(self, scripted_server: Start) -> None:
        server = scripted_server(tls_stall)
        https = f"https://127.0.0.1:{server.port}"
        client = _client(server, Timeouts(connect=T, headers=30), api_base=https)
        with client, pytest.raises(RequestTimeoutError) as caught:
            next(client.completion(**CHAT, stream=True))
        assert (caught.value.phase, caught.value.timeout) == ("connect", T)

    def test_idle_after_first_event_is_never_a_clean_end(self, scripted_server: Start) -> None:
        """B7 (F4)."""
        server = scripted_server(stream_stall)
        with _client(server, Timeouts(idle=T)) as client:
            stream = client.with_response_metadata.completion(**CHAT, stream=True)
            first = next(stream)
            started = time.monotonic()
            with pytest.raises(StreamIdleTimeoutError) as caught:
                next(stream)
            _assert_elapsed(started, T)
        assert first.choices[0].delta.content == "Hi"
        error = caught.value
        assert isinstance(error, RequestTimeoutError)
        assert isinstance(error, StreamingError)
        assert (error.phase, error.timeout) == ("idle", T)
        assert error.request_id == "req-deadline-1"
        assert stream.metadata.cost.__class__.__name__ == "CostNotReported"
        _assert_released(server)

    def test_keepalive_comments_reset_idle(self, scripted_server: Start) -> None:
        """B8 (F5, chat): ``: keepalive`` comments keep a slow stream alive."""
        frames = [": keepalive\n\n"] * KEEPALIVE_FRAMES
        frames += [chat_event("Hi"), chat_event(None, "stop"), "data: [DONE]\n\n"]
        server = scripted_server(sse_paced(frames, 0.05))
        with _client(server, Timeouts(idle=T)) as client:
            chunks = list(client.completion(**CHAT, stream=True))
        assert [c.choices[0].delta.content for c in chunks] == ["Hi", None]

    def test_ping_events_reset_idle(self, scripted_server: Start) -> None:
        """B8 (F5, messages): ``event: ping`` keeps a slow stream alive."""
        ping = 'event: ping\ndata: {"type": "ping"}\n\n'
        frames = [ping] * KEEPALIVE_FRAMES + [
            'data: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hi"}}\n\n',
            'data: {"type": "message_stop"}\n\n',
        ]
        server = scripted_server(sse_paced(frames, 0.05))
        with _client(server, Timeouts(idle=T)) as client:
            events = list(client.message(**CHAT, max_tokens=8, stream=True))
        assert [e["type"] for e in events] == ["content_block_delta", "message_stop"]

    def test_total_never_bounds_a_stream_body(self, scripted_server: Start) -> None:
        """B9 (F6): a stream lasting three times ``total`` completes."""
        frames = [chat_event(str(i)) for i in range(12)] + [chat_event(None, "stop"), "data: [DONE]\n\n"]
        server = scripted_server(sse_paced(frames, 0.05))
        with _client(server, Timeouts(total=T)) as client:
            started = time.monotonic()
            chunks = list(client.completion(**CHAT, stream=True))
        assert time.monotonic() - started > T
        assert len(chunks) == 13

    @pytest.mark.parametrize("how", ["close", "with"])
    def test_consumer_close_is_silent_and_releases_the_socket(self, scripted_server: Start, how: str) -> None:
        """B10."""
        server = scripted_server(stream_stall)
        with _client(server, Timeouts(idle=30)) as client:
            stream = client.with_response_metadata.completion(**CHAT, stream=True)
            if how == "with":
                with stream:
                    next(stream)
            else:
                next(stream)
                stream.close()
            _assert_released(server)

    def test_per_call_idle_override_and_disable(self, scripted_server: Start) -> None:
        server = scripted_server(stream_stall)
        with _client(server, Timeouts(idle=30)) as client:
            stream = client.completion(**CHAT, stream=True, request_options=RequestOptions(timeout=Timeouts(idle=T)))
            next(stream)
            with pytest.raises(StreamIdleTimeoutError):
                next(stream)

    def test_request_options_never_reach_the_body(self, scripted_server: Start) -> None:
        server = scripted_server(sse_paced([chat_event(None, "stop"), "data: [DONE]\n\n"], 0))
        with _client(server) as client:
            list(client.completion(**CHAT, stream=True, request_options=RequestOptions(timeout=Timeouts(idle=5))))
        body = json.loads(server.bodies[0])
        assert set(body) == {"model", "messages", "stream"}


# -- Raw httpx: buffered requests and MCP -----------------------------------------------------


class TestRawRequests:
    def test_total(self, scripted_server: Start) -> None:
        server = scripted_server(slow_headers)
        with _client(server, Timeouts(total=T)) as client:
            started = time.monotonic()
            with pytest.raises(RequestTimeoutError) as caught:
                client.speech(model="openai:tts-1", input="hi", voice="alloy")
            _assert_elapsed(started, T)
        assert caught.value.phase == "total"
        assert isinstance(caught.value.__cause__, httpx.ReadTimeout)

    def test_mcp_execute_stays_outcome_unknown(self, scripted_server: Start) -> None:
        """B15."""
        server = scripted_server(slow_headers)
        with _client(server, Timeouts(total=T)) as client, pytest.raises(MCPOutcomeUnknownError) as caught:
            client.mcp.execute(**MCP_EXECUTE)
        cause = caught.value.__cause__
        assert isinstance(cause, RequestTimeoutError)
        assert cause.phase == "total"
        assert cause.original_error is None  # the httpx error references the tool arguments
        assert "secret" not in repr(cause)

    def test_mcp_list_tools_stays_not_started(self, scripted_server: Start) -> None:
        """B15."""
        server = scripted_server(slow_headers)
        with _client(server) as client, pytest.raises(MCPError) as caught:
            client.mcp.list_tools(
                MCP_EXECUTE["mcp_server_id"], request_options=RequestOptions(timeout=Timeouts(total=T))
            )
        assert caught.value.execution_state == "not_started"
        assert isinstance(caught.value.__cause__, RequestTimeoutError)


class TestHttpcorePin:
    def test_read_timeout_is_read_again_when_the_body_starts(self, scripted_server: Start) -> None:
        """Pins the httpcore behavior ``TimeoutPlan.arm_idle`` relies on.

        If httpcore stops re-reading ``extensions["timeout"]["read"]`` at body
        time, this takes the original 5 s and fails.
        """
        server = scripted_server(stream_stall)
        with httpx.Client(timeout=httpx.Timeout(5.0)) as client, client.stream("POST", server.url) as response:
            response.request.extensions["timeout"]["read"] = T
            started = time.monotonic()
            with pytest.raises(httpx.ReadTimeout):
                for _ in response.iter_raw():
                    pass
            _assert_elapsed(started, T)
