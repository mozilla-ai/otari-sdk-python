"""Exception hierarchy for otari gateway errors.

Mirrors the TypeScript SDK's exception classes. HTTP errors from the gateway
are mapped to these typed errors in both auth modes so callers can handle
specific failure modes. Classification prefers the gateway's stable error code
(``Otari-Error-Code`` header or ``code`` in the body) and falls back to the HTTP
status; see :func:`otari._base.map_api_exception`.
"""

from __future__ import annotations

from typing import Literal


class OtariError(Exception):
    """Base exception for all otari errors.

    Attributes:
        message: Human-readable error message.
        status_code: HTTP status code from the gateway, if available.
        original_error: The original SDK exception that triggered this error.
        provider_name: Name of the provider that raised the error.
        code: The gateway's stable error code (for example ``"budget_exceeded"``),
            when the response carried a well-formed one. ``None`` otherwise.
        request_id: The ``Otari-Request-ID`` the gateway sent with the error,
            when it sent a well-formed one. ``None`` when the request never
            reached the gateway's handlers (a failed authentication, a body that
            does not validate) or the answer came from a proxy in front of it.
    """

    default_message: str = "An error occurred"

    def __init__(
        self,
        message: str | None = None,
        *,
        status_code: int | None = None,
        original_error: Exception | None = None,
        provider_name: str | None = None,
        code: str | None = None,
        request_id: str | None = None,
    ) -> None:
        self.message = message or self.default_message
        super().__init__(self.message)
        self.status_code = status_code
        self.original_error = original_error
        self.provider_name = provider_name
        self.code = code
        self.request_id = request_id

    def __str__(self) -> str:
        if self.provider_name:
            return f"[{self.provider_name}] {self.message}"
        return self.message


class MCPError(OtariError):
    """Caller-orchestrated MCP failure, distinct from inference/batch errors.

    ``code`` is absent without a typed gateway response; ``request_id`` may
    still be available from its response header.
    ``execution_state`` is conservative: ``outcome_unknown`` means the remote
    tool may already have run; ``completed`` preserves a known completed
    execution. No state triggers an SDK retry. ``sign_in_url`` is set with
    ``mcp_sign_in_required``: a short-lived link that starts the key's user's
    own sign-in to the server. It is never included in the message.
    """

    def __init__(
        self,
        message: str,
        *,
        execution_state: Literal["not_started", "outcome_unknown", "completed"],
        code: str | None = None,
        request_id: str | None = None,
        status_code: int | None = None,
        retry_after: str | None = None,
        sign_in_url: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            provider_name="gateway",
            code=code,
            request_id=request_id,
        )
        self.execution_state = execution_state
        self.retry_after = retry_after
        self.sign_in_url = sign_in_url


class MCPOutcomeUnknownError(MCPError):
    """Execution may have occurred. Do not retry or fall back to direct MCP."""


class AuthenticationError(OtariError):
    """Raised when authentication with the gateway fails (HTTP 401, 403).

    A 403 that carries a known gateway error code (such as ``budget_exceeded``
    or ``model_not_allowed``) is a policy refusal of valid credentials and raises
    :class:`PermissionDeniedError` instead. A 403 with no code, or with a code
    this SDK does not know, still raises this class.
    """

    default_message = "Authentication failed"


class PermissionDeniedError(OtariError):
    """Raised when the gateway refuses a request made with valid credentials.

    The gateway sends these refusals with a stable error code, available as
    :attr:`code`: ``model_not_allowed``, ``model_not_serving``,
    ``user_blocked``, ``user_mismatch``, ``private_inference_not_allowed``,
    ``country_not_supported``, ``web_access_disabled``,
    ``end_user_budget_not_allowed``, ``end_user_limit_reached``,
    ``guardrail_violation`` and, as :class:`BudgetExceededError`,
    ``budget_exceeded``. Retrying the same request does not help; the key, the
    request or the organization's policy has to change.

    This is deliberately not a subclass of :class:`AuthenticationError`: the
    credentials were accepted, so re-authenticating cannot fix it.

    Attributes:
        end_user: The service key's end user the refusal names (``end_user`` in
            the body), sent with ``user_blocked`` and with a ``budget_exceeded``
            from that end user's own budget. ``None`` otherwise.
    """

    default_message = "The gateway refused the request"

    def __init__(
        self,
        message: str | None = None,
        *,
        status_code: int | None = None,
        original_error: Exception | None = None,
        provider_name: str | None = None,
        code: str | None = None,
        request_id: str | None = None,
        end_user: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            original_error=original_error,
            provider_name=provider_name,
            code=code,
            request_id=request_id,
        )
        self.end_user = end_user


class BudgetExceededError(PermissionDeniedError):
    """Raised when a budget refuses the request (gateway code ``budget_exceeded``).

    Attributes:
        budget_scope: Which budget refused (``Otari-Budget-Scope``): ``user``
            for the billed user's own budget, otherwise the ceiling's scope such
            as ``organization``, ``workspace``, ``workspace_member``,
            ``org_member`` or ``api_token``.
        retry_after: Value of the ``Retry-After`` header: seconds until the
            refusing budget's window ends, when a fresh window would fit the
            request. This can be days for a monthly budget. ``None`` when the
            gateway sent none.
        end_user_budget: The end-user budget the refusal names
            (``Otari-End-User-Budget``), when the scope is ``user`` and the billed
            user is a service key's end user.
    """

    default_message = "Budget exceeded"

    def __init__(
        self,
        message: str | None = None,
        *,
        status_code: int | None = None,
        original_error: Exception | None = None,
        provider_name: str | None = None,
        code: str | None = None,
        request_id: str | None = None,
        end_user: str | None = None,
        budget_scope: str | None = None,
        retry_after: str | None = None,
        end_user_budget: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            original_error=original_error,
            provider_name=provider_name,
            code=code,
            request_id=request_id,
            end_user=end_user,
        )
        self.budget_scope = budget_scope
        self.retry_after = retry_after
        self.end_user_budget = end_user_budget


class ProviderSetupError(OtariError):
    """Raised when the gateway cannot serve the request until an operator fixes its setup (HTTP 424).

    Gateway codes: ``provider_not_configured`` (nothing declares the model's
    provider or its key), ``provider_credential_rejected`` (the provider refused
    the gateway's own credential, not the caller's) and
    ``guardrail_not_configured``. Nothing a client retries fixes it. A 424 with
    no code, or with a code this SDK does not know, also raises this class,
    since the gateway answers 424 only for setup failures.
    """

    default_message = "The gateway is not set up to serve this request"


class ModelNotFoundError(OtariError):
    """Raised when the requested model is not found (HTTP 404, or codes ``model_not_found`` and ``invalid_model``)."""

    default_message = "Model not found"


class InsufficientFundsError(OtariError):
    """Raised when funds or pricing are missing (HTTP 402, codes ``insufficient_funds`` and ``pricing_required``).

    A ``budget_exceeded`` refusal (HTTP 403) raises :class:`BudgetExceededError` instead.
    """

    default_message = "Insufficient funds or budget exceeded"


class RateLimitError(OtariError):
    """Raised when the API rate limit is exceeded (HTTP 429, codes ``rate_limited`` and ``upstream_rate_limited``).

    Attributes:
        retry_after: Value of the ``Retry-After`` header, when the server
            provides one. May be a number of seconds or an HTTP-date string.
    """

    default_message = "Rate limit exceeded"

    def __init__(
        self,
        message: str | None = None,
        *,
        status_code: int | None = None,
        original_error: Exception | None = None,
        provider_name: str | None = None,
        retry_after: str | None = None,
        code: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            original_error=original_error,
            provider_name=provider_name,
            code=code,
            request_id=request_id,
        )
        self.retry_after = retry_after


class RedirectError(OtariError):
    """Raised when the gateway answers with a redirect.

    The SDK never follows one, because the request carries credentials and a
    redirect may name another host.

    Attributes:
        location: Value of the ``Location`` header, when the gateway sent one.
    """

    default_message = "The gateway answered with a redirect"

    def __init__(
        self,
        message: str | None = None,
        *,
        status_code: int | None = None,
        original_error: Exception | None = None,
        provider_name: str | None = None,
        location: str | None = None,
        code: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            original_error=original_error,
            provider_name=provider_name,
            code=code,
            request_id=request_id,
        )
        self.location = location


class UpstreamProviderError(OtariError):
    """Raised when the upstream provider is unreachable or errors (HTTP 502)."""

    default_message = "Upstream provider error"


class StreamingError(OtariError):
    """Raised when a stream fails after the gateway accepted it (HTTP 200 already sent).

    Covers an error event sent inside the stream, a body that ended before the
    stream's terminator (a truncated response), an event the SDK cannot parse,
    and a transport failure or timeout while reading the body. Events yielded
    before the failure are partial output, not a complete response.

    :attr:`message` is only the gateway's ``error.message`` for an error event,
    or a fixed description otherwise; it never contains raw event payloads.
    :attr:`code` is the gateway's error code when the error event carried a
    well-formed one, and :attr:`request_id` is the stream's ``Otari-Request-ID``
    when the gateway sent one. :attr:`status_code` is ``None``. For a transport
    failure, :attr:`original_error` (and ``__cause__``) is the ``httpx`` error.
    """

    default_message = "The stream failed before completion"


class GatewayTimeoutError(OtariError):
    """Raised when the gateway times out waiting for the upstream provider (HTTP 504)."""

    default_message = "Gateway timeout waiting for upstream provider"


TimeoutPhase = Literal["connect", "headers", "total", "idle"]
"""Which SDK timeout fired; see :class:`otari.Timeouts`."""


class RequestTimeoutError(OtariError, TimeoutError):
    """Raised when a timeout set through :class:`otari.Timeouts` fires.

    Only the explicit knobs raise it. The legacy ``timeout=<float>`` client
    option keeps its earlier behavior (an ``httpx`` timeout exception, or
    :class:`StreamingError` once a stream is open). It is also a builtin
    :class:`TimeoutError`, but it is unrelated to :class:`GatewayTimeoutError`:
    that one is the gateway answering HTTP 504, this one is the SDK giving up
    on its own clock. A caller's own ``asyncio.timeout`` or task cancellation
    never surfaces as this class.

    Attributes:
        phase: The knob that fired: ``"connect"``, ``"headers"``, ``"total"``
            or ``"idle"``.
        timeout: The configured duration in seconds.
    """

    default_message = "The request timed out"

    def __init__(
        self,
        message: str | None = None,
        *,
        phase: TimeoutPhase,
        timeout: float | None,
        original_error: Exception | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message, original_error=original_error, request_id=request_id)
        self.phase: TimeoutPhase = phase
        self.timeout = timeout


class StreamIdleTimeoutError(RequestTimeoutError, StreamingError):
    """Raised when the ``idle`` knob fires while reading an open stream.

    It is both a :class:`RequestTimeoutError` (``phase == "idle"``) and a
    :class:`StreamingError`, so code that already catches ``StreamingError``
    for failures after the stream opened keeps working. Events yielded before
    it are partial output.
    """

    default_message = "The stream received no data within the idle timeout"


class BatchNotCompleteError(OtariError):
    """Raised when attempting to retrieve results for a batch that is not yet complete (HTTP 409).

    Attributes:
        batch_id: The ID of the batch.
        batch_status: The current status of the batch.
    """

    default_message = "Batch is not yet complete"

    def __init__(
        self,
        message: str | None = None,
        *,
        status_code: int | None = None,
        original_error: Exception | None = None,
        provider_name: str | None = None,
        batch_id: str | None = None,
        batch_status: str | None = None,
        code: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            original_error=original_error,
            provider_name=provider_name,
            code=code,
            request_id=request_id,
        )
        self.batch_id = batch_id
        self.batch_status = batch_status


class UnsupportedCapabilityError(OtariError):
    """Raised when the gateway reports that the selected provider does not
    support a requested capability (e.g. moderation).

    Attributes:
        capability: Capability that was requested (e.g. ``"moderation"``).
        provider: Provider name reported by the gateway (e.g. ``"anthropic"``).
    """

    default_message = "The selected provider does not support this capability"

    def __init__(
        self,
        message: str | None = None,
        *,
        status_code: int | None = None,
        original_error: Exception | None = None,
        provider_name: str | None = None,
        capability: str = "",
        provider: str = "",
        code: str | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            original_error=original_error,
            provider_name=provider_name,
            code=code,
            request_id=request_id,
        )
        self.capability = capability
        self.provider = provider
