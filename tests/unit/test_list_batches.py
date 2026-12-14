"""``list_batches`` must surface the batches the gateway sent.

The generated core returns a typed ``BatchListResponse`` model, not a dict, so
reading it as a dict silently produced an empty list. Items are the generated
``BatchResponse`` models, the same type ``retrieve_batch`` returns.
"""

from __future__ import annotations

from typing import Any

import pytest

from otari import AsyncOtariClient, OtariClient


def _batch(batch_id: str, status: str) -> dict[str, Any]:
    return {
        "id": batch_id,
        "object": "batch",
        "endpoint": "/v1/chat/completions",
        "input_file_id": "file-1",
        "completion_window": "24h",
        "status": status,
        "created_at": 1700000000,
        "provider": "openai",
    }


BATCH_LIST: dict[str, Any] = {"data": [_batch("batch-1", "completed"), _batch("batch-2", "in_progress")]}


def _check(batches: list[Any]) -> None:
    assert [b.id for b in batches] == ["batch-1", "batch-2"]
    assert [b.status for b in batches] == ["completed", "in_progress"]
    assert all(b.provider == "openai" for b in batches)


def test_list_batches_returns_batches(mock_rest: Any) -> None:
    mock = mock_rest(status=200, body=BATCH_LIST)
    client = OtariClient(api_base="http://localhost:8000", api_key="dummy-app-key")

    _check(client.list_batches("openai", {"limit": 2}))
    assert "limit=2" in mock.last.url


def test_list_batches_empty(mock_rest: Any) -> None:
    mock_rest(status=200, body={"data": []})
    client = OtariClient(api_base="http://localhost:8000", api_key="dummy-app-key")

    assert client.list_batches("openai") == []


@pytest.mark.asyncio
async def test_async_list_batches_returns_batches(mock_rest: Any) -> None:
    mock_rest(status=200, body=BATCH_LIST)
    client = AsyncOtariClient(api_base="http://localhost:8000", api_key="dummy-app-key")

    _check(await client.list_batches("openai"))


@pytest.mark.asyncio
async def test_async_list_batches_empty(mock_rest: Any) -> None:
    mock_rest(status=200, body={"data": []})
    client = AsyncOtariClient(api_base="http://localhost:8000", api_key="dummy-app-key")

    assert await client.list_batches("openai") == []
