"""AsyncOtariClient: asynchronous Python client for the otari gateway.

A thin async shell over the OpenAPI-generated core in
:mod:`otari._client`. The generated core is synchronous (urllib3-based), so
non-streaming calls are dispatched to a worker thread via ``asyncio.to_thread``;
streaming is natively async over ``httpx.AsyncClient`` and the SSE shim in
:mod:`otari._streaming`. Generated ``ApiException``\\s are mapped to the typed
errors in :mod:`otari.errors`.

Example::

    from otari import AsyncOtariClient

    client = AsyncOtariClient(
        api_base="http://localhost:8000",
        platform_token="tk_xxx",
    )

    response = await client.completion(
        model="openai:gpt-4o-mini",
        messages=[{"role": "user", "content": "Hello!"}],
    )
    print(response.choices[0].message.content)
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
from functools import cached_property, partial
from typing import TYPE_CHECKING, Any, Literal, cast, overload

import httpx
import urllib3

from otari._base import (
    _as_dict,
    _BaseOtariClient,
    _url_encode,
    build_request,
    no_redirect_retries,
)
from otari._client import ApiClient, Configuration
from otari._client.api.batches_api import BatchesApi
from otari._client.api.chat_api import ChatApi
from otari._client.api.embeddings_api import EmbeddingsApi
from otari._client.api.files_api import FilesApi
from otari._client.api.images_api import ImagesApi
from otari._client.api.messages_api import MessagesApi
from otari._client.api.models_api import ModelsApi
from otari._client.api.moderations_api import ModerationsApi
from otari._client.api.rerank_api import RerankApi
from otari._client.api.responses_api import ResponsesApi
from otari._client.exceptions import ApiException
from otari._client.models.chat_completion_request import ChatCompletionRequest
from otari._client.models.count_tokens_request import CountTokensRequest
from otari._client.models.create_batch_request import CreateBatchRequest
from otari._client.models.embedding_request import EmbeddingRequest
from otari._client.models.image_generation_request import ImageGenerationRequest
from otari._client.models.messages_request import MessagesRequest
from otari._client.models.moderation_request import ModerationRequest
from otari._client.models.rerank_request import RerankRequest
from otari._streaming import aiter_sse
from otari._timeouts import deadline
from otari.control_plane import ControlPlane
from otari.errors import OtariError
from otari.mcp import AsyncMCP
from otari.response_metadata import (
    AsyncOtariStream,
    OtariResponse,
    cost_from_body,
    metadata_from_headers,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from uuid import UUID

    from otari._client.models.chat_completion import ChatCompletion
    from otari._client.models.chat_completion_chunk import ChatCompletionChunk
    from otari._client.models.count_tokens_response import CountTokensResponse
    from otari._client.models.create_embedding_response import CreateEmbeddingResponse
    from otari._client.models.images_response import ImagesResponse
    from otari._client.models.message_response import MessageResponse
    from otari._client.models.model_object import ModelObject
    from otari._client.models.moderation_response import ModerationResponse
    from otari._client.models.rerank_response import RerankResponse
    from otari._timeouts import RequestOptions, TimeoutPlan, Timeouts
    from otari.types import (
        BatchResult,
        CreateBatchParams,
        ListBatchesOptions,
        TranscriptionResult,
    )


class AsyncOtariClient(_BaseOtariClient):
    """Asynchronous client for the otari gateway.

    Supports the same two authentication modes as
    :class:`~otari.client.OtariClient`:

    - **Platform mode**: Bearer token in the ``Authorization`` header.
    - **Non-platform mode**: API key in the custom ``Otari-Key`` header.

    The generated core is synchronous; non-streaming calls run in a worker
    thread (``asyncio.to_thread``) while streaming is natively async.

    Args:
        api_base: Origin of the gateway, without a path prefix. Falls back
            to ``OTARI_API_BASE``; in platform mode defaults to
            ``https://api.otari.ai``.
        api_key: API key for non-platform mode (``OTARI_API_KEY``).
        platform_token: Platform token (``OTARI_AI_TOKEN``).
        admin_key: Master/admin key for the control-plane (``OTARI_ADMIN_KEY``).
        default_headers: Additional default headers sent with every request.
        timeout: Either the legacy per-request timeout in seconds (raw
            ``httpx`` requests only, unchanged) or a :class:`~otari.Timeouts`
            with explicit knobs that apply to every request; see
            :class:`~otari.client.OtariClient`. Task cancellation and
            ``asyncio.timeout`` work as usual and are never wrapped.
    """

    def __init__(
        self,
        api_base: str | None = None,
        *,
        api_key: str | None = None,
        platform_token: str | None = None,
        admin_key: str | None = None,
        default_headers: dict[str, str] | None = None,
        timeout: float | Timeouts | None = None,
    ) -> None:
        super().__init__(
            api_base,
            api_key=api_key,
            platform_token=platform_token,
            admin_key=admin_key,
            default_headers=default_headers,
        )
        self._timeout = timeout
        legacy_timeout = self._init_timeouts(timeout)
        config = Configuration(host=self._gateway_root_url, retries=no_redirect_retries())
        self._api = ApiClient(config)
        # set_default_header is generated (untyped); seed the per-mode auth header.
        api_any = cast("Any", self._api)
        for name, value in self._default_headers.items():
            api_any.set_default_header(name, value)
        # Raw httpx client for the SSE streaming shim and MCP. HTTPX defaults to
        # retries=0 (including environment proxy transports); MCP tests count
        # attempts below httpcore's retry loop. Keep the default transport:
        # supplying a custom one disables environment proxy discovery.
        self._http = httpx.AsyncClient(timeout=legacy_timeout, follow_redirects=False)

        self._chat = ChatApi(self._api)
        self._responses = ResponsesApi(self._api)
        self._embeddings = EmbeddingsApi(self._api)
        self._files = FilesApi(self._api)
        self._moderations = ModerationsApi(self._api)
        self._rerank = RerankApi(self._api)
        self._messages = MessagesApi(self._api)
        self._models = ModelsApi(self._api)
        self._images = ImagesApi(self._api)
        self._batches = BatchesApi(self._api)

    @cached_property
    def mcp(self) -> AsyncMCP:
        """Stored-server tool discovery and single-attempt authorized execution."""
        return AsyncMCP(self)

    @cached_property
    def control_plane(self) -> ControlPlane:
        """Typed client for the management endpoints (keys, users, budgets, pricing, usage).

        Requires an admin credential: pass ``admin_key`` (the gateway master key),
        set ``OTARI_ADMIN_KEY``, or use ``platform_token``.
        """
        if not self._admin_token:
            msg = (
                "control-plane management requires an admin credential; pass "
                "admin_key=... or set OTARI_ADMIN_KEY (the gateway master key) for a "
                "self-hosted gateway, or use platform_token=... for the hosted gateway"
            )
            raise OtariError(msg)
        return ControlPlane(self._gateway_root_url, self._admin_token)

    @cached_property
    def with_response_metadata(self) -> AsyncOtariClientWithResponseMetadata:
        """Inference methods that return per-request Otari response metadata."""
        return AsyncOtariClientWithResponseMetadata(self)

    # -- Chat completions ---------------------------------------------------

    @overload
    async def completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        stream: None = ...,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> ChatCompletion: ...

    @overload
    async def completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        stream: bool,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> ChatCompletion | AsyncIterator[ChatCompletionChunk]: ...

    async def completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        stream: bool | None = None,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Create a chat completion.

        When ``stream=True``, returns an async iterator of typed
        ``ChatCompletionChunk``; otherwise a typed ``ChatCompletion``.

        ``idempotency_key`` sends an ``Idempotency-Key`` header on a buffered
        call; see :meth:`otari.OtariClient.completion`. It is rejected with
        ``ValueError`` for ``stream=True`` or a malformed key, before any I/O.
        """
        key = self._idempotency_key(idempotency_key, stream=stream)
        body = {"model": model, "messages": messages, **kwargs}
        if stream:
            body["stream"] = True
            return self._stream("/chat/completions", body, "chat", request_options)
        request = build_request(ChatCompletionRequest, body)
        return await self._call(
            lambda t: self._chat.chat_chat_completions(request, idempotency_key=key, _request_timeout=t),
            request_options,
        )

    # -- Responses API ------------------------------------------------------

    async def response(
        self,
        *,
        model: str,
        input: Any,  # noqa: A002
        stream: bool | None = None,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Create a response via the OpenAI-style Responses API.

        When ``stream=True``, returns an async iterator of raw event dicts;
        otherwise the parsed response object.

        ``idempotency_key`` sends an ``Idempotency-Key`` header on a buffered
        call; see :meth:`otari.OtariClient.completion`. It is rejected with
        ``ValueError`` for ``stream=True`` or a malformed key, before any I/O.
        """
        key = self._idempotency_key(idempotency_key, stream=stream)
        body = {"model": model, "input": input, **kwargs}
        if stream:
            body["stream"] = True
            return self._stream("/responses", body, "responses", request_options)
        return await self._call(
            lambda t: self._responses.responses_create_response(body, idempotency_key=key, _request_timeout=t),  # type: ignore[arg-type]
            request_options,
        )

    # -- Messages API (Anthropic-shaped /messages) --------------------------

    async def message(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        stream: bool | None = None,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """Create an Anthropic-style message via the gateway ``/messages`` endpoint.

        When ``stream=True``, returns an async iterator of raw event dicts;
        otherwise a typed ``MessageResponse``.

        ``idempotency_key`` sends an ``Idempotency-Key`` header on a buffered
        call; see :meth:`otari.OtariClient.completion`. It is rejected with
        ``ValueError`` for ``stream=True`` or a malformed key, before any I/O.
        """
        key = self._idempotency_key(idempotency_key, stream=stream)
        body = {"model": model, "messages": messages, "max_tokens": max_tokens, **kwargs}
        if stream:
            body["stream"] = True
            return self._stream("/messages", body, "messages", request_options)
        request = build_request(MessagesRequest, body)
        return await self._call(
            lambda t: self._messages.messages_create_message(request, idempotency_key=key, _request_timeout=t),
            request_options,
        )

    async def count_tokens(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        request_options: RequestOptions | None = None,
        **kwargs: Any,
    ) -> CountTokensResponse:
        """Count input tokens for an Anthropic-style message request.

        Calls the gateway ``/api/v1/messages/count_tokens`` endpoint, which counts
        the tokens a ``/messages`` request would consume without generating a
        response. Returns a typed ``CountTokensResponse``.
        """
        request = build_request(CountTokensRequest, {"model": model, "messages": messages, **kwargs})
        result = await self._call(
            lambda t: self._messages.messages_count_message_tokens(request, _request_timeout=t),
            request_options,
        )
        return cast("CountTokensResponse", result)

    # -- Embeddings ---------------------------------------------------------

    async def embedding(
        self,
        *,
        model: str,
        input: str | list[str],  # noqa: A002
        request_options: RequestOptions | None = None,
        **kwargs: Any,
    ) -> CreateEmbeddingResponse:
        """Create embeddings for the given input."""
        request = build_request(EmbeddingRequest, {"model": model, "input": input, **kwargs})
        result = await self._call(
            lambda t: self._embeddings.embeddings_create_embedding(request, _request_timeout=t),
            request_options,
        )
        return cast("CreateEmbeddingResponse", result)

    # -- Moderations --------------------------------------------------------

    async def moderation(
        self,
        *,
        model: str,
        input: str | list[str],  # noqa: A002
        request_options: RequestOptions | None = None,
        **kwargs: Any,
    ) -> ModerationResponse:
        """Classify text against the gateway moderation endpoint."""
        request = build_request(ModerationRequest, {"model": model, "input": input, **kwargs})
        result = await self._call(
            lambda t: self._moderations.moderations_create_moderation(request, _request_timeout=t),
            request_options,
        )
        return cast("ModerationResponse", result)

    # -- Rerank -------------------------------------------------------------

    async def rerank(
        self,
        *,
        model: str,
        query: str,
        documents: list[str],
        request_options: RequestOptions | None = None,
        **kwargs: Any,
    ) -> RerankResponse:
        """Rerank ``documents`` by relevance to ``query``."""
        request = build_request(
            RerankRequest, {"model": model, "query": query, "documents": documents, **kwargs}
        )
        result = await self._call(
            lambda t: self._rerank.rerank_create_rerank(request, _request_timeout=t),
            request_options,
        )
        return cast("RerankResponse", result)

    # -- Images -------------------------------------------------------------

    async def image_generation(
        self,
        *,
        model: str,
        prompt: str,
        request_options: RequestOptions | None = None,
        **kwargs: Any,
    ) -> ImagesResponse:
        """Generate images from a text prompt.

        Returns the gateway's OpenAI-compatible
        :class:`~otari._client.models.images_response.ImagesResponse`.

        Args:
            model: Model identifier (e.g. ``"openai:dall-e-3"``).
            prompt: Text prompt describing the desired image(s).
            **kwargs: Additional parameters (``n``, ``size``, ``quality``,
                ``response_format``, ``style``, ``user``).
        """
        request = build_request(
            ImageGenerationRequest, {"model": model, "prompt": prompt, **kwargs}
        )
        result = await self._call(
            lambda t: self._images.images_create_image(request, _request_timeout=t),
            request_options,
        )
        return cast("ImagesResponse", result)

    # -- Audio --------------------------------------------------------------

    async def speech(
        self,
        *,
        model: str,
        input: str,  # noqa: A002
        voice: str,
        request_options: RequestOptions | None = None,
        **kwargs: Any,
    ) -> bytes:
        """Synthesize speech (text-to-speech), returning raw audio bytes.

        The gateway returns binary audio (``audio/mpeg`` by default) with no
        JSON response model, so this posts over httpx and returns the raw
        ``bytes``.

        Args:
            model: Model identifier (e.g. ``"openai:tts-1"``).
            input: Text to synthesize.
            voice: Voice to use (e.g. ``"alloy"``).
            **kwargs: Additional parameters (``response_format``, ``speed``,
                ``instructions``, ``user``).
        """
        body = {"model": model, "input": input, "voice": voice, **kwargs}
        response = await self._post("/audio/speech", json=body, request_options=request_options)
        return response.content

    async def transcription(
        self,
        *,
        model: str,
        file: bytes,
        filename: str = "audio",
        request_options: RequestOptions | None = None,
        **kwargs: Any,
    ) -> TranscriptionResult:
        """Transcribe audio to text.

        ``file`` is the raw audio bytes uploaded as multipart form data. Returns
        a :class:`~otari.types.TranscriptionResult` whose ``json`` field is set
        for JSON response formats and whose ``text`` field is set for the
        ``text`` / ``srt`` / ``vtt`` formats.

        Args:
            model: Model identifier (e.g. ``"openai:whisper-1"``).
            file: Raw audio bytes to transcribe.
            filename: Filename for the multipart upload (some providers infer
                the audio format from its extension).
            **kwargs: Additional parameters (``language``, ``prompt``,
                ``response_format``, ``temperature``, ``user``).
        """
        from otari.types import TranscriptionResult  # noqa: PLC0415

        data = {"model": model, **{key: str(value) for key, value in kwargs.items()}}
        files = {"file": (filename, file)}
        response = await self._post(
            "/audio/transcriptions", data=data, files=files, request_options=request_options
        )
        if "application/json" in response.headers.get("content-type", ""):
            return TranscriptionResult(json=response.json())
        return TranscriptionResult(text=response.text)

    # -- Files --------------------------------------------------------------

    async def upload_file(
        self,
        *,
        file: bytes,
        filename: str,
        purpose: str = "user_data",
        content_type: str | None = None,
        user: str | None = None,
        request_options: RequestOptions | None = None,
    ) -> dict[str, Any]:
        """Upload a file to a standalone Otari gateway.

        Args:
            file: Raw file bytes.
            filename: Filename sent in the multipart upload.
            purpose: Caller-defined purpose, defaulting to ``"user_data"``.
            content_type: Optional MIME type for the multipart file part.
            user: User override accepted by the gateway's master-key flow.
        """
        data = {"purpose": purpose}
        if user is not None:
            data["user"] = user
        file_part = (
            (filename, file, content_type) if content_type is not None else (filename, file)
        )
        response = await self._post(
            "/files", data=data, files={"file": file_part}, request_options=request_options
        )
        return cast("dict[str, Any]", response.json())

    async def list_files(
        self,
        *,
        purpose: str | None = None,
        user: str | None = None,
        workspace_id: UUID | None = None,
        limit: int | None = None,
        after: str | None = None,
        order: Literal["asc", "desc"] | None = None,
        request_options: RequestOptions | None = None,
    ) -> dict[str, Any]:
        """List one page of files visible to the authenticated standalone gateway user.

        Returns the gateway's list object, including ``data`` and the pagination
        fields ``has_more``, ``first_id`` and ``last_id``. To fetch the next page,
        pass the previous page's ``last_id`` as ``after`` while ``has_more`` is true.

        Args:
            purpose: Only return files uploaded with this purpose.
            user: User override accepted by the gateway's master-key flow.
            workspace_id: Narrow a master-key listing to one workspace.
            limit: Page size (1 to 1000; the gateway defaults to 100).
            after: Cursor: the ``id`` of the last file on the previous page.
            order: Sort order by creation time, ``"asc"`` or ``"desc"``.
        """
        result = await self._call(
            lambda t: self._files.files_list_files(
                user=user,
                purpose=purpose,
                workspace_id=workspace_id,
                limit=limit,
                after=after,
                order=order, _request_timeout=t,
            ),
            request_options,
        )
        return _as_dict(result)

    async def retrieve_file(
        self,
        file_id: str,
        *,
        user: str | None = None,
        request_options: RequestOptions | None = None,
    ) -> dict[str, Any]:
        """Retrieve metadata for a file from a standalone gateway."""
        result = await self._call(
            lambda t: self._files.files_get_file(file_id, user=user, _request_timeout=t),
            request_options,
        )
        return _as_dict(result)

    async def download_file(
        self,
        file_id: str,
        *,
        user: str | None = None,
        request_options: RequestOptions | None = None,
    ) -> bytes:
        """Download raw file bytes from a standalone gateway.

        The whole file is read into memory; the gateway enforces its upload size limit.
        """
        params = {"user": user} if user is not None else None
        response = await self._get(
            f"/files/{_url_encode(file_id)}/content", params=params, request_options=request_options
        )
        return response.content

    async def delete_file(
        self,
        file_id: str,
        *,
        user: str | None = None,
        request_options: RequestOptions | None = None,
    ) -> dict[str, Any]:
        """Delete a file from a standalone gateway.

        Uses raw httpx because the generated ``OpenAIFileDeleted`` model rejects
        the gateway's boolean ``deleted: true`` and the ``anyOf`` wrapper would
        silently fall back to the Anthropic shape, dropping fields.
        """
        params = {"user": user} if user is not None else None
        response = await self._delete(
            f"/files/{_url_encode(file_id)}", params=params, request_options=request_options
        )
        return cast("dict[str, Any]", response.json())

    # -- Models -------------------------------------------------------------

    async def list_models(self, *, request_options: RequestOptions | None = None) -> list[ModelObject]:
        """List available models from the gateway."""
        result = await self._call(
            lambda t: self._models.models_list_models(_request_timeout=t),
            request_options,
        )
        return list(result.data)

    # -- Batch operations ---------------------------------------------------

    async def create_batch(
        self, params: CreateBatchParams, *, request_options: RequestOptions | None = None
    ) -> Any:
        """Create a batch job."""
        request = build_request(CreateBatchRequest, dict(params))
        return await self._call(
            lambda t: self._batches.batches_create_batch(request, _request_timeout=t),
            request_options,
        )

    async def retrieve_batch(
        self, batch_id: str, provider: str, *, request_options: RequestOptions | None = None
    ) -> Any:
        """Retrieve the status of a batch job."""
        return await self._call(
            lambda t: self._batches.batches_retrieve_batch(batch_id, provider, _request_timeout=t),
            request_options,
        )

    async def cancel_batch(
        self, batch_id: str, provider: str, *, request_options: RequestOptions | None = None
    ) -> Any:
        """Cancel a batch job."""
        return await self._call(
            lambda t: self._batches.batches_cancel_batch(batch_id, provider, _request_timeout=t),
            request_options,
        )

    async def list_batches(
        self,
        provider: str,
        options: ListBatchesOptions | None = None,
        *,
        request_options: RequestOptions | None = None,
    ) -> list[Any]:
        """List batch jobs for a provider."""
        options = options or {}
        result = await self._call(
            lambda t: self._batches.batches_list_batches(
                provider,
                after=options.get("after"),
                limit=options.get("limit"), _request_timeout=t,
            ),
            request_options,
        )
        data = result.get("data", []) if isinstance(result, dict) else []
        return list(data)

    async def retrieve_batch_results(
        self, batch_id: str, provider: str, *, request_options: RequestOptions | None = None
    ) -> BatchResult:
        """Retrieve the results of a completed batch job.

        Raises:
            BatchNotCompleteError: If the batch is not yet complete (HTTP 409).
        """
        from otari.types import BatchResult as BatchResultType  # noqa: PLC0415
        from otari.types import BatchResultItem  # noqa: PLC0415

        data = await self._call(
            lambda t: self._batches.batches_retrieve_batch_results(
                batch_id, provider, _request_timeout=t
            ),
            request_options,
        )
        results = data.get("results", []) if isinstance(data, dict) else []
        items = [
            BatchResultItem(
                custom_id=entry["custom_id"],
                result=entry.get("result"),
                error=entry.get("error"),
            )
            for entry in results
        ]
        return BatchResultType(results=items)

    # -- Internal helpers ---------------------------------------------------

    async def _call(self, fn: Callable[[Any], Any], request_options: RequestOptions | None = None) -> Any:
        """Run a synchronous generated call off-thread, mapping its errors.

        An explicit ``total`` bounds the await with ``asyncio.timeout`` and is
        also handed to the worker thread as urllib3's ``_request_timeout``, so a
        call the caller abandoned (cancelled) still ends within its budget.
        Without an explicit knob, a cancelled call returns at once but its
        worker thread runs until the HTTP request finishes.
        """
        plan = self._timeout_plan(request_options)
        try:
            async with deadline(plan.total_budget()):
                return await asyncio.to_thread(fn, plan.core_request_timeout())
        except ApiException as exc:
            raise self._map_api_exception(exc) from exc
        except urllib3.exceptions.HTTPError as exc:
            error = plan.core_error(exc)
            if error is None:
                raise
            raise error from exc

    async def _call_with_response_metadata(
        self,
        fn: Callable[[Any], Any],
        request_options: RequestOptions | None = None,
    ) -> OtariResponse[Any]:
        """Run a generated HTTP-info call and keep its per-request metadata."""
        response = await self._call(fn, request_options)
        metadata = replace(
            metadata_from_headers(response.headers),
            cost=cost_from_body(response.raw_data),
        )
        return OtariResponse(
            data=response.data,
            request_id=metadata.request_id,
            metadata=metadata,
        )

    async def _raw(
        self,
        method: str,
        path: str,
        request_options: RequestOptions | None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Issue a non-streaming raw httpx request, mapping timeouts and error responses.

        Binary and multipart endpoints that do not fit the generated core use
        raw httpx while retaining the SDK's typed error mapping.
        """
        plan = self._timeout_plan(request_options)
        try:
            async with deadline(plan.total_budget()):
                response = await self._http.request(
                    method,
                    f"{self._base_url}{path}",
                    headers=self._default_headers,
                    **kwargs,
                    timeout=plan.httpx_timeout(stream=False),
                )
        except httpx.TimeoutException as exc:
            error = plan.httpx_error(exc, stream=False)
            if error is None:
                raise
            raise error from exc
        if response.status_code >= 300:
            raise self._map_streaming_response(response, response.content)
        return response

    async def _post(
        self,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        request_options: RequestOptions | None = None,
    ) -> httpx.Response:
        """Issue a non-streaming raw httpx POST, mapping error responses."""
        return await self._raw("POST", path, request_options, json=json, data=data, files=files)

    async def _get(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        request_options: RequestOptions | None = None,
    ) -> httpx.Response:
        """Issue a non-streaming raw httpx GET, mapping error responses."""
        return await self._raw("GET", path, request_options, params=params)

    async def _delete(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        request_options: RequestOptions | None = None,
    ) -> httpx.Response:
        """Issue a non-streaming raw httpx DELETE, mapping error responses."""
        return await self._raw("DELETE", path, request_options, params=params)

    def _stream(
        self,
        path: str,
        body: dict[str, Any],
        kind: Any,
        request_options: RequestOptions | None = None,
    ) -> AsyncIterator[Any]:
        """Open a raw async streaming POST and yield parsed SSE chunks."""
        # Resolve now so an invalid request_options fails at the call, not at first iteration.
        plan = self._timeout_plan(request_options)
        return self._iter_stream(path, body, kind, plan)

    def _stream_with_response_metadata(
        self,
        path: str,
        body: dict[str, Any],
        kind: Any,
        request_options: RequestOptions | None = None,
    ) -> AsyncOtariStream[Any]:
        """Open a stream that exposes metadata for its individual request."""
        plan = self._timeout_plan(request_options)
        return AsyncOtariStream(lambda stream: self._iter_stream(path, body, kind, plan, stream))

    async def _iter_stream(
        self,
        path: str,
        body: dict[str, Any],
        kind: Any,
        plan: TimeoutPlan,
        stream: AsyncOtariStream[Any] | None = None,
    ) -> AsyncIterator[Any]:
        """Issue and parse the raw HTTP streaming request."""
        url = f"{self._base_url}{path}"
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            **self._default_headers,
        }
        async with AsyncExitStack() as exits:
            try:
                # The headers budget is a wall clock here: it covers connecting,
                # sending and waiting for the status line, not each step alone.
                async with deadline(plan.headers_budget()):
                    response = await exits.enter_async_context(
                        self._http.stream(
                            "POST", url, json=body, headers=headers, timeout=plan.httpx_timeout(stream=True)
                        )
                    )
                    if response.status_code >= 300:
                        raw = await response.aread()
                        raise self._map_streaming_response(response, raw)
            except httpx.TimeoutException as exc:
                error = plan.httpx_error(exc, stream=True)
                if error is None:
                    raise
                raise error from exc
            idle = plan.arm_idle(response)
            on_payload: Callable[[str], None] | None = None
            on_complete: Callable[[], None] | None = None
            if stream is not None:
                stream._set_response_headers(response.headers)
                on_payload = partial(stream._observe_event, kind)
                on_complete = stream._complete
            async for chunk in aiter_sse(
                response,
                kind,
                on_payload,
                on_complete=on_complete,
                idle=idle,
            ):
                yield chunk

    # -- Cleanup ------------------------------------------------------------

    async def close(self) -> None:
        """Close the underlying HTTP clients."""
        await self._http.aclose()
        await asyncio.to_thread(cast("Any", self._api).__exit__, None, None, None)

    async def __aenter__(self) -> AsyncOtariClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()


class AsyncOtariClientWithResponseMetadata:
    """Opt-in async inference API that retains metadata for each HTTP response."""

    def __init__(self, client: AsyncOtariClient) -> None:
        self._client = client

    @overload
    async def completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        stream: Literal[False] | None = None,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> OtariResponse[ChatCompletion]: ...

    @overload
    async def completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        stream: Literal[True],
        request_options: RequestOptions | None = None,
        **kwargs: Any,
    ) -> AsyncOtariStream[ChatCompletionChunk]: ...

    @overload
    async def completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        stream: bool | None,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> OtariResponse[ChatCompletion] | AsyncOtariStream[ChatCompletionChunk]: ...

    async def completion(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        stream: bool | None = None,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> OtariResponse[ChatCompletion] | AsyncOtariStream[ChatCompletionChunk]:
        """Create a chat completion and retain its Otari request ID.

        ``idempotency_key`` works as on the plain method; a replay sets
        ``result.idempotent_replayed``.
        """
        key = self._client._idempotency_key(idempotency_key, stream=stream)
        body = {"model": model, "messages": messages, **kwargs}
        if stream:
            body["stream"] = True
            return self._client._stream_with_response_metadata("/chat/completions", body, "chat", request_options)
        request = build_request(ChatCompletionRequest, body)
        return await self._client._call_with_response_metadata(
            lambda t: self._client._chat.chat_chat_completions_with_http_info(
                request, idempotency_key=key, _request_timeout=t
            ),
            request_options,
        )

    @overload
    async def response(
        self,
        *,
        model: str,
        input: Any,
        stream: Literal[False] | None = None,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> OtariResponse[Any]: ...

    @overload
    async def response(
        self,
        *,
        model: str,
        input: Any,
        stream: Literal[True],
        request_options: RequestOptions | None = None,
        **kwargs: Any,
    ) -> AsyncOtariStream[dict[str, Any]]: ...

    @overload
    async def response(
        self,
        *,
        model: str,
        input: Any,
        stream: bool | None,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> OtariResponse[Any] | AsyncOtariStream[dict[str, Any]]: ...

    async def response(
        self,
        *,
        model: str,
        input: Any,  # noqa: A002
        stream: bool | None = None,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> OtariResponse[Any] | AsyncOtariStream[dict[str, Any]]:
        """Create an OpenAI-style response and retain its Otari request ID.

        ``idempotency_key`` works as on the plain method; a replay sets
        ``result.idempotent_replayed``.
        """
        key = self._client._idempotency_key(idempotency_key, stream=stream)
        body = {"model": model, "input": input, **kwargs}
        if stream:
            body["stream"] = True
            return self._client._stream_with_response_metadata("/responses", body, "responses", request_options)
        return await self._client._call_with_response_metadata(
            lambda t: self._client._responses.responses_create_response_with_http_info(
                body, idempotency_key=key, _request_timeout=t  # type: ignore[arg-type]
            ),
            request_options,
        )

    @overload
    async def message(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        stream: Literal[False] | None = None,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> OtariResponse[MessageResponse]: ...

    @overload
    async def message(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        stream: Literal[True],
        request_options: RequestOptions | None = None,
        **kwargs: Any,
    ) -> AsyncOtariStream[dict[str, Any]]: ...

    @overload
    async def message(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        stream: bool | None,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> OtariResponse[MessageResponse] | AsyncOtariStream[dict[str, Any]]: ...

    async def message(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        stream: bool | None = None,
        request_options: RequestOptions | None = None,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> OtariResponse[MessageResponse] | AsyncOtariStream[dict[str, Any]]:
        """Create an Anthropic-style message and retain its Otari request ID.

        ``idempotency_key`` works as on the plain method; a replay sets
        ``result.idempotent_replayed``.
        """
        key = self._client._idempotency_key(idempotency_key, stream=stream)
        body = {"model": model, "messages": messages, "max_tokens": max_tokens, **kwargs}
        if stream:
            body["stream"] = True
            return self._client._stream_with_response_metadata("/messages", body, "messages", request_options)
        request = build_request(MessagesRequest, body)
        return await self._client._call_with_response_metadata(
            lambda t: self._client._messages.messages_create_message_with_http_info(
                request, idempotency_key=key, _request_timeout=t
            ),
            request_options,
        )
