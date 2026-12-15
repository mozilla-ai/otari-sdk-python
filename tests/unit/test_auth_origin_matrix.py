"""Auth and origin resolution matrix, observed at the transport.

Each case builds a client from a given environment and arguments, makes a call
through a mocked transport, and records what would have gone on the wire: the
origin (scheme, host and port), which credential header names are present
(``Authorization`` versus ``Otari-Key``), and which credential reaches them.
No request leaves the process: the generated core is mocked with ``mock_rest``
and the raw httpx streaming path with ``respx``.

Every credential here is a dummy marker. The assertions compare sets of marker
labels and (header, label) pairs, never header values, so a failure cannot print
a real credential even if one were somehow present. A credential counts as
carried by a header only when that header's value is exactly ``Bearer <marker>``,
so a missing ``Bearer`` prefix or a credential in the wrong header fails.

The documented semantics under test are in the README "Authentication"
section: an explicit ``api_key`` selects self-hosted mode; otherwise a platform
token (argument or ``OTARI_AI_TOKEN``) selects hosted mode, even when
``OTARI_API_KEY`` is also set; explicit arguments beat environment variables;
the control-plane bearer is ``admin_key``, then ``OTARI_ADMIN_KEY``, then (hosted
mode only) the platform token.

Cases already covered elsewhere are not repeated here: the self-hosted
control-plane scoping basics live in ``test_control_plane_auth.py`` and the
self-hosted redirect refusal (sync and async) in ``test_redirect.py``. This
module adds the cross-product (both clients, every transport) and the missing
combinations, including redirect refusal for a hosted-mode client.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx
import pytest
import respx

from otari import AsyncOtariClient, OtariClient, OtariError, RedirectError
from tests.unit.test_redirect import gateway  # noqa: F401 (fixture reused from test_redirect.py)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from tests.unit.test_redirect import Gateway

HOSTED = "dummy-hosted-token"
APP = "dummy-app-key"
ADMIN_ARG = "dummy-admin-key"
ADMIN_ENV = "dummy-admin-env-key"
MARKERS = {
    "hosted": HOSTED,
    "app": APP,
    "admin-arg": ADMIN_ARG,
    "admin-env": ADMIN_ENV,
}

US_ORIGIN = "https://api.otari.ai"
EU_ORIGIN = "https://eu.api.otari.ai"
ENV_ORIGIN = "http://127.0.0.1:1"
EXPLICIT_ORIGIN = "http://127.0.0.1:2"
SELF_HOSTED_ORIGIN = "http://127.0.0.1:3"

ENV_VARS = (
    "OTARI_API_KEY",
    "OTARI_AI_TOKEN",
    "OTARI_ADMIN_KEY",
    "OTARI_MASTER_KEY",
    "OTARI_API_BASE",
    "OTARI_MODEL",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "MISTRAL_API_KEY",
)

MESSAGES = [{"role": "user", "content": "hi"}]
ANY_CLIENT = OtariClient | AsyncOtariClient

CLIENTS = pytest.mark.parametrize("client_cls", [OtariClient, AsyncOtariClient], ids=["sync", "async"])


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@dataclass(frozen=True)
class Wire:
    """What one request would put on the wire: origin, header names, and which markers appear."""

    origin: str
    header_names: frozenset[str]
    markers: frozenset[str]
    """Every marker label that appears anywhere in any header value."""
    bearers: frozenset[tuple[str, str]]
    """(lowercase header name, marker label) for each header whose value is exactly ``Bearer <marker>``."""


def _wire(url: str, headers: Mapping[str, Any]) -> Wire:
    parts = urlsplit(url)
    names = frozenset(str(name).lower() for name in headers)
    blob = " ".join(str(value) for value in headers.values())
    found = frozenset(label for label, marker in MARKERS.items() if marker in blob)
    bearers = frozenset(
        (str(name).lower(), label)
        for name, value in headers.items()
        for label, marker in MARKERS.items()
        if str(value) == f"Bearer {marker}"
    )
    return Wire(f"{parts.scheme}://{parts.netloc}", names, found, bearers)


async def _settle(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


async def _core_wire(client: ANY_CLIENT, mock_rest: Callable[..., Any]) -> Wire:
    """Inference through the generated core (urllib3 seam)."""
    mock = mock_rest(status=200, body={"object": "list", "data": []})
    await _settle(client.list_models())
    return _wire(mock.last.url, mock.last.headers)


async def _stream_wire(client: ANY_CLIENT) -> Wire:
    """Streaming inference through the hand-written raw httpx path."""
    with respx.mock(assert_all_called=False) as router:
        route = router.route().mock(
            return_value=httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=b"data: [DONE]\n\n"
            )
        )
        if isinstance(client, AsyncOtariClient):
            stream = await client.completion(model="openai:x", messages=MESSAGES, stream=True)
            async for _ in stream:
                pass
        else:
            for _ in client.completion(model="openai:x", messages=MESSAGES, stream=True):
                pass
        request = route.calls.last.request
    return _wire(str(request.url), request.headers)


async def _control_plane_wire(client: ANY_CLIENT, mock_rest: Callable[..., Any]) -> Wire:
    """A management call through the control-plane client."""
    mock = mock_rest(status=200, body=[])
    client.control_plane.keys.list()
    return _wire(mock.last.url, mock.last.headers)


@dataclass(frozen=True)
class Case:
    """One resolution scenario and the wire it must produce."""

    env: dict[str, str]
    kwargs: dict[str, str]
    origin: str
    auth_header: str
    marker: str
    admin_marker: str | None = None


CASES: dict[str, Case] = {
    "hosted_default": Case(
        env={"OTARI_AI_TOKEN": HOSTED},
        kwargs={},
        origin=US_ORIGIN,
        auth_header="authorization",
        marker="hosted",
        admin_marker="hosted",
    ),
    "hosted_eu_override": Case(
        env={"OTARI_AI_TOKEN": HOSTED, "OTARI_API_BASE": EU_ORIGIN},
        kwargs={},
        origin=EU_ORIGIN,
        auth_header="authorization",
        marker="hosted",
        admin_marker="hosted",
    ),
    "explicit_origin_over_env[hosted]": Case(
        env={"OTARI_AI_TOKEN": HOSTED, "OTARI_API_BASE": ENV_ORIGIN},
        kwargs={"api_base": EXPLICIT_ORIGIN},
        origin=EXPLICIT_ORIGIN,
        auth_header="authorization",
        marker="hosted",
        admin_marker="hosted",
    ),
    "explicit_origin_over_env[self_hosted]": Case(
        env={"OTARI_API_BASE": ENV_ORIGIN},
        kwargs={"api_base": EXPLICIT_ORIGIN, "api_key": APP},
        origin=EXPLICIT_ORIGIN,
        auth_header="otari-key",
        marker="app",
    ),
    "explicit_self_hosted_with_stale_hosted_token": Case(
        env={"OTARI_AI_TOKEN": HOSTED},
        kwargs={"api_base": SELF_HOSTED_ORIGIN, "api_key": APP},
        origin=SELF_HOSTED_ORIGIN,
        auth_header="otari-key",
        marker="app",
    ),
    # Documented precedence: a platform token selects hosted mode even when
    # OTARI_API_KEY is also set, so the hosted bearer goes to OTARI_API_BASE.
    "mixed_env_credentials": Case(
        env={"OTARI_AI_TOKEN": HOSTED, "OTARI_API_KEY": APP, "OTARI_API_BASE": ENV_ORIGIN},
        kwargs={},
        origin=ENV_ORIGIN,
        auth_header="authorization",
        marker="hosted",
        admin_marker="hosted",
    ),
}
CASE_IDS = list(CASES)
OTHER_HEADER = {"authorization": "otari-key", "otari-key": "authorization"}


def _build(case: Case, client_cls: type[ANY_CLIENT], monkeypatch: pytest.MonkeyPatch) -> ANY_CLIENT:
    for name, value in case.env.items():
        monkeypatch.setenv(name, value)
    return client_cls(**case.kwargs)  # type: ignore[arg-type]


def _assert_inference_wire(case: Case, wire: Wire) -> None:
    assert wire.origin == case.origin
    assert case.auth_header in wire.header_names
    assert OTHER_HEADER[case.auth_header] not in wire.header_names
    # Exactly the expected credential reaches the wire, in the expected header
    # and as a Bearer value, and no other marker appears in any header.
    assert wire.bearers == {(case.auth_header, case.marker)}
    assert wire.markers == {case.marker}


@CLIENTS
class TestInferenceWire:
    """Origin, header names and credential on both inference transports."""

    @pytest.mark.parametrize("case_id", CASE_IDS)
    async def test_generated_core(
        self,
        client_cls: type[ANY_CLIENT],
        case_id: str,
        monkeypatch: pytest.MonkeyPatch,
        mock_rest: Callable[..., Any],
    ) -> None:
        case = CASES[case_id]
        client = _build(case, client_cls, monkeypatch)

        _assert_inference_wire(case, await _core_wire(client, mock_rest))

    @pytest.mark.parametrize("case_id", CASE_IDS)
    async def test_streaming(
        self, client_cls: type[ANY_CLIENT], case_id: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        case = CASES[case_id]
        client = _build(case, client_cls, monkeypatch)

        _assert_inference_wire(case, await _stream_wire(client))


@CLIENTS
class TestControlPlaneWire:
    """The management client is scoped to the same origin as inference.

    Self-hosted cases with no admin credential are covered once, in
    ``TestAdminPrecedence`` (``self_hosted_no_admin_infers_nothing``).
    """

    @pytest.mark.parametrize("case_id", [cid for cid, case in CASES.items() if case.admin_marker is not None])
    async def test_control_plane_origin_and_credential(
        self,
        client_cls: type[ANY_CLIENT],
        case_id: str,
        monkeypatch: pytest.MonkeyPatch,
        mock_rest: Callable[..., Any],
    ) -> None:
        case = CASES[case_id]
        client = _build(case, client_cls, monkeypatch)

        wire = await _control_plane_wire(client, mock_rest)
        assert wire.origin == case.origin
        assert "otari-key" not in wire.header_names
        assert wire.bearers == {("authorization", case.admin_marker)}
        assert wire.markers == {case.admin_marker}

    async def test_stale_hosted_token_with_admin_key_stays_off_the_wire(
        self,
        client_cls: type[ANY_CLIENT],
        monkeypatch: pytest.MonkeyPatch,
        mock_rest: Callable[..., Any],
    ) -> None:
        monkeypatch.setenv("OTARI_AI_TOKEN", HOSTED)
        client = client_cls(api_base=SELF_HOSTED_ORIGIN, api_key=APP, admin_key=ADMIN_ARG)  # type: ignore[arg-type]

        inference = await _core_wire(client, mock_rest)
        management = await _control_plane_wire(client, mock_rest)

        assert inference.origin == SELF_HOSTED_ORIGIN
        assert inference.bearers == {("otari-key", "app")}
        assert inference.markers == {"app"}
        assert "authorization" not in inference.header_names
        assert management.origin == SELF_HOSTED_ORIGIN
        assert "otari-key" not in management.header_names
        assert management.bearers == {("authorization", "admin-arg")}
        assert management.markers == {"admin-arg"}


# (id, hosted-mode?, explicit admin_key, OTARI_ADMIN_KEY) -> control-plane marker
ADMIN_CASES = {
    "hosted_explicit_beats_env_and_platform": (True, ADMIN_ARG, ADMIN_ENV, "admin-arg"),
    "hosted_env_beats_platform": (True, None, ADMIN_ENV, "admin-env"),
    "hosted_falls_back_to_platform_token": (True, None, None, "hosted"),
    "self_hosted_explicit_beats_env": (False, ADMIN_ARG, ADMIN_ENV, "admin-arg"),
    "self_hosted_env_admin": (False, None, ADMIN_ENV, "admin-env"),
    "self_hosted_no_admin_infers_nothing": (False, None, None, None),
}


@CLIENTS
class TestAdminPrecedence:
    @pytest.mark.parametrize("case_id", list(ADMIN_CASES))
    async def test_control_plane_bearer(
        self,
        client_cls: type[ANY_CLIENT],
        case_id: str,
        monkeypatch: pytest.MonkeyPatch,
        mock_rest: Callable[..., Any],
    ) -> None:
        hosted_mode, explicit, from_env, expected = ADMIN_CASES[case_id]
        # A stale hosted token in the environment is present in every case; in
        # self-hosted mode the explicit api_key must keep it off the wire.
        monkeypatch.setenv("OTARI_AI_TOKEN", HOSTED)
        if from_env:
            monkeypatch.setenv("OTARI_ADMIN_KEY", from_env)
        kwargs: dict[str, str] = {"api_base": SELF_HOSTED_ORIGIN}
        if not hosted_mode:
            kwargs["api_key"] = APP
        if explicit:
            kwargs["admin_key"] = explicit
        client = client_cls(**kwargs)  # type: ignore[arg-type]
        assert client.platform_mode is hosted_mode

        if expected is None:
            with pytest.raises(OtariError, match="admin credential") as excinfo:
                _ = client.control_plane
            assert [label for label, marker in MARKERS.items() if marker in str(excinfo.value)] == []
            return

        management = await _control_plane_wire(client, mock_rest)
        assert management.origin == SELF_HOSTED_ORIGIN
        assert "otari-key" not in management.header_names
        assert management.bearers == {("authorization", expected)}
        assert management.markers == {expected}

        # An admin credential never reaches the inference wire.
        inference = await _core_wire(client, mock_rest)
        expected_inference = ("authorization", "hosted") if hosted_mode else ("otari-key", "app")
        assert inference.bearers == {expected_inference}
        assert inference.markers == {expected_inference[1]}


class TestMixedEnvironmentIsAmbiguous:
    """Pin the documented, order-dependent outcome of a mixed environment.

    With OTARI_AI_TOKEN and OTARI_API_KEY both set, hosted mode wins, so the
    hosted bearer is sent to whatever OTARI_API_BASE names, including a
    self-hosted origin. The README guards this by telling self-hosted users to
    unset OTARI_AI_TOKEN. The wire assertions live in ``CASES``; this test
    checks the mode flag and that the app key is not used for inference.
    """

    @CLIENTS
    def test_hosted_wins_over_env_api_key(
        self, client_cls: type[ANY_CLIENT], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _build(CASES["mixed_env_credentials"], client_cls, monkeypatch)

        assert client.platform_mode is True
        assert client._api_key is None


# -- Redirects -------------------------------------------------------------


@pytest.fixture
def redirecting(gateway: Gateway, monkeypatch: pytest.MonkeyPatch) -> Gateway:  # noqa: F811
    # Keep the loopback requests off any proxy configured on the machine.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    return gateway


def _assert_refused(error: RedirectError, target: Gateway) -> None:
    assert error.status_code == 307
    assert error.location is not None
    assert error.location.startswith(target.other_url)
    # Nothing reached the redirect target, and no marker is echoed in the error.
    assert target.hits == []
    assert [label for label, marker in MARKERS.items() if marker in str(error)] == []


async def _drain(client: ANY_CLIENT) -> None:
    if isinstance(client, AsyncOtariClient):
        stream = await client.completion(model="openai:x", messages=MESSAGES, stream=True)
        async for _ in stream:
            pass
    else:
        for _ in client.completion(model="openai:x", messages=MESSAGES, stream=True):
            pass


@CLIENTS
class TestWrongOriginRedirectRefused:
    """A gateway answering 307 to another origin is refused; the target sees nothing.

    Self-hosted clients are covered in ``test_redirect.py`` (sync: every
    transport and the control plane; async: generated core, streaming, raw POST)
    and, for the async control plane, in ``TestSelfHostedAsyncControlPlaneRedirect``.
    These cases add a hosted-mode client (platform token, explicit loopback
    origin), whose Bearer credential is the one that would leak.
    """

    @pytest.mark.parametrize("mode", ["hosted"])
    async def test_generated_core(
        self, client_cls: type[ANY_CLIENT], mode: str, redirecting: Gateway
    ) -> None:
        client = _loopback_client(client_cls, mode, redirecting.url)

        with pytest.raises(RedirectError) as excinfo:
            await _settle(client.list_models())

        _assert_refused(excinfo.value, redirecting)

    @pytest.mark.parametrize("mode", ["hosted"])
    async def test_streaming(
        self, client_cls: type[ANY_CLIENT], mode: str, redirecting: Gateway
    ) -> None:
        client = _loopback_client(client_cls, mode, redirecting.url)

        with pytest.raises(RedirectError) as excinfo:
            await _drain(client)

        _assert_refused(excinfo.value, redirecting)

    @pytest.mark.parametrize("mode", ["hosted"])
    async def test_control_plane(
        self, client_cls: type[ANY_CLIENT], mode: str, redirecting: Gateway
    ) -> None:
        client = _loopback_client(client_cls, mode, redirecting.url)

        with pytest.raises(RedirectError) as excinfo:
            client.control_plane.keys.list()

        _assert_refused(excinfo.value, redirecting)

    async def test_hosted_raw_post(self, client_cls: type[ANY_CLIENT], redirecting: Gateway) -> None:
        client = _loopback_client(client_cls, "hosted", redirecting.url)

        with pytest.raises(RedirectError) as excinfo:
            await _settle(client.speech(model="openai:tts-1", input="hi", voice="alloy"))

        _assert_refused(excinfo.value, redirecting)


class TestSelfHostedAsyncControlPlaneRedirect:
    """The one self-hosted combination ``test_redirect.py`` does not reach: the async client's control plane."""

    async def test_async_control_plane(self, redirecting: Gateway) -> None:
        client = _loopback_client(AsyncOtariClient, "self_hosted", redirecting.url)

        with pytest.raises(RedirectError) as excinfo:
            client.control_plane.keys.list()

        _assert_refused(excinfo.value, redirecting)


def _loopback_client(client_cls: type[ANY_CLIENT], mode: str, url: str) -> ANY_CLIENT:
    if mode == "hosted":
        # Hosted mode with an explicit loopback origin; the platform token is
        # also the control-plane bearer here.
        return client_cls(api_base=url, platform_token=HOSTED)  # type: ignore[arg-type]
    return client_cls(api_base=url, api_key=APP, admin_key=ADMIN_ARG)  # type: ignore[arg-type]
