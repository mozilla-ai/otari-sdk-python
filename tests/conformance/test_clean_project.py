"""Clean-project quickstart against the replay server (tier 2 smoke, opt-in).

Builds the wheel, installs it into a fresh virtual environment, and runs the
README quickstart (with an explicit base URL) in both auth modes, from outside
the repository so only the installed package is importable. Every ``uv`` step
runs with ``--offline``: dependencies come from the local uv cache, never the
network, and the only server contacted is the loopback replay server.

Opt in with ``CONFORMANCE_CLEAN_PROJECT=1``. It is not part of the default run
because it needs ``uv`` on ``PATH`` and a warm uv cache (hatchling plus the
runtime dependencies) to stay offline.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests.conformance.adapter import ENV_VARS_TO_CLEAR, load_cases

if TYPE_CHECKING:
    from tests.conformance.conftest import ReplayServer

REPO_ROOT = Path(__file__).resolve().parents[2]
OPT_IN = "CONFORMANCE_CLEAN_PROJECT"

pytestmark = pytest.mark.skipif(os.environ.get(OPT_IN) != "1", reason=f"set {OPT_IN}=1 to run")

QUICKSTART = """
import sys

import otari
from otari import OtariClient

mode, api_base, credential, model, prompt = sys.argv[1:6]
auth = {"api_key": credential} if mode == "api_key" else {"platform_token": credential}
client = OtariClient(api_base=api_base, **auth)

response = client.completion(
    model=model,
    messages=[{"role": "user", "content": prompt}],
)

print(otari.__file__)
print(response.choices[0].message.content)
"""


def _uv(*args: str) -> None:
    uv = shutil.which("uv")
    assert uv is not None, "uv is required on PATH"
    proc = subprocess.run([uv, *args], capture_output=True, text=True, timeout=120, check=False)  # noqa: S603
    assert proc.returncode == 0, f"uv {' '.join(args)} failed:\n{proc.stdout}{proc.stderr}"


@pytest.fixture(scope="module")
def installed_python(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A fresh venv holding only the built wheel and its dependencies."""
    root = tmp_path_factory.mktemp("clean-project")
    dist, venv = root / "dist", root / "venv"
    _uv("build", "--wheel", "--offline", "--quiet", "--out-dir", str(dist), str(REPO_ROOT))
    wheels = sorted(dist.glob("otari-*.whl"))
    assert len(wheels) == 1, wheels
    _uv("venv", "--offline", "--quiet", "--python", sys.executable, str(venv))
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    _uv("pip", "install", "--offline", "--quiet", "--python", str(python), str(wheels[0]))
    return python


class TestCleanProjectQuickstart:
    @pytest.mark.parametrize("case_id", ["auth.api_key", "auth.platform"])
    def test_readme_quickstart(
        self,
        case_id: str,
        installed_python: Path,
        replay_server: ReplayServer,
        run_id: str,
        tmp_path: Path,
    ) -> None:
        call = load_cases()[case_id]["call"]
        env = {k: v for k, v in os.environ.items() if k not in ENV_VARS_TO_CLEAR}
        script = tmp_path / "quickstart.py"
        script.write_text(QUICKSTART, encoding="utf-8")
        argv = [
            str(installed_python),
            "-I",
            str(script),
            call["auth"],
            replay_server.case_url(case_id, run_id),
            call["credential"],
            call["model"],
            call["input"],
        ]

        proc = subprocess.run(argv, capture_output=True, text=True, timeout=60, cwd=tmp_path, env=env, check=False)  # noqa: S603
        observed = replay_server.observed(case_id, run_id)

        assert proc.returncode == 0, proc.stderr
        module_path, reply = proc.stdout.splitlines()
        assert Path(module_path).is_relative_to(installed_python.parent.parent), module_path
        assert reply == "Hello"
        assert observed["mismatches"] == []
        assert observed["requests"] == 1
