"""Adapter between the shared SDK conformance pack and this SDK's public API.

The pack (``tests/conformance/pack/``, vendored byte-for-byte; see its README)
describes each case in abstract terms: a call to make (``case.call``) and the
outcome to expect (``case.expect``), with error kinds from ``kinds.json``. This
module is the Python half of that contract:

- :func:`run_sync` and :func:`run_async` make the call through
  :class:`otari.OtariClient` / :class:`otari.AsyncOtariClient` only (their
  ``with_response_metadata`` accessor, so request IDs come from the public
  response-metadata API), and record what happened as a :class:`Result`.
- :func:`native_kind` maps a raised exception to a ``kinds.json`` kind.
- :func:`check` compares a :class:`Result` with ``case.expect`` and returns the
  mismatches; :func:`evaluate` also tries the case's ``also_acceptable``
  allowances.

Nothing here imports the pack's own Python modules; the pack is data plus a
replay server that runs in a separate process.
"""

from __future__ import annotations

import copy
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

import otari.errors as otari_errors
from otari import AsyncOtariClient, OtariClient
from otari.errors import (
    AuthenticationError,
    BudgetExceededError,
    GatewayTimeoutError,
    InsufficientFundsError,
    ModelNotFoundError,
    OtariError,
    PermissionDeniedError,
    ProviderSetupError,
    RateLimitError,
    UpstreamProviderError,
)

HERE = Path(__file__).resolve().parent
PACK = HERE / "pack"
XFAIL_PATH = HERE / "xfail.json"
DIGEST_PIN_PATH = HERE / "PACK_DIGEST"

CALL_TOKEN = "{{call}}"  # noqa: S105 - placeholder in fixture request IDs, not a secret
XFAIL_REASONS = frozenset({"unsupported", "p0-pending"})
MESSAGES_MAX_TOKENS = 16
ENV_VARS_TO_CLEAR = ("OTARI_API_KEY", "OTARI_AI_TOKEN", "OTARI_API_BASE", "OTARI_ADMIN_KEY")

# Streams surface an in-stream failure (error frame, truncated body) as one
# exception type, added by the streaming terminal rules work (item 2). Looked up
# by name so this harness runs on SDK versions that predate it; there, the
# stream cases are expected failures in xfail.json.
STREAMING_ERROR: type[Exception] | None = getattr(otari_errors, "StreamingError", None)

# Most specific first: BudgetExceededError is a PermissionDeniedError.
_KIND_BY_TYPE: tuple[tuple[str, type[Exception]], ...] = (
    ("budget_exceeded", BudgetExceededError),
    ("permission_denied", PermissionDeniedError),
    ("authentication", AuthenticationError),
    ("provider_setup", ProviderSetupError),
    ("model_not_found", ModelNotFoundError),
    ("insufficient_funds", InsufficientFundsError),
    ("rate_limit", RateLimitError),
    ("provider_error", UpstreamProviderError),
    ("timeout", GatewayTimeoutError),
)

# Kinds this SDK reports through another kind's type. Python raises one
# StreamingError for both an error frame and a truncated body.
_SHARED_KINDS = {"stream_truncated": "stream_error"}

_TERMINAL_EVENTS = {
    "responses": frozenset({"response.completed", "response.incomplete", "response.failed"}),
    "messages": frozenset({"message_stop"}),
}

_MISSING = object()

# also_acceptable matches seen this session, printed by conftest's terminal summary.
ALLOWANCES_USED: list[str] = []


# -- Pack data ---------------------------------------------------------------


def load_cases() -> dict[str, dict[str, Any]]:
    """Return every ``cases/*/case.json`` keyed by case id."""
    cases: dict[str, dict[str, Any]] = {}
    for path in sorted((PACK / "cases").glob("*/case.json")):
        case = json.loads(path.read_bytes().decode("utf-8"))
        cases[case["id"]] = case
    return cases


def load_kinds() -> dict[str, dict[str, Any]]:
    kinds: dict[str, dict[str, Any]] = json.loads((PACK / "kinds.json").read_bytes().decode("utf-8"))["kinds"]
    return kinds


def load_xfail() -> dict[str, dict[str, str]]:
    xfail: dict[str, dict[str, str]] = json.loads(XFAIL_PATH.read_text(encoding="utf-8"))
    return xfail


def expand(value: Any, call_no: int) -> Any:
    """Replace ``{{call}}`` in a fixture string with the 1-based call number."""
    if isinstance(value, str):
        return value.replace(CALL_TOKEN, str(call_no))
    return value


# -- Kinds -------------------------------------------------------------------


def is_deadline(exc: BaseException | None) -> bool:
    """Return whether ``exc`` is the client-side deadline (the ``timeout=`` option) firing."""
    if isinstance(exc, httpx.TimeoutException):
        return True
    return isinstance(exc, OtariError) and isinstance(exc.original_error, httpx.TimeoutException)


def native_kind(exc: BaseException | None) -> str | None:
    """Map an exception this SDK raised to the most specific ``kinds.json`` kind."""
    if exc is None:
        return None
    if is_deadline(exc):
        return "timeout"
    if STREAMING_ERROR is not None and isinstance(exc, STREAMING_ERROR):
        return "stream_error"
    for kind, cls in _KIND_BY_TYPE:
        if isinstance(exc, cls):
            return kind
    if isinstance(exc, OtariError):
        # 400/422 have no subclass: the base OtariError carries the status.
        if exc.status_code in (400, 422):
            return "invalid_request"
        return "api_error"
    return None


def satisfies(exc: BaseException | None, kind: str, kinds: dict[str, dict[str, Any]]) -> bool:
    """Return whether ``exc`` is ``kind`` here, including through a parent kind."""
    actual = native_kind(exc)
    if actual is None:
        return False
    expected = _SHARED_KINDS.get(kind, kind)
    while actual is not None:
        if actual == expected:
            return True
        actual = kinds.get(actual, {}).get("parent")
    return False


# -- Running a case ----------------------------------------------------------


@dataclass
class Result:
    """What one SDK call did, in the pack's vocabulary."""

    outcome: str
    """ok, http_error, stream_error, timeout, cancelled, or unexpected."""
    error: BaseException | None = None
    text: str | None = None
    """Non-stream reply text."""
    stream_text: str = ""
    events: int = 0
    """Items the stream yielded before it ended, failed or was cancelled."""
    terminal: str | None = None
    usage: dict[str, Any] | None = None
    request_id: str | None = None
    yielded_after_error: bool = False
    elapsed_ms: float = 0.0
    """Time the cancel (or the call, for a deadline) took to return."""
    notes: list[str] = field(default_factory=list)


def outcome_of(exc: BaseException) -> str:
    """Classify a raised exception into a pack outcome."""
    if is_deadline(exc):
        return "timeout"
    if isinstance(exc, OtariError):
        # An HTTP error carries the status; an in-stream failure (after a 200) does not.
        return "http_error" if exc.status_code is not None else "stream_error"
    return "unexpected"


def _plain(value: Any) -> Any:
    to_dict = getattr(value, "to_dict", None)
    return to_dict() if callable(to_dict) else value


def _usage_dict(value: Any) -> dict[str, Any] | None:
    usage = _plain(value)
    if not isinstance(usage, dict):
        return None
    return {k: v for k, v in usage.items() if v is not None}


class _StreamRecorder:
    """Collect text deltas, the protocol terminal and usage from yielded items."""

    def __init__(self, api: str) -> None:
        self.api = api
        self.text: list[str] = []
        self.deltas = 0
        self.events = 0
        self.terminal: str | None = None
        self.usage: dict[str, Any] | None = None

    def add(self, item: Any) -> None:
        self.events += 1
        before = len(self.text)
        if self.api == "chat":
            for choice in item.choices or []:
                content = choice.delta.content if choice.delta is not None else None
                if content:
                    self.text.append(content)
            if item.usage is not None:
                self.usage = _usage_dict(item.usage)
        else:
            name = item.get("type") if isinstance(item, dict) else None
            if self.api == "responses":
                if name == "response.output_text.delta":
                    self.text.append(item.get("delta", ""))
                if name in _TERMINAL_EVENTS["responses"]:
                    self.usage = _usage_dict((item.get("response") or {}).get("usage"))
            elif name == "content_block_delta":
                self.text.append((item.get("delta") or {}).get("text", ""))
            elif name == "message_delta" and item.get("usage"):
                self.usage = _usage_dict(item["usage"])
            if name in _TERMINAL_EVENTS[self.api]:
                self.terminal = name
        if len(self.text) > before:
            self.deltas += 1

    def result(self, outcome: str, **kwargs: Any) -> Result:
        return Result(
            outcome=outcome,
            stream_text="".join(self.text),
            events=self.events,
            terminal=self.terminal,
            usage=self.usage,
            **kwargs,
        )


def _client_kwargs(case: dict[str, Any], base_url: str) -> dict[str, Any]:
    call = case["call"]
    kwargs: dict[str, Any] = {"api_base": base_url}
    if call["auth"] == "platform":
        kwargs["platform_token"] = call["credential"]
    else:
        kwargs["api_key"] = call["credential"]
    deadline_ms = (call.get("cancel") or {}).get("deadline_ms")
    if deadline_ms is not None:
        kwargs["timeout"] = deadline_ms / 1000.0
    # max_retries: the SDK has no retry option and does not retry on an HTTP
    # status; the test asserts the server saw exactly one request per call.
    return kwargs


def _call_kwargs(case: dict[str, Any]) -> dict[str, Any]:
    call = case["call"]
    kwargs: dict[str, Any] = {"model": call["model"], "stream": call["stream"]}
    if call["api"] == "responses":
        kwargs["input"] = call["input"]
    else:
        kwargs["messages"] = [{"role": "user", "content": call["input"]}]
    if call["api"] == "messages":
        kwargs["max_tokens"] = MESSAGES_MAX_TOKENS
    return kwargs


def _method(meta: Any, api: str) -> Any:
    return {"chat": meta.completion, "responses": meta.response, "messages": meta.message}[api]


def response_text(api: str, data: Any) -> str | None:
    """Return the reply text of a non-stream response."""
    body = _plain(data)
    if not isinstance(body, dict):
        return None
    if api == "chat":
        return body["choices"][0]["message"]["content"]  # type: ignore[no-any-return]
    if api == "messages":
        return "".join(block.get("text", "") for block in body.get("content") or [])
    parts = [
        content.get("text", "")
        for item in body.get("output") or []
        for content in item.get("content") or []
        if content.get("type") == "output_text"
    ]
    return "".join(parts)


def run_sync(case: dict[str, Any], base_url: str) -> Result:
    """Make ``case.call`` through :class:`OtariClient` and record the result."""
    call = case["call"]
    cancel = call.get("cancel") or {}
    with OtariClient(**_client_kwargs(case, base_url)) as client:
        method = _method(client.with_response_metadata, call["api"])
        started = time.monotonic()
        if not call["stream"]:
            try:
                response = method(**_call_kwargs(case))
            except Exception as exc:  # every outcome is recorded, then asserted
                return Result(outcome_of(exc), error=exc, request_id=getattr(exc, "request_id", None))
            return Result("ok", text=response_text(call["api"], response.data), request_id=response.request_id)

        stream = method(**_call_kwargs(case))
        recorder = _StreamRecorder(call["api"])
        try:
            for item in stream:
                recorder.add(item)
                if "after_events" in cancel and recorder.deltas >= cancel["after_events"]:
                    cancel_started = time.monotonic()
                    stream.close()
                    elapsed = (time.monotonic() - cancel_started) * 1000
                    return recorder.result("cancelled", request_id=stream.request_id, elapsed_ms=elapsed)
        except Exception as exc:  # every outcome is recorded, then asserted
            elapsed = (time.monotonic() - started) * 1000
            after = _sync_yields_after_error(stream)
            return recorder.result(
                outcome_of(exc),
                error=exc,
                request_id=stream.request_id if stream.request_id is not None else getattr(exc, "request_id", None),
                yielded_after_error=after,
                elapsed_ms=elapsed,
            )
        return recorder.result("ok", request_id=stream.request_id)


def _sync_yields_after_error(stream: Any) -> bool:
    try:
        next(stream)
    except StopIteration:
        return False
    except Exception:  # a second error is still nothing yielded
        return False
    return True


async def run_async(case: dict[str, Any], base_url: str) -> Result:
    """Make ``case.call`` through :class:`AsyncOtariClient` and record the result."""
    call = case["call"]
    cancel = call.get("cancel") or {}
    async with AsyncOtariClient(**_client_kwargs(case, base_url)) as client:
        method = _method(client.with_response_metadata, call["api"])
        started = time.monotonic()
        if not call["stream"]:
            try:
                response = await method(**_call_kwargs(case))
            except Exception as exc:  # every outcome is recorded, then asserted
                return Result(outcome_of(exc), error=exc, request_id=getattr(exc, "request_id", None))
            return Result("ok", text=response_text(call["api"], response.data), request_id=response.request_id)

        stream = await method(**_call_kwargs(case))
        recorder = _StreamRecorder(call["api"])
        try:
            async for item in stream:
                recorder.add(item)
                if "after_events" in cancel and recorder.deltas >= cancel["after_events"]:
                    cancel_started = time.monotonic()
                    await stream.aclose()
                    elapsed = (time.monotonic() - cancel_started) * 1000
                    return recorder.result("cancelled", request_id=stream.request_id, elapsed_ms=elapsed)
        except Exception as exc:  # every outcome is recorded, then asserted
            elapsed = (time.monotonic() - started) * 1000
            after = await _async_yields_after_error(stream)
            return recorder.result(
                outcome_of(exc),
                error=exc,
                request_id=stream.request_id if stream.request_id is not None else getattr(exc, "request_id", None),
                yielded_after_error=after,
                elapsed_ms=elapsed,
            )
        return recorder.result("ok", request_id=stream.request_id)


async def _async_yields_after_error(stream: Any) -> bool:
    try:
        await stream.__anext__()
    except StopAsyncIteration:
        return False
    except Exception:  # a second error is still nothing yielded
        return False
    return True


# -- Asserting expect --------------------------------------------------------


def _outcome_matches(want: str, result: Result) -> bool:
    if want == "http_error":
        # For a stream, the typed error must come before any chunk.
        return result.outcome == "http_error" and result.events == 0
    if want == "stream_truncated":
        # Python reports truncation with the same exception as an error frame.
        return result.outcome == "stream_error"
    return result.outcome == want


def _describe(result: Result) -> str:
    err = result.error
    err_desc = "none" if err is None else f"{type(err).__name__}(status={getattr(err, 'status_code', None)})"
    return f"outcome={result.outcome} error={err_desc} events={result.events} text={result.stream_text!r}"


def _check_error(
    exp_error: dict[str, Any], result: Result, kinds: dict[str, dict[str, Any]], call_no: int
) -> list[str]:
    problems: list[str] = []
    err = result.error
    kind = exp_error.get("kind")
    if kind is not None and not satisfies(err, kind, kinds):
        problems.append(f"error.kind: want {kind}, got {native_kind(err)} ({type(err).__name__})")
    parent = kinds.get(kind or "", {}).get("parent")
    if parent is not None and not satisfies(err, parent, kinds):
        problems.append(f"error.kind: {kind} must also satisfy {parent}")
    fields = {
        "code": getattr(err, "code", None),
        "status": getattr(err, "status_code", None),
        "request_id": getattr(err, "request_id", None),
        "budget_scope": getattr(err, "budget_scope", None),
    }
    for name, actual in fields.items():
        if name in exp_error and expand(exp_error[name], call_no) != actual:
            problems.append(f"error.{name}: want {expand(exp_error[name], call_no)!r}, got {actual!r}")
    if "retry_after_s" in exp_error:
        raw = getattr(err, "retry_after", None)
        actual_retry: Any = int(raw) if isinstance(raw, str) and raw.strip().isdigit() else raw
        if exp_error["retry_after_s"] != actual_retry:
            problems.append(f"error.retry_after_s: want {exp_error['retry_after_s']!r}, got {raw!r}")
    if exp_error.get("provider") is not None:
        provider = getattr(err, "provider", _MISSING)
        if provider is _MISSING:
            result.notes.append("error.provider not exposed by this SDK; not compared")
        elif provider != exp_error["provider"]:
            problems.append(f"error.provider: want {exp_error['provider']!r}, got {provider!r}")
    return problems


def _check_stream(exp_stream: dict[str, Any], result: Result, api: str) -> list[str]:
    problems: list[str] = []
    if "text" in exp_stream and exp_stream["text"] != result.stream_text:
        problems.append(f"stream.text: want {exp_stream['text']!r}, got {result.stream_text!r}")
    if "terminal" in exp_stream:
        if api in _TERMINAL_EVENTS:
            if exp_stream["terminal"] != result.terminal:
                problems.append(f"stream.terminal: want {exp_stream['terminal']!r}, got {result.terminal!r}")
        else:
            # Chat yields chunks only; [DONE] and the EOF ending are not surfaced.
            result.notes.append("stream.terminal not surfaced for chat; not compared")
    if "usage" in exp_stream and exp_stream["usage"] != result.usage:
        problems.append(f"stream.usage: want {exp_stream['usage']!r}, got {result.usage!r}")
    return problems


def check(
    case: dict[str, Any],
    expect: dict[str, Any],
    result: Result,
    observed: dict[str, Any],
    kinds: dict[str, dict[str, Any]],
    *,
    calls: int = 1,
) -> list[str]:
    """Return every way ``result`` and the server's ``observed`` record differ from ``expect``."""
    problems: list[str] = []
    if observed.get("mismatches"):
        problems.append(f"server conformance_mismatch: {observed['mismatches']}")
    if observed.get("requests") != calls:
        problems.append(f"server saw {observed.get('requests')} requests, want {calls} (no retries)")

    want = expect["outcome"]
    if not _outcome_matches(want, result):
        problems.append(f"outcome: want {want}, got {_describe(result)}")
        return problems

    if "request_id" in expect and expand(expect["request_id"], calls) != result.request_id:
        problems.append(f"request_id: want {expand(expect['request_id'], calls)!r}, got {result.request_id!r}")
    if "text" in expect and expect["text"] != result.text:
        problems.append(f"text: want {expect['text']!r}, got {result.text!r}")
    if "stream" in expect:
        problems.extend(_check_stream(expect["stream"], result, case["call"]["api"]))
    if want in ("http_error", "stream_error", "stream_truncated", "timeout") and "error" in expect:
        problems.extend(_check_error(expect["error"], result, kinds, calls))
    if want == "timeout" and native_kind(result.error) != "timeout":
        problems.append(f"error.kind: want timeout, got {native_kind(result.error)}")
    if want in ("stream_error", "stream_truncated") and result.yielded_after_error:
        problems.append("stream yielded an item after its error")

    if case["contract"] == "cancellation":
        within = expect.get("client_returns_within_ms")
        if within is not None and result.elapsed_ms > within:
            problems.append(f"cancel took {result.elapsed_ms:.0f} ms, bound {within} ms")
        if not observed.get("disconnected"):
            problems.append("server did not observe the client disconnect")
        if observed.get("completed"):
            problems.append(f"server completed the response {observed['completed']} times; want 0")
    return problems


def _with_allowance(expect: dict[str, Any], allowance: dict[str, Any]) -> dict[str, Any]:
    alt = copy.deepcopy(expect)
    alt.pop("also_acceptable", None)
    for key, value in allowance.items():
        if key == "reason":
            continue
        target = alt
        *parents, leaf = key.split(".")
        for part in parents:
            target = target.setdefault(part, {})
        target[leaf] = value
    return alt


def evaluate(
    case: dict[str, Any],
    result: Result,
    observed: dict[str, Any],
    kinds: dict[str, dict[str, Any]],
    *,
    calls: int = 1,
) -> tuple[list[str], str | None]:
    """Check ``case.expect``, then each ``also_acceptable`` allowance.

    Returns the primary mismatches (empty on a match or an allowed match) and
    the reason of the allowance that matched, if one did.
    """
    problems = check(case, case["expect"], result, observed, kinds, calls=calls)
    if not problems:
        return [], None
    for allowance in case["expect"].get("also_acceptable", []):
        if not check(case, _with_allowance(case["expect"], allowance), result, observed, kinds, calls=calls):
            return [], allowance["reason"]
    return problems, None
