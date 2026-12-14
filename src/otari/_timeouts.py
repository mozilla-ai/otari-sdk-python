"""Explicit timeout knobs (:class:`Timeouts`) and their per-call resolution.

The SDK has two ways to bound a request, kept deliberately separate:

- The legacy ``timeout=<float>`` client option. It is handed to the raw
  ``httpx`` client only (streams, audio, files, MCP) and keeps exactly the
  behavior it always had. It never reaches the generated core.
- The explicit knobs in :class:`Timeouts`, set on the client
  (``timeout=Timeouts(...)``) and overridden per call
  (``request_options=RequestOptions(timeout=...)``). They apply to every
  transport, the generated core included, and raise
  :class:`~otari.errors.RequestTimeoutError` when they fire.

Every knob defaults to :data:`UNSET`, which inherits from the layer below
(per call -> client -> legacy ``timeout=`` for the raw ``httpx`` paths, or no
timeout for the generated core). ``None`` disables the knob.

:class:`TimeoutPlan` is the resolved view for one call. It translates the knobs
into each transport's own options (urllib3's ``_request_timeout``, an
``httpx.Timeout``, an ``asyncio.timeout`` scope) and maps the transport's
timeout exception back to :class:`~otari.errors.RequestTimeoutError` when, and
only when, an explicit knob is the timer that fired.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import httpx
import urllib3

from otari.errors import RequestTimeoutError, TimeoutPhase

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from httpx._client import UseClientDefault


class _Unset(enum.Enum):
    """Sentinel type for a knob that inherits from the layer below."""

    UNSET = "UNSET"

    def __repr__(self) -> str:
        return "UNSET"


UNSET: Final = _Unset.UNSET
"""Default of every :class:`Timeouts` field: inherit from the layer below."""

TimeoutValue = float | None | _Unset
"""A knob value: seconds (``> 0``), ``None`` (disabled) or :data:`UNSET` (inherit)."""

_FIELDS: Final = ("connect", "headers", "total", "idle")

UNBOUNDED_READ: Final = 1e9
"""Read bound (about 31 years) for a generated-core call with ``connect`` but no ``total``.

The generated methods validate ``_request_timeout`` as positive floats, so a
``(connect, None)`` pair cannot be expressed; this stands in for "no limit".
"""


def _check(name: str, value: object) -> None:
    if value is UNSET or value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"Timeouts.{name} must be a number of seconds, None or UNSET, not {type(value).__name__}"
        raise TypeError(msg)
    if not math.isfinite(value) or value <= 0:
        msg = f"Timeouts.{name} must be a positive, finite number of seconds (use None to disable), got {value!r}"
        raise ValueError(msg)


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class Timeouts:
    """Explicit, independent timeout knobs, in seconds.

    Each field defaults to :data:`UNSET` (inherit) and accepts a positive number
    of seconds or ``None`` (disabled). Zero, negative and non-finite values are
    rejected when the object is built.

    Attributes:
        connect: Establishing the TCP and TLS connection (every request).
        headers: Streaming requests: from sending the request until the
            response status and headers arrive. When unset it falls back to
            ``total``.
        total: Non-streaming requests: from sending the request until the body
            has been read. It never bounds a stream's body.
        idle: Streaming body: the longest gap between two received chunks of
            bytes. Keepalive comments and pings reset it, so set it above the
            gateway's keepalive interval (15 s by default; 60 s is a safe
            choice).
    """

    connect: TimeoutValue = UNSET
    headers: TimeoutValue = UNSET
    total: TimeoutValue = UNSET
    idle: TimeoutValue = UNSET

    def __post_init__(self) -> None:
        for name in _FIELDS:
            _check(name, getattr(self, name))

    def __repr__(self) -> str:
        parts = [f"{name}={getattr(self, name)!r}" for name in _FIELDS if getattr(self, name) is not UNSET]
        return f"Timeouts({', '.join(parts)})"

    @property
    def is_unset(self) -> bool:
        """Whether every field is :data:`UNSET`."""
        return all(getattr(self, name) is UNSET for name in _FIELDS)

    def merged(self, override: Timeouts) -> Timeouts:
        """Return these knobs with every field ``override`` sets taking precedence."""
        values = {
            name: getattr(self, name) if getattr(override, name) is UNSET else getattr(override, name)
            for name in _FIELDS
        }
        return Timeouts(**values)


DISABLED: Final = Timeouts(connect=None, headers=None, total=None, idle=None)


@dataclass(frozen=True, slots=True, kw_only=True)
class RequestOptions:
    """Per-call options, passed as ``request_options=`` to any client method.

    Attributes:
        timeout: :class:`Timeouts` overriding the client's knobs field by field
            (unset fields inherit), ``None`` to disable every SDK timeout for
            this call (the legacy ``timeout=`` included), or :data:`UNSET`
            (the default) to use the client's settings unchanged.
    """

    timeout: Timeouts | _Unset | None = UNSET

    def __post_init__(self) -> None:
        if self.timeout is not UNSET and self.timeout is not None and not isinstance(self.timeout, Timeouts):
            msg = f"RequestOptions.timeout must be a Timeouts, None or UNSET, not {type(self.timeout).__name__}"
            raise TypeError(msg)


@dataclass(frozen=True, slots=True)
class Budget:
    """One resolved timer: its duration, the phase it reports and where it came from."""

    value: float | None
    phase: TimeoutPhase
    explicit: bool
    """Set by an explicit knob (``True``) or inherited from the legacy ``timeout=`` (``False``)."""

    @property
    def armed(self) -> bool:
        """Whether this is an explicit knob with a duration (the only case that maps errors)."""
        return self.explicit and self.value is not None

    @property
    def message(self) -> str:
        """Fixed description of this timer firing (no request data)."""
        duration = "no limit" if self.value is None else f"{self.value:g}s"
        return f"the request timed out: {self.phase} timeout of {duration}"

    def error(self, cause: BaseException | None = None) -> RequestTimeoutError:
        """Build the :class:`RequestTimeoutError` this timer raises before a response is usable."""
        return RequestTimeoutError(
            self.message,
            phase=self.phase,
            timeout=self.value,
            original_error=cause if isinstance(cause, Exception) else None,
        )


def _number(value: TimeoutValue) -> float | None:
    return value if isinstance(value, (int, float)) else None


class TimeoutPlan:
    """The timeouts that apply to one call, translated for each transport."""

    __slots__ = ("_knobs", "_legacy")

    def __init__(self, legacy: httpx.Timeout, knobs: Timeouts) -> None:
        self._legacy = legacy
        self._knobs = knobs

    @classmethod
    def resolve(
        cls,
        legacy: httpx.Timeout,
        client_knobs: Timeouts,
        options: RequestOptions | None,
    ) -> TimeoutPlan:
        """Layer per-call ``options`` over the client's knobs."""
        if options is not None and not isinstance(options, RequestOptions):
            msg = f"request_options must be a RequestOptions, not {type(options).__name__}"
            raise TypeError(msg)
        knobs = client_knobs
        if options is not None and options.timeout is not UNSET:
            override = DISABLED if options.timeout is None else options.timeout
            knobs = knobs.merged(override)
        return cls(legacy, knobs)

    # -- Generated core (urllib3) ---------------------------------------------

    def core_request_timeout(self) -> float | tuple[float, float] | None:
        """Return the generated core's ``_request_timeout`` for this call.

        ``None`` (no timeout, exactly as before) unless ``connect`` or ``total``
        is set. With only ``total``, a float: urllib3 then spends one budget on
        connecting and reading the response headers. With ``connect``, a
        ``(connect, read)`` pair. The generated methods accept only positive
        floats, so the values are cast and a missing read bound becomes
        :data:`UNBOUNDED_READ`. Never zero, which urllib3 would treat as "no
        timeout".
        """
        connect = _number(self._knobs.connect)
        total = _number(self._knobs.total)
        if connect is not None:
            return (float(connect), UNBOUNDED_READ if total is None else float(total))
        return None if total is None else float(total)

    def core_error(self, exc: BaseException) -> RequestTimeoutError | None:
        """Map a urllib3 timeout from the generated core, or ``None`` to leave it alone."""
        reason: object = exc.reason if isinstance(exc, urllib3.exceptions.MaxRetryError) else exc
        connect = Budget(_number(self._knobs.connect), "connect", explicit=True)
        total = Budget(_number(self._knobs.total), "total", explicit=True)
        if isinstance(reason, urllib3.exceptions.ReadTimeoutError):
            # urllib3 also reports a stalled TLS handshake (bounded by the
            # connect timeout) as a read timeout; without a total, that is the
            # only timer that can have fired.
            budget = total if total.armed else connect
        elif isinstance(reason, urllib3.exceptions.ConnectTimeoutError) and not isinstance(
            reason, urllib3.exceptions.NewConnectionError
        ):
            budget = connect if connect.armed else total
        else:
            return None
        return budget.error(exc) if budget.armed else None

    # -- Raw httpx --------------------------------------------------------------

    def _main(self, *, stream: bool) -> Budget:
        """The budget that runs until the response is usable: headers (stream) or total."""
        if stream:
            value = self._knobs.headers if self._knobs.headers is not UNSET else self._knobs.total
            if value is not UNSET:
                return Budget(value, "headers", explicit=True)
            return Budget(self._legacy.read, "headers", explicit=False)
        if self._knobs.total is not UNSET:
            return Budget(self._knobs.total, "total", explicit=True)
        return Budget(self._legacy.read, "total", explicit=False)

    def _slots(self, *, stream: bool) -> dict[str, Budget]:
        main = self._main(stream=stream)
        if self._knobs.connect is not UNSET:
            connect = Budget(self._knobs.connect, "connect", explicit=True)
        elif main.explicit:
            connect = main
        else:
            connect = Budget(self._legacy.connect, "connect", explicit=False)
        pool = connect if connect.explicit else Budget(self._legacy.pool, "connect", explicit=False)
        if main.explicit:
            read = write = main
        else:
            read = main
            write = Budget(self._legacy.write, main.phase, explicit=False)
        return {"connect": connect, "read": read, "write": write, "pool": pool}

    def httpx_timeout(self, *, stream: bool) -> httpx.Timeout | UseClientDefault:
        """The ``timeout=`` for an httpx request: the client default (legacy) unless a knob is set."""
        if self._knobs.is_unset:
            return httpx.USE_CLIENT_DEFAULT
        slots = self._slots(stream=stream)
        return httpx.Timeout(
            connect=slots["connect"].value,
            read=slots["read"].value,
            write=slots["write"].value,
            pool=slots["pool"].value,
        )

    def httpx_error(self, exc: httpx.TimeoutException, *, stream: bool) -> RequestTimeoutError | None:
        """Map an httpx timeout raised before a usable response, or ``None`` to leave it alone."""
        if self._knobs.is_unset:
            return None
        slots = self._slots(stream=stream)
        if isinstance(exc, httpx.ConnectTimeout):
            budget = slots["connect"]
        elif isinstance(exc, httpx.PoolTimeout):
            budget = slots["pool"]
        elif isinstance(exc, httpx.WriteTimeout):
            budget = slots["write"]
        else:
            budget = slots["read"]
        return budget.error(exc) if budget.armed else None

    def idle_budget(self) -> Budget | None:
        """The read timeout for a stream's body, or ``None`` when no knob is set (legacy)."""
        if self._knobs.is_unset:
            return None
        if self._knobs.idle is not UNSET:
            return Budget(self._knobs.idle, "idle", explicit=True)
        return Budget(self._legacy.read, "idle", explicit=False)

    def arm_idle(self, response: httpx.Response) -> Budget | None:
        """Switch an open stream's read timeout from the headers budget to ``idle``.

        httpcore reads ``request.extensions["timeout"]["read"]`` again when it
        starts streaming the body, so changing it here applies to every socket
        read of the body (a byte-level idle timer: keepalive bytes reset it).
        ``tests/unit/test_deadlines.py`` pins this httpcore behavior.
        """
        budget = self.idle_budget()
        if budget is not None:
            timeouts = response.request.extensions.get("timeout")
            if isinstance(timeouts, dict):
                timeouts["read"] = budget.value
        return budget

    # -- asyncio wall clocks ----------------------------------------------------

    def total_budget(self) -> Budget | None:
        """The explicit ``total`` for a non-streaming call, if set to a duration."""
        budget = Budget(_number(self._knobs.total), "total", explicit=True)
        return budget if budget.armed else None

    def headers_budget(self) -> Budget | None:
        """The explicit ``headers`` (falling back to ``total``) for a stream, if set."""
        budget = self._main(stream=True)
        return budget if budget.armed else None


@contextlib.asynccontextmanager
async def deadline(budget: Budget | None) -> AsyncIterator[None]:
    """Bound the enclosed awaits by ``budget`` and raise its :class:`RequestTimeoutError`.

    A caller's own cancellation or ``asyncio.timeout`` is not ours: it
    propagates unchanged (asyncio's timeout scopes tell their cancellations
    apart, and the caller's source wins when both fire).
    """
    if budget is None or budget.value is None:
        yield
        return
    try:
        async with asyncio.timeout(budget.value) as scope:
            yield
    except TimeoutError as exc:
        if scope.expired() and not isinstance(exc, RequestTimeoutError):
            raise budget.error(exc) from exc
        raise
