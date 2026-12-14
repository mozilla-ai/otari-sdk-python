"""``retrieve_batch_results`` must surface the results the gateway sent.

The generated core returns a typed ``BatchResultsResponse`` model, not a dict, so
reading it as a dict silently produced an empty result list.
"""

from __future__ import annotations

from typing import Any

import pytest

from otari import AsyncOtariClient, BatchResultItem, OtariClient
from tests.unit.test_client import CHAT_RESPONSE

BATCH_RESULTS: dict[str, Any] = {
    "results": [
        {"custom_id": "req-1", "result": CHAT_RESPONSE, "error": None},
        {"custom_id": "req-2", "result": None, "error": {"code": "invalid_request", "message": "bad input"}},
    ]
}


def _check(items: list[BatchResultItem]) -> None:
    assert [i.custom_id for i in items] == ["req-1", "req-2"]
    ok, failed = items
    assert ok.error is None
    assert ok.result is not None
    assert ok.result["id"] == "chatcmpl-1"
    assert ok.result["choices"][0]["message"]["content"] == "Hi"
    assert failed.result is None
    assert failed.error == {"code": "invalid_request", "message": "bad input"}


def test_retrieve_batch_results_returns_items(mock_rest: Any) -> None:
    mock_rest(status=200, body=BATCH_RESULTS)
    client = OtariClient(api_base="http://localhost:8000", api_key="dummy-app-key")

    _check(client.retrieve_batch_results("batch-1", provider="openai").results)


@pytest.mark.asyncio
async def test_async_retrieve_batch_results_returns_items(mock_rest: Any) -> None:
    mock_rest(status=200, body=BATCH_RESULTS)
    client = AsyncOtariClient(api_base="http://localhost:8000", api_key="dummy-app-key")

    _check((await client.retrieve_batch_results("batch-1", provider="openai")).results)
