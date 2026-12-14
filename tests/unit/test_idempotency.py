"""Tests for the opt-in ``Idempotency-Key`` on buffered chat, messages and responses calls.

Buffered calls are mocked at the generated transport (``RESTClientObject.request``);
the stream rejection is checked against both that seam and ``respx`` so a request
on either transport would be counted. The no-retry checks use a real local socket
server, because the retry policy lives in urllib3 itself.
"""

from __future__ import annotations

import inspect
import json
import socket
from dataclasses import fields
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import respx
import urllib3

from otari import (
    AsyncOtariClient,
    OtariClient,
    RequestOptions,
    RequestTimeoutError,
    ResponseMetadata,
    Timeouts,
)
from otari._client.models.chat_completion import ChatCompletion
from otari._client.models.message_response import MessageResponse
from otari._client.rest import RESTClientObject, RESTResponse
from otari.errors import BatchNotCompleteError, OtariError, UpstreamProviderError
from otari.mcp import MCP, AsyncMCP
from tests.unit.conftest import RecordedRequest, RestMock
from tests.unit.socket_server import slow_headers
from tests.unit.test_client import CHAT_RESPONSE, MESSAGE_RESPONSE, RESPONSES_RESPONSE

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.unit.socket_server import Conn, ScriptedServer

    Start = Callable[[Callable[[Conn], None]], ScriptedServer]

BASE = "http://localhost:8000"
KEY = "3f9c1e1a-6d1b-4a51-9a63-0c0d9e2f7b11"

CHAT = {"model": "openai:gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}
MESSAGE = {"model": "anthropic:claude-3-5-haiku", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 16}
RESPONSE = {"model": "openai:gpt-4o-mini", "input": "hi"}

# (method name, call kwargs, canned body, path suffix)
ROUTES = [
    pytest.param("completion", CHAT, CHAT_RESPONSE, "/chat/completions", id="chat"),
    pytest.param("message", MESSAGE, MESSAGE_RESPONSE, "/messages", id="messages"),
    pytest.param("response", RESPONSE, RESPONSES_RESPONSE, "/responses", id="responses"),
]
STREAM_PATHS = {"completion": "/chat/completions", "message": "/messages", "response": "/responses"}


class CountingRest(RestMock):
    """A :class:`RestMock` that keeps every request, not only the last one."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.calls: list[RecordedRequest] = []

    def request(self, *args: Any, **kwargs: Any) -> RESTResponse:
        response = super().request(*args, **kwargs)
        self.calls.append(self.last)
        return response


@pytest.fixture
def rest(monkeypatch: pytest.MonkeyPatch) -> Callable[..., CountingRest]:
    def _install(*, status: int = 200, body: Any = None, headers: dict[str, str] | None = None) -> CountingRest:
        mock = CountingRest(status=status, body=body, headers=headers)
        monkeypatch.setattr(RESTClientObject, "request", mock.request)
        return mock

    return _install


def _key_headers(headers: dict[str, Any]) -> list[Any]:
    return [value for name, value in headers.items() if name.lower() == "idempotency-key"]


def _assert_keyed(call: RecordedRequest, path: str) -> None:
    assert call.url.endswith(path)
    assert _key_headers(call.headers) == [KEY]
    raw = call.body if isinstance(call.body, (bytes, str)) else json.dumps(call.body)
    assert KEY not in (raw.decode() if isinstance(raw, bytes) else raw)
    assert "idempotency_key" not in call.json_body


def _sync_client(**kwargs: Any) -> OtariClient:
    return OtariClient(api_base=BASE, api_key="vk", **kwargs)


def _async_client(**kwargs: Any) -> AsyncOtariClient:
    return AsyncOtariClient(api_base=BASE, api_key="vk", **kwargs)


class TestHeader:
    @pytest.mark.parametrize(("method", "params", "body", "path"), ROUTES)
    def test_sent_once_on_plain_method(self, rest: Any, method: str, params: Any, body: Any, path: str) -> None:
        mock = rest(body=body)
        getattr(_sync_client(), method)(**params, idempotency_key=KEY)
        assert len(mock.calls) == 1
        _assert_keyed(mock.calls[0], path)

    @pytest.mark.parametrize(("method", "params", "body", "path"), ROUTES)
    def test_sent_once_on_metadata_variant(
        self, rest: Any, method: str, params: Any, body: Any, path: str
    ) -> None:
        mock = rest(body=body)
        getattr(_sync_client().with_response_metadata, method)(**params, idempotency_key=KEY)
        assert len(mock.calls) == 1
        _assert_keyed(mock.calls[0], path)

    @pytest.mark.parametrize(("method", "params", "body", "path"), ROUTES)
    async def test_sent_once_on_async(self, rest: Any, method: str, params: Any, body: Any, path: str) -> None:
        mock = rest(body=body)
        client = _async_client()
        await getattr(client, method)(**params, idempotency_key=KEY)
        await getattr(client.with_response_metadata, method)(**params, idempotency_key=KEY)
        assert len(mock.calls) == 2
        for call in mock.calls:
            _assert_keyed(call, path)

    @pytest.mark.parametrize(("method", "params", "body", "path"), ROUTES)
    def test_absent_without_key(self, rest: Any, method: str, params: Any, body: Any, path: str) -> None:
        mock = rest(body=body)
        client = _sync_client()
        getattr(client, method)(**params)
        getattr(client.with_response_metadata, method)(**params, idempotency_key=None)
        assert len(mock.calls) == 2
        for call in mock.calls:
            assert call.url.endswith(path)
            assert _key_headers(call.headers) == []

    @pytest.mark.parametrize(("method", "params", "body", "path"), ROUTES)
    def test_same_params_serialize_identically(
        self, rest: Any, method: str, params: Any, body: Any, path: str
    ) -> None:
        """A retry from the same params must hash the same at the gateway (body and shaping headers)."""
        mock = rest(body=body)
        client = _sync_client(default_headers={"Otari-Tags": "run=1"})
        getattr(client, method)(**params, idempotency_key=KEY)
        getattr(client.with_response_metadata, method)(**params, idempotency_key=KEY)
        first, second = mock.calls
        assert first.url.endswith(path)
        assert first.body == second.body
        assert first.headers == second.headers

    def test_key_with_inner_spaces_and_max_length_is_accepted(self, rest: Any) -> None:
        mock = rest(body=CHAT_RESPONSE)
        client = _sync_client()
        for key in ("a b", "k", "x" * 255, "~!@#$%^&*()"):
            client.completion(**CHAT, idempotency_key=key)
            assert _key_headers(mock.calls[-1].headers) == [key]


class TestLocalRejection:
    """Rejected before any I/O: no request on the generated core or the httpx transport."""

    @pytest.fixture
    def no_io(self, rest: Any) -> Any:
        mock = rest(body=CHAT_RESPONSE)
        with respx.mock(assert_all_called=False) as router:
            route = router.route().mock(return_value=httpx.Response(200))
            yield
            assert route.call_count == 0
        assert mock.calls == []

    @pytest.mark.parametrize(
        "key",
        ["", "x" * 256, "clé", "a\tb", "a\x00b", "a\nb", " a", "a ", " ", "\x7f"],
        ids=["empty", "256", "non-ascii", "tab", "nul", "newline", "leading", "trailing", "space", "del"],
    )
    @pytest.mark.usefixtures("no_io")
    def test_invalid_key(self, key: str) -> None:
        client = _sync_client()
        with pytest.raises(ValueError, match="printable ASCII"):
            client.completion(**CHAT, idempotency_key=key)
        with pytest.raises(ValueError, match="printable ASCII"):
            client.with_response_metadata.message(**MESSAGE, idempotency_key=key)

    @pytest.mark.usefixtures("no_io")
    def test_non_string_key(self) -> None:
        with pytest.raises(TypeError, match="must be a str"):
            _sync_client().response(**RESPONSE, idempotency_key=b"abc")  # type: ignore[arg-type]

    @pytest.mark.parametrize("method", ["completion", "message", "response"])
    @pytest.mark.usefixtures("no_io")
    def test_stream_with_key_sync(self, method: str) -> None:
        params = {"completion": CHAT, "message": MESSAGE, "response": RESPONSE}[method]
        client = _sync_client()
        with pytest.raises(ValueError, match="not supported for streaming"):
            getattr(client, method)(**params, stream=True, idempotency_key=KEY)
        with pytest.raises(ValueError, match="not supported for streaming"):
            getattr(client.with_response_metadata, method)(**params, stream=True, idempotency_key=KEY)

    @pytest.mark.parametrize("method", ["completion", "message", "response"])
    @pytest.mark.usefixtures("no_io")
    async def test_stream_with_key_async(self, method: str) -> None:
        params = {"completion": CHAT, "message": MESSAGE, "response": RESPONSE}[method]
        client = _async_client()
        with pytest.raises(ValueError, match="not supported for streaming"):
            await getattr(client, method)(**params, stream=True, idempotency_key=KEY)
        with pytest.raises(ValueError, match="not supported for streaming"):
            await getattr(client.with_response_metadata, method)(**params, stream=True, idempotency_key=KEY)

    @pytest.mark.usefixtures("no_io")
    def test_default_header_conflict(self) -> None:
        client = _sync_client(default_headers={"idempotency-key": "fixed"})
        with pytest.raises(ValueError, match="default_headers already sets"):
            client.completion(**CHAT, idempotency_key=KEY)

    def test_invalid_key_is_rejected_even_without_stream_io(self) -> None:
        """Validation does not depend on a transport being mocked."""
        with pytest.raises(ValueError, match="printable ASCII"):
            _sync_client()._idempotency_key("", stream=None)


class TestReplayIndicator:
    def test_replay_header_sets_flag_and_keeps_request_id(self, rest: Any) -> None:
        rest(body=CHAT_RESPONSE, headers={"Otari-Idempotent-Replayed": "true", "Otari-Request-ID": "req-orig"})
        result = _sync_client().with_response_metadata.completion(**CHAT, idempotency_key=KEY)
        assert result.idempotent_replayed is True
        assert result.metadata.idempotent_replayed is True
        assert result.request_id == "req-orig"
        assert isinstance(result.data, ChatCompletion)

    @pytest.mark.parametrize(
        ("value", "expected"),
        [("true", True), ("TRUE", True), (" True ", True), ("false", False), ("yes", None), ("", None)],
    )
    def test_header_parsing(self, rest: Any, value: str, expected: bool | None) -> None:
        rest(body=MESSAGE_RESPONSE, headers={"Otari-Idempotent-Replayed": value})
        result = _sync_client().with_response_metadata.message(**MESSAGE, idempotency_key=KEY)
        assert result.idempotent_replayed is expected

    def test_absent_header_is_none(self, rest: Any) -> None:
        rest(body=RESPONSES_RESPONSE, headers={"Otari-Request-ID": "req-1"})
        result = _sync_client().with_response_metadata.response(**RESPONSE, idempotency_key=KEY)
        assert result.idempotent_replayed is None
        assert result.request_id == "req-1"

    async def test_async_metadata_variant(self, rest: Any) -> None:
        rest(body=CHAT_RESPONSE, headers={"Otari-Idempotent-Replayed": "true", "Otari-Request-ID": "req-orig"})
        result = await _async_client().with_response_metadata.completion(**CHAT, idempotency_key=KEY)
        assert result.idempotent_replayed is True
        assert result.request_id == "req-orig"

    def test_plain_method_returns_body_unchanged(self, rest: Any) -> None:
        rest(body=MESSAGE_RESPONSE, headers={"Otari-Idempotent-Replayed": "true"})
        result = _sync_client().message(**MESSAGE, idempotency_key=KEY)
        assert isinstance(result, MessageResponse)
        assert result.id == MESSAGE_RESPONSE["id"]

    def test_metadata_default(self) -> None:
        assert ResponseMetadata().idempotent_replayed is None


class TestConflictMapping:
    """The gateway sends no error code on its idempotency 409 and 422, so the status fallback applies.

    These pin that no keyed conflict is classified without gateway evidence; see the
    README "Retrying safely" section.
    """

    def test_keyed_409_keeps_status_fallback(self, rest: Any) -> None:
        mock = rest(
            status=409,
            body={"detail": "A request with this Idempotency-Key is still in progress."},
            headers={"Retry-After": "5", "Otari-Request-ID": "req-2"},
        )
        with pytest.raises(BatchNotCompleteError) as caught:
            _sync_client().completion(**CHAT, idempotency_key=KEY)
        assert caught.value.status_code == 409
        assert caught.value.code is None
        assert caught.value.request_id == "req-2"
        assert len(mock.calls) == 1

    def test_keyed_422_reuse_is_a_plain_otari_error(self, rest: Any) -> None:
        mock = rest(
            status=422,
            body={"detail": "This Idempotency-Key was already used for a different request."},
        )
        with pytest.raises(OtariError) as caught:
            _sync_client().response(**RESPONSE, idempotency_key=KEY)
        assert type(caught.value) is OtariError
        assert caught.value.status_code == 422
        assert caught.value.code is None
        assert len(mock.calls) == 1

    def test_keyed_422_validation_keeps_its_code(self, rest: Any) -> None:
        rest(
            status=422,
            body={"detail": [{"type": "missing", "loc": ["body", "x"], "msg": "required"}], "code": "invalid_request"},
            headers={"Otari-Error-Code": "invalid_request"},
        )
        with pytest.raises(OtariError) as caught:
            _sync_client().completion(**CHAT, idempotency_key=KEY)
        assert type(caught.value) is OtariError
        assert caught.value.code == "invalid_request"


class TestSurface:
    """Only the buffered chat, messages and responses calls take a key."""

    def test_request_options_has_no_key(self) -> None:
        assert "idempotency_key" not in {f.name for f in fields(RequestOptions)}

    @pytest.mark.parametrize("cls", [MCP, AsyncMCP])
    def test_mcp_has_no_key(self, cls: type) -> None:
        for name, member in inspect.getmembers(cls, inspect.isfunction):
            params = inspect.signature(member).parameters
            assert "idempotency_key" not in params, name
            assert not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()), name

    @pytest.mark.parametrize("cls", [OtariClient, AsyncOtariClient])
    def test_only_supported_methods_declare_key(self, cls: type) -> None:
        declared = {
            name
            for name, member in inspect.getmembers(cls, inspect.isfunction)
            if "idempotency_key" in inspect.signature(member).parameters
        }
        assert declared == {"completion", "message", "response"}

    @pytest.mark.parametrize("factory", [_sync_client, _async_client])
    def test_metadata_variant_declares_key(self, factory: Callable[[], Any]) -> None:
        variant = type(factory().with_response_metadata)
        for name in ("completion", "message", "response"):
            assert "idempotency_key" in inspect.signature(getattr(variant, name)).parameters


def _reset_after_request(conn: Conn) -> None:
    """Read the whole request, then hang up without a byte of response (a lost response)."""
    conn.read_request()
    conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")


def _unavailable(conn: Conn) -> None:
    conn.read_request()
    conn.send_json(503, {"detail": "unavailable"})


class TestNoRetry:
    """The SDK issues exactly one request with a key, whatever the outcome."""

    def test_lost_response_raises_transport_error_once(self, scripted_server: Start) -> None:
        server = scripted_server(_reset_after_request)
        client = OtariClient(api_base=server.url, api_key="vk")
        with client, pytest.raises(urllib3.exceptions.ProtocolError) as caught:
            client.completion(**CHAT, idempotency_key=KEY)
        assert not isinstance(caught.value, RequestTimeoutError)
        assert not isinstance(caught.value, OtariError)
        assert server.connections == 1
        assert len(server.bodies) == 1

    async def test_lost_response_raises_transport_error_once_async(self, scripted_server: Start) -> None:
        server = scripted_server(_reset_after_request)
        client = AsyncOtariClient(api_base=server.url, api_key="vk")
        with pytest.raises(urllib3.exceptions.ProtocolError):
            await client.with_response_metadata.message(**MESSAGE, idempotency_key=KEY)
        await client.close()
        assert server.connections == 1
        assert len(server.bodies) == 1

    def test_503_once(self, scripted_server: Start) -> None:
        server = scripted_server(_unavailable)
        client = OtariClient(api_base=server.url, api_key="vk")
        with client, pytest.raises(UpstreamProviderError):
            client.response(**RESPONSE, idempotency_key=KEY)
        assert server.connections == 1
        assert len(server.bodies) == 1

    def test_timeout_once(self, scripted_server: Start) -> None:
        server = scripted_server(slow_headers)
        client = OtariClient(api_base=server.url, api_key="vk", timeout=Timeouts(total=0.3))
        with client, pytest.raises(RequestTimeoutError):
            client.completion(**CHAT, idempotency_key=KEY)
        assert server.connections == 1
        assert len(server.bodies) == 1
