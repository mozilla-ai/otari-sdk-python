"""Code-first classification of gateway HTTP errors.

The gateway marks refusals a caller is expected to act on with a stable code
(``Otari-Error-Code`` header and ``code`` in the body). These tests pin the
classification order (redirect, unsupported moderation, known code, status),
the structured ``code``/``request_id`` fields, and that both clients and both
auth modes, plus the streaming shim, go through the same mapping.
"""

from __future__ import annotations

import json
import pickle
from typing import Any

import httpx
import pytest
import respx

from otari import (
    AsyncOtariClient,
    AuthenticationError,
    BudgetExceededError,
    GatewayTimeoutError,
    InsufficientFundsError,
    ModelNotFoundError,
    OtariClient,
    OtariError,
    PermissionDeniedError,
    ProviderSetupError,
    RateLimitError,
    UnsupportedCapabilityError,
    UpstreamProviderError,
)
from otari._base import extract_error_code, map_api_exception
from otari._client.exceptions import ApiException

API_BASE = "http://localhost:8000"
MESSAGES = [{"role": "user", "content": "Hi"}]
CREDENTIALS = pytest.mark.parametrize(
    "credentials",
    [{"platform_token": "tk_test"}, {"api_key": "vk"}],
    ids=["platform", "self-hosted"],
)

BUDGET_DETAIL = "Budget for api_token has exceeded budget limit"
BUDGET_HEADERS = {
    "Otari-Error-Code": "budget_exceeded",
    "Otari-Budget-Scope": "api_token",
    "Retry-After": "86400",
    "Otari-Request-ID": "req-budget-1",
}


def _api_exception(status: int, body: Any = None, headers: dict[str, str] | None = None) -> ApiException:
    exc = ApiException(
        status=status,
        reason="err",
        body=json.dumps(body) if isinstance(body, (dict, list)) else body,
    )
    exc.headers = headers or {}
    return exc


def _map(status: int, body: Any = None, headers: dict[str, str] | None = None) -> OtariError:
    return map_api_exception(_api_exception(status, body, headers))


# ---------------------------------------------------------------------------
# Code extraction
# ---------------------------------------------------------------------------


class TestExtractErrorCode:
    def test_header_first(self) -> None:
        assert extract_error_code({"Otari-Error-Code": "rate_limited"}, {"code": "budget_exceeded"}) == "rate_limited"

    def test_header_lookup_is_case_insensitive(self) -> None:
        assert extract_error_code({"otari-error-code": "rate_limited"}, None) == "rate_limited"

    def test_top_level_body_code(self) -> None:
        assert extract_error_code({}, {"detail": "x", "code": "model_not_allowed"}) == "model_not_allowed"

    def test_messages_envelope_top_level_code(self) -> None:
        body = {"type": "error", "error": {"type": "permission_error", "message": "x"}, "code": "budget_exceeded"}
        assert extract_error_code({}, body) == "budget_exceeded"

    def test_detail_object_code(self) -> None:
        body = {"detail": {"message": "blocked", "code": "guardrail_violation", "guardrails": []}}
        assert extract_error_code({}, body) == "guardrail_violation"

    def test_top_level_code_beats_detail_code(self) -> None:
        body = {"detail": {"code": "guardrail_violation"}, "code": "user_blocked"}
        assert extract_error_code({}, body) == "user_blocked"

    def test_nested_openai_error_code_is_not_read(self) -> None:
        assert extract_error_code({}, {"error": {"message": "x", "code": "rate_limited"}}) is None

    def test_trims_whitespace(self) -> None:
        assert extract_error_code({"Otari-Error-Code": "  rate_limited \t"}, None) == "rate_limited"

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "Budget_Exceeded",
            "1abc",
            "budget-exceeded",
            "budget exceeded",
            "a" * 65,
            "rate_limited, budget_exceeded",
        ],
    )
    def test_malformed_header_falls_through_to_body(self, value: str) -> None:
        assert extract_error_code({"Otari-Error-Code": value}, {"code": "user_blocked"}) == "user_blocked"

    @pytest.mark.parametrize("value", [400, None, ["budget_exceeded"], "BAD", "x" * 100])
    def test_malformed_body_code_is_absent(self, value: Any) -> None:
        assert extract_error_code({}, {"detail": "x", "code": value}) is None

    def test_longest_valid_code(self) -> None:
        code = "a" + "b" * 63
        assert extract_error_code({}, {"code": code}) == code


# ---------------------------------------------------------------------------
# map_api_exception: classification table
# ---------------------------------------------------------------------------


class TestCodeTable:
    def test_budget_exceeded_header_and_body(self) -> None:
        err = _map(403, {"detail": BUDGET_DETAIL, "code": "budget_exceeded"}, BUDGET_HEADERS)
        assert isinstance(err, BudgetExceededError)
        assert isinstance(err, PermissionDeniedError)
        assert not isinstance(err, AuthenticationError)
        assert err.status_code == 403
        assert err.code == "budget_exceeded"
        assert err.budget_scope == "api_token"
        assert err.retry_after == "86400"
        assert err.request_id == "req-budget-1"
        assert err.end_user is None
        assert err.end_user_budget is None
        assert err.message == BUDGET_DETAIL

    def test_budget_exceeded_body_only(self) -> None:
        err = _map(403, {"detail": BUDGET_DETAIL, "code": "budget_exceeded"})
        assert isinstance(err, BudgetExceededError)
        assert err.code == "budget_exceeded"
        assert err.budget_scope is None
        assert err.retry_after is None
        assert err.request_id is None

    def test_budget_exceeded_messages_envelope(self) -> None:
        body = {
            "type": "error",
            "error": {"type": "permission_error", "message": BUDGET_DETAIL},
            "code": "budget_exceeded",
            "end_user": "alice",
        }
        headers = {
            "Otari-Budget-Scope": "user",
            "Otari-End-User-Budget": "budget-123",
            "Otari-Request-ID": "req-msg",
        }
        err = _map(403, body, headers)
        assert isinstance(err, BudgetExceededError)
        assert err.message == BUDGET_DETAIL
        assert err.budget_scope == "user"
        assert err.end_user == "alice"
        assert err.end_user_budget == "budget-123"
        assert err.request_id == "req-msg"

    def test_malformed_budget_scope_is_dropped(self) -> None:
        err = _map(403, {"detail": "x", "code": "budget_exceeded"}, {"Otari-Budget-Scope": "Org Wide!"})
        assert isinstance(err, BudgetExceededError)
        assert err.budget_scope is None

    @pytest.mark.parametrize(
        "code",
        [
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
        ],
    )
    def test_permission_denied_codes(self, code: str) -> None:
        err = _map(403, {"detail": "refused", "code": code}, {"Otari-Request-ID": "req-1"})
        assert type(err) is PermissionDeniedError
        assert not isinstance(err, AuthenticationError)
        assert err.code == code
        assert err.request_id == "req-1"
        assert err.message == "refused"

    def test_user_blocked_carries_end_user(self) -> None:
        err = _map(403, {"detail": "End user 'alice' is blocked", "code": "user_blocked", "end_user": "alice"})
        assert isinstance(err, PermissionDeniedError)
        assert err.end_user == "alice"

    @pytest.mark.parametrize(
        "code", ["provider_not_configured", "provider_credential_rejected", "guardrail_not_configured"]
    )
    def test_provider_setup_codes(self, code: str) -> None:
        err = _map(424, {"detail": "fix the provider", "code": code}, {"Otari-Error-Code": code})
        assert type(err) is ProviderSetupError
        assert err.code == code
        assert err.status_code == 424

    def test_424_without_code_is_provider_setup(self) -> None:
        err = _map(424, {"detail": "setup"})
        assert type(err) is ProviderSetupError
        assert err.code is None

    @pytest.mark.parametrize("code", ["rate_limited", "upstream_rate_limited"])
    def test_rate_limit_codes(self, code: str) -> None:
        err = _map(429, {"detail": "slow down", "code": code}, {"Otari-Error-Code": code, "Retry-After": "7"})
        assert isinstance(err, RateLimitError)
        assert err.code == code
        assert err.retry_after == "7"

    @pytest.mark.parametrize("code", ["insufficient_funds", "pricing_required"])
    def test_insufficient_funds_codes(self, code: str) -> None:
        err = _map(402, {"detail": "pay", "code": code})
        assert type(err) is InsufficientFundsError
        assert err.code == code

    def test_invalid_model_on_400_is_model_not_found(self) -> None:
        err = _map(400, {"detail": "no such model", "code": "invalid_model"})
        assert type(err) is ModelNotFoundError
        assert err.code == "invalid_model"
        assert err.status_code == 400

    def test_model_not_found_code(self) -> None:
        err = _map(404, {"detail": "no such model", "code": "model_not_found"})
        assert type(err) is ModelNotFoundError
        assert err.code == "model_not_found"

    def test_context_length_exceeded_falls_back_to_status(self) -> None:
        err = _map(400, {"detail": "too long", "code": "context_length_exceeded"})
        assert type(err) is OtariError
        assert err.code == "context_length_exceeded"

    def test_header_wins_over_body(self) -> None:
        err = _map(
            403,
            {"detail": "x", "code": "model_not_allowed"},
            {"Otari-Error-Code": "budget_exceeded"},
        )
        assert isinstance(err, BudgetExceededError)
        assert err.code == "budget_exceeded"

    def test_malformed_header_code_uses_body(self) -> None:
        err = _map(403, {"detail": "x", "code": "model_not_allowed"}, {"Otari-Error-Code": "NOT A CODE"})
        assert type(err) is PermissionDeniedError
        assert err.code == "model_not_allowed"


class TestStatusFallback:
    def test_401_without_code(self) -> None:
        err = _map(401, {"detail": "Invalid API key"})
        assert type(err) is AuthenticationError
        assert err.code is None
        assert err.request_id is None

    def test_403_without_code_stays_authentication(self) -> None:
        err = _map(403, {"detail": "forbidden"}, {"Otari-Request-ID": "req-403"})
        assert type(err) is AuthenticationError
        assert err.code is None
        assert err.request_id == "req-403"

    @pytest.mark.parametrize(
        ("status", "expected"),
        [(400, OtariError), (403, AuthenticationError)],
    )
    def test_unknown_code_falls_back_with_code_preserved(self, status: int, expected: type[OtariError]) -> None:
        err = _map(status, {"detail": "x", "code": "future_thing"})
        assert type(err) is expected
        assert err.code == "future_thing"
        assert err.message == "x"

    def test_unknown_header_code_on_429_still_rate_limit(self) -> None:
        err = _map(429, {"detail": "x"}, {"Otari-Error-Code": "future_limit", "Retry-After": "3"})
        assert type(err) is RateLimitError
        assert err.code == "future_limit"
        assert err.retry_after == "3"

    def test_504_html_proxy_page(self) -> None:
        html = "<html><body><h1>504 Gateway Time-out</h1></body></html>"
        err = _map(504, html)
        assert type(err) is GatewayTimeoutError
        assert err.code is None
        assert err.request_id is None

    def test_502_with_code_preserved(self) -> None:
        err = _map(502, {"detail": "no choices", "code": "provider_error"})
        assert type(err) is UpstreamProviderError
        assert err.code == "provider_error"

    def test_unsupported_moderation_precedes_codes(self) -> None:
        err = _map(
            400,
            {"detail": "Provider anthropic does not support moderation", "code": "model_not_allowed"},
        )
        assert type(err) is UnsupportedCapabilityError
        assert err.code == "model_not_allowed"

    def test_attempt_id_still_in_message(self) -> None:
        err = _map(
            403,
            {"detail": "refused", "code": "model_not_allowed"},
            {"Otari-Attempt-ID": "att-1", "Otari-Request-ID": "req-1"},
        )
        assert err.message == "refused (attempt_id=att-1)"
        assert "req-1" not in str(err)


class TestRequestId:
    def test_valid_request_id(self) -> None:
        assert _map(500, {"detail": "x"}, {"Otari-Request-ID": "req_01HX-abc.def"}).request_id == "req_01HX-abc.def"

    def test_case_insensitive_header(self) -> None:
        assert _map(500, {"detail": "x"}, {"otari-request-id": "abc"}).request_id == "abc"

    def test_max_length_accepted(self) -> None:
        value = "r" * 128
        assert _map(500, {"detail": "x"}, {"Otari-Request-ID": value}).request_id == value

    @pytest.mark.parametrize("value", ["", "r" * 129, "has space", "tab\tinside", "café", "nul\x00"])
    def test_malformed_request_id_is_dropped(self, value: str) -> None:
        assert _map(500, {"detail": "x"}, {"Otari-Request-ID": value}).request_id is None


class TestErrorFields:
    def test_base_defaults_are_none(self) -> None:
        err = OtariError("x")
        assert err.code is None
        assert err.request_id is None

    def test_subclass_accepts_fields(self) -> None:
        err = RateLimitError("x", retry_after="1", code="rate_limited", request_id="r")
        assert (err.code, err.request_id, err.retry_after) == ("rate_limited", "r", "1")

    def test_new_class_defaults(self) -> None:
        assert PermissionDeniedError().message == "The gateway refused the request"
        assert BudgetExceededError().message == "Budget exceeded"
        assert ProviderSetupError().message == "The gateway is not set up to serve this request"

    def test_str_unchanged(self) -> None:
        err = BudgetExceededError("over", provider_name="gateway", code="budget_exceeded", request_id="r")
        assert str(err) == "[gateway] over"

    def test_budget_error_pickles(self) -> None:
        err = BudgetExceededError(
            "over",
            status_code=403,
            provider_name="gateway",
            code="budget_exceeded",
            request_id="r",
            budget_scope="user",
            retry_after="5",
            end_user="alice",
            end_user_budget="b1",
        )
        restored = pickle.loads(pickle.dumps(err))  # noqa: S301
        assert type(restored) is BudgetExceededError
        assert str(restored) == str(err)
        assert (restored.code, restored.request_id, restored.budget_scope, restored.end_user) == (
            "budget_exceeded",
            "r",
            "user",
            "alice",
        )


# ---------------------------------------------------------------------------
# Through the clients (sync + async, both auth modes)
# ---------------------------------------------------------------------------


class TestSyncClient:
    @CREDENTIALS
    def test_budget_exceeded(self, mock_rest: Any, credentials: dict[str, str]) -> None:
        mock_rest(status=403, body={"detail": BUDGET_DETAIL, "code": "budget_exceeded"}, headers=BUDGET_HEADERS)
        client = OtariClient(api_base=API_BASE, **credentials)
        with pytest.raises(BudgetExceededError) as exc_info:
            client.completion(model="m", messages=MESSAGES)
        err = exc_info.value
        assert not isinstance(err, AuthenticationError)
        assert (err.budget_scope, err.retry_after, err.request_id) == ("api_token", "86400", "req-budget-1")

    @CREDENTIALS
    def test_budget_exceeded_messages_envelope(self, mock_rest: Any, credentials: dict[str, str]) -> None:
        mock_rest(
            status=403,
            body={
                "type": "error",
                "error": {"type": "permission_error", "message": BUDGET_DETAIL},
                "code": "budget_exceeded",
            },
        )
        client = OtariClient(api_base=API_BASE, **credentials)
        with pytest.raises(BudgetExceededError) as exc_info:
            client.message(model="m", messages=MESSAGES, max_tokens=10)
        assert exc_info.value.message == BUDGET_DETAIL

    @CREDENTIALS
    def test_model_not_allowed(self, mock_rest: Any, credentials: dict[str, str]) -> None:
        mock_rest(status=403, body={"detail": "no", "code": "model_not_allowed"})
        client = OtariClient(api_base=API_BASE, **credentials)
        with pytest.raises(PermissionDeniedError) as exc_info:
            client.completion(model="m", messages=MESSAGES)
        assert not isinstance(exc_info.value, AuthenticationError)

    @CREDENTIALS
    def test_401_and_uncoded_403_stay_authentication(self, mock_rest: Any, credentials: dict[str, str]) -> None:
        client = OtariClient(api_base=API_BASE, **credentials)
        for status in (401, 403):
            mock_rest(status=status, body={"detail": "denied"})
            with pytest.raises(AuthenticationError) as exc_info:
                client.completion(model="m", messages=MESSAGES)
            assert exc_info.value.request_id is None
            assert exc_info.value.code is None

    @CREDENTIALS
    def test_provider_not_configured(self, mock_rest: Any, credentials: dict[str, str]) -> None:
        mock_rest(
            status=424,
            body={"detail": "add the provider", "code": "provider_not_configured"},
            headers={"Otari-Error-Code": "provider_not_configured", "Otari-Request-ID": "req-424"},
        )
        client = OtariClient(api_base=API_BASE, **credentials)
        with pytest.raises(ProviderSetupError) as exc_info:
            client.completion(model="m", messages=MESSAGES)
        assert exc_info.value.request_id == "req-424"

    @respx.mock
    def test_raw_httpx_path_maps_codes(self) -> None:
        respx.post(f"{API_BASE}/api/v1/audio/speech").mock(
            return_value=httpx.Response(
                402,
                json={"detail": "unpriced", "code": "pricing_required"},
                headers={"Otari-Request-ID": "req-speech"},
            )
        )
        client = OtariClient(api_base=API_BASE, api_key="vk")
        with pytest.raises(InsufficientFundsError) as exc_info:
            client.speech(model="m", input="hi", voice="alloy")
        assert (exc_info.value.code, exc_info.value.request_id) == ("pricing_required", "req-speech")


class TestSyncStreaming:
    @CREDENTIALS
    @respx.mock
    def test_pre_first_chunk_budget_exceeded(self, credentials: dict[str, str]) -> None:
        respx.post(f"{API_BASE}/api/v1/chat/completions").mock(
            return_value=httpx.Response(
                403,
                json={"detail": BUDGET_DETAIL, "code": "budget_exceeded"},
                headers=BUDGET_HEADERS,
            )
        )
        client = OtariClient(api_base=API_BASE, **credentials)
        with pytest.raises(BudgetExceededError) as exc_info:
            list(client.completion(model="m", messages=MESSAGES, stream=True))
        err = exc_info.value
        assert (err.code, err.budget_scope, err.retry_after, err.request_id) == (
            "budget_exceeded",
            "api_token",
            "86400",
            "req-budget-1",
        )

    @respx.mock
    def test_messages_stream_envelope(self) -> None:
        respx.post(f"{API_BASE}/api/v1/messages").mock(
            return_value=httpx.Response(
                403,
                json={
                    "type": "error",
                    "error": {"type": "permission_error", "message": "not allowed"},
                    "code": "model_not_allowed",
                },
            )
        )
        client = OtariClient(api_base=API_BASE, api_key="vk")
        with pytest.raises(PermissionDeniedError) as exc_info:
            list(client.message(model="m", messages=MESSAGES, max_tokens=10, stream=True))
        assert exc_info.value.message == "not allowed"


class TestAsyncClient:
    @CREDENTIALS
    async def test_budget_exceeded(self, mock_rest: Any, credentials: dict[str, str]) -> None:
        mock_rest(status=403, body={"detail": BUDGET_DETAIL, "code": "budget_exceeded"}, headers=BUDGET_HEADERS)
        client = AsyncOtariClient(api_base=API_BASE, **credentials)
        with pytest.raises(BudgetExceededError) as exc_info:
            await client.completion(model="m", messages=MESSAGES)
        assert exc_info.value.request_id == "req-budget-1"
        assert not isinstance(exc_info.value, AuthenticationError)

    @CREDENTIALS
    async def test_provider_credential_rejected(self, mock_rest: Any, credentials: dict[str, str]) -> None:
        mock_rest(status=424, body={"detail": "fix the key", "code": "provider_credential_rejected"})
        client = AsyncOtariClient(api_base=API_BASE, **credentials)
        with pytest.raises(ProviderSetupError) as exc_info:
            await client.completion(model="m", messages=MESSAGES)
        assert exc_info.value.code == "provider_credential_rejected"

    async def test_403_without_code_stays_authentication(self, mock_rest: Any) -> None:
        mock_rest(status=403, body={"detail": "forbidden"})
        client = AsyncOtariClient(api_base=API_BASE, api_key="vk")
        with pytest.raises(AuthenticationError):
            await client.completion(model="m", messages=MESSAGES)

    @CREDENTIALS
    @respx.mock
    async def test_streaming_pre_first_chunk_budget_exceeded(self, credentials: dict[str, str]) -> None:
        respx.post(f"{API_BASE}/api/v1/chat/completions").mock(
            return_value=httpx.Response(
                403,
                json={"detail": BUDGET_DETAIL, "code": "budget_exceeded"},
                headers=BUDGET_HEADERS,
            )
        )
        client = AsyncOtariClient(api_base=API_BASE, **credentials)
        stream = await client.completion(model="m", messages=MESSAGES, stream=True)
        with pytest.raises(BudgetExceededError) as exc_info:
            _ = [chunk async for chunk in stream]
        assert exc_info.value.budget_scope == "api_token"
        assert exc_info.value.request_id == "req-budget-1"
