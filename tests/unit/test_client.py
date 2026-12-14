"""Tests for the synchronous OtariClient (generated-core shell).

Covers constructor / auth-mode wiring, request shaping, typed response parsing,
generated ``ApiException`` -> typed error mapping, and the hand-written SSE
streaming shim. Non-streaming calls are mocked at the generated transport
(``RESTClientObject.request``, see ``conftest.py``); streaming is mocked with
``respx`` over the httpx layer the shim uses.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import httpx
import pytest
import respx

from otari import OtariResponse, OtariStream, __version__
from otari._client.models.chat_completion import ChatCompletion
from otari._client.models.chat_completion_chunk import ChatCompletionChunk
from otari.client import OtariClient
from otari.errors import (
    AuthenticationError,
    GatewayTimeoutError,
    InsufficientFundsError,
    ModelNotFoundError,
    OtariError,
    PermissionDeniedError,
    RateLimitError,
    UnsupportedCapabilityError,
    UpstreamProviderError,
)

# ---------------------------------------------------------------------------
# Response fixtures (validated against the generated models)
# ---------------------------------------------------------------------------

CHAT_RESPONSE: dict[str, Any] = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 1,
    "model": "openai:gpt-4o-mini",
    "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "Hi"}}
    ],
}

EMBEDDING_RESPONSE: dict[str, Any] = {
    "object": "list",
    "model": "openai:text-embedding-3-small",
    "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
    "usage": {"prompt_tokens": 1, "total_tokens": 1},
}

RERANK_RESPONSE: dict[str, Any] = {
    "id": "rerank-1",
    "results": [{"index": 0, "relevance_score": 0.9}],
}

MESSAGE_RESPONSE: dict[str, Any] = {
    "id": "msg-1",
    "type": "message",
    "role": "assistant",
    "model": "anthropic:claude-3-5-sonnet",
    "content": [{"type": "text", "text": "Hi"}],
    "usage": {"input_tokens": 1, "output_tokens": 1},
}

RESPONSES_RESPONSE: dict[str, Any] = {
    "id": "resp-1",
    "object": "response",
    "status": "completed",
    "output": [],
}

COUNT_TOKENS_RESPONSE: dict[str, Any] = {"input_tokens": 42}

MODERATION_RESPONSE: dict[str, Any] = {
    "id": "modr-1",
    "model": "openai:omni-moderation-latest",
    "results": [{"flagged": False, "categories": {}, "category_scores": {}}],
}

MODELS_RESPONSE: dict[str, Any] = {
    "object": "list",
    "data": [{"id": "openai:gpt-4o", "object": "model", "created": 1, "owned_by": "openai"}],
}

IMAGE_RESPONSE: dict[str, Any] = {
    "created": 1,
    "data": [{"url": "https://example.com/image.png"}],
}

TRANSCRIPTION_RESPONSE: dict[str, Any] = {"text": "hello world"}

FILE_OBJECT: dict[str, Any] = {
    "id": "file-abc123",
    "object": "file",
    "bytes": 12,
    "created_at": 1,
    "expires_at": None,
    "filename": "report.pdf",
    "purpose": "user_data",
}

FILE_LIST_RESPONSE: dict[str, Any] = {
    "object": "list",
    "data": [FILE_OBJECT],
    "first_id": "file-abc123",
    "last_id": "file-abc123",
    "has_more": False,
}

FILE_LIST_PAGE_WITH_MORE: dict[str, Any] = {
    "object": "list",
    "data": [FILE_OBJECT],
    "first_id": "file-abc123",
    "last_id": "file-abc123",
    "has_more": True,
}

FILE_DELETE_RESPONSE: dict[str, Any] = {
    "id": "file-abc123",
    "object": "file",
    "deleted": True,
}


def _sse(*events: str) -> bytes:
    """Build a ``text/event-stream`` body from JSON event strings + the DONE sentinel."""
    body = "".join(f"data: {e}\n\n" for e in events)
    return (body + "data: [DONE]\n\n").encode()


# ---------------------------------------------------------------------------
# Constructor / auth-mode wiring
# ---------------------------------------------------------------------------


class TestConstructor:
    def test_throws_when_api_base_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("OTARI_API_BASE", "OTARI_AI_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        with pytest.raises(ValueError, match="api_base is required"):
            OtariClient()

    def test_uses_api_base_from_options(self) -> None:
        client = OtariClient(api_base="http://localhost:8000")
        assert client._base_url == "http://localhost:8000/api/v1"
        assert client._gateway_root_url == "http://localhost:8000"

    @pytest.mark.parametrize(
        "api_base",
        ["http://localhost:8000/api/v1", "http://localhost:8000/api/v1/"],
    )
    def test_rejects_api_base_carrying_the_api_root(self, api_base: str) -> None:
        with pytest.raises(ValueError, match="without the /api/v1 path prefix"):
            OtariClient(api_base=api_base)

    def test_api_root_error_does_not_echo_the_url(self) -> None:
        with pytest.raises(ValueError, match="without the /api/v1 path prefix") as excinfo:
            OtariClient(api_base="http://dummy-user:dummy-pass@localhost:8000/api/v1")
        assert "dummy-pass" not in str(excinfo.value)
        assert "localhost" not in str(excinfo.value)

    def test_strips_trailing_slash(self) -> None:
        client = OtariClient(api_base="http://localhost:8000/")
        assert client._base_url == "http://localhost:8000/api/v1"

    def test_falls_back_to_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OTARI_API_BASE", "http://env-gateway:9000")
        client = OtariClient()
        assert client._base_url == "http://env-gateway:9000/api/v1"


class TestAuthModes:
    def test_platform_mode_sets_bearer_header(self) -> None:
        client = OtariClient(api_base="http://localhost:8000", platform_token="tk_test")  # noqa: S106
        assert client.platform_mode is True
        assert client._default_headers["Authorization"] == "Bearer tk_test"
        assert "Otari-Key" not in client._default_headers
        # The header is fed into the generated ApiClient default headers.
        assert client._api.default_headers["Authorization"] == "Bearer tk_test"

    def test_platform_mode_via_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OTARI_AI_TOKEN", "tk_env")
        client = OtariClient(api_base="http://localhost:8000")
        assert client.platform_mode is True
        assert client._default_headers["Authorization"] == "Bearer tk_env"

    def test_non_platform_mode_sets_otari_key_header(self) -> None:
        client = OtariClient(api_base="http://localhost:8000", api_key="vk_123")
        assert client.platform_mode is False
        assert client._default_headers["Otari-Key"] == "Bearer vk_123"
        assert "Authorization" not in client._default_headers
        assert client._api.default_headers["Otari-Key"] == "Bearer vk_123"

    def test_api_key_overrides_platform_token_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OTARI_AI_TOKEN", "tk_env")
        client = OtariClient(api_base="http://localhost:8000", api_key="vk_123")
        assert client.platform_mode is False

    def test_hosted_default_base_in_platform_mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("OTARI_API_BASE", "OTARI_AI_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        client = OtariClient(platform_token="tk_x")  # noqa: S106
        assert client._base_url == "https://api.otari.ai/api/v1"


# ---------------------------------------------------------------------------
# Request shaping + typed response parsing
# ---------------------------------------------------------------------------


class TestCompletion:
    def test_returns_typed_chat_completion(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=CHAT_RESPONSE)
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        result = client.completion(
            model="openai:gpt-4o-mini",
            messages=[{"role": "user", "content": "Hi"}],
            temperature=0.5,
        )
        assert isinstance(result, ChatCompletion)
        assert result.choices[0].message.content == "Hi"
        # Request shaping: correct path + body, with the Otari-Key auth header.
        assert mock.last.method == "POST"
        assert mock.last.url.endswith("/api/v1/chat/completions")
        body = mock.last.json_body
        assert body["model"] == "openai:gpt-4o-mini"
        assert body["temperature"] == 0.5
        assert mock.last.headers.get("Otari-Key") == "Bearer vk"
        assert mock.last.headers.get("User-Agent") == f"otari-python/{__version__}"

    def test_custom_user_agent_is_case_insensitive(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=CHAT_RESPONSE)
        client = OtariClient(
            api_base="http://localhost:8000",
            api_key="vk",
            default_headers={"user-agent": "my-app/1.0"},
        )
        client.completion(model="m", messages=[{"role": "user", "content": "Hi"}])
        assert {
            name: value for name, value in mock.last.headers.items() if name.lower() == "user-agent"
        } == {"User-Agent": "my-app/1.0"}

    def test_platform_mode_sends_bearer(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=CHAT_RESPONSE)
        client = OtariClient(api_base="http://localhost:8000", platform_token="tk")  # noqa: S106
        client.completion(model="m", messages=[{"role": "user", "content": "Hi"}])
        assert mock.last.headers.get("Authorization") == "Bearer tk"


class TestResponseMetadata:
    def test_non_streaming_exposes_request_id_without_changing_response(self, mock_rest: Any) -> None:
        mock_rest(
            status=200,
            body=RESPONSES_RESPONSE,
            headers={"Otari-Request-ID": "req-response-123"},
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        result = client.with_response_metadata.response(model="openai:gpt-4o-mini", input="Hi")

        assert result.data == RESPONSES_RESPONSE
        assert result.request_id == "req-response-123"

    @respx.mock
    def test_streaming_exposes_request_id_without_changing_events(self) -> None:
        event = '{"type":"response.completed","response":{"id":"resp-1"}}'
        respx.post("http://localhost:8000/api/v1/responses").mock(
            return_value=httpx.Response(
                200,
                headers={
                    "content-type": "text/event-stream",
                    "Otari-Request-ID": "req-response-stream-123",
                },
                content=_sse(event),
            )
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        stream = client.with_response_metadata.response(
            model="openai:gpt-4o-mini",
            input="Hi",
            stream=True,
        )

        assert list(stream) == [{"type": "response.completed", "response": {"id": "resp-1"}}]
        assert stream.request_id == "req-response-stream-123"


class TestEmbedding:
    def test_returns_typed_embedding(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=EMBEDDING_RESPONSE)
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        result = client.embedding(model="openai:text-embedding-3-small", input="hello")
        assert result.data[0].embedding == [0.1, 0.2]
        assert mock.last.url.endswith("/api/v1/embeddings")
        assert mock.last.json_body["input"] == "hello"


class TestRerank:
    def test_returns_typed_rerank(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=RERANK_RESPONSE)
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        result = client.rerank(model="m", query="q", documents=["a", "b"])
        assert result.results[0].relevance_score == 0.9
        assert mock.last.url.endswith("/api/v1/rerank")
        assert mock.last.json_body["documents"] == ["a", "b"]


class TestMessage:
    def test_returns_typed_message_response(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=MESSAGE_RESPONSE)
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        result = client.message(
            model="anthropic:claude-3-5-sonnet",
            messages=[{"role": "user", "content": "Hi"}],
            max_tokens=64,
        )
        assert result.id == "msg-1"
        assert mock.last.url.endswith("/api/v1/messages")
        body = mock.last.json_body
        assert body["max_tokens"] == 64
        assert body["model"] == "anthropic:claude-3-5-sonnet"

    def test_serializes_container(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=MESSAGE_RESPONSE)
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        client.message(
            model="anthropic:claude-5-sonnet",
            messages=[{"role": "user", "content": "Hi"}],
            max_tokens=64,
            container="container_123",
        )

        assert mock.last.json_body["container"] == "container_123"

    def test_with_response_metadata_exposes_request_id(self, mock_rest: Any) -> None:
        mock_rest(
            status=200,
            body=MESSAGE_RESPONSE,
            headers={"otari-request-id": "req-message-123"},
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        result = client.with_response_metadata.message(
            model="anthropic:claude-3-5-sonnet",
            messages=[{"role": "user", "content": "Hi"}],
            max_tokens=64,
        )

        assert isinstance(result, OtariResponse)
        assert result.data.id == "msg-1"
        assert result.request_id == "req-message-123"

    def test_with_response_metadata_is_available_for_chat(self, mock_rest: Any) -> None:
        mock_rest(
            status=200,
            body=CHAT_RESPONSE,
            headers={"Otari-Request-ID": "req-chat-123"},
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        result = client.with_response_metadata.completion(
            model="openai:gpt-4o-mini",
            messages=[{"role": "user", "content": "Hi"}],
        )

        assert isinstance(result, OtariResponse)
        assert isinstance(result.data, ChatCompletion)
        assert result.request_id == "req-chat-123"

    def test_count_tokens_returns_typed_response(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=COUNT_TOKENS_RESPONSE)
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        result = client.count_tokens(
            model="anthropic:claude-3-5-sonnet",
            messages=[{"role": "user", "content": "Hi"}],
        )
        assert result.input_tokens == 42
        assert mock.last.url.endswith("/api/v1/messages/count_tokens")
        body = mock.last.json_body
        assert body["model"] == "anthropic:claude-3-5-sonnet"
        assert "max_tokens" not in body


class TestModeration:
    def test_returns_typed_moderation(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=MODERATION_RESPONSE)
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        result = client.moderation(model="m", input="text")
        assert result.results[0].flagged is False
        assert mock.last.url.endswith("/api/v1/moderations")


class TestListModels:
    def test_returns_typed_models(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=MODELS_RESPONSE)
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        models = client.list_models()
        assert models[0].id == "openai:gpt-4o"
        assert mock.last.url.endswith("/api/v1/models")


# ---------------------------------------------------------------------------
# Error mapping (generated ApiException -> typed otari errors)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, AuthenticationError),
        (403, AuthenticationError),
        (402, InsufficientFundsError),
        (404, ModelNotFoundError),
        (429, RateLimitError),
        (502, UpstreamProviderError),
        (503, UpstreamProviderError),
        (504, GatewayTimeoutError),
        (418, OtariError),
    ],
)
class TestErrorMapping:
    def test_status_maps_to_error(
        self, mock_rest: Any, status: int, expected: type[OtariError]
    ) -> None:
        mock_rest(status=status, body={"detail": "boom"}, reason="err")
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        with pytest.raises(expected) as exc_info:
            client.completion(model="m", messages=[{"role": "user", "content": "Hi"}])
        assert exc_info.value.status_code == status
        assert "boom" in str(exc_info.value)


class TestErrorDetails:
    @pytest.mark.parametrize(
        "credentials", [{"platform_token": "tk_test"}, {"api_key": "vk"}], ids=["platform", "self-hosted"]
    )
    def test_message_error_unwraps_nested_envelope(self, mock_rest: Any, credentials: dict[str, str]) -> None:
        mock_rest(
            status=429,
            body={"detail": {"type": "error", "error": {"type": "rate_limit_error", "message": "Rate limit exceeded"}}},
            headers={"retry-after": "30"},
        )
        client = OtariClient(api_base="http://localhost:8000", **credentials)
        with pytest.raises(RateLimitError) as exc_info:
            client.message(model="m", messages=[{"role": "user", "content": "Hi"}], max_tokens=10)
        assert exc_info.value.message == "Rate limit exceeded"
        assert exc_info.value.retry_after == "30"

    @pytest.mark.parametrize(
        "credentials", [{"platform_token": "tk_test"}, {"api_key": "vk"}], ids=["platform", "self-hosted"]
    )
    def test_guardrail_error_preserves_diagnostics(self, mock_rest: Any, credentials: dict[str, str]) -> None:
        detail = {
            "message": "Request blocked by guardrail policy.",
            "code": "guardrail_violation",
            "guardrails": [{"profile": "safety", "explanation": "Request violates policy", "score": 0.95}],
        }
        mock_rest(status=403, body={"detail": detail})
        client = OtariClient(api_base="http://localhost:8000", **credentials)
        with pytest.raises(PermissionDeniedError) as exc_info:
            client.completion(model="m", messages=[{"role": "user", "content": "Hi"}])
        assert not isinstance(exc_info.value, AuthenticationError)
        assert exc_info.value.code == "guardrail_violation"
        assert json.loads(exc_info.value.message) == detail

    def test_rate_limit_carries_retry_after(self, mock_rest: Any) -> None:
        mock_rest(status=429, body={"detail": "slow down"}, headers={"retry-after": "30"})
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        with pytest.raises(RateLimitError) as exc_info:
            client.completion(model="m", messages=[{"role": "user", "content": "Hi"}])
        assert exc_info.value.retry_after == "30"

    def test_attempt_id_in_message(self, mock_rest: Any) -> None:
        mock_rest(status=402, body={"detail": "no funds"}, headers={"Otari-Attempt-ID": "abc-123"})
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        with pytest.raises(InsufficientFundsError) as exc_info:
            client.completion(model="m", messages=[{"role": "user", "content": "Hi"}])
        assert "attempt_id=abc-123" in str(exc_info.value)

    def test_unsupported_moderation_maps_in_any_mode(self, mock_rest: Any) -> None:
        mock_rest(
            status=400, body={"detail": "Provider anthropic does not support moderation"}
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        with pytest.raises(UnsupportedCapabilityError) as exc_info:
            client.moderation(model="anthropic:claude", input="text")
        assert exc_info.value.provider == "anthropic"
        assert exc_info.value.capability == "moderation"


# ---------------------------------------------------------------------------
# SSE streaming shim (chat = must-have)
# ---------------------------------------------------------------------------


class TestChatStreaming:
    @respx.mock
    def test_yields_typed_chunks_and_stops_on_done(self) -> None:
        chunk1 = (
            '{"id":"c","object":"chat.completion.chunk","created":1,"model":"m",'
            '"choices":[{"index":0,"delta":{"role":"assistant","content":"He"}}]}'
        )
        chunk2 = (
            '{"id":"c","object":"chat.completion.chunk","created":1,"model":"m",'
            '"choices":[{"index":0,"delta":{"content":"llo"}}]}'
        )
        route = respx.post("http://localhost:8000/api/v1/chat/completions").mock(
            return_value=httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sse(chunk1, chunk2),
            )
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        stream = client.completion(
            model="m", messages=[{"role": "user", "content": "Hi"}], stream=True
        )
        chunks = list(stream)
        assert all(isinstance(c, ChatCompletionChunk) for c in chunks)
        assert [c.choices[0].delta.content for c in chunks] == ["He", "llo"]
        # The streaming request set the SSE Accept + auth header and stream flag.
        request = route.calls.last.request
        assert request.headers["accept"] == "text/event-stream"
        assert request.headers["otari-key"] == "Bearer vk"
        assert request.headers["user-agent"] == f"otari-python/{__version__}"

    @respx.mock
    def test_streaming_error_maps_to_typed_error(self) -> None:
        respx.post("http://localhost:8000/api/v1/chat/completions").mock(
            return_value=httpx.Response(429, json={"detail": "rate limited"})
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        with pytest.raises(RateLimitError):
            list(
                client.completion(
                    model="m", messages=[{"role": "user", "content": "Hi"}], stream=True
                )
            )

    @respx.mock
    def test_platform_mode_streaming_sends_bearer(self) -> None:
        chunk = (
            '{"id":"c","object":"chat.completion.chunk","created":1,"model":"m",'
            '"choices":[{"index":0,"delta":{"content":"x"}}]}'
        )
        route = respx.post("http://localhost:8000/api/v1/chat/completions").mock(
            return_value=httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=_sse(chunk)
            )
        )
        client = OtariClient(api_base="http://localhost:8000", platform_token="tk")  # noqa: S106
        list(
            client.completion(
                model="m", messages=[{"role": "user", "content": "Hi"}], stream=True
            )
        )
        assert route.calls.last.request.headers["authorization"] == "Bearer tk"

    @respx.mock
    def test_message_stream_metadata_exposes_request_id_without_mutating_events(self) -> None:
        event = '{"type":"message_stop"}'
        respx.post("http://localhost:8000/api/v1/messages").mock(
            return_value=httpx.Response(
                200,
                headers={
                    "content-type": "text/event-stream",
                    "Otari-Request-ID": "req-stream-123",
                },
                content=_sse(event),
            )
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        stream = client.with_response_metadata.message(
            model="anthropic:claude-3-5-sonnet",
            messages=[{"role": "user", "content": "Hi"}],
            max_tokens=64,
            stream=True,
        )

        assert isinstance(stream, OtariStream)
        assert stream.request_id is None
        assert list(stream) == [{"type": "message_stop"}]
        assert stream.request_id == "req-stream-123"


# ---------------------------------------------------------------------------
# Images (generated core) + audio (raw httpx)
# ---------------------------------------------------------------------------


class TestImages:
    def test_image_generation_returns_typed(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=IMAGE_RESPONSE)
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        result = client.image_generation(model="openai:dall-e-3", prompt="a cat")
        assert result.created == 1
        assert result.data[0].url == "https://example.com/image.png"
        assert mock.last.url.endswith("/api/v1/images/generations")
        body = mock.last.json_body
        assert body["model"] == "openai:dall-e-3"
        assert body["prompt"] == "a cat"

    def test_image_generation_maps_errors(self, mock_rest: Any) -> None:
        mock_rest(status=402, body={"detail": "no funds"}, reason="err")
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        with pytest.raises(InsufficientFundsError):
            client.image_generation(model="m", prompt="x")


class TestAudio:
    @respx.mock
    def test_speech_returns_bytes(self) -> None:
        route = respx.post("http://localhost:8000/api/v1/audio/speech").mock(
            return_value=httpx.Response(
                200, headers={"content-type": "audio/mpeg"}, content=b"AUDIO"
            )
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        audio = client.speech(model="openai:tts-1", input="hi", voice="alloy")
        assert audio == b"AUDIO"
        request = route.calls.last.request
        assert request.headers["otari-key"] == "Bearer vk"
        assert request.headers["content-type"] == "application/json"

    @respx.mock
    def test_speech_maps_errors(self) -> None:
        respx.post("http://localhost:8000/api/v1/audio/speech").mock(
            return_value=httpx.Response(429, json={"detail": "slow down"})
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        with pytest.raises(RateLimitError):
            client.speech(model="m", input="hi", voice="alloy")

    @respx.mock
    def test_transcription_returns_json(self) -> None:
        route = respx.post("http://localhost:8000/api/v1/audio/transcriptions").mock(
            return_value=httpx.Response(200, json=TRANSCRIPTION_RESPONSE)
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        result = client.transcription(model="openai:whisper-1", file=b"\x00\x01")
        assert result.json == TRANSCRIPTION_RESPONSE
        assert result.text is None
        request = route.calls.last.request
        assert request.headers["content-type"].startswith("multipart/form-data")
        assert b'name="model"' in request.content
        assert b'name="file"' in request.content

    @respx.mock
    def test_transcription_returns_text(self) -> None:
        respx.post("http://localhost:8000/api/v1/audio/transcriptions").mock(
            return_value=httpx.Response(
                200, headers={"content-type": "text/plain"}, content=b"hello"
            )
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        result = client.transcription(
            model="m", file=b"\x00", response_format="text"
        )
        assert result.text == "hello"
        assert result.json is None


class TestFiles:
    @respx.mock
    def test_upload_file_sends_multipart_bytes(self) -> None:
        route = respx.post("http://localhost:8000/api/v1/files").mock(
            return_value=httpx.Response(200, json=FILE_OBJECT)
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        result = client.upload_file(
            file=b"PDF-CONTENT",
            filename="report.pdf",
            content_type="application/pdf",
            user="user-123",
        )

        assert result == FILE_OBJECT
        request = route.calls.last.request
        assert request.headers["otari-key"] == "Bearer vk"
        assert request.headers["content-type"].startswith("multipart/form-data")
        assert b'name="file"; filename="report.pdf"' in request.content
        assert b"Content-Type: application/pdf" in request.content
        assert b"PDF-CONTENT" in request.content
        assert b'name="purpose"' in request.content
        assert b"user_data" in request.content
        assert b'name="user"' in request.content
        assert b"user-123" in request.content

    def test_list_files_returns_data_and_forwards_filters(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=FILE_LIST_RESPONSE)
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        result = client.list_files(
            purpose="user_data",
            user="user-123",
            workspace_id=UUID("00000000-0000-0000-0000-000000000123"),
        )

        assert result == FILE_LIST_RESPONSE
        assert mock.last.method == "GET"
        assert mock.last.url.endswith(
            "/api/v1/files?user=user-123&purpose=user_data&"
            "workspace_id=00000000-0000-0000-0000-000000000123"
        )

    def test_list_files_exposes_pagination(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=FILE_LIST_PAGE_WITH_MORE)
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        page = client.list_files(limit=1, after="file-prev", order="asc")

        assert page["has_more"] is True
        assert page["last_id"] == "file-abc123"
        assert page["data"] == [FILE_OBJECT]
        assert mock.last.url.endswith("/api/v1/files?limit=1&after=file-prev&order=asc")

    def test_retrieve_file_returns_metadata(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=FILE_OBJECT)
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        result = client.retrieve_file("file-abc123", user="user-123")

        assert result == FILE_OBJECT
        assert mock.last.url.endswith("/api/v1/files/file-abc123?user=user-123")

    @respx.mock
    def test_download_file_returns_raw_bytes(self) -> None:
        route = respx.get("http://localhost:8000/api/v1/files/file-abc123/content").mock(
            return_value=httpx.Response(
                200,
                headers={"content-type": "application/pdf"},
                content=b"PDF-CONTENT",
            )
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        result = client.download_file("file-abc123", user="user-123")

        assert result == b"PDF-CONTENT"
        request = route.calls.last.request
        assert request.headers["otari-key"] == "Bearer vk"
        assert request.url.params["user"] == "user-123"

    @respx.mock
    def test_delete_file_returns_confirmation(self) -> None:
        route = respx.delete("http://localhost:8000/api/v1/files/file-abc123").mock(
            return_value=httpx.Response(200, json=FILE_DELETE_RESPONSE)
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        result = client.delete_file("file-abc123", user="user-123")

        assert result == FILE_DELETE_RESPONSE
        request = route.calls.last.request
        assert request.headers["otari-key"] == "Bearer vk"
        assert request.url.params["user"] == "user-123"

    @respx.mock
    def test_delete_file_maps_errors(self) -> None:
        respx.delete("http://localhost:8000/api/v1/files/missing").mock(
            return_value=httpx.Response(404, json={"detail": "File not found"})
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        with pytest.raises(ModelNotFoundError, match="File not found"):
            client.delete_file("missing")

    @respx.mock
    def test_download_file_encodes_the_file_id_as_one_path_segment(self) -> None:
        route = respx.get(
            "http://localhost:8000/api/v1/files/file%2F..%2Fsecret/content"
        ).mock(return_value=httpx.Response(200, content=b"FILE"))
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        assert client.download_file("file/../secret") == b"FILE"
        assert route.calls.last.request.url.raw_path == (
            b"/api/v1/files/file%2F..%2Fsecret/content"
        )

    @respx.mock
    def test_download_file_maps_errors(self) -> None:
        respx.get("http://localhost:8000/api/v1/files/missing/content").mock(
            return_value=httpx.Response(404, json={"detail": "File not found"})
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        with pytest.raises(ModelNotFoundError, match="File not found"):
            client.download_file("missing")

    @respx.mock
    def test_download_file_does_not_return_redirect_body(self) -> None:
        respx.get("http://localhost:8000/api/v1/files/file-abc123/content").mock(
            return_value=httpx.Response(
                302, headers={"location": "https://elsewhere.example/x"}, content=b"moved"
            )
        )
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")

        with pytest.raises(OtariError):
            client.download_file("file-abc123")


# ---------------------------------------------------------------------------
# Control-plane accessor
# ---------------------------------------------------------------------------


class TestControlPlane:
    def test_requires_admin_credential(self) -> None:
        client = OtariClient(api_base="http://localhost:8000", api_key="vk")
        with pytest.raises(OtariError, match="admin credential"):
            _ = client.control_plane

    def test_available_with_admin_key(self) -> None:
        client = OtariClient(api_base="http://localhost:8000", admin_key="master")
        cp = client.control_plane
        assert cp.keys is not None
        assert cp._api_client.default_headers["Authorization"] == "Bearer master"
        cp.close()
