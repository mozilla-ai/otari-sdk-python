"""Tier 1 conformance: every pack case through the SDK's public API, sync and async.

Each case runs against the session replay server in its own ``<case>@<run>``
namespace. A case listed in ``xfail.json`` is a strict expected failure: if it
passes, the run fails, so the list cannot go stale.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from tests.conformance.adapter import (
    ALLOWANCES_USED,
    evaluate,
    load_cases,
    load_kinds,
    load_xfail,
    run_async,
    run_sync,
)

if TYPE_CHECKING:
    from tests.conformance.adapter import Result
    from tests.conformance.conftest import ReplayServer

CASES = load_cases()
KINDS = load_kinds()
XFAIL = load_xfail()
FLAVORS = ("sync", "async")


def _params() -> list[Any]:
    params: list[Any] = []
    for case_id in sorted(CASES):
        entry = XFAIL.get(case_id)
        marks = []
        if entry is not None:
            marks.append(pytest.mark.xfail(strict=True, reason=f"{entry['reason']}: {entry['issue']}"))
        params.extend(pytest.param(case_id, flavor, id=f"{case_id}-{flavor}", marks=marks) for flavor in FLAVORS)
    return params


def _run(flavor: str, case: dict[str, Any], base_url: str) -> Result:
    if flavor == "sync":
        return run_sync(case, base_url)
    return asyncio.run(run_async(case, base_url))


class TestConformanceReplay:
    @pytest.mark.parametrize(("case_id", "flavor"), _params())
    def test_case(self, case_id: str, flavor: str, replay_server: ReplayServer, run_id: str) -> None:
        case = CASES[case_id]
        result = _run(flavor, case, replay_server.case_url(case_id, run_id))
        observed = replay_server.observed(case_id, run_id)

        problems, allowance = evaluate(case, result, observed, KINDS)

        assert not problems, f"{case_id} ({flavor}):\n  " + "\n  ".join(problems)
        if allowance is not None:
            ALLOWANCES_USED.append(f"{case_id} ({flavor}): {allowance}")

    @pytest.mark.parametrize("flavor", FLAVORS)
    def test_request_id_is_per_call(self, flavor: str, replay_server: ReplayServer, run_id: str) -> None:
        """Two calls in one namespace report their own request IDs, ``_1`` then ``_2``."""
        case_id = "rid.nonstream.ok"
        case = CASES[case_id]
        base_url = replay_server.case_url(case_id, run_id)
        first = _run(flavor, case, base_url)
        second = _run(flavor, case, base_url)
        observed = replay_server.observed(case_id, run_id)

        assert observed["requests"] == 2
        assert observed["mismatches"] == []
        assert (first.outcome, second.outcome) == ("ok", "ok")
        assert first.request_id == "req_conf_rid_nonstream_ok_1"
        assert second.request_id == "req_conf_rid_nonstream_ok_2"


class TestXfailList:
    def test_entries_name_known_cases(self) -> None:
        unknown = sorted(set(XFAIL) - set(CASES))
        assert not unknown, f"xfail.json lists cases the pack does not have: {unknown}"

    def test_entries_are_well_formed(self) -> None:
        for case_id, entry in XFAIL.items():
            assert set(entry) == {"reason", "issue"}, case_id
            assert entry["reason"] in {"unsupported", "p0-pending"}, case_id
            assert entry["issue"].strip(), case_id

    def test_cancellation_failures_are_not_unsupported(self) -> None:
        """A cancel.* failure needs fixing or a tracked pending item, never 'unsupported'."""
        for case_id, entry in XFAIL.items():
            if CASES[case_id]["contract"] == "cancellation":
                assert entry["reason"] != "unsupported", case_id
