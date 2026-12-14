"""Per-request response metadata wrappers for the Otari SDK.

Every value here comes from a single HTTP response: the headers the gateway
sent for that call and, for cost, the ``usage`` object in that call's body (or
its stream's terminal usage event). The SDK keeps no client-level "last
response" state.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Generic, TypeGuard, TypeVar

from otari._base import IDEMPOTENT_REPLAYED_HEADER_NAME, REQUEST_ID_HEADER_NAME, _header_get

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator
    from types import TracebackType

_T = TypeVar("_T")

PROVIDER_HEADER_NAME = "Otari-Provider"
MODEL_HEADER_NAME = "Otari-Model"
ATTEMPT_COUNT_HEADER_NAME = "Otari-Attempt-Count"
FALLBACK_HEADER_NAME = "Otari-Fallback"
DEPLOYMENT_PAID_HEADER_NAME = "Otari-Deployment-Paid"
RESPONSE_DURATION_MS_HEADER_NAME = "Otari-Response-Duration-Ms"

_COST_PATTERN = re.compile(r"[0-9]+\.[0-9]{6}")
_INT_PATTERN = re.compile(r"[0-9]+")


@dataclass(frozen=True, slots=True)
class CostReported:
    """The gateway reported this call's cost inline.

    Amounts are the gateway's decimal strings (six decimal places), kept as
    strings so no precision is lost. ``"0.000000"`` is a reported zero, not an
    absent cost.
    """

    cost_usd: str
    """Total cost in USD, for example ``"0.012400"``."""
    pricing_source: str
    """Where the price came from (``organization``, ``deployment``, ``defaults``,
    ``reported``, or a value added by a newer gateway)."""
    tool_cost_usd: str | None = None
    """Tool cost in USD, or ``None`` when the gateway did not report one."""


@dataclass(frozen=True, slots=True)
class CostNotReported:
    """The response carried no inline cost.

    This is **not** the same as "unpriced". The gateway omits inline cost for
    several reasons the SDK cannot tell apart: an unpriced model, a
    fixed-amount estimate, no provider usage, a failed attach, a stream that
    errored or was closed early, or a gateway that does not report inline cost.
    Use ``GET /api/v1/usage/requests/{request_id}`` to look up the settled cost.
    """


Cost = CostReported | CostNotReported
"""Inline cost for one call: :class:`CostReported` or :class:`CostNotReported`."""

COST_NOT_REPORTED = CostNotReported()


@dataclass(frozen=True, slots=True)
class ResponseMetadata:
    """Diagnostics for one gateway call.

    Each field is ``None`` when the gateway did not send it or sent a value the
    SDK could not parse. ``None`` means absent, never zero or ``False``.
    """

    request_id: str | None = None
    """``Otari-Request-ID``."""
    provider: str | None = None
    """``Otari-Provider``: the configured provider instance name that served
    the call (for example ``azure-eu``), not necessarily the provider type."""
    model: str | None = None
    """``Otari-Model``: the model sent to the provider. The gateway omits it for
    model names that are not printable ASCII."""
    attempt_count: int | None = None
    """``Otari-Attempt-Count``: how many candidates were sent the request."""
    fallback: bool | None = None
    """``Otari-Fallback``: whether a fallback candidate served the call."""
    deployment_paid: bool | None = None
    """``Otari-Deployment-Paid``."""
    duration_ms: int | None = None
    """``Otari-Response-Duration-Ms``. For a stream, the time until it opened."""
    cost: Cost = field(default=COST_NOT_REPORTED)
    """Inline cost from the response body or the stream's terminal usage event."""
    idempotent_replayed: bool | None = None
    """``Otari-Idempotent-Replayed``: ``True`` when the gateway answered a call
    sent with ``idempotency_key`` from its stored response, without calling the
    provider or billing again. The gateway sends the header only on a replay, so
    ``None`` is the usual value for a call it executed. ``None`` does not prove
    the call ran once: a gateway with idempotency off ignores the key and never
    sends the header."""


def _parse_int(value: str | None) -> int | None:
    if value is None:
        return None
    stripped = value.strip()
    if not _INT_PATTERN.fullmatch(stripped):
        return None
    return int(stripped)


def _parse_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    stripped = value.strip()
    if stripped == "true":
        return True
    if stripped == "false":
        return False
    return None


def _parse_flag(value: str | None) -> bool | None:
    """Parse a boolean header case-insensitively (``true`` / ``false``)."""
    if value is None:
        return None
    lowered = value.strip().lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    return None


def _parse_str(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    return value


def metadata_from_headers(headers: Any) -> ResponseMetadata:
    """Build metadata from one response's headers. Malformed values are absent."""
    return ResponseMetadata(
        request_id=_header_get(headers, REQUEST_ID_HEADER_NAME),
        provider=_parse_str(_header_get(headers, PROVIDER_HEADER_NAME)),
        model=_parse_str(_header_get(headers, MODEL_HEADER_NAME)),
        attempt_count=_parse_int(_header_get(headers, ATTEMPT_COUNT_HEADER_NAME)),
        fallback=_parse_bool(_header_get(headers, FALLBACK_HEADER_NAME)),
        deployment_paid=_parse_bool(_header_get(headers, DEPLOYMENT_PAID_HEADER_NAME)),
        duration_ms=_parse_int(_header_get(headers, RESPONSE_DURATION_MS_HEADER_NAME)),
        idempotent_replayed=_parse_flag(_header_get(headers, IDEMPOTENT_REPLAYED_HEADER_NAME)),
    )


def _is_amount(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and _COST_PATTERN.fullmatch(value) is not None


def cost_from_usage(usage: Any) -> Cost:
    """Read inline cost from a raw JSON ``usage`` object.

    Reported only when ``cost_usd`` is a six-decimal string and
    ``pricing_source`` is a string; anything else is not reported.
    """
    if not isinstance(usage, dict):
        return COST_NOT_REPORTED
    cost_usd = usage.get("cost_usd")
    pricing_source = usage.get("pricing_source")
    if not _is_amount(cost_usd) or not isinstance(pricing_source, str):
        return COST_NOT_REPORTED
    tool_cost_usd = usage.get("tool_cost_usd")
    return CostReported(
        cost_usd=cost_usd,
        pricing_source=pricing_source,
        tool_cost_usd=tool_cost_usd if _is_amount(tool_cost_usd) else None,
    )


def cost_from_body(raw: bytes | str | None) -> Cost:
    """Read inline cost from a buffered response body's top-level ``usage``."""
    if not raw:
        return COST_NOT_REPORTED
    try:
        body = json.loads(raw)
    except (TypeError, ValueError):
        return COST_NOT_REPORTED
    if not isinstance(body, dict):
        return COST_NOT_REPORTED
    return cost_from_usage(body.get("usage"))


def _terminal_usage(kind: str, event: dict[str, Any]) -> Any:
    """Return the usage object of a terminal usage event, or ``None``."""
    if kind == "chat":
        usage = event.get("usage")
        if usage is None:
            return None
        choices = event.get("choices")
        if not choices:
            return usage
        if isinstance(choices, list) and any(
            isinstance(choice, dict) and choice.get("finish_reason") for choice in choices
        ):
            return usage
        return None
    if kind == "messages":
        return event.get("usage") if event.get("type") == "message_delta" else None
    if kind == "responses":
        if event.get("type") != "response.completed":
            return None
        response = event.get("response")
        return response.get("usage") if isinstance(response, dict) else None
    return None


def stream_event_cost(kind: str, payload: str) -> CostReported | None:
    """Return the cost carried by a terminal stream event, if this is one."""
    if "cost_usd" not in payload:
        return None
    try:
        event = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(event, dict):
        return None
    cost = cost_from_usage(_terminal_usage(kind, event))
    return cost if isinstance(cost, CostReported) else None


@dataclass(frozen=True, slots=True)
class OtariResponse(Generic[_T]):
    """A non-streaming response paired with metadata for its individual request.

    ``request_id`` is kept for compatibility and equals ``metadata.request_id``.
    """

    data: _T
    request_id: str | None
    metadata: ResponseMetadata = field(default_factory=ResponseMetadata)

    @property
    def idempotent_replayed(self) -> bool | None:
        """Shortcut for ``metadata.idempotent_replayed``."""
        return self.metadata.idempotent_replayed


class _StreamMetadataMixin:
    """Shared metadata state for sync and async streams."""

    request_id: str | None
    metadata: ResponseMetadata
    _pending_cost: CostReported | None

    def _set_request_id(self, request_id: str | None) -> None:
        self.request_id = request_id
        self.metadata = replace(self.metadata, request_id=request_id)

    def _set_response_headers(self, headers: Any) -> None:
        self.metadata = replace(metadata_from_headers(headers), cost=self.metadata.cost)
        self.request_id = self.metadata.request_id

    def _observe_event(self, kind: str, payload: str) -> None:
        # Held back until the stream ends legitimately: a stream that errors,
        # is truncated or is closed early must not report a cost as if complete.
        cost = stream_event_cost(kind, payload)
        if cost is not None:
            self._pending_cost = cost

    def _complete(self) -> None:
        if self._pending_cost is not None:
            self.metadata = replace(self.metadata, cost=self._pending_cost)


class OtariStream(_StreamMetadataMixin, Generic[_T]):
    """A synchronous response stream with metadata for its individual request.

    ``request_id`` and the header fields of ``metadata`` are populated when
    iteration opens the HTTP response, before the first event is yielded. They
    are therefore ``None`` before iteration starts. ``metadata.cost`` stays
    :class:`CostNotReported` until the stream ends legitimately after its
    terminal usage event; read it after draining the stream. A stream that
    errors, is truncated or is closed early keeps :class:`CostNotReported`.

    A failure after the stream opened (an error event, a truncated body, a
    transport error or timeout) raises :class:`otari.errors.StreamingError`.
    Use it as a context manager (``with stream:``) or call :meth:`close` to
    release the HTTP response when you stop iterating early.
    """

    def __init__(self, iterator_factory: Callable[[OtariStream[_T]], Iterator[_T]]) -> None:
        self.request_id: str | None = None
        self.metadata: ResponseMetadata = ResponseMetadata()
        self._pending_cost = None
        self._iterator = iterator_factory(self)

    def __iter__(self) -> OtariStream[_T]:
        return self

    def __next__(self) -> _T:
        return next(self._iterator)

    def close(self) -> None:
        """Close the underlying response stream. Safe to call more than once."""
        close = getattr(self._iterator, "close", None)
        if close is not None:
            close()

    def __enter__(self) -> OtariStream[_T]:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


class AsyncOtariStream(_StreamMetadataMixin, Generic[_T]):
    """An asynchronous response stream with metadata for its individual request.

    ``request_id`` and the header fields of ``metadata`` are populated when
    iteration opens the HTTP response, before the first event is yielded. They
    are therefore ``None`` before iteration starts. ``metadata.cost`` stays
    :class:`CostNotReported` until the stream ends legitimately after its
    terminal usage event; read it after draining the stream. A stream that
    errors, is truncated or is closed early keeps :class:`CostNotReported`.

    A failure after the stream opened (an error event, a truncated body, a
    transport error or timeout) raises :class:`otari.errors.StreamingError`.
    Use it as a context manager (``async with stream:``) or call :meth:`aclose` to
    release the HTTP response when you stop iterating early.
    """

    def __init__(
        self,
        iterator_factory: Callable[[AsyncOtariStream[_T]], AsyncIterator[_T]],
    ) -> None:
        self.request_id: str | None = None
        self.metadata: ResponseMetadata = ResponseMetadata()
        self._pending_cost = None
        self._iterator = iterator_factory(self)

    def __aiter__(self) -> AsyncOtariStream[_T]:
        return self

    async def __anext__(self) -> _T:
        return await self._iterator.__anext__()

    async def aclose(self) -> None:
        """Close the underlying response stream. Safe to call more than once."""
        close = getattr(self._iterator, "aclose", None)
        if close is not None:
            await close()

    async def __aenter__(self) -> AsyncOtariStream[_T]:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()
