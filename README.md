<p align="center">
  <img src="assets/otari-logo.svg" width="320" alt="otari logo"/>
</p>

<div align="center">

# Otari Python SDK

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)
[![PyPI](https://img.shields.io/pypi/v/otari)](https://pypi.org/project/otari/)
<a href="https://discord.gg/ZfZPfTdtSe">
    <img src="https://img.shields.io/static/v1?label=Chat%20on&message=Discord&color=blue&logo=Discord&style=flat-square" alt="Discord">
</a>

**The Python client for [Otari](https://github.com/mozilla-ai/otari), the open-source AI gateway behind [otari.ai](https://otari.ai/).**
One typed interface to many model providers, with budgets, virtual keys and usage tracking handled by the gateway.

[TypeScript SDK](https://github.com/mozilla-ai/otari-sdk-ts) | [Go SDK](https://github.com/mozilla-ai/otari-sdk-go) | [Rust SDK](https://github.com/mozilla-ai/otari-sdk-rust) | [Documentation](https://github.com/mozilla-ai/otari/blob/main/docs/index.md) | [otari.ai](https://otari.ai/)

</div>

`OtariClient` (synchronous) and `AsyncOtariClient` send requests to an Otari gateway over HTTP and return typed
responses and typed errors. The same client works against both ways of running Otari:

| | Hosted | Self-hosted |
|---|---|---|
| Where | [otari.ai](https://otari.ai/), a US region and an EU region | A gateway you run ([self-hosted quickstart](https://github.com/mozilla-ai/otari/blob/main/docs/self-hosted-quickstart.md)) |
| Origin | `https://api.otari.ai` (US, the default) or `https://eu.api.otari.ai` (EU) | Your own, for example `http://localhost:8000` |
| Credential | A workspace API key created in the dashboard | An API key you create on your gateway |
| Environment | `OTARI_AI_TOKEN`; for US, unset `OTARI_API_BASE`; for EU, set it to the EU origin ([setup](#hosted-mode)) | `OTARI_API_BASE` and `OTARI_API_KEY`, with `OTARI_AI_TOKEN` unset ([setup](#self-hosted-mode)) |

> New to Otari? The [Otari repo](https://github.com/mozilla-ai/otari) explains what it is and why you would use it.

## Requirements and installation

### Requirements

- Python 3.11 or newer
- An Otari gateway to talk to: a hosted [otari.ai](https://otari.ai/) account, or your own [self-hosted gateway](https://github.com/mozilla-ai/otari/blob/main/docs/self-hosted-quickstart.md)

### Installation

```bash
pip install otari
```

or, with [uv](https://docs.astral.sh/uv/):

```bash
uv add otari
```

> **Published release and `main`.** This README describes the `main` branch. Sections marked **Next release** use
> APIs that are not in otari 0.74.0, the version on PyPI, yet. To try them before the release, install from source:
> `pip install "otari @ git+https://github.com/mozilla-ai/otari-sdk-python"`. Everything not marked works with 0.74.0.

## Quickstart

This sends one request through hosted Otari. To use your own gateway instead, see
[Self-hosted mode](#self-hosted-mode).

1. Sign in to [otari.ai](https://otari.ai/dashboard) and open your workspace.
2. Open the **API keys** page and click **Create API key**. Name it, and optionally limit it to specific models. Copy
   the token right away: it is shown once. Treat it like a password and keep it out of source control.
3. Open the **Models** page, choose a model your key can use, click **Use this model**, and copy the model selector.
   A model that is listed is not guaranteed to be callable by your key: if a call answers "model not found", choose
   another model (see [Errors](#errors)).
4. Put both in your environment. Clear any `OTARI_API_BASE` left in your shell from another setup first: the client
   sends your key to that origin, so a stale value points it at the wrong gateway. For the US region (the default),
   unset it:

```bash
unset OTARI_API_BASE   # US region: the SDK's default origin applies
export OTARI_AI_TOKEN="<the API key you just created>"
export OTARI_MODEL="<the model selector you copied>"
```

For an EU account, set the EU origin instead of unsetting it, and export the same two variables:

```bash
export OTARI_API_BASE="https://eu.api.otari.ai"
export OTARI_AI_TOKEN="<the API key you just created>"
export OTARI_MODEL="<the model selector you copied>"
```

Save this as `quickstart.py`:

```python
import os

from otari import OtariClient

client = OtariClient()  # reads OTARI_AI_TOKEN (and OTARI_API_BASE, if set)

response = client.completion(
    model=os.environ["OTARI_MODEL"],
    messages=[{"role": "user", "content": "Say hello in one short sentence."}],
)

print(response.choices[0].message.content)
```

Run it:

```bash
python quickstart.py
```

The request then shows up under **Traces**, in its **Requests** view, in the dashboard. For the full hosted walkthrough
see the [hosted quickstart](https://github.com/mozilla-ai/otari/blob/main/docs/quickstart.md).

## Authentication

The client has two authentication modes. When you pass no credentials, it picks the mode from the environment.

### Hosted mode

Hosted mode targets [otari.ai](https://otari.ai/). The workspace API key (called the *platform token* in this SDK) is
sent as `Authorization: Bearer <token>`. Setting `OTARI_AI_TOKEN` selects it.

Each region is a separate account with its own keys, and a key only works against its own region's origin:

| Region | Origin (what you pass as `api_base`) |
|---|---|
| United States (default) | `https://api.otari.ai` |
| European Union | `https://eu.api.otari.ai` |

With no `api_base`, the client uses the US origin. For an EU account, name the origin explicitly:

```python
from otari import OtariClient

client = OtariClient(
    platform_token="<your workspace API key>",
    api_base="https://eu.api.otari.ai",
)
```

or set it in the environment, where `OtariClient()` picks it up:

```bash
export OTARI_AI_TOKEN="<your workspace API key>"
export OTARI_API_BASE="https://eu.api.otari.ai"
```

If a stale `OTARI_API_BASE` is left over in your shell from another setup, run one of these, not both. For the US
region, unset it so the SDK default applies:

```bash
unset OTARI_API_BASE
```

For the EU region, set it to the EU origin:

```bash
export OTARI_API_BASE="https://eu.api.otari.ai"
```

Custom origins are supported, but the SDK sends your credential to whatever origin you name: point it only at an origin
you trust.

A key sent to the other region's origin is refused with HTTP 421 naming the host it belongs to. The SDK raises
`OtariError` with `status_code == 421`.

### Self-hosted mode

Self-hosted mode targets a gateway you run. The API key is sent in the `Otari-Key` header, and `api_base` is required:
the client cannot guess where you host it. Use an application API key created on your gateway (the `key` returned by
`POST /api/v1/keys`), not the gateway's master key. Set up the gateway first with the
[self-hosted quickstart](https://github.com/mozilla-ai/otari/blob/main/docs/self-hosted-quickstart.md), and give it
provider credentials so it can reach a model.

```python
from otari import OtariClient

client = OtariClient(
    api_base="http://localhost:8000",  # the origin of your gateway
    api_key="<your gateway API key>",
)
```

or set it in the environment. Unset the hosted variable first: an `OTARI_AI_TOKEN` left in your shell would otherwise
select hosted mode (see the resolution order below).

```bash
unset OTARI_AI_TOKEN
export OTARI_API_BASE="http://localhost:8000"
export OTARI_API_KEY="<your gateway API key>"
```

`api_base` is always the gateway **origin**, with no path prefix. The SDK appends the API root, `/api/v1`, itself, so
`http://localhost:8000` reaches `http://localhost:8000/api/v1/chat/completions`. Never append `/api/v1` yourself: a
value that already ends in it raises `ValueError`.

### Environment variables

| Variable | Mode | Purpose |
|----------|------|---------|
| `OTARI_AI_TOKEN` | Hosted | Workspace API key, sent as `Authorization: Bearer …`. |
| `OTARI_API_BASE` | Both | Gateway origin, with no path prefix. Required for self-hosted; for hosted it overrides the US default (for example the EU origin). |
| `OTARI_API_KEY` | Self-hosted | API key, sent in the `Otari-Key` header. |
| `OTARI_ADMIN_KEY` | Either | Admin or master key for the control-plane endpoints (`client.control_plane`). Required for a self-hosted gateway. |

The control-plane client (`client.control_plane`, for keys, users, budgets, pricing and usage) needs an admin
credential. The SDK uses the first of these that is set:

1. the `admin_key` argument;
2. `OTARI_ADMIN_KEY`;
3. in hosted mode only (from the next release), your platform token.

For a self-hosted gateway, pass the gateway's master key as `admin_key` or set `OTARI_ADMIN_KEY`.

> **Next release.** From the next release, the platform token is a control-plane fallback in hosted mode only, so an
> `OTARI_AI_TOKEN` in your environment is not sent to your self-hosted gateway. Without `admin_key` or
> `OTARI_ADMIN_KEY`, `client.control_plane` then raises `OtariError`. In 0.74.0 the platform token is also a fallback in
> self-hosted mode: with `OTARI_AI_TOKEN` set and no admin key, it is sent to your gateway as the control-plane
> credential. With 0.74.0, when you manage a self-hosted gateway, set `admin_key` or `OTARI_ADMIN_KEY` and unset
> `OTARI_AI_TOKEN`.

Resolution order: an explicit `api_key` argument selects self-hosted mode; otherwise a platform token (argument or
`OTARI_AI_TOKEN`) selects hosted mode, even when `OTARI_API_KEY` is also set; otherwise the client is self-hosted and
needs `api_base`. Explicit arguments beat environment variables.

## Usage

The examples assume a client configured from the environment and a model from `OTARI_MODEL`. Replace placeholders such
as `<embedding-model>` with a model from the **Models** page (or `client.list_models()`) that serves that endpoint.

```python
import os

from otari import OtariClient

client = OtariClient()
MODEL = os.environ["OTARI_MODEL"]
```

Which endpoints a model serves depends on its provider. The gateway's `GET /api/v1/models` response and its OpenAPI
document are the authority for a given deployment. The Files API is currently available on standalone gateways only.

### Chat completions

```python
response = client.completion(
    model=MODEL,
    messages=[{"role": "user", "content": "Hello!"}],
)

print(response.choices[0].message.content)
```

### Streaming

Pass `stream=True` and iterate the typed chunks. Wrap the stream in `contextlib.closing` so the connection is closed
even when you stop reading early:

```python
from contextlib import closing

with closing(
    client.completion(
        model=MODEL,
        messages=[{"role": "user", "content": "Tell me a story."}],
        stream=True,
    )
) as stream:
    for chunk in stream:
        content = chunk.choices[0].delta.content if chunk.choices else None
        if content:
            print(content, end="", flush=True)
```

Leaving the `with` block, even through `break` or an exception, closes the HTTP response and releases the connection.

> **Next release.** Streams from `client.with_response_metadata` are themselves context managers (`with stream:`), and
> a stream that fails after it opened raises `StreamingError` (see [Errors](#errors)). In 0.74.0 a truncated stream
> ends silently.

### Responses API

```python
response = client.response(
    model=MODEL,
    input="Summarize this in one sentence.",
)

print(response["output"][0]["content"][0]["text"])
```

`response(...)` returns the gateway's Responses object as a plain `dict` (there is no `output_text` shortcut): the
generated text is in `output[...]["content"][...]["text"]`.

### Messages API

The gateway's `/messages` endpoint (Anthropic message shape) is exposed as `message(...)`. `max_tokens` is required.
With `stream=True` it yields raw message-stream event dicts, as `response(..., stream=True)` yields raw Responses
events.

```python
message = client.message(
    model=MODEL,
    messages=[{"role": "user", "content": "Hello!"}],
    max_tokens=256,
)

print(message.content)
```

### Embeddings

```python
result = client.embedding(
    model="<embedding-model>",
    input="Hello world",
)

print(result.data[0].embedding)
```

### Listing models

```python
for model in client.list_models():
    print(model.id)
```

Use one of these ids, or a selector copied from the **Models** page, as `model`. Listing a model does not guarantee your
key can call it.

### Moderation

```python
result = client.moderation(
    model="<moderation-model>",
    input="Some text to classify.",
)

print(result.results[0].flagged)
```

### Reranking

```python
result = client.rerank(
    model="<rerank-model>",
    query="What is the capital of France?",
    documents=["Paris is the capital of France.", "Berlin is in Germany."],
)

for item in result.results:
    print(item.index, item.relevance_score)
```

### Image generation

```python
result = client.image_generation(
    model="<image-model>",
    prompt="A watercolor fox in a misty forest",
)

print(result.data[0].url)
```

The gateway returns a typed OpenAI-compatible `ImagesResponse`.

### Audio

Text to speech returns the raw audio bytes:

```python
from pathlib import Path

audio = client.speech(
    model="<speech-model>",
    input="Hello from Otari.",
    voice="alloy",
)
Path("speech.mp3").write_bytes(audio)
```

Transcription uploads audio bytes and returns the parsed response:

```python
from pathlib import Path

result = client.transcription(
    model="<transcription-model>",
    file=Path("speech.mp3").read_bytes(),
)
print(result.json["text"])
```

### Files

The Files API is currently available on standalone Otari gateways. Upload a file, inspect or list its metadata,
download its bytes, and delete it:

```python
from pathlib import Path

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
print(metadata["id"], metadata["filename"])

# Choose the output path yourself; do not build it from the stored filename.
Path("report-downloaded.pdf").write_bytes(client.download_file(uploaded["id"]))
client.delete_file(uploaded["id"])
```

`list_files` returns one page: the gateway's list object with `data`, `has_more`, `first_id` and `last_id`. Pass the
previous page's `last_id` as `after` to fetch the next one. The asynchronous client exposes the same methods as
coroutines.

### Batch operations

Submit many requests as a single batch job, poll for status, then fetch results once the batch completes. Batch
endpoints are scoped to a `provider`.

```python
import time

PROVIDER = "<provider>"  # the provider that serves the batch

batch = client.create_batch(
    {
        "model": MODEL,
        "requests": [
            {
                "custom_id": "req-1",
                "body": {
                    "model": MODEL,
                    "messages": [{"role": "user", "content": "Hello!"}],
                },
            },
        ],
        "completion_window": "24h",
    }
)

# Poll until the batch reaches a final status.
FINAL = {"completed", "failed", "expired", "cancelled"}
status = client.retrieve_batch(batch.id, provider=PROVIDER)
while status.status not in FINAL:
    time.sleep(30)
    status = client.retrieve_batch(batch.id, provider=PROVIDER)

# Fetch results once complete (raises BatchNotCompleteError on HTTP 409 if it is not).
# Next release: 0.74.0 returns an empty list of results.
if status.status == "completed":
    results = client.retrieve_batch_results(batch.id, provider=PROVIDER)
    for item in results.results:
        print(item.custom_id, item.result)

# List batches for a provider (next release: 0.74.0 returns an empty list).
batches = client.list_batches(PROVIDER, {"limit": 20})
```

To stop a batch that is still running, cancel it instead of waiting for it:

```python
client.cancel_batch(batch.id, provider=PROVIDER)
```

> **Next release.** In 0.74.0, `retrieve_batch_results` returns an empty `results` list even for a completed batch
> (fixed by [#262](https://github.com/mozilla-ai/otari-sdk-python/pull/262)), and `list_batches` returns an
> empty list (fixed by [#264](https://github.com/mozilla-ai/otari-sdk-python/pull/264)). Both fixes are on `main`. The other calls in
> this example work with 0.74.0. Once released, `list_batches` returns the same batch objects as `retrieve_batch`.

### Response metadata

`client.with_response_metadata` runs Chat, Messages and Responses calls and returns the result together with the
`Otari-Request-ID` of that one call. The client keeps no "last response" state, so concurrent calls never mix up their
ids:

```python
result = client.with_response_metadata.completion(
    model=MODEL,
    messages=[{"role": "user", "content": "Hello!"}],
)

print(result.request_id)  # quote it when you contact support or look the request up
print(result.data.choices[0].message.content)
```

`request_id` is `None` when the gateway sent no `Otari-Request-ID` header (for example a proxy answered, or a
standalone server that does not send it). A streaming call returns a stream whose `request_id` is `None` until
iteration opens the response, and set before the first event is yielded.

> **Next release.** `result.metadata` adds the served-by headers and the call's inline cost, for Chat, Messages and
> Responses, sync and async, streaming and not. The request id above works in 0.74.0 and later.

```python
from otari import CostReported

result = client.with_response_metadata.message(
    model=MODEL,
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

A field is `None` when the gateway did not send it or sent a value the SDK could not parse. **Absent is not zero**:
`None` never means `0` or `False`. Standalone and non-Otari servers may send none of these headers; the call still
succeeds. `result.request_id` is kept and equals `result.metadata.request_id`.

`cost` is `CostReported` only when the gateway reported both a six-decimal `cost_usd` and a `pricing_source`. Amounts
stay strings (no float conversion); `"0.000000"` is a reported zero. `CostNotReported` means the response carried no
inline cost. **It is not the same as "unpriced"**: the gateway also omits inline cost for estimates, missing provider
usage, failed attaches, errored or abandoned streams, and older gateways.

Streams expose the same `metadata`. For sync and async streams, `stream.request_id` and the header fields start as
`None`; iteration opens the HTTP response and reads the headers before yielding the first event. `stream.metadata.cost`
stays `CostNotReported` until the stream ends normally after its terminal usage event (the Chat chunk with usage,
Messages `message_delta`, or Responses `response.completed`), so read it after draining the stream. A stream that
errors, is truncated, or is closed early keeps `CostNotReported`. These streams are context managers (`with stream:` /
`async with stream:`); `stream.close()` and `await stream.aclose()` do the same.

To recover the cost of a call after an error or an interrupted stream, look up its settlement with
`GET /api/v1/usage/requests/{request_id}` (needs the `usage:read` scope). A 404 there can mean not settled yet,
unknown, or not visible to your key.

### Async usage

Every method on `OtariClient` has an asynchronous counterpart on `AsyncOtariClient`. It accepts the same constructor
arguments and exposes the same methods, but they are coroutines you `await` (and streams are async iterables):

```python
import asyncio
import os

from otari import AsyncOtariClient


async def main() -> None:
    model = os.environ["OTARI_MODEL"]
    async with AsyncOtariClient() as client:
        response = await client.completion(
            model=model,
            messages=[{"role": "user", "content": "Hello!"}],
        )
        print(response.choices[0].message.content)

        stream = await client.completion(
            model=model,
            messages=[{"role": "user", "content": "Tell me a story."}],
            stream=True,
        )
        async for chunk in stream:
            content = chunk.choices[0].delta.content if chunk.choices else None
            if content:
                print(content, end="", flush=True)


asyncio.run(main())
```

### Context manager

Both clients are context managers that release their connections on exit:

```python
with OtariClient() as client:
    response = client.completion(
        model=MODEL,
        messages=[{"role": "user", "content": "Hello!"}],
    )
```

`AsyncOtariClient` supports the async equivalent:

```python
from otari import AsyncOtariClient

async with AsyncOtariClient() as client:
    response = await client.completion(
        model=MODEL,
        messages=[{"role": "user", "content": "Hello!"}],
    )
```

Run it inside a coroutine, as in the example above.

### Timeouts and cancellation

> **Next release.** Not in 0.74.0, where `OtariClient(timeout=<float>)` is the only timeout option.

By default the SDK sets no timeout of its own. Bound requests with the explicit `Timeouts` knobs, in seconds:

| Knob | Applies to | Measured from, to |
|------|------------|-------------------|
| `connect` | every request | opening the TCP connection until TLS is established |
| `headers` | streaming requests | sending the request until the status and headers arrive (falls back to `total` when unset) |
| `total` | non-streaming requests | sending the request until the body has been read. It never bounds a stream's body |
| `idle` | streaming body | the longest gap between two received chunks of bytes |

```python
from otari import OtariClient, RequestOptions, Timeouts

client = OtariClient(timeout=Timeouts(connect=5, total=60, headers=30, idle=60))

# Per call: set fields override the client's, unset fields inherit, None disables.
client.embedding(
    model="<embedding-model>",
    input="hello",
    request_options=RequestOptions(timeout=Timeouts(total=10)),
)
stream = client.completion(
    model=MODEL,
    messages=[{"role": "user", "content": "Tell me a long story."}],
    stream=True,
    request_options=RequestOptions(timeout=Timeouts(idle=None)),
)
# RequestOptions(timeout=None) turns every SDK timeout off for that call.
```

Layering: per-call `request_options` override the client's `Timeouts` field by field; every field defaults to unset
(inherit) and `None` disables it. Zero, negative and non-finite values raise `ValueError` when the `Timeouts` is built.
Every method accepts `request_options`, including the `with_response_metadata` variants and `client.mcp`; it is never
sent to the gateway. The control-plane client (`client.control_plane`) is not covered: pass the generated
`_request_timeout` to its methods directly.

The gateway sends a keepalive on open streams every 15 seconds by default (a `: keepalive` comment, or a `ping` event
on `/messages`), and those bytes reset `idle`. Keep `idle` above that interval: 60 seconds is a safe choice. A long wait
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
| The legacy `timeout=<float>` (below) | unchanged: the raw `httpx` timeout exception, or `StreamingError` once a stream is open. On `client.mcp` it is `MCPOutcomeUnknownError` for `execute` and `MCPError` for discovery, never a raw `httpx` exception |

On `client.mcp`, an explicit knob that fires raises the MCP error for that call (`MCPOutcomeUnknownError` for `execute`, whose tool may already have run; `MCPError` for discovery), with the `RequestTimeoutError` as its `__cause__`.

Native controls compose with the knobs, and whichever fires first wins. With the async client, use them as usual:

```python
import asyncio
import os

from otari import AsyncOtariClient


async def main() -> None:
    async with AsyncOtariClient() as client:
        async with asyncio.timeout(30):  # your deadline: raises your TimeoutError
            response = await client.completion(
                model=os.environ["OTARI_MODEL"],
                messages=[{"role": "user", "content": "Hello!"}],
            )
        print(response.choices[0].message.content)


asyncio.run(main())
```

**The legacy `timeout=<float>`.** A plain number (`OtariClient(timeout=30)`) keeps exactly its earlier meaning: it is
the `httpx` client's timeout, so it bounds only the requests the SDK sends through `httpx` (streams, audio, file upload,
download and delete, and MCP), and it does not bound the generated non-streaming calls (chat, responses, messages,
embeddings, moderation, rerank, images, models, file listing and batches). Its errors are unchanged too. Use `Timeouts`
to bound those calls; a per-call `RequestOptions` applies on top of either form.

**Caveats:**

- Synchronous non-streaming calls use urllib3, which applies `total` to connecting and to each individual socket read,
  not as one wall clock. A response body that keeps trickling in, with each read arriving within `total`, can take much
  longer than `total` overall. urllib3 also retries a timed-out connection (up to three times), and a timed-out read of
  an idempotent `GET`, so those can take a multiple of the budget. The async client bounds the await with
  `asyncio.timeout`, so its `total` is a wall clock for your code.
- On the synchronous streaming path, `headers` bounds connecting and waiting for the headers separately (the async
  client bounds them together).
- The async client runs non-streaming calls in a worker thread (`asyncio.to_thread`), because the generated core is
  synchronous. Cancelling the task, or your `asyncio.timeout` firing, returns control at once, but the worker thread
  keeps the HTTP request running until it finishes, and `asyncio.run()` waits for that thread when it exits. With an
  explicit `total`, that thread's urllib3 reads are bounded individually as described above (not as one wall clock);
  without one, it runs until the gateway answers.
- Cancelling or timing out only stops your code from waiting. The gateway may keep processing the request, and it may
  still be billed. Treat the outcome as unknown, and see [Retrying safely](#retrying-safely-idempotency-key) before you
  resend a call.

### Retrying safely (Idempotency-Key)

> **Next release.** Not in 0.74.0.

A buffered (non-streaming) call can lose its response after the gateway has already run and billed it: the connection
drops, or one of your timeouts fires. Retrying blindly would run and bill it again. To make that retry safe, opt in by
passing your own key to `completion`, `message` or `response` (on `OtariClient`, `AsyncOtariClient` and their
`with_response_metadata` variants):

```python
import time
import uuid

import urllib3

from otari import OtariClient, OtariError, RequestTimeoutError

client = OtariClient()
params = {
    "model": MODEL,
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
        # The original is still running: wait as the gateway asks, then resend with the same key.
        headers = {k.lower(): v for k, v in (getattr(e.original_error, "headers", None) or {}).items()}
        try:
            delay = max(0, int(headers.get("retry-after", "")))
        except ValueError:
            delay = 5  # missing, an HTTP date, or malformed: use a fallback
        time.sleep(delay)
else:
    raise RuntimeError("gave up; the request may or may not have run")

print(result.idempotent_replayed, result.request_id)
```

How it works and what it does not promise:

- **Opt-in and caller-owned.** The SDK sends the key only in the `Idempotency-Key` header, never in the body. It never
  generates a key and **never retries on its own**: the loop above is yours. A key is 1 to 255 printable ASCII
  characters with no leading or trailing whitespace (a UUID works). A key that is not a string raises `TypeError`, and
  any other invalid key raises `ValueError`, both before a request is sent. An `Idempotency-Key` in `default_headers` is
  rejected with `ValueError` only when you also pass a per-call key, so that exactly one value is sent.
- **Same request, same key.** A retry is answered from the stored response only when it is the identical request: the
  same params and the same values for the headers that change what a request does (`Otari-Tags`,
  `Otari-Conversation-Id`, `Otari-Router`, `Otari-Web-Search`, `Otari-Web-Fetch`, `Otari-Code-Execution`,
  `Otari-End-User-Budget`, `anthropic-beta`). Use a new key for any changed request. Never switch keys while the
  original may still be running: a new key runs and bills again.
- **Replay indicator.** `result.idempotent_replayed` (also `result.metadata.idempotent_replayed`) is `True` when the
  gateway answered from its stored response, without calling the provider or billing again; `result.request_id` (the
  `Otari-Request-ID` the gateway sent, `None` when it sent none) is then the original request's ID and the body (including `usage.cost_usd`) is the original's. The gateway sends
  `Otari-Idempotent-Replayed` only on a replay, so a call it executed has `None`. **`None` does not prove the call ran once**: a gateway that
  ignores the key never sends the header either.
- **Lost responses.** The SDK reports a dropped connection with the same error as without a key (urllib3's
  `ProtocolError` or another `urllib3` transport error), and an explicit timeout as `RequestTimeoutError`. Neither means
  the call failed: the outcome is unknown, so resend with the same key.
- **In flight and conflicts.** A retry while the original is still running gets HTTP 409 with a `Retry-After` header; reusing
  a key for a different request gets HTTP 422. The gateway sends no error code that tells these apart from other 409 and
  422 answers, so the SDK does not classify them: the 409 surfaces as `BatchNotCompleteError` (its status fallback) and
  the 422 as `OtariError`, each with `status_code` set and `code` set to `None`. `request_id` is the `Otari-Request-ID`
  header when the gateway sent a valid one, otherwise `None`. Check `status_code`, and read `Retry-After` from
  `e.original_error.headers`.
- **Buffered calls only.** `stream=True` with a key raises `ValueError` before a request is sent, because the gateway
  ignores the key on a stream. MCP execution has no replay (`client_execution_id` is correlation, not idempotency), and
  no other method takes a key.
- **Gateway configuration.** Replay works only when the gateway has idempotency enabled: a retention above zero
  (`idempotency_retention_sec`, 24 hours by default) and `OTARI_SECRET_KEY`, which encrypts the stored response (a
  SQLite deployment generates one). Otherwise the gateway ignores the key silently and every retry runs and bills again.
  Even when enabled, a keyed retry runs again if the response was larger than 8 MiB, the retention passed, the secret
  key was rotated, the original failed, the gateway stopped after the provider answered but before it stored the
  response, or the gateway's database stayed unreachable for about `idempotency_lease_sec` while the original ran, so
  its claim lapsed and a retry took it over. The gateway's
  [Retrying safely](https://github.com/mozilla-ai/otari/blob/main/docs/api-reference.md#retrying-safely) reference has
  the details.

## Errors

HTTP errors from the gateway are raised as typed exceptions, in both hosted and self-hosted mode. All of them derive
from `OtariError`, which carries `message`, `status_code` and the original error:

```python
from otari import AuthenticationError, ModelNotFoundError, OtariError, RateLimitError

try:
    response = client.completion(
        model=MODEL,
        messages=[{"role": "user", "content": "Hello!"}],
    )
except ModelNotFoundError as e:
    print(f"Model not found or not available to this key; choose another model. Gateway said: {e.message}")
except AuthenticationError as e:
    print(f"Credentials rejected; check the key and its region's origin: {e.message}")
except RateLimitError as e:
    print(f"Rate limited, retry after: {e.retry_after}")
except OtariError as e:
    print(f"Request failed with HTTP {e.status_code}: {e.message}")
```

`ModelNotFoundError` means the model does not exist, or is not available to this key or workspace (the gateway's
detail is in `message`). It is not an SDK failure. Pick another model from `client.list_models()` or the **Models**
page, or ask for access.

By HTTP status (all releases):

| HTTP Status | Error Class | Description |
|------------|-------------|-------------|
| 400 (capability) | `UnsupportedCapabilityError` | Selected provider does not support the requested capability |
| 401, 403 | `AuthenticationError` | Invalid or missing credentials |
| 402 | `InsufficientFundsError` | Funds or pricing missing |
| 404 | `ModelNotFoundError` | Model not found, or not available to this key or workspace (no provider key configured, no access) |
| 409 | `BatchNotCompleteError` | Batch results requested before the batch finished |
| 429 | `RateLimitError` | Rate limit exceeded (includes `retry_after`, the `Retry-After` header as a string) |
| 502, other 5xx | `UpstreamProviderError` | Upstream provider unreachable |
| 504 | `GatewayTimeoutError` | Gateway timed out waiting for provider |
| 301, 302, 303, 307, 308 | `RedirectError` | Gateway answered with a redirect (includes `location`). The SDK never follows one, because the request carries credentials. Hosted: use your region's official origin (US `https://api.otari.ai`, EU `https://eu.api.otari.ai`). Self-hosted: confirm the gateway's origin with its operator. Do not copy the redirect target into `api_base` without checking it |
| 424 | 0.74.0: `OtariError`. Next release: `ProviderSetupError` | The gateway is not set up for the request; see [Classified by gateway error code](#classified-by-gateway-error-code) |
| anything else (for example 421, 422) | `OtariError` | Check `status_code` and `message` |

### Classified by gateway error code

> **Next release.** In 0.74.0 a 403 is always `AuthenticationError`, a 424 is a plain `OtariError`, and mapped errors
> carry no `code`, `request_id` or `budget_scope`.

From the next release, after the redirect and moderation checks below, the gateway's stable error code decides the class, and every mapped error carries
`status_code`, `code` and `request_id`:

```python
from otari import (
    AuthenticationError,
    BudgetExceededError,
    PermissionDeniedError,
    ProviderSetupError,
    RateLimitError,
)

try:
    response = client.completion(
        model=MODEL,
        messages=[{"role": "user", "content": "Hello!"}],
    )
except BudgetExceededError as e:
    reset = f", window resets in {e.retry_after}s" if e.retry_after else ""
    print(f"{e.budget_scope} budget exceeded{reset} (request {e.request_id})")
except PermissionDeniedError as e:
    print(f"Refused ({e.code}): {e.message}")
except ProviderSetupError as e:
    print(f"The gateway is not set up for this request ({e.code}); ask its operator. Request {e.request_id}")
except AuthenticationError as e:
    print(f"Invalid credentials: {e.message}")
except RateLimitError as e:
    print(f"Rate limited, retry after: {e.retry_after}")
```

- `code` is the gateway's stable error code, read from the `Otari-Error-Code` header, then `code` in the body
  (including the Messages envelope), then `detail.code`. It is `None` when the response has none, or when the value is
  not a snake_case token.
- `request_id` is the `Otari-Request-ID` header the gateway sent with the refusal, for looking the request up later. It
  is `None` when the request was rejected before the gateway handled it (a `401`, a `422`) or the answer came from a
  proxy in front of the gateway.

| Gateway code | Error Class | Notes |
|------------|-------------|-------|
| `budget_exceeded` | `BudgetExceededError` (a `PermissionDeniedError`) | Includes `budget_scope` (`Otari-Budget-Scope`), `retry_after` (the `Retry-After` header as a string, `None` when the gateway sent none), and `end_user` / `end_user_budget` for a service key's end user |
| `model_not_allowed`, `model_not_serving`, `user_blocked`, `user_mismatch`, `private_inference_not_allowed`, `country_not_supported`, `web_access_disabled`, `end_user_budget_not_allowed`, `end_user_limit_reached`, `guardrail_violation` | `PermissionDeniedError` | The credentials were accepted and the request was refused by policy. Not an `AuthenticationError` |
| `provider_not_configured`, `provider_credential_rejected`, `guardrail_not_configured` | `ProviderSetupError` | HTTP 424: an operator has to fix the gateway's setup; retrying does not help |
| `rate_limited`, `upstream_rate_limited` | `RateLimitError` | Includes `retry_after` |
| `insufficient_funds`, `pricing_required` | `InsufficientFundsError` | |
| `model_not_found`, `invalid_model` | `ModelNotFoundError` | Includes the HTTP 400 `invalid_model` answer. Not an SDK failure: choose another model |

A redirect (`RedirectError`) and the HTTP 400 that names a provider without moderation support
(`UnsupportedCapabilityError`) take precedence in class selection; the error still carries the gateway's `code` when
one was sent. Any other code, or none, falls back to the status
table above. A streamed request the gateway refuses before its first
chunk raises the same errors.

### Streaming errors

> **Next release.** In 0.74.0 a truncated stream ends as if it had finished, and an error event raises a parsing error.

A stream that fails after it opened raises `StreamingError` while you iterate: an error event from the gateway (its
`message`, plus `code` when the event carried one), a body that ends before the stream's terminator (the response was
truncated), an event the SDK cannot parse, or a transport error or timeout while reading. Events already yielded are
partial output. A Responses `response.failed` event is not an error: it is yielded like any other event.

Timeouts and cancellation have their own error types; see [Timeouts and cancellation](#timeouts-and-cancellation).

## Reference and contributing

### Development

Install the project with its development dependencies and run the checks with [uv](https://docs.astral.sh/uv/):

```bash
uv sync --extra dev

# Run the tests (unit tests are mocked and offline)
uv run pytest

# Lint
uv run ruff check .

# Type-check
uv run mypy src/
```

`src/otari/_client/` is generated from the gateway's OpenAPI spec and is not edited by hand. See
[AGENTS.md](AGENTS.md) for the architecture and conventions.

### Documentation

- **[Otari documentation](https://github.com/mozilla-ai/otari/blob/main/docs/index.md)**: what Otari is and how to use it
- **[Hosted quickstart](https://github.com/mozilla-ai/otari/blob/main/docs/quickstart.md)**: your first request on otari.ai
- **[Self-hosted quickstart](https://github.com/mozilla-ai/otari/blob/main/docs/self-hosted-quickstart.md)**: run a gateway yourself
- **[Models](https://github.com/mozilla-ai/otari/blob/main/docs/models.md)** and **[model providers](https://github.com/mozilla-ai/otari/blob/main/docs/model-providers.md)**: model selectors and provider setup
- **[otari.ai](https://otari.ai/)**: the hosted platform, with key management, usage tracking and cost visibility

### Other SDKs

The same gateway has clients for other languages, with the same hosted and self-hosted modes:

- [TypeScript SDK](https://github.com/mozilla-ai/otari-sdk-ts)
- [Go SDK](https://github.com/mozilla-ai/otari-sdk-go)
- [Rust SDK](https://github.com/mozilla-ai/otari-sdk-rust)

### Contributing

We welcome contributions from developers of all skill levels! Please see the
[Contributing Guide](https://github.com/mozilla-ai/otari/blob/main/CONTRIBUTING.md) or open an issue to discuss
changes.

### License

This project is licensed under the Apache License 2.0. See the [LICENSE](LICENSE) file for details.
