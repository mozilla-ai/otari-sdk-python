"""Shared logic for the sync and async otari gateway clients.

Holds everything that does not depend on whether the underlying transport is
synchronous or asynchronous: auth-mode resolution, base-URL normalization,
header building, and error mapping. The concrete clients
(:class:`~otari.client.OtariClient` and
:class:`~otari.async_client.AsyncOtariClient`) construct their own generated
``_client`` and httpx clients and implement the I/O methods on top of this base.

The inference path is a thin shell over the OpenAPI-generated core in
:mod:`otari._client` (typed models + per-endpoint API classes). The generated
``ApiException`` is the single error type all generated calls raise; this module
maps it to the typed otari exception hierarchy in :mod:`otari.errors`.
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
from typing import Any, Protocol, TypedDict, TypeVar, cast

import httpx
import urllib3

import otari
from otari._client.exceptions import ApiException
from otari._timeouts import RequestOptions, TimeoutPlan, Timeouts
from otari.errors import (
    AuthenticationError,
    BatchNotCompleteError,
    BudgetExceededError,
    GatewayTimeoutError,
    InsufficientFundsError,
    ModelNotFoundError,
    OtariError,
    PermissionDeniedError,
    ProviderSetupError,
    RateLimitError,
    RedirectError,
    UnsupportedCapabilityError,
    UpstreamProviderError,
)
from otari.types import BatchResult, BatchResultItem

PROVIDER_NAME = "gateway"
API_KEY_HEADER_NAME = "Otari-Key"

# Otari sets these on inference responses. Lookup is case-insensitive, so the casing is documentary.
REQUEST_ID_HEADER_NAME = "Otari-Request-ID"
ATTEMPT_ID_HEADER_NAME = "Otari-Attempt-ID"
ERROR_CODE_HEADER_NAME = "Otari-Error-Code"
BUDGET_SCOPE_HEADER_NAME = "Otari-Budget-Scope"
END_USER_BUDGET_HEADER_NAME = "Otari-End-User-Budget"
IDEMPOTENCY_KEY_HEADER_NAME = "Idempotency-Key"
IDEMPOTENT_REPLAYED_HEADER_NAME = "Otari-Idempotent-Replayed"

# The gateway accepts 1 to 255 printable ASCII characters (0x20 to 0x7E) with no
# leading or trailing whitespace; anything else is a 400 before admission.
MAX_IDEMPOTENCY_KEY_LENGTH = 255
_IDEMPOTENCY_KEY_RE = re.compile(r"[\x21-\x7e](?:[\x20-\x7e]{0,253}[\x21-\x7e])?")

# A gateway error code is a short snake_case token. Anything else (a number, a
# provider's own code shape, a proxy's garbage) is treated as no code at all.
_GATEWAY_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# Identifiers echoed from headers: printable, non-whitespace ASCII, bounded.
_HEADER_ID_RE = re.compile(r"[\x21-\x7e]{1,128}")
_MAX_END_USER_LENGTH = 256

# Locked phrasing used by the gateway to signal that the selected
# provider does not support a moderation request.
_UNSUPPORTED_MODERATION_RE = re.compile(r"does not support (?:multimodal )?moderation")

_DEFAULT_PLATFORM_API_BASE = "https://api.otari.ai"

# Single owner of the API path prefix. Every Otari API path hangs off this root;
# the generated core's operation paths already carry it.
API_ROOT = "/api/v1"

_ENV_API_BASE = "OTARI_API_BASE"
_ENV_API_KEY = "OTARI_API_KEY"
_ENV_PLATFORM_TOKEN = "OTARI_AI_TOKEN"  # noqa: S105
# Admin/master credential for the control-plane (management) endpoints.
_ENV_ADMIN_KEY = "OTARI_ADMIN_KEY"


class _BaseOtariClient:
    """Transport-agnostic base for the otari gateway clients.

    Subclasses are responsible for constructing the generated ``_client``
    ``ApiClient`` (seeded with the default headers assembled here) and an httpx
    client (``httpx.Client`` or ``httpx.AsyncClient``) for the SSE streaming
    shim, using the resolved configuration attributes set up here.
    """

    platform_mode: bool
    """Whether the client is operating in platform mode."""

    def __init__(
        self,
        api_base: str | None = None,
        *,
        api_key: str | None = None,
        platform_token: str | None = None,
        admin_key: str | None = None,
        default_headers: dict[str, str] | None = None,
    ) -> None:
        resolved_platform_token = platform_token or os.environ.get(_ENV_PLATFORM_TOKEN)
        resolved_api_key = api_key or os.environ.get(_ENV_API_KEY, "")

        # Platform mode activates when a platform token is available and the
        # caller hasn't explicitly passed an api_key (which forces non-platform
        # mode). Mirrors the TS SDK's `!options.apiKey` check.
        will_use_platform_mode = bool(resolved_platform_token) and not api_key

        # In platform mode, fall back to the hosted otari.ai gateway so that
        # ``OtariClient(platform_token=...)`` works with no further setup. For
        # self-hosted gateways the caller must supply api_base — we have no way
        # to know where they've hosted it.
        raw_base = (
            api_base
            or os.environ.get(_ENV_API_BASE)
            or (_DEFAULT_PLATFORM_API_BASE if will_use_platform_mode else None)
        )

        if not raw_base:
            msg = (
                "api_base is required for the gateway client. "
                f"Pass it as api_base or set the {_ENV_API_BASE} environment variable."
            )
            raise ValueError(msg)

        # api_base is an origin. The API root is appended here for the
        # hand-written request helpers; the generated core carries it in its
        # own operation paths and so is configured with the bare origin.
        cleaned = raw_base.rstrip("/")
        if cleaned.endswith(API_ROOT):
            # The supplied URL is not echoed: it may carry userinfo credentials.
            msg = (
                f"api_base must be the gateway origin, without the {API_ROOT} "
                f"path prefix. Remove {API_ROOT} from the end of api_base."
            )
            raise ValueError(msg)

        self._gateway_root_url = cleaned
        self._base_url = f"{self._gateway_root_url}{API_ROOT}"

        headers = {"User-Agent": sdk_user_agent()}
        for name, value in (default_headers or {}).items():
            headers["User-Agent" if name.lower() == "user-agent" else name] = value

        # Auth resolution (same logic as TS SDK / Python GatewayProvider):
        # 1. Explicit platform_token -> platform mode (Bearer Authorization)
        # 2. OTARI_AI_TOKEN env + no api_key
        #    option -> platform mode
        # 3. Otherwise -> non-platform mode (Otari-Key header)
        if resolved_platform_token and not api_key:
            self.platform_mode = True
            self._platform_token: str | None = resolved_platform_token
            self._api_key: str | None = None
            headers["Authorization"] = f"Bearer {resolved_platform_token}"
        else:
            self.platform_mode = False
            self._platform_token = None
            self._api_key = resolved_api_key or None
            if resolved_api_key:
                headers[API_KEY_HEADER_NAME] = f"Bearer {resolved_api_key}"

        # Default headers fed into the generated ApiClient and the streaming
        # shim's httpx requests. Includes the auth header for the active mode.
        self._default_headers: dict[str, str] = headers

        # Control-plane (management) auth. Those endpoints expect
        # ``Authorization: Bearer <admin/master key>``, distinct from the
        # ``Otari-Key`` virtual key used for inference. In platform mode the
        # platform token already serves as that bearer; for a self-hosted
        # gateway the caller passes the master key as ``admin_key`` (or via
        # ``OTARI_ADMIN_KEY``). The fallback is the mode-scoped
        # ``self._platform_token`` (None in self-hosted mode), never the raw
        # ``resolved_platform_token``: the platform token is not used as an
        # automatic fallback in self-hosted mode, so a hosted token found in the
        # environment is not sent to a self-hosted gateway (a different host).
        # An explicit ``admin_key`` or ``OTARI_ADMIN_KEY`` still applies.
        self._admin_token: str | None = (
            admin_key or os.environ.get(_ENV_ADMIN_KEY) or self._platform_token
        )

    # -- Timeouts -----------------------------------------------------------

    def _init_timeouts(self, timeout: float | Timeouts | None) -> float | None:
        """Record the client's timeout settings; return the legacy value for httpx.

        A :class:`Timeouts` sets the explicit knobs (applied to every
        transport). Anything else is the legacy ``timeout=`` value, handed
        unchanged to the raw httpx client and to nothing else.
        """
        if isinstance(timeout, Timeouts):
            self._client_timeouts = timeout
            legacy = None
        else:
            self._client_timeouts = Timeouts()
            legacy = timeout
        self._legacy_timeout = httpx.Timeout(legacy)
        return legacy

    def _timeout_plan(self, request_options: RequestOptions | None) -> TimeoutPlan:
        """Resolve the timeouts for one call (per-call options over client settings)."""
        return TimeoutPlan.resolve(self._legacy_timeout, self._client_timeouts, request_options)

    # -- Idempotency --------------------------------------------------------

    def _idempotency_key(self, key: str | None, *, stream: bool | None) -> str | None:
        """Validate a caller's ``Idempotency-Key`` before any I/O; return it unchanged.

        ``None`` (the default) sends no header. A key is accepted only on a
        buffered call: the gateway silently ignores it on a stream, which would
        suggest a protection the request does not have. It is also refused when
        ``default_headers`` already carries the header, so exactly one value is
        sent and it is the one passed here.
        """
        if key is None:
            return None
        if not isinstance(key, str):
            msg = f"idempotency_key must be a str, not {type(key).__name__}"
            raise TypeError(msg)
        if stream:
            msg = (
                "idempotency_key is not supported for streaming requests: the gateway "
                "ignores the key on a stream, so a retry would run and bill again."
            )
            raise ValueError(msg)
        if not _IDEMPOTENCY_KEY_RE.fullmatch(key):
            msg = (
                f"idempotency_key must be 1 to {MAX_IDEMPOTENCY_KEY_LENGTH} printable ASCII "
                "characters with no leading or trailing whitespace."
            )
            raise ValueError(msg)
        if any(name.lower() == IDEMPOTENCY_KEY_HEADER_NAME.lower() for name in self._default_headers):
            msg = (
                f"default_headers already sets {IDEMPOTENCY_KEY_HEADER_NAME}; pass the key "
                "only as idempotency_key, one per request."
            )
            raise ValueError(msg)
        return key

    # -- Error handling -----------------------------------------------------

    def _map_api_exception(self, error: ApiException) -> OtariError:
        """Map a generated ``ApiException`` to a typed otari exception.

        Thin wrapper over the module-level :func:`map_api_exception` so the
        control-plane resources can reuse the same mapping without a client
        instance.
        """
        return map_api_exception(error)

    @staticmethod
    def _extract_detail(error: ApiException) -> str:
        """Pull the gateway's human-readable detail from an ``ApiException`` body."""
        return extract_detail(error)

    def _map_streaming_response(self, response: httpx.Response, body: bytes) -> OtariError:
        """Map a failed raw streaming response to a typed otari exception.

        The SSE shim issues raw httpx requests, so it never goes through the
        generated client and never raises ``ApiException``. To keep one mapping
        path, adapt the failed response into an ``ApiException`` and reuse
        :meth:`_map_api_exception`.
        """
        exc = ApiException(
            status=response.status_code,
            reason=response.reason_phrase,
            body=body.decode("utf-8", "replace"),
        )
        exc.headers = dict(response.headers)
        return self._map_api_exception(exc)


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def sdk_user_agent() -> str:
    """Build the User-Agent after the package has initialized its version."""
    return f"otari-python/{otari.__version__}"


def no_redirect_retries() -> urllib3.Retry:
    """Return the retry policy for the generated core: urllib3's default, minus redirects.

    urllib3 drops ``Authorization`` when a redirect leaves the host, but it keeps
    ``Otari-Key`` and the request body, so following one would hand both to
    whatever address the response named. With this policy the redirect response
    comes back instead, and :func:`map_api_exception` raises it as
    :class:`~otari.errors.RedirectError`.
    """
    return urllib3.Retry.DEFAULT.new(redirect=0, raise_on_redirect=False)



class _FromDict(Protocol):
    """Structural type for the generated request models' ``from_dict`` classmethod."""

    @classmethod
    def from_dict(cls, obj: dict[str, Any] | None) -> Any: ...


_M = TypeVar("_M", bound=_FromDict)


def build_request(model: type[_M], body: dict[str, Any]) -> _M:
    """Build a generated request model from ``body``, narrowing the ``Optional``.

    The generated ``from_dict`` is typed ``-> Optional[Self]`` (it returns ``None``
    only for ``None`` input); we always pass a real dict, so the result is never
    ``None``. This wrapper keeps that fact in one place instead of scattering
    ``# type: ignore`` across every ergonomic method.
    """
    return cast("_M", model.from_dict(body))


def _header_get(headers: Any, name: str) -> str | None:
    """Case-insensitively read a header from a dict or HTTPHeaderDict."""
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if getter is not None:
        value = getter(name)
        if value is not None:
            return str(value)
    lowered = name.lower()
    try:
        for key, value in dict(headers).items():
            if str(key).lower() == lowered:
                return str(value)
    except (TypeError, ValueError):
        return None
    return None


def _as_dict(result: Any) -> dict[str, Any]:
    """Flatten a generated response model (including ``anyOf`` wrappers) to a dict."""
    to_dict = getattr(result, "to_dict", None)
    if callable(to_dict):
        result = to_dict()
    if isinstance(result, dict):
        return result
    msg = f"Unexpected response type: {type(result).__name__}"
    raise TypeError(msg)


def _without_userinfo(url: str) -> str:
    """Return ``url`` with any ``user:password@`` part removed, for messages."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "<unparseable location>"
    if "@" not in parts.netloc:
        return url
    return urllib.parse.urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))


def _parse_unsupported_provider(detail: str) -> str:
    """Parse the provider name from a gateway 400 detail string.

    Example: ``"Provider anthropic does not support moderation"``
    """
    match = re.search(r"Provider\s+(\S+)\s+does not", detail)
    return match.group(1) if match else "unknown"


def _extract_batch_id(message: str) -> str | None:
    match = re.search(r"Batch '([^']+)'", message)
    return match.group(1) if match else None


def _extract_status(message: str) -> str | None:
    match = re.search(r"status: (\w+)", message)
    return match.group(1) if match else None


def _url_encode(value: str) -> str:
    """Percent-encode a single URL component."""
    return urllib.parse.quote(value, safe="")


_ENVELOPE_KEYS = frozenset({"type", "message", "param", "code"})


def _envelope_message(detail: dict[str, Any]) -> str | None:
    """Unwrap a recognized error envelope without discarding diagnostic fields."""
    if detail.keys() <= {"type", "error"}:
        nested = detail.get("error")
        if isinstance(nested, dict):
            detail = nested
    if detail.keys() <= _ENVELOPE_KEYS:
        message = detail.get("message")
        if isinstance(message, str):
            return message
    return None


def extract_detail(error: ApiException) -> str:
    """Pull the gateway's human-readable detail from an ``ApiException`` body.

    Recognizes string details and OpenAI-style ``error.message`` or
    Anthropic-style ``detail.error.message`` envelopes. Other structured details,
    including validation lists, remain JSON with non-ASCII text preserved.
    """
    body = error.body
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8", "replace")
    if isinstance(body, str) and body:
        try:
            parsed = json.loads(body)
        except (ValueError, TypeError):
            return body
        if isinstance(parsed, dict):
            detail = parsed.get("detail") or parsed.get("message") or parsed.get("error")
            if isinstance(detail, str):
                return detail
            if isinstance(detail, dict):
                message = _envelope_message(detail)
                if message is not None:
                    return message
            if detail is not None:
                return json.dumps(detail, ensure_ascii=False)
        return body
    return error.reason or "An error occurred"


def _parse_body(error: ApiException) -> dict[str, Any] | None:
    """Return the error body as a JSON object, or ``None`` when it is not one."""
    body = error.body
    if isinstance(body, (bytes, bytearray)):
        body = body.decode("utf-8", "replace")
    if not isinstance(body, str) or not body:
        return None
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _valid_code(value: Any) -> str | None:
    """Return ``value`` as a gateway error code if it is well formed, else ``None``."""
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    return candidate if _GATEWAY_CODE_RE.fullmatch(candidate) else None


def _valid_header_id(value: str | None) -> str | None:
    """Return a header identifier if it is printable, non-whitespace ASCII of at most 128 chars."""
    if value is None:
        return None
    candidate = value.strip()
    return candidate if _HEADER_ID_RE.fullmatch(candidate) else None


def extract_error_code(headers: Any, body: dict[str, Any] | None) -> str | None:
    """Return the gateway's stable error code for a failed response, if any.

    Precedence: the ``Otari-Error-Code`` header, then ``code`` at the top level
    of the body (both the ``{"detail", "code"}`` shape and the Messages envelope
    ``{"type": "error", "error": {...}, "code": ...}``), then ``detail.code``
    when ``detail`` is an object (a guardrail refusal). A malformed value at one
    level counts as absent there, so the next level is consulted; a well-formed
    header always wins over the body.
    """
    code = _valid_code(_header_get(headers, ERROR_CODE_HEADER_NAME))
    if code is not None:
        return code
    if body is None:
        return None
    code = _valid_code(body.get("code"))
    if code is not None:
        return code
    detail = body.get("detail")
    if isinstance(detail, dict):
        return _valid_code(detail.get("code"))
    return None


def _end_user(body: dict[str, Any] | None) -> str | None:
    """Return the ``end_user`` a refusal names at the top level of the body, if any."""
    if body is None:
        return None
    value = body.get("end_user")
    if isinstance(value, str) and 0 < len(value) <= _MAX_END_USER_LENGTH:
        return value
    return None


class _ErrorFields(TypedDict):
    """Keyword arguments every mapped HTTP error receives."""

    status_code: int
    original_error: ApiException
    provider_name: str
    code: str | None
    request_id: str | None


_PERMISSION_DENIED_CODES = frozenset(
    {
        "model_not_allowed",
        "model_not_serving",
        "user_blocked",
        "user_mismatch",
        "private_inference_not_allowed",
        "country_not_supported",
        "web_access_disabled",
        "end_user_budget_not_allowed",
        "end_user_limit_reached",
        "guardrail_violation",
    }
)
_PROVIDER_SETUP_CODES = frozenset(
    {"provider_not_configured", "provider_credential_rejected", "guardrail_not_configured"}
)
_RATE_LIMIT_CODES = frozenset({"rate_limited", "upstream_rate_limited"})
_INSUFFICIENT_FUNDS_CODES = frozenset({"insufficient_funds", "pricing_required"})
_MODEL_NOT_FOUND_CODES = frozenset({"model_not_found", "invalid_model"})


def batch_result_from(data: Any) -> BatchResult:
    """Build a :class:`~otari.types.BatchResult` from the generated core's answer.

    The core returns a typed ``BatchResultsResponse`` whose items are models; a
    plain dict is accepted too. Items are flattened to plain dicts (the shape of
    ``BatchResultItem.result`` and ``.error``).
    """
    raw = data.get("results") if isinstance(data, dict) else getattr(data, "results", None)
    items: list[BatchResultItem] = []
    for entry in raw or []:
        to_dict = getattr(entry, "to_dict", None)
        row: dict[str, Any] = to_dict() if callable(to_dict) else entry
        items.append(
            BatchResultItem(custom_id=row["custom_id"], result=row.get("result"), error=row.get("error"))
        )
    return BatchResult(results=items)


def batch_list_from(data: Any) -> list[Any]:
    """Return the batches from the generated core's ``list_batches`` answer.

    The core returns a typed ``BatchListResponse`` whose ``data`` items are
    ``BatchResponse`` models (the type ``retrieve_batch`` returns); a plain dict
    is accepted too, in which case the items stay dicts.
    """
    raw = data.get("data") if isinstance(data, dict) else getattr(data, "data", None)
    return list(raw or [])


def map_api_exception(error: ApiException) -> OtariError:
    """Map a generated ``ApiException`` to a typed otari exception.

    ``ApiException`` carries ``.status`` (int) and ``.body`` (the raw JSON
    string the gateway returned) plus ``.headers``. The gateway encodes the
    human-readable reason under the ``detail`` key (FastAPI convention).

    The mapping is the same in platform and self-hosted mode. Classification
    order:

    1. A redirect status raises :class:`RedirectError`.
    2. A 400 naming a provider that does not support moderation raises
       :class:`UnsupportedCapabilityError`.
    3. A known gateway error code (see :func:`extract_error_code`) picks the
       class, whatever the status.
    4. Otherwise the status picks it. An unknown code never raises on its own:
       it falls back to the status and is still exposed as ``code``.

    Every mapped error carries ``status_code``, ``code`` and ``request_id``
    (from ``Otari-Request-ID``; ``None`` when absent or malformed).
    """
    status = error.status if isinstance(error.status, int) else 0
    headers = error.headers or {}
    detail = extract_detail(error)
    body = _parse_body(error)
    code = extract_error_code(headers, body)
    request_id = _valid_header_id(_header_get(headers, REQUEST_ID_HEADER_NAME))
    attempt_id = _header_get(headers, ATTEMPT_ID_HEADER_NAME)
    retry_after = _header_get(headers, "retry-after")

    full = f"{detail} (attempt_id={attempt_id})" if attempt_id else detail
    common: _ErrorFields = {
        "status_code": status,
        "original_error": error,
        "provider_name": PROVIDER_NAME,
        "code": code,
        "request_id": request_id,
    }

    if status in _REDIRECT_STATUSES:
        location = _header_get(headers, "location")
        # The message may be logged, so it never repeats userinfo from the target.
        target = f" to {_without_userinfo(location)}" if location else ""
        return RedirectError(
            f"The gateway answered with a redirect{target}, which the SDK does not follow. "
            "Set api_base to the address the gateway answers on.",
            location=location,
            **common,
        )

    # Unsupported-capability is surfaced regardless of mode.
    if status == 400 and _UNSUPPORTED_MODERATION_RE.search(detail):
        provider = _parse_unsupported_provider(detail)
        capability = "multimodal_moderation" if "multimodal" in detail else "moderation"
        return UnsupportedCapabilityError(full, provider=provider, capability=capability, **common)

    by_code = _map_known_code(code, full, headers, body, retry_after, common)
    if by_code is not None:
        return by_code

    return _map_status(status, full, detail, retry_after, common)


def _map_known_code(
    code: str | None,
    full: str,
    headers: Any,
    body: dict[str, Any] | None,
    retry_after: str | None,
    common: _ErrorFields,
) -> OtariError | None:
    """Return the error for a known gateway code, or ``None`` to fall back to the status."""
    if code is None:
        return None
    if code == "budget_exceeded":
        return BudgetExceededError(
            full,
            end_user=_end_user(body),
            budget_scope=_valid_code(_header_get(headers, BUDGET_SCOPE_HEADER_NAME)),
            retry_after=retry_after,
            end_user_budget=_valid_header_id(_header_get(headers, END_USER_BUDGET_HEADER_NAME)),
            **common,
        )
    if code in _PERMISSION_DENIED_CODES:
        return PermissionDeniedError(full, end_user=_end_user(body), **common)
    if code in _PROVIDER_SETUP_CODES:
        return ProviderSetupError(full, **common)
    if code in _RATE_LIMIT_CODES:
        return RateLimitError(full, retry_after=retry_after, **common)
    if code in _INSUFFICIENT_FUNDS_CODES:
        return InsufficientFundsError(full, **common)
    if code in _MODEL_NOT_FOUND_CODES:
        return ModelNotFoundError(full, **common)
    return None


def _map_status(
    status: int,
    full: str,
    detail: str,
    retry_after: str | None,
    common: _ErrorFields,
) -> OtariError:
    """Classify by HTTP status alone, for a response with no known gateway code."""
    if status in (401, 403):
        # A 403 with no code, or one this SDK does not know, stays an
        # AuthenticationError for compatibility with earlier releases.
        return AuthenticationError(full, **common)
    if status == 402:
        return InsufficientFundsError(full, **common)
    if status == 404:
        return ModelNotFoundError(full, **common)
    if status == 409:
        return BatchNotCompleteError(
            full,
            batch_id=_extract_batch_id(detail),
            batch_status=_extract_status(detail),
            **common,
        )
    if status == 424:
        # The gateway answers 424 only for setup failures an operator must fix.
        return ProviderSetupError(full, **common)
    if status == 429:
        return RateLimitError(full, retry_after=retry_after, **common)
    if status == 504:
        return GatewayTimeoutError(full, **common)
    # 502 and any other 5xx are upstream-provider failures.
    if status == 502 or 500 <= status < 600:
        return UpstreamProviderError(full, **common)

    return OtariError(full, **common)
