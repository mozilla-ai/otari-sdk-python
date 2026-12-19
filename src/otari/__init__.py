"""otari - Python client for the otari gateway.

Example::

    from otari import OtariClient

    client = OtariClient(
        api_base="http://localhost:8000",
        platform_token="your-token-here",
    )

    response = client.completion(
        model="openai:gpt-4o-mini",
        messages=[{"role": "user", "content": "Hello!"}],
    )
    print(response.choices[0].message.content)
"""

from importlib.metadata import PackageNotFoundError, version

# Gateway/spec version the generated core was built from, stamped into the core by
# the gateway codegen pipeline. Surfaced here so callers can check which gateway
# spec this SDK targets (see https://github.com/mozilla-ai/otari spec compatibility).
from otari._client._spec_version import __spec_version__ as __spec_version__
from otari._timeouts import RequestOptions, Timeouts
from otari.async_client import AsyncOtariClient
from otari.client import OtariClient
from otari.control_plane import ControlPlane
from otari.errors import (
    AuthenticationError,
    BatchNotCompleteError,
    BudgetExceededError,
    GatewayTimeoutError,
    InsufficientFundsError,
    MCPError,
    MCPOutcomeUnknownError,
    ModelNotFoundError,
    OtariError,
    PermissionDeniedError,
    ProviderSetupError,
    RateLimitError,
    RedirectError,
    RequestTimeoutError,
    StreamIdleTimeoutError,
    StreamingError,
    UnsupportedCapabilityError,
    UpstreamProviderError,
)
from otari.response_metadata import (
    AsyncOtariStream,
    Cost,
    CostNotReported,
    CostReported,
    OtariResponse,
    OtariStream,
    ResponseMetadata,
)
from otari.types import (
    BatchRequestItem,
    BatchResult,
    BatchResultError,
    BatchResultItem,
    CallToolResult,
    ChatCompletion,
    ChatCompletionChunk,
    CreateBatchParams,
    CreateEmbeddingResponse,
    ExecutionState,
    ListBatchesOptions,
    McpErrorBody,
    McpExecuteRequest,
    McpToolDefinition,
    McpToolsResponse,
    McpToolWarning,
    MessageResponse,
    ModelObject,
    ModerationResponse,
    OtariClientOptions,
    RerankResponse,
    TranscriptionResult,
)

try:
    __version__ = version("otari")
except PackageNotFoundError:
    __version__ = "0.80.0"


__all__ = [
    "AsyncOtariClient",
    "AsyncOtariStream",
    "AuthenticationError",
    "BatchNotCompleteError",
    "BatchRequestItem",
    "BatchResult",
    "BatchResultError",
    "BatchResultItem",
    "BudgetExceededError",
    "CallToolResult",
    "ChatCompletion",
    "ChatCompletionChunk",
    "ControlPlane",
    "Cost",
    "CostNotReported",
    "CostReported",
    "CreateBatchParams",
    "CreateEmbeddingResponse",
    "ExecutionState",
    "GatewayTimeoutError",
    "InsufficientFundsError",
    "ListBatchesOptions",
    "MCPError",
    "MCPOutcomeUnknownError",
    "McpErrorBody",
    "McpExecuteRequest",
    "McpToolDefinition",
    "McpToolWarning",
    "McpToolsResponse",
    "MessageResponse",
    "ModelNotFoundError",
    "ModelObject",
    "ModerationResponse",
    "OtariClient",
    "OtariClientOptions",
    "OtariError",
    "OtariResponse",
    "OtariStream",
    "PermissionDeniedError",
    "ProviderSetupError",
    "RateLimitError",
    "RedirectError",
    "RequestOptions",
    "RequestTimeoutError",
    "RerankResponse",
    "ResponseMetadata",
    "StreamIdleTimeoutError",
    "StreamingError",
    "Timeouts",
    "TranscriptionResult",
    "UnsupportedCapabilityError",
    "UpstreamProviderError",
]
