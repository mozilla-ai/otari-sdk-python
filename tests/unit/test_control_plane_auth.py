"""Control-plane credential scoping.

The control-plane bearer must come from the active mode. In self-hosted mode
the platform token (an ``OTARI_AI_TOKEN`` in the environment, or a
``platform_token`` argument) is not used as a fallback, so it is not sent to a
self-hosted gateway, which is a different host; there the caller supplies the
master key as ``admin_key`` or ``OTARI_ADMIN_KEY``.

All credentials here are dummy values and every request goes through the mocked
transport.
"""

from __future__ import annotations

from typing import Any

import pytest

from otari import AsyncOtariClient, OtariClient, OtariError

HOSTED = "dummy-hosted-token"
MASTER = "dummy-master-key"
SELF_HOSTED_BASE = "http://self-hosted.invalid:8000"

CLIENTS = pytest.mark.parametrize("client_cls", [OtariClient, AsyncOtariClient], ids=["sync", "async"])


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("OTARI_API_BASE", "OTARI_API_KEY", "OTARI_AI_TOKEN", "OTARI_ADMIN_KEY"):
        monkeypatch.delenv(name, raising=False)


def _bearer(client: OtariClient | AsyncOtariClient) -> str | None:
    return client.control_plane._api_client.default_headers.get("Authorization")


@CLIENTS
class TestSelfHostedNeverUsesHostedToken:
    def test_env_hosted_token_is_not_the_control_plane_bearer(
        self, client_cls: type[OtariClient | AsyncOtariClient], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OTARI_AI_TOKEN", HOSTED)
        client = client_cls(api_base=SELF_HOSTED_BASE, api_key="dummy-app-key")
        assert client.platform_mode is False

        with pytest.raises(OtariError, match="admin credential") as excinfo:
            _ = client.control_plane

        assert HOSTED not in str(excinfo.value)

    def test_explicit_platform_token_is_not_the_control_plane_bearer(
        self, client_cls: type[OtariClient | AsyncOtariClient]
    ) -> None:
        client = client_cls(api_base=SELF_HOSTED_BASE, api_key="dummy-app-key", platform_token=HOSTED)
        assert client.platform_mode is False

        with pytest.raises(OtariError, match="admin credential") as excinfo:
            _ = client.control_plane

        assert HOSTED not in str(excinfo.value)

    def test_explicit_admin_key_wins_over_env_hosted_token(
        self, client_cls: type[OtariClient | AsyncOtariClient], monkeypatch: pytest.MonkeyPatch, mock_rest: Any
    ) -> None:
        monkeypatch.setenv("OTARI_AI_TOKEN", HOSTED)
        client = client_cls(api_base=SELF_HOSTED_BASE, api_key="dummy-app-key", admin_key=MASTER)
        mock = mock_rest(status=200, body=[])

        client.control_plane.keys.list()

        assert mock.last.headers.get("Authorization") == f"Bearer {MASTER}"

    def test_env_admin_key_is_honored(
        self, client_cls: type[OtariClient | AsyncOtariClient], monkeypatch: pytest.MonkeyPatch, mock_rest: Any
    ) -> None:
        monkeypatch.setenv("OTARI_AI_TOKEN", HOSTED)
        monkeypatch.setenv("OTARI_ADMIN_KEY", MASTER)
        client = client_cls(api_base=SELF_HOSTED_BASE, api_key="dummy-app-key")
        mock = mock_rest(status=200, body=[])

        client.control_plane.keys.list()

        assert mock.last.headers.get("Authorization") == f"Bearer {MASTER}"


@CLIENTS
class TestPlatformModeControlPlane:
    def test_platform_token_is_the_control_plane_bearer(
        self, client_cls: type[OtariClient | AsyncOtariClient]
    ) -> None:
        client = client_cls(platform_token=HOSTED)
        assert client.platform_mode is True
        assert _bearer(client) == f"Bearer {HOSTED}"

    def test_env_platform_token_is_the_control_plane_bearer(
        self, client_cls: type[OtariClient | AsyncOtariClient], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OTARI_AI_TOKEN", HOSTED)
        client = client_cls()
        assert client.platform_mode is True
        assert _bearer(client) == f"Bearer {HOSTED}"

    def test_admin_key_still_overrides_in_platform_mode(
        self, client_cls: type[OtariClient | AsyncOtariClient], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OTARI_ADMIN_KEY", MASTER)
        client = client_cls(platform_token=HOSTED)
        assert _bearer(client) == f"Bearer {MASTER}"
