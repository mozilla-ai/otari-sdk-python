"""Lost-response replay with ``Idempotency-Key`` against a real gateway and a fake provider.

Drives the SDK's public API through the shared replay fixture: a real Otari
gateway (Docker), a fake OpenAI-compatible provider that counts executions, and a
lossy proxy that forwards a request, lets the gateway answer (and bill and store)
it in full, then hangs up on the client without relaying a byte.

The test self-skips unless the fixture's environment is exported::

    export OTARI_FIXTURE_STATE_DIR=$(mktemp -d)
    <fixture>/fixture.sh up
    eval "$(<fixture>/fixture.sh env)"
    uv run --frozen pytest tests/integration/test_idempotency_replay.py -v
    <fixture>/fixture.sh down

Every assertion uses deltas of the fixture's counters and a fresh user per
test, so runs can repeat on one stack. The SDK never retries: each retry here is
the caller's, by hand, with the same params and key.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
import uuid
from typing import Any

import httpx
import pytest
import urllib3

from otari import (
    AsyncOtariClient,
    BatchNotCompleteError,
    CostReported,
    OtariClient,
    OtariError,
    OtariResponse,
    RequestOptions,
    Timeouts,
)

pytestmark = pytest.mark.integration

PROXY_URL = os.environ.get("OTARI_FIXTURE_PROXY_URL")
GATEWAY_URL = os.environ.get("OTARI_FIXTURE_GATEWAY_URL", "")
CONTROL_URL = os.environ.get("OTARI_FIXTURE_CONTROL_URL", "")
MASTER_KEY = os.environ.get("OTARI_FIXTURE_MASTER_KEY", "")
MODEL = os.environ.get("OTARI_FIXTURE_MODEL", "fake:fake-model")

ONE_CALL_SPEND = 0.00005  # 10 input tokens at $1/M plus 20 output tokens at $2/M
MAX_409_RETRIES = 10

if not PROXY_URL:
    pytest.skip(
        "OTARI_FIXTURE_PROXY_URL is not set; start the replay fixture to run these tests",
        allow_module_level=True,
    )

PROTOCOLS: dict[str, dict[str, Any]] = {
    "chat": {"method": "completion", "params": {"messages": [{"role": "user", "content": "say hi"}]}},
    "messages": {
        "method": "message",
        "params": {"messages": [{"role": "user", "content": "say hi"}], "max_tokens": 64},
    },
    "responses": {"method": "response", "params": {"input": "say hi"}},
}


# -- Fixture plumbing (plain HTTP, not the SDK under test) --------------------


def _control(path: str, body: dict[str, Any] | None = None) -> Any:
    if body is None:
        response = httpx.get(f"{CONTROL_URL}{path}", timeout=10)
    else:
        response = httpx.post(f"{CONTROL_URL}{path}", json=body, timeout=10)
    response.raise_for_status()
    return response.json()


def _admin(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    response = httpx.request(
        method,
        f"{GATEWAY_URL}{path}",
        json=body,
        headers={"Authorization": f"Bearer {MASTER_KEY}"},
        timeout=10,
    )
    response.raise_for_status()
    return response.json()


class Caller:
    """A fresh user and API key, so idempotency scope and usage are this test's alone."""

    def __init__(self, tag: str) -> None:
        self.user_id = f"sdk-python-{tag}-{uuid.uuid4().hex[:8]}"
        created = _admin("POST", "/api/v1/keys", {"user_id": self.user_id, "key_name": f"sdk-python {tag}"})
        self.api_key: str = created["key"]

    def client(self) -> OtariClient:
        return OtariClient(api_base=PROXY_URL, api_key=self.api_key)

    def async_client(self) -> AsyncOtariClient:
        return AsyncOtariClient(api_base=PROXY_URL, api_key=self.api_key)

    def usage_rows(self) -> int:
        return len(_admin("GET", f"/api/v1/users/{self.user_id}/usage?limit=1000"))

    def spend(self) -> float:
        return float(_admin("GET", f"/api/v1/users/{self.user_id}")["spend"])


def _call(client: Any, protocol: str, **extra: Any) -> Any:
    spec = PROTOCOLS[protocol]
    return getattr(client, spec["method"])(model=MODEL, **spec["params"], **extra)


def _retry_after(error: OtariError) -> float:
    headers = getattr(error.original_error, "headers", None) or {}
    value = next((v for k, v in dict(headers).items() if k.lower() == "retry-after"), "1")
    return min(float(value), 5.0)


def _retry_same_key(client: OtariClient, protocol: str, key: str) -> OtariResponse[Any]:
    """The documented caller recipe: same params, same key; wait out a 409. The SDK never does this."""
    for _ in range(MAX_409_RETRIES):
        try:
            return _call(client.with_response_metadata, protocol, idempotency_key=key)
        except OtariError as error:
            if error.status_code != 409:
                raise
            time.sleep(_retry_after(error))
    pytest.fail("still 409 after retries")


def _as_dict(data: Any) -> Any:
    to_dict = getattr(data, "to_dict", None)
    return to_dict() if callable(to_dict) else data


def _parse_like(data: Any, raw: dict[str, Any]) -> Any:
    """Parse the proxy-captured body with the same generated model the SDK used."""
    from_dict = getattr(type(data), "from_dict", None)
    return _as_dict(from_dict(raw)) if callable(from_dict) else raw


def _assert_replay_of(result: OtariResponse[Any], dropped: dict[str, Any]) -> None:
    raw = dropped["json"]
    assert result.idempotent_replayed is True, "Otari-Idempotent-Replayed missing: gateway idempotency is off"
    assert result.request_id == dropped["headers"]["otari-request-id"]
    assert _as_dict(result.data)["id"] == raw["id"]
    assert _as_dict(result.data) == _parse_like(result.data, raw)
    cost = result.metadata.cost
    assert isinstance(cost, CostReported)
    assert cost.cost_usd == raw["usage"]["cost_usd"]


def _assert_dropped(s0: dict[str, Any], s1: dict[str, Any], key: str) -> dict[str, Any]:
    assert s1["proxyRequests"] - s0["proxyRequests"] == 1, "the SDK made exactly one attempt"
    assert len(s1["drops"]) - len(s0["drops"]) == 1
    dropped: dict[str, Any] = s1["drops"][-1]
    assert dropped["status"] == 200, dropped.get("body")
    assert dropped["idempotencyKey"] == key
    assert dropped["headers"].get("otari-request-id")
    assert str(dropped["headers"].get("otari-idempotent-replayed", "")).lower() != "true"
    assert s1["providerHits"] - s0["providerHits"] == 1
    return dropped


def _assert_single_charge(caller: Caller, s0: dict[str, Any]) -> None:
    assert _control("/state")["providerHits"] - s0["providerHits"] == 1
    assert caller.usage_rows() == 1
    assert caller.spend() == pytest.approx(ONE_CALL_SPEND, abs=1e-12)


# -- Case A: lost response, single execution, single charge -------------------


@pytest.mark.parametrize("protocol", list(PROTOCOLS))
def test_lost_response_replays_once(protocol: str) -> None:
    caller = Caller(f"a-{protocol}")
    key = str(uuid.uuid4())
    s0 = _control("/state")
    _control("/drop-next", {"count": 1})

    with caller.client() as client:
        with pytest.raises(urllib3.exceptions.ProtocolError):
            _call(client, protocol, idempotency_key=key)
        dropped = _assert_dropped(s0, _control("/state"), key)

        second = _retry_same_key(client, protocol, key)
        _assert_replay_of(second, dropped)
        third = _retry_same_key(client, protocol, key)
        _assert_replay_of(third, dropped)

    _assert_single_charge(caller, s0)


def test_lost_response_replays_once_async() -> None:
    caller = Caller("a-async")
    key = str(uuid.uuid4())
    s0 = _control("/state")
    _control("/drop-next", {"count": 1})

    async def scenario() -> tuple[OtariResponse[Any], OtariResponse[Any]]:
        client = caller.async_client()
        try:
            with pytest.raises(urllib3.exceptions.ProtocolError):
                await _call(client, "chat", idempotency_key=key)
            second = await _call(client.with_response_metadata, "chat", idempotency_key=key)
            third = await _call(client.with_response_metadata, "chat", idempotency_key=key)
        finally:
            await client.close()
        return second, third

    second, third = asyncio.run(scenario())
    dropped = _control("/state")["drops"][len(s0["drops"])]
    assert dropped["idempotencyKey"] == key
    _assert_replay_of(second, dropped)
    _assert_replay_of(third, dropped)
    _assert_single_charge(caller, s0)


# -- Case C: same key, different request ---------------------------------------


@pytest.mark.parametrize("protocol", list(PROTOCOLS))
def test_key_reuse_with_changed_request_is_refused(protocol: str) -> None:
    caller = Caller(f"c-{protocol}")
    key = str(uuid.uuid4())
    spec = PROTOCOLS[protocol]
    with caller.client() as client:
        _call(client, protocol, idempotency_key=key)
        s0 = _control("/state")
        changed = {**spec["params"]}
        if "messages" in changed:
            changed["messages"] = [{"role": "user", "content": "something else"}]
        else:
            changed["input"] = "something else"
        with pytest.raises(OtariError) as caught:
            getattr(client, spec["method"])(model=MODEL, **changed, idempotency_key=key)
    # No gateway code distinguishes this 422, so the SDK keeps its status fallback.
    assert type(caught.value) is OtariError
    assert caught.value.status_code == 422
    assert caught.value.code is None
    assert _control("/state")["providerHits"] == s0["providerHits"]
    assert caller.usage_rows() == 1


# -- Case B: in flight ----------------------------------------------------------


def test_in_flight_conflict_then_replay() -> None:
    caller = Caller("b-chat")
    key = str(uuid.uuid4())
    s0 = _control("/state")
    first: dict[str, Any] = {}
    client = caller.client()

    def run_first() -> None:
        try:
            first["result"] = _call(client.with_response_metadata, "chat", idempotency_key=key)
        except Exception as error:
            first["error"] = error

    _control("/gate", {"closed": True})
    try:
        worker = threading.Thread(target=run_first)
        worker.start()
        deadline = time.monotonic() + 10
        while _control("/state")["providerHits"] - s0["providerHits"] < 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        # Bounded: a gateway that ignores the key would hold this call at the closed gate.
        with pytest.raises(OtariError) as caught:
            _call(client, "chat", idempotency_key=key, request_options=RequestOptions(timeout=Timeouts(total=10)))
    finally:
        _control("/gate", {"closed": False})
    worker.join(30)

    # No gateway code distinguishes this 409, so the SDK keeps its status fallback
    # (today a BatchNotCompleteError, documented in the README).
    assert isinstance(caught.value, BatchNotCompleteError)
    assert caught.value.status_code == 409
    assert caught.value.code is None
    assert _retry_after(caught.value) == 5
    assert "error" not in first, first.get("error")
    assert first["result"].idempotent_replayed is None
    third = _call(client.with_response_metadata, "chat", idempotency_key=key)
    assert third.idempotent_replayed is True
    assert third.request_id == first["result"].request_id
    assert _as_dict(third.data)["id"] == _as_dict(first["result"].data)["id"]
    client.close()
    _assert_single_charge(caller, s0)


# -- Case D: unkeyed control ----------------------------------------------------


def test_unkeyed_calls_execute_twice() -> None:
    """Shows the harness detects a double execution, so Case A's single charge is meaningful."""
    caller = Caller("d-chat")
    s0 = _control("/state")
    with caller.client() as client:
        a = _call(client.with_response_metadata, "chat")
        b = _call(client.with_response_metadata, "chat")
    assert a.idempotent_replayed is None
    assert b.idempotent_replayed is None
    assert _as_dict(a.data)["id"] != _as_dict(b.data)["id"]
    assert _control("/state")["providerHits"] - s0["providerHits"] == 2
    assert caller.usage_rows() == 2
