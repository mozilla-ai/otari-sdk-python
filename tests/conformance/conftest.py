"""Fixtures for the SDK conformance suite (tier 1: mocked replay, offline).

One replay server per test session, spawned from the vendored pack with the
interpreter running the tests (so no separate ``python3`` lookup is needed).
Its stdin is a pipe: the server exits when this process closes it or dies.
"""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from tests.conformance.adapter import ALLOWANCES_USED, ENV_VARS_TO_CLEAR, PACK

if TYPE_CHECKING:
    from collections.abc import Iterator

# The pack is data plus stdlib tools with their own self-test; never collect it.
collect_ignore = ["pack"]


@dataclass(frozen=True)
class ReplayServer:
    """The running replay server and its control routes."""

    origin: str
    manifest_sha256: str
    fixtures_version: int

    def case_url(self, case_id: str, run: str) -> str:
        """SDK base URL (gateway origin) for one ``<case-id>@<run>`` namespace."""
        return f"{self.origin}/__case/{case_id}@{run}"

    def observed(self, case_id: str, run: str, wait_ms: int = 2000) -> dict[str, Any]:
        """Long-poll the server's record of the namespace until completion or disconnect."""
        response = httpx.get(
            f"{self.origin}/__control/observed/{case_id}@{run}",
            params={"wait_ms": str(wait_ms)},
            timeout=wait_ms / 1000.0 + 5.0,
        )
        response.raise_for_status()
        observed: dict[str, Any] = response.json()
        return observed


@pytest.fixture(scope="session")
def replay_server() -> Iterator[ReplayServer]:
    command = [sys.executable, "-I", str(PACK / "replay_server.py"), "--exit-on-stdin-eof"]
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)  # noqa: S603 - fixed argv
    assert proc.stdout is not None
    assert proc.stdin is not None
    try:
        line = proc.stdout.readline()
        if not line:
            pytest.fail(f"replay server exited before announcing its address (exit code {proc.wait(timeout=5)})")
        info = json.loads(line)
        yield ReplayServer(
            origin=info["base_url"],
            manifest_sha256=info["manifest_sha256"],
            fixtures_version=info["fixtures_version"],
        )
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()


@pytest.fixture
def run_id() -> str:
    """A fresh ``<run>`` token, so every test gets its own server namespace."""
    return uuid.uuid4().hex


@pytest.fixture(autouse=True)
def _clear_otari_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cases pass credentials and base URL explicitly; ambient config must not leak in."""
    for name in ENV_VARS_TO_CLEAR:
        monkeypatch.delenv(name, raising=False)


def pytest_terminal_summary(terminalreporter: Any) -> None:
    if ALLOWANCES_USED:
        terminalreporter.section("conformance: passed through also_acceptable")
        for line in ALLOWANCES_USED:
            terminalreporter.write_line(line)
