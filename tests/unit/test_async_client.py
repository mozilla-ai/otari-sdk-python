"""Tests for the asynchronous AsyncOtariClient (generated-core shell).

The async client dispatches the (synchronous) generated calls off-thread via
``asyncio.to_thread`` and streams natively over ``httpx.AsyncClient``. Non-
streaming calls reuse the ``mock_rest`` fixture (it patches the same generated
``RESTClientObject.request``); streaming uses ``respx``.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx

from otari import AsyncOtariStream, OtariResponse, __version__
from otari._client.models.chat_completion import ChatCompletion
from otari._client.models.chat_completion_chunk import ChatCompletionChunk
from otari.async_client import AsyncOtariClient
from otari.errors import (
    AuthenticationError,
    GatewayTimeoutError,
    InsufficientFundsError,
    ModelNotFoundError,
    OtariError,
    RateLimitError,
    UpstreamProviderError,
)
from tests.unit.test_client import (
    CHAT_RESPONSE,
    COUNT_TOKENS_RESPONSE,
    EMBEDDING_RESPONSE,
    FILE_DELETE_RESPONSE,
    FILE_LIST_PAGE_WITH_MORE,
    FILE_LIST_RESPONSE,
    FILE_OBJECT,
    IMAGE_RESPONSE,
    MESSAGE_RESPONSE,
    MODELS_RESPONSE,
    RERANK_RESPONSE,
    RESPONSES_RESPONSE,
    TRANSCRIPTION_RESPONSE,
    _sse,
)


class TestConstructor:
    def test_throws_when_api_base_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("OTARI_API_BASE", "OTARI_AI_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        with pytest.raises(ValueError, match="api_base is required"):
            AsyncOtariClient()

    def test_platform_mode_sets_bearer(self) -> None:
        client = AsyncOtariClient(api_base="http://localhost:8000", platform_token="tk")  # noqa: S106
        assert client.platform_mode is True
        assert client._api.default_headers["Authorization"] == "Bearer tk"

    def test_non_platform_mode_sets_otari_key(self) -> None:
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")
        assert client.platform_mode is False
        assert client._api.default_headers["Otari-Key"] == "Bearer vk"


class TestInference:
    async def test_completion_returns_typed(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=CHAT_RESPONSE)
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")
        result = await client.completion(
            model="openai:gpt-4o-mini", messages=[{"role": "user", "content": "Hi"}]
        )
        assert isinstance(result, ChatCompletion)
        assert result.choices[0].message.content == "Hi"
        assert mock.last.url.endswith("/api/v1/chat/completions")
        assert mock.last.headers.get("Otari-Key") == "Bearer vk"
        assert mock.last.headers.get("User-Agent") == f"otari-python/{__version__}"

    async def test_response_with_metadata_exposes_request_id_without_changing_response(
        self,
        mock_rest: Any,
    ) -> None:
        mock_rest(
            status=200,
            body=RESPONSES_RESPONSE,
            headers={"Otari-Request-ID": "req-async-response-123"},
        )
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")

        result = await client.with_response_metadata.response(
            model="openai:gpt-4o-mini",
            input="Hi",
        )

        assert result.data == RESPONSES_RESPONSE
        assert result.request_id == "req-async-response-123"

    async def test_embedding_returns_typed(self, mock_rest: Any) -> None:
        mock_rest(status=200, body=EMBEDDING_RESPONSE)
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")
        result = await client.embedding(model="m", input="hi")
        assert result.data[0].embedding == [0.1, 0.2]

    async def test_rerank_returns_typed(self, mock_rest: Any) -> None:
        mock_rest(status=200, body=RERANK_RESPONSE)
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")
        result = await client.rerank(model="m", query="q", documents=["a"])
        assert result.results[0].relevance_score == 0.9

    async def test_message_returns_typed(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=MESSAGE_RESPONSE)
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")
        result = await client.message(
            model="anthropic:claude", messages=[{"role": "user", "content": "Hi"}], max_tokens=8
        )
        assert result.id == "msg-1"
        assert mock.last.url.endswith("/api/v1/messages")

    async def test_message_serializes_container(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=MESSAGE_RESPONSE)
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")

        await client.message(
            model="anthropic:claude-5-sonnet",
            messages=[{"role": "user", "content": "Hi"}],
            max_tokens=8,
            container="container_123",
        )

        assert mock.last.json_body["container"] == "container_123"

    async def test_message_with_response_metadata_exposes_request_id(self, mock_rest: Any) -> None:
        mock_rest(
            status=200,
            body=MESSAGE_RESPONSE,
            headers={"otari-request-id": "req-async-message-123"},
        )
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")

        result = await client.with_response_metadata.message(
            model="anthropic:claude",
            messages=[{"role": "user", "content": "Hi"}],
            max_tokens=8,
        )

        assert isinstance(result, OtariResponse)
        assert result.data.id == "msg-1"
        assert result.request_id == "req-async-message-123"

    async def test_count_tokens_returns_typed(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=COUNT_TOKENS_RESPONSE)
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")
        result = await client.count_tokens(
            model="anthropic:claude", messages=[{"role": "user", "content": "Hi"}]
        )
        assert result.input_tokens == 42
        assert mock.last.url.endswith("/api/v1/messages/count_tokens")

    async def test_list_models_returns_typed(self, mock_rest: Any) -> None:
        mock_rest(status=200, body=MODELS_RESPONSE)
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")
        models = await client.list_models()
        assert models[0].id == "openai:gpt-4o"


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, AuthenticationError),
        (402, InsufficientFundsError),
        (404, ModelNotFoundError),
        (429, RateLimitError),
        (502, UpstreamProviderError),
        (504, GatewayTimeoutError),
        (418, OtariError),
    ],
)
class TestErrorMapping:
    async def test_status_maps(
        self, mock_rest: Any, status: int, expected: type[OtariError]
    ) -> None:
        mock_rest(status=status, body={"detail": "boom"}, reason="err")
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")
        with pytest.raises(expected) as exc_info:
            await client.completion(model="m", messages=[{"role": "user", "content": "Hi"}])
        assert exc_info.value.status_code == status


class TestStreaming:
    @respx.mock
    async def test_yields_typed_chunks_and_stops_on_done(self) -> None:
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
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")
        stream = await client.completion(
            model="m", messages=[{"role": "user", "content": "Hi"}], stream=True
        )
        chunks = [chunk async for chunk in stream]
        assert all(isinstance(c, ChatCompletionChunk) for c in chunks)
        assert [c.choices[0].delta.content for c in chunks] == ["He", "llo"]
        assert route.calls.last.request.headers["accept"] == "text/event-stream"
        assert route.calls.last.request.headers["otari-key"] == "Bearer vk"
        assert route.calls.last.request.headers["user-agent"] == f"otari-python/{__version__}"

    @respx.mock
    async def test_response_stream_metadata_exposes_request_id_without_changing_events(self) -> None:
        event = '{"type":"response.completed","response":{"id":"resp-1"}}'
        respx.post("http://localhost:8000/api/v1/responses").mock(
            return_value=httpx.Response(
                200,
                headers={
                    "content-type": "text/event-stream",
                    "Otari-Request-ID": "req-async-response-stream-123",
                },
                content=_sse(event),
            )
        )
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")

        stream = await client.with_response_metadata.response(
            model="openai:gpt-4o-mini",
            input="Hi",
            stream=True,
        )

        assert [event async for event in stream] == [
            {"type": "response.completed", "response": {"id": "resp-1"}}
        ]
        assert stream.request_id == "req-async-response-stream-123"

    @respx.mock
    async def test_message_stream_metadata_exposes_request_id_without_mutating_events(self) -> None:
        event = '{"type":"message_stop"}'
        respx.post("http://localhost:8000/api/v1/messages").mock(
            return_value=httpx.Response(
                200,
                headers={
                    "content-type": "text/event-stream",
                    "Otari-Request-ID": "req-async-stream-123",
                },
                content=_sse(event),
            )
        )
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")

        stream = await client.with_response_metadata.message(
            model="anthropic:claude",
            messages=[{"role": "user", "content": "Hi"}],
            max_tokens=8,
            stream=True,
        )

        assert isinstance(stream, AsyncOtariStream)
        assert stream.request_id is None
        assert [event async for event in stream] == [{"type": "message_stop"}]
        assert stream.request_id == "req-async-stream-123"

    @respx.mock
    async def test_streaming_error_maps(self) -> None:
        respx.post("http://localhost:8000/api/v1/chat/completions").mock(
            return_value=httpx.Response(429, json={"detail": "rate limited"})
        )
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")
        stream = await client.completion(
            model="m", messages=[{"role": "user", "content": "Hi"}], stream=True
        )
        with pytest.raises(RateLimitError):
            _ = [chunk async for chunk in stream]


class TestImages:
    async def test_image_generation_returns_typed(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=IMAGE_RESPONSE)
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")
        result = await client.image_generation(model="openai:dall-e-3", prompt="a cat")
        assert result.created == 1
        assert result.data[0].url == "https://example.com/image.png"
        assert mock.last.url.endswith("/api/v1/images/generations")


class TestAudio:
    @respx.mock
    async def test_speech_returns_bytes(self) -> None:
        route = respx.post("http://localhost:8000/api/v1/audio/speech").mock(
            return_value=httpx.Response(
                200, headers={"content-type": "audio/mpeg"}, content=b"AUDIO"
            )
        )
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")
        audio = await client.speech(model="openai:tts-1", input="hi", voice="alloy")
        assert audio == b"AUDIO"
        assert route.calls.last.request.headers["otari-key"] == "Bearer vk"

    @respx.mock
    async def test_speech_maps_errors(self) -> None:
        respx.post("http://localhost:8000/api/v1/audio/speech").mock(
            return_value=httpx.Response(429, json={"detail": "slow down"})
        )
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")
        with pytest.raises(RateLimitError):
            await client.speech(model="m", input="hi", voice="alloy")

    @respx.mock
    async def test_transcription_returns_json(self) -> None:
        route = respx.post("http://localhost:8000/api/v1/audio/transcriptions").mock(
            return_value=httpx.Response(200, json=TRANSCRIPTION_RESPONSE)
        )
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")
        result = await client.transcription(model="openai:whisper-1", file=b"\x00\x01")
        assert result.json == TRANSCRIPTION_RESPONSE
        assert result.text is None
        request = route.calls.last.request
        assert request.headers["content-type"].startswith("multipart/form-data")
        assert b'name="file"' in request.content


class TestFiles:
    @respx.mock
    async def test_upload_file_sends_multipart_bytes(self) -> None:
        route = respx.post("http://localhost:8000/api/v1/files").mock(
            return_value=httpx.Response(200, json=FILE_OBJECT)
        )
        client = AsyncOtariClient(
            api_base="http://localhost:8000", api_key="vk"
        )

        result = await client.upload_file(
            file=b"PDF-CONTENT",
            filename="report.pdf",
            content_type="application/pdf",
        )

        assert result == FILE_OBJECT
        request = route.calls.last.request
        assert request.headers["otari-key"] == "Bearer vk"
        assert request.headers["content-type"].startswith("multipart/form-data")
        assert b'name="file"; filename="report.pdf"' in request.content
        assert b"Content-Type: application/pdf" in request.content
        assert b"PDF-CONTENT" in request.content

    async def test_list_files_returns_data(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=FILE_LIST_RESPONSE)
        client = AsyncOtariClient(
            api_base="http://localhost:8000", api_key="vk"
        )

        result = await client.list_files(purpose="user_data")

        assert result == FILE_LIST_RESPONSE
        assert mock.last.url.endswith("/api/v1/files?purpose=user_data")

    async def test_list_files_exposes_pagination(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=FILE_LIST_PAGE_WITH_MORE)
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")

        page = await client.list_files(limit=1, after="file-prev", order="desc")

        assert page["has_more"] is True
        assert page["last_id"] == "file-abc123"
        assert mock.last.url.endswith("/api/v1/files?limit=1&after=file-prev&order=desc")

    async def test_retrieve_file_returns_metadata(self, mock_rest: Any) -> None:
        mock = mock_rest(status=200, body=FILE_OBJECT)
        client = AsyncOtariClient(
            api_base="http://localhost:8000", api_key="vk"
        )

        result = await client.retrieve_file("file-abc123")

        assert result == FILE_OBJECT
        assert mock.last.url.endswith("/api/v1/files/file-abc123")

    @respx.mock
    async def test_download_file_returns_raw_bytes(self) -> None:
        route = respx.get("http://localhost:8000/api/v1/files/file-abc123/content").mock(
            return_value=httpx.Response(
                200,
                headers={"content-type": "application/pdf"},
                content=b"PDF-CONTENT",
            )
        )
        client = AsyncOtariClient(
            api_base="http://localhost:8000", api_key="vk"
        )

        result = await client.download_file("file-abc123")

        assert result == b"PDF-CONTENT"
        assert route.calls.last.request.headers["otari-key"] == "Bearer vk"

    @respx.mock
    async def test_delete_file_returns_confirmation(self) -> None:
        route = respx.delete("http://localhost:8000/api/v1/files/file-abc123").mock(
            return_value=httpx.Response(200, json=FILE_DELETE_RESPONSE)
        )
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")

        result = await client.delete_file("file-abc123")

        assert result == FILE_DELETE_RESPONSE
        assert route.calls.last.request.headers["otari-key"] == "Bearer vk"

    @respx.mock
    async def test_download_file_maps_errors(self) -> None:
        respx.get("http://localhost:8000/api/v1/files/missing/content").mock(
            return_value=httpx.Response(404, json={"detail": "File not found"})
        )
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")

        with pytest.raises(ModelNotFoundError, match="File not found"):
            await client.download_file("missing")

    @respx.mock
    async def test_download_file_does_not_return_redirect_body(self) -> None:
        respx.get("http://localhost:8000/api/v1/files/file-abc123/content").mock(
            return_value=httpx.Response(
                302, headers={"location": "https://elsewhere.example/x"}, content=b"moved"
            )
        )
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")

        with pytest.raises(OtariError):
            await client.download_file("file-abc123")


class TestControlPlane:
    def test_requires_admin_credential(self) -> None:
        client = AsyncOtariClient(api_base="http://localhost:8000", api_key="vk")
        with pytest.raises(OtariError, match="admin credential"):
            _ = client.control_plane
