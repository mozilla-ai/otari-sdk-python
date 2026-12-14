"""Integrity of the vendored conformance pack (byte-for-byte, no local edits).

This repository holds the canonical copy of the pack. ``pack.py check`` verifies
every file against ``MANIFEST.json`` (sha256, no unlisted or missing file, no
CRLF, case schema, ``CASES.md`` current). ``PACK_DIGEST``, kept outside the pack,
pins ``sha256(MANIFEST.json)``: changing the pack means regenerating the manifest
and updating the pin in the same PR, so the new digest is visible in review.
Other SDKs vendor the pack from this repository's merge commit and record that
digest in their own ``SOURCE`` file (see the pack README, "Version pinning plan").
The canonical copy has no ``SOURCE`` file, so ``check --source`` does not apply here.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from typing import TYPE_CHECKING

from tests.conformance.adapter import DIGEST_PIN_PATH, PACK

if TYPE_CHECKING:
    from tests.conformance.conftest import ReplayServer


def _run_pack_tool(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, vendored stdlib tool
        [sys.executable, "-I", *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


class TestPackIntegrity:
    def test_pack_check_passes(self) -> None:
        proc = _run_pack_tool(str(PACK / "pack.py"), "check")
        assert proc.returncode == 0, proc.stdout + proc.stderr

    def test_manifest_digest_matches_pin(self) -> None:
        digest = hashlib.sha256((PACK / "MANIFEST.json").read_bytes()).hexdigest()
        assert digest == DIGEST_PIN_PATH.read_text(encoding="utf-8").strip()

    def test_server_announces_the_pinned_pack(self, replay_server: ReplayServer) -> None:
        manifest = json.loads((PACK / "MANIFEST.json").read_bytes().decode("utf-8"))
        assert replay_server.manifest_sha256 == DIGEST_PIN_PATH.read_text(encoding="utf-8").strip()
        assert replay_server.fixtures_version == manifest["fixtures_version"]

    def test_pack_selftest_passes(self) -> None:
        """The pack's own oracle still derives every case's expect from its bytes."""
        proc = _run_pack_tool(str(PACK / "selftest.py"))
        assert proc.returncode == 0, proc.stdout + proc.stderr
