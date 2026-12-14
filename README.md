<p align="center">
  <img src="assets/otari-logo.svg" width="320" alt="otari logo"/>
</p>

<div align="center">

# Otari Python Client SDK

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)
[![PyPI](https://img.shields.io/pypi/v/otari)](https://pypi.org/project/otari/)
<a href="https://discord.gg/4gf3zXrQUc">
    <img src="https://img.shields.io/static/v1?label=Chat%20on&message=Discord&color=blue&logo=Discord&style=flat-square" alt="Discord">
</a>

**Python client for [otari](https://github.com/mozilla-ai/otari), the open-source core that powers [otari.ai](https://otari.ai).**
Communicate with any LLM provider through otari using a single, typed interface.

[TypeScript SDK](https://github.com/mozilla-ai/otari-sdk-ts) | [Documentation](https://mozilla-ai.github.io/otari/) | [Platform (Beta)](https://otari.ai/)

</div>

> New to otari? The [otari repo](https://github.com/mozilla-ai/otari) explains what it is and why you’d use it.

## Quickstart

```bash
pip install otari
```

Generate an API token at [otari.ai/organization-settings/api-tokens](https://otari.ai/organization-settings/api-tokens), then add a provider key (e.g. OpenAI) at [otari.ai/organization-settings/provider-keys](https://otari.ai/organization-settings/provider-keys) so the gateway can route requests to that provider. Then use the client:

```python
from otari import OtariClient

client = OtariClient(
    platform_token="tk_your_api_token",
)

response = client.completion(
    model="openai:gpt-4o-mini",
    messages=[{"role": "user", "content": "Hello!"}],
)

print(response.choices[0].message.content)
```

With no `api_base`, the client defaults to the hosted gateway at `https://api.otari.ai`. Change the model string to switch between LLM providers through the gateway.

## Installation

### Requirements

- Python 3.11 or newer
- A running [otari](https://mozilla-ai.github.io/otari/gateway/overview/) instance (or the hosted gateway at [otari.ai](https://otari.ai/))

### Install

```bash
pip install otari
```

### Setting up credentials

For the hosted gateway, set your platform token (no `api_base` needed, it defaults to `https://api.otari.ai`):

```bash
export OTARI_AI_TOKEN="tk_your_api_token"
```

For a self-hosted gateway, set the base URL and an API key instead:

```bash
export OTARI_API_BASE="http://localhost:8000"
export OTARI_API_KEY="your-key-here"
```

Alternatively, pass credentials directly when creating the client (see [Authentication](#authentication)).

## Authentication

The client supports two authentication modes, matching the TypeScript SDK. When no explicit credentials are passed, the client auto-detects the mode from environment variables.

**Platform mode (hosted)**

Targets the hosted platform at [otari.ai](https://otari.ai/). The platform token is sent as a Bearer token in the standard `Authorization` header. Generate an API token at [otari.ai/organization-settings/api-tokens](https://otari.ai/organization-settings/api-tokens) and add a provider key (e.g. OpenAI) at [otari.ai/organization-settings/provider-keys](https://otari.ai/organization-settings/provider-keys) so the gateway can route requests to that provider. With no `api_base`, the client defaults to the hosted gateway at `https://api.otari.ai`:

```python
from otari import OtariClient

client = OtariClient(
    platform_token="tk_your_api_token",
)
```

Set `OTARI_AI_TOKEN` and `OtariClient()` picks up the token automatically.

**Self-hosted mode**

Targets a gateway you run yourself. The API key is sent via the custom `Otari-Key` header, and an explicit `api_base` is required. Follow the setup in the [otari repo](https://github.com/mozilla-ai/otari), then point the SDK at your gateway.

`api_base` is the gateway **origin**, with no path prefix. The SDK appends the API root, `/api/v1`, itself, so `http://localhost:8000` reaches `http://localhost:8000/api/v1/chat/completions`. Passing a value that already ends in `/api/v1` raises `ValueError`.

```python
from otari import OtariClient

client = OtariClient(
    api_base="http://localhost:8000",  # or wherever you host the gateway
    api_key="your-gateway-api-key",
)
```

Set `OTARI_API_BASE` and `OTARI_API_KEY` and `OtariClient()` picks them up automatically. Make sure your gateway has provider keys configured (e.g. OpenAI) so it can route requests upstream; see the [otari repo](https://github.com/mozilla-ai/otari) for setup.

**Environment variable quick reference**

| Variable | Mode | Purpose |
|----------|------|---------|
| `OTARI_AI_TOKEN` | Platform | Platform token, sent as `Authorization: Bearer …`. |
| `OTARI_API_BASE` | Self-hosted | Origin of the gateway, with no path prefix (required in self-hosted mode). |
| `OTARI_API_KEY` | Self-hosted | API key, sent via the `Otari-Key` header. |
| `OTARI_ADMIN_KEY` | Either | Admin/master key for the control-plane endpoints. |

When no explicit credentials are provided, the client reads from these variables:

```python
from otari import OtariClient

# Platform mode: OTARI_AI_TOKEN, defaulting to the hosted gateway.
# Self-hosted: OTARI_API_BASE + OTARI_API_KEY.
client = OtariClient()
```

## Usage

> **Migrating from a previous version?** `OtariClient` is now synchronous, call its methods directly (no `await`). For asynchronous code, switch to `AsyncOtariClient`, which keeps the previous `await`-based API. See [Async usage](#async-usage).

### Chat completions

```python
response = client.completion(
    model="openai:gpt-4o-mini",
    messages=[{"role": "user", "content": "Hello!"}],
)

print(response.choices[0].message.content)
```

### Streaming

```python
stream = client.completion(
    model="openai:gpt-4o-mini",
    messages=[{"role": "user", "content": "Tell me a story."}],
    stream=True,
)

for chunk in stream:
    content = chunk.choices[0].delta.content
    if content:
        print(content, end="", flush=True)
```

### Responses API

```python
response = client.response(
    model="openai:gpt-4o-mini",
    input="Summarize this in one sentence.",
)

print(response.output_text)
```

### Messages API

The gateway's `/messages` endpoint (Anthropic message shape) is exposed via `message(...)`. `max_tokens` is required. Set `stream=True` to iterate raw message-stream event dicts.

```python
message = client.message(
    model="anthropic:claude-3-5-sonnet",
    messages=[{"role": "user", "content": "Hello!"}],
    max_tokens=256,
)

print(message.content)
```

### Response metadata

Use `with_response_metadata` to get diagnostics for an individual call on Chat,
Messages, and Responses. Each result carries a `ResponseMetadata` built only
from that call's HTTP response; the client keeps no "last response" state.

```python
from otari import CostReported

result = client.with_response_metadata.message(
    model="anthropic:claude-3-5-sonnet",
    messages=[{"role": "user", "content": "Hello!"}],
    max_tokens=256,
)
meta = result.metadata
print(meta.request_id, meta.provider, meta.model, meta.attempt_count)
if isinstance(meta.cost, CostReported):
    print(meta.cost.cost_usd, meta.cost.pricing_source)
```

| Field | Source | Type |
|---|---|---|
| `request_id` | `Otari-Request-ID` header | `str \| None` |
| `provider` | `Otari-Provider`: the provider instance name (for example `azure-eu`), not necessarily the provider type | `str \| None` |
| `model` | `Otari-Model`: the model sent to the provider (omitted for model names that are not printable ASCII) | `str \| None` |
| `attempt_count` | `Otari-Attempt-Count`: candidates sent the request | `int \| None` |
| `fallback` | `Otari-Fallback` | `bool \| None` |
| `deployment_paid` | `Otari-Deployment-Paid` | `bool \| None` |
| `duration_ms` | `Otari-Response-Duration-Ms` (for a stream, the time until it opened) | `int \| None` |
| `cost` | the body's `usage.cost_usd`, `usage.pricing_source`, `usage.tool_cost_usd` | `CostReported \| CostNotReported` |
| `idempotent_replayed` | `Otari-Idempotent-Replayed`: `True` when a call sent with `idempotency_key` was answered from the stored response (see [Retrying safely](#retrying-safely-idempotency-key)) | `bool \| None` |

A field is `None` when the gateway did not send it or sent a value the SDK
could not parse. **Absent is not zero**: `None` never means `0` or `False`.
Standalone and non-Otari servers may send none of these headers; the call still
succeeds. `result.request_id` is kept and equals `result.metadata.request_id`.

`cost` is `CostReported` only when the gateway reported both a six-decimal
`cost_usd` and a `pricing_source`. Amounts stay strings (no float conversion);
`"0.000000"` is a reported zero. `CostNotReported` means the response carried no
inline cost. **It is not the same as "unpriced"**: the gateway also omits inline
cost for estimates, missing provider usage, failed attaches, errored or
abandoned streams, and older gateways.

Streams expose the same `metadata`. For sync and async streams, `stream.request_id`
and the header fields start as `None`; iteration opens the HTTP response and
reads the headers before yielding the first event. `stream.metadata.cost` stays
`CostNotReported` until the stream ends normally after its terminal usage event
(the Chat chunk with usage, Messages `message_delta`, or Responses
`response.completed`), so read it after draining the stream. A stream that
errors, is truncated, or is closed early keeps `CostNotReported`.

These streams are context managers (`with stream:` / `async with stream:`), which
close the HTTP response when you stop reading early; `stream.close()` and
`await stream.aclose()` do the same.

To recover the cost of a call after an error or an interrupted stream, look up
its settlement with `GET /api/v1/usage/requests/{request_id}` (needs the
`usage:read` scope). A 404 there can mean not settled yet, unknown, or not
visible to your key.

### Embeddings

```python
result = client.embedding(
    model="openai:text-embedding-3-small",
    input="Hello world",
)

print(result.data[0].embedding)
```

### Listing models

```python
models = client.list_models()
for model in models:
    print(model.id)
```

### Moderation

```python
result = client.moderation(
    model="openai:omni-moderation-latest",
    input="Some text to classify.",
)

print(result.results[0].flagged)
```

### Reranking

```python
result = client.rerank(
    model="cohere:rerank-v3.5",
    query="What is the capital of France?",
    documents=["Paris is the capital of France.", "Berlin is in Germany."],
)

for item in result.results:
    print(item.index, item.relevance_score)
```

### Image generation

```python
result = client.image_generation(
    model="openai:dall-e-3",
    prompt="A watercolor fox in a misty forest",
)

print(result.data[0].url)
```

The gateway returns a typed OpenAI-compatible `ImagesResponse`.

### Audio

Text to speech returns the raw audio bytes:

```python
audio = client.speech(
    model="openai:tts-1",
    input="Hello from otari.",
    voice="alloy",
)
Path("speech.mp3").write_bytes(audio)
```

Transcription uploads audio bytes and returns the parsed response:

```python
result = client.transcription(
    model="openai:whisper-1",
    file=Path("speech.mp3").read_bytes(),
)
print(result.json["text"])
```

### Files

The Files API is currently available on standalone Otari gateways. Upload a
file, inspect or list its metadata, download its bytes, and delete it:

```python
uploaded = client.upload_file(
    file=Path("report.pdf").read_bytes(),
    filename="report.pdf",
    content_type="application/pdf",
)

page = client.list_files(purpose="user_data", limit=50)
while True:
    for item in page["data"]:
        print(item["id"], item["filename"])
    if not page["has_more"]:
        break
    page = client.list_files(purpose="user_data", limit=50, after=page["last_id"])

metadata = client.retrieve_file(uploaded["id"])
Path(metadata["filename"]).write_bytes(client.download_file(uploaded["id"]))
client.delete_file(uploaded["id"])
```

`list_files` returns one page: the gateway's list object with `data`, `has_more`, `first_id` and `last_id`. Pass the previous page's `last_id` as `after` to fetch the next one. The asynchronous client exposes the same methods as coroutines.

### Batch operations

Submit many requests as a single batch job, poll for status, then fetch results once the batch completes. Batch endpoints are scoped to a `provider`.

```python
batch = client.create_batch(
    {
        "model": "openai:gpt-4o-mini",
        "requests": [
            {
                "custom_id": "req-1",
                "body": {
                    "model": "openai:gpt-4o-mini",
                    "messages": [{"role": "user", "content": "Hello!"}],
                },
            },
        ],
        "completion_window": "24h",
    }
)

# Poll for status.
status = client.retrieve_batch(batch.id, provider="openai")

# List batches for a provider.
batches = client.list_batches("openai", {"limit": 20})

# Fetch results once complete (raises BatchNotCompleteError on HTTP 409).
results = client.retrieve_batch_results(batch.id, provider="openai")
for item in results.results:
    print(item.custom_id, item.result)

# Cancel a running batch.
client.cancel_batch(batch.id, provider="openai")
```

### Error handling

HTTP errors from the gateway are mapped to typed exceptions, in both platform and self-hosted mode:

```python
from otari import AuthenticationError, BudgetExceededError, OtariClient, PermissionDeniedError, RateLimitError

try:
    response = client.completion(
        model="openai:gpt-4o-mini",
        messages=[{"role": "user", "content": "Hello!"}],
    )
except BudgetExceededError as e:
    print(f"{e.budget_scope} budget exceeded, resets in {e.retry_after}s (request {e.request_id})")
except PermissionDeniedError as e:
    print(f"Refused ({e.code}): {e.message}")
except AuthenticationError as e:
    print(f"Invalid credentials: {e.message}")
except RateLimitError as e:
    print(f"Rate limited, retry after: {e.retry_after}")
```

Every mapped error carries `status_code`, `code` and `request_id`:

- `code` is the gateway's stable error code, read from the `Otari-Error-Code` header, then `code` in the body (including the Messages envelope), then `detail.code`. It is `None` when the response has none, or when the value is not a snake_case token.
- `request_id` is the `Otari-Request-ID` header the gateway sent with the refusal, for looking the request up later. It is `None` when the request was rejected before the gateway handled it (a `401`, a `422`) or the answer came from a proxy in front of the gateway.

A known gateway code decides the class first:

| Gateway code | Error Class | Notes |
|------------|-------------|-------|
| `budget_exceeded` | `BudgetExceededError` (a `PermissionDeniedError`) | Includes `budget_scope` (`Otari-Budget-Scope`), `retry_after`, and `end_user` / `end_user_budget` for a service key's end user |
| `model_not_allowed`, `model_not_serving`, `user_blocked`, `user_mismatch`, `private_inference_not_allowed`, `country_not_supported`, `web_access_disabled`, `end_user_budget_not_allowed`, `end_user_limit_reached`, `guardrail_violation` | `PermissionDeniedError` | The credentials were accepted and the request was refused by policy. Not an `AuthenticationError` |
| `provider_not_configured`, `provider_credential_rejected`, `guardrail_not_configured` | `ProviderSetupError` | HTTP 424: an operator has to fix the gateway's setup; retrying does not help |
| `rate_limited`, `upstream_rate_limited` | `RateLimitError` | Includes `retry_after` |
| `insufficient_funds`, `pricing_required` | `InsufficientFundsError` | |
| `model_not_found`, `invalid_model` | `ModelNotFoundError` | |

Any other code, or none, falls back to the HTTP status, and the code is still exposed as `code`:

| HTTP Status | Error Class | Description |
|------------|-------------|-------------|
| 400 (capability) | `UnsupportedCapabilityError` | Selected provider does not support the requested capability |
| 401, 403 | `AuthenticationError` | Invalid or missing credentials (a 403 with a known code above maps by code) |
| 402 | `InsufficientFundsError` | Funds or pricing missing |
| 404 | `ModelNotFoundError` | Model not found, or no provider key configured for the requested provider. The exception's `message` carries the gateway's detail. |
| 409 | `BatchNotCompleteError` | Batch results requested before the batch finished. Also the 409 for a call sent with `idempotency_key` whose original is still running (see [Retrying safely](#retrying-safely-idempotency-key)) |
| 424 | `ProviderSetupError` | The gateway is not set up to serve the request |
| 429 | `RateLimitError` | Rate limit exceeded (includes `retry_after`) |
| 502, other 5xx | `UpstreamProviderError` | Upstream provider unreachable |
| 504 | `GatewayTimeoutError` | Gateway timed out waiting for provider |
| 301, 302, 303, 307, 308 | `RedirectError` | Gateway answered with a redirect (includes `location`). The SDK never follows one, because the request carries credentials; set `api_base` to the address the gateway answers on |
| anything else | `OtariError` | |

A streamed request the gateway refuses before its first chunk raises the same errors.

A stream that fails after it opened raises `StreamingError` while you iterate: an
error event from the gateway (its `message`, plus `code` when the event carried
one), a body that ends before the stream's terminator (the response was
truncated), an event the SDK cannot parse, or a transport error or timeout while
reading. Events already yielded are partial output. A Responses
`response.failed` event is not an error: it is yielded like any other event.

Timeouts and cancellation have their own error types; see
[Timeouts and cancellation](#timeouts-and-cancellation).

### Async usage

Every method on `OtariClient` has an asynchronous counterpart on `AsyncOtariClient`. It accepts the same constructor arguments and exposes the same methods, but they are coroutines you `await` (and streams are async iterables):

```python
import asyncio

from otari import AsyncOtariClient


async def main() -> None:
    async with AsyncOtariClient(platform_token="tk_your_api_token") as client:
        response = await client.completion(
            model="openai:gpt-4o-mini",
            messages=[{"role": "user", "content": "Hello!"}],
        )
        print(response.choices[0].message.content)

        stream = await client.completion(
            model="openai:gpt-4o-mini",
            messages=[{"role": "user", "content": "Tell me a story."}],
            stream=True,
        )
        async for chunk in stream:
            content = chunk.choices[0].delta.content
            if content:
                print(content, end="", flush=True)


asyncio.run(main())
```

### Context manager

The client supports a context manager for automatic cleanup:

```python
with OtariClient(api_base="http://localhost:8000") as client:
    response = client.completion(
        model="openai:gpt-4o-mini",
        messages=[{"role": "user", "content": "Hello!"}],
    )
```

`AsyncOtariClient` supports the async equivalent:

```python
async with AsyncOtariClient(api_base="http://localhost:8000") as client:
    response = await client.completion(
        model="openai:gpt-4o-mini",
        messages=[{"role": "user", "content": "Hello!"}],
    )
```

### Timeouts and cancellation

By default the SDK sets no timeout of its own. Bound requests with the explicit
`Timeouts` knobs, in seconds:

| Knob | Applies to | Measured from, to |
|------|------------|-------------------|
| `connect` | every request | opening the TCP connection until TLS is established |
| `headers` | streaming requests | sending the request until the status and headers arrive (falls back to `total` when unset) |
| `total` | non-streaming requests | sending the request until the body has been read. It never bounds a stream's body |
| `idle` | streaming body | the longest gap between two received chunks of bytes |

```python
from otari import OtariClient, RequestOptions, Timeouts

client = OtariClient(
    api_base="http://localhost:8000",
    timeout=Timeouts(connect=5, total=60, headers=30, idle=60),
)

# Per call: set fields override the client's, unset fields inherit, None disables.
client.embedding(
    model="openai:text-embedding-3-small",
    input="hello",
    request_options=RequestOptions(timeout=Timeouts(total=10)),
)
stream = client.completion(
    model="openai:gpt-4o-mini",
    messages=[{"role": "user", "content": "Tell me a long story."}],
    stream=True,
    request_options=RequestOptions(timeout=Timeouts(idle=None)),
)
# RequestOptions(timeout=None) turns every SDK timeout off for that call.
```

Layering: per-call `request_options` override the client's `Timeouts` field by
field; every field defaults to unset (inherit) and `None` disables it. Zero,
negative and non-finite values raise `ValueError` when the `Timeouts` is built.
Every method accepts `request_options`, including the `with_response_metadata`
variants and `client.mcp`; it is never sent to the gateway. The control-plane
client (`client.control_plane`) is not covered: pass the generated
`_request_timeout` to its methods directly.

The gateway sends a keepalive on open streams every 15 seconds by default (a
`: keepalive` comment, or a `ping` event on `/messages`), and those bytes reset
`idle`. Keep `idle` above that interval: 60 seconds is a safe choice. A long wait
for the first token is therefore not reported as idle.

**What you get when something fires:**

| Source | Raised as |
|--------|-----------|
| An SDK knob before the response is usable (`connect`, `headers`, `total`) | `RequestTimeoutError` with `phase` and `timeout` (the configured seconds). It is also a builtin `TimeoutError` |
| The `idle` knob while reading an open stream | `StreamIdleTimeoutError`: both a `RequestTimeoutError` (`phase="idle"`) and a `StreamingError`, so existing `except StreamingError` code still catches it. The stream never ends quietly |
| Your own `asyncio.timeout(...)` | your `TimeoutError`, not a `RequestTimeoutError` |
| Task cancellation (`task.cancel()`) | `asyncio.CancelledError`, unwrapped |
| Closing a stream yourself (`close()`, `aclose()`, leaving `with` or `async with`) | nothing: the stream stops silently and the connection is closed |
| The gateway answering HTTP 504 | `GatewayTimeoutError`, which is unrelated to `RequestTimeoutError` |
| The legacy `timeout=<float>` (below) | unchanged: the raw `httpx` timeout exception, or `StreamingError` once a stream is open |

Native controls compose with the knobs, and whichever fires first wins. With the
async client, use them as usual:

```python
import asyncio

async with asyncio.timeout(30):  # your deadline: raises your TimeoutError
    response = await client.completion(
        model="openai:gpt-4o-mini",
        messages=[{"role": "user", "content": "Hello!"}],
    )
```

**The legacy `timeout=<float>`.** A plain number (`OtariClient(timeout=30)`)
keeps exactly its earlier meaning: it is the `httpx` client's timeout, so it
bounds only the requests the SDK sends through `httpx` (streams, audio, file
upload, download and delete, and MCP), and it does not bound the generated
non-streaming calls (chat, responses, messages, embeddings, moderation, rerank,
images, models, file listing and batches). Its errors are unchanged too. Use
`Timeouts` to bound those calls; a per-call `RequestOptions` applies on top of
either form.

**Caveats:**

- Synchronous non-streaming calls use urllib3, which applies `total` to
  connecting and to each socket read rather than as one wall clock. Waiting for
  the response headers is bounded exactly, but a body that trickles in slowly
  can overrun `total` by up to one read interval. urllib3 also retries a
  timed-out connection (up to three times), and a timed-out read of an
  idempotent `GET`, so those can take a multiple of the budget. The async client
  bounds the whole call with `asyncio.timeout`, so its `total` is a wall clock.
- On the synchronous streaming path, `headers` bounds connecting and waiting for
  the headers separately (the async client bounds them together).
- The async client runs non-streaming calls in a worker thread
  (`asyncio.to_thread`), because the generated core is synchronous. Cancelling
  the task, or your `asyncio.timeout` firing, returns control at once, but the
  worker thread keeps the HTTP request running until it finishes. With an
  explicit `total`, the thread is bounded by the same budget; without one, it
  runs until the gateway answers.
- Cancelling or timing out stops the gateway from generating more, but the work
  it already did may still be charged.

### Retrying safely (Idempotency-Key)

A buffered (non-streaming) call can lose its response after the gateway has
already run and billed it: the connection drops, or one of your timeouts fires.
Retrying blindly would run and bill it again. To make that retry safe, opt in by
passing your own key to `completion`, `message` or `response` (on `OtariClient`,
`AsyncOtariClient` and their `with_response_metadata` variants):

```python
import time
import uuid

import urllib3

from otari import OtariClient, OtariError, RequestTimeoutError

client = OtariClient(api_base="http://localhost:8000", api_key="...")
params = {
    "model": "openai:gpt-4o-mini",
    "messages": [{"role": "user", "content": "Summarize this ticket."}],
}
key = str(uuid.uuid4())  # one key per logical request; store it with the request

for attempt in range(5):
    try:
        result = client.with_response_metadata.completion(**params, idempotency_key=key)
        break
    except (urllib3.exceptions.HTTPError, RequestTimeoutError):
        time.sleep(2**attempt)  # outcome unknown: resend the same params with the same key
    except OtariError as e:
        if e.status_code != 409:
            raise
        time.sleep(5)  # the original is still running; wait, then resend with the same key
else:
    raise RuntimeError("gave up; the request may or may not have run")

print(result.idempotent_replayed, result.request_id)
```

How it works and what it does not promise:

- **Opt-in and caller-owned.** The SDK sends the key only in the
  `Idempotency-Key` header, never in the body. It never generates a key and
  **never retries on its own**: the loop above is yours. A key is 1 to 255
  printable ASCII characters with no leading or trailing whitespace (a UUID
  works); anything else raises `ValueError` before a request is sent, as does
  a key in `default_headers`.
- **Same request, same key.** A retry is answered from the stored response only
  when it is the identical request: the same params and the same values for the
  headers that change what a request does (`Otari-Tags`, `Otari-Conversation-Id`,
  `Otari-Router`, `Otari-Web-Search`, `Otari-Web-Fetch`, `Otari-Code-Execution`,
  `Otari-End-User-Budget`, `anthropic-beta`). Use a new key for any changed
  request. Never switch keys while the original may still be running: a new key
  runs and bills again.
- **Replay indicator.** `result.idempotent_replayed` (also
  `result.metadata.idempotent_replayed`) is `True` when the gateway answered
  from its stored response, without calling the provider or billing again;
  `result.request_id` is then the original request's ID and the body (including
  `usage.cost_usd`) is the original's. The gateway sends the header only on a
  replay, so a call it executed has `None`. **`None` does not prove the call ran
  once**: a gateway that ignores the key never sends the header either.
- **Lost responses.** The SDK reports a dropped connection with the same error
  as without a key (urllib3's `ProtocolError` or another `urllib3` transport
  error), and an explicit timeout as `RequestTimeoutError`. Neither means the
  call failed: the outcome is unknown, so resend with the same key.
- **In flight and conflicts.** A retry while the original is still running gets
  HTTP 409 with `Retry-After: 5`; reusing a key for a different request gets
  HTTP 422. The gateway sends no error code that tells these apart from other
  409 and 422 answers, so the SDK does not classify them: the 409 surfaces as
  `BatchNotCompleteError` (its status fallback) and the 422 as `OtariError`,
  each with `status_code` set, `code` set to `None` and `request_id`. Check
  `status_code`, and read `Retry-After` from `e.original_error.headers`.
- **Buffered calls only.** `stream=True` with a key raises `ValueError` before a
  request is sent, because the gateway ignores the key on a stream. MCP
  execution has no replay (`client_execution_id` is correlation, not
  idempotency), and no other method takes a key.
- **Gateway configuration.** Replay works only when the gateway has idempotency
  enabled: a retention above zero (`idempotency_retention_sec`, 24 hours by
  default) and `OTARI_SECRET_KEY`, which encrypts the stored response (a
  SQLite deployment generates one). Otherwise the gateway ignores the key
  silently and every retry runs and bills again. Even when enabled, a keyed
  retry runs again if the response was larger than 8 MiB, the retention passed,
  the secret key was rotated, the original failed, or the gateway stopped after
  the provider answered but before it stored the response.

## Development

```bash
# Create a virtual environment
python -m venv .venv
source .venv/bin/activate

# Install with dev dependencies
pip install -e ".[dev]"

# Run unit tests
pytest tests/

# Lint
ruff check src/ tests/

# Type-check
mypy src/
```

## Documentation

- **[Full Documentation](https://mozilla-ai.github.io/otari/)** - Complete guides and API reference
- **[Supported Providers](https://mozilla-ai.github.io/otari/providers/)** - List of all supported LLM providers
- **[Gateway Documentation](https://mozilla-ai.github.io/otari/gateway/overview/)** - Gateway setup and deployment
- **[TypeScript SDK](https://github.com/mozilla-ai/otari-sdk-ts)** - The TypeScript SDK for Node.js applications
- **[otari Platform (Beta)](https://otari.ai/)** - Hosted control plane for key management, usage tracking, and cost visibility

## Contributing

We welcome contributions from developers of all skill levels! Please see the [Contributing Guide](https://github.com/mozilla-ai/otari/blob/main/CONTRIBUTING.md) or open an issue to discuss changes.

## License

This project is licensed under the Apache License 2.0 - see the [LICENSE](LICENSE) file for details.
