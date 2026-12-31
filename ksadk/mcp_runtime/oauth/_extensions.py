"""Optional workload features. These never alter the v1 capability or receipt digest."""

from __future__ import annotations

EXTENSION_HEADER = "X-MCP-Extensions"
DIAGNOSTICS = "diagnostics-v1"
RESOURCE_HEADERS = "resource-headers-v1"
_EXTENSIONS = (DIAGNOSTICS, RESOURCE_HEADERS)

# ReasonCode reaches exceptions and model-facing tools. Match the workload
# Broker and Gateway vocabularies exactly; an uppercase string can still be a secret.
_BROKER_CODES = frozenset(
    """
    ACCOUNT_AUTHORIZATION_DENIED ACCOUNT_LOGIN_REQUIRED AUTHORIZATION_DENIED
    AUTHORIZATION_EXCHANGING AUTHORIZATION_FAILED BROKER_REJECTED BROKER_UNAVAILABLE
    BUSINESS_PERMISSION_DENIED CONFIG_CHANGED CONNECTION_FAILED CREDENTIAL_NOT_READY
    CREDENTIAL_REFRESHING CREDENTIAL_UNREADABLE IDENTITY_REQUIRED INSUFFICIENT_SCOPE
    INVALID_AUTHORIZATION_CODE INVALID_BROKER_OPERATION INVALID_BROWSER_BINDING
    INVALID_CALLBACK INVALID_CALLBACK_BINDING INVALID_MANAGED_TASK_PERMIT INVALID_OAUTH_STATE
    INVALID_RUNTIME_IO_RESULT INVALID_SERVICE_CREDENTIAL INVALID_WAIT_TRANSITION
    MCP_ACTION_NOT_FOUND MCP_AGENT_VERSION_REQUIRED MCP_CLIENT_NOT_FOUND
    MCP_CONFIGURATION_INVALID MCP_CONFIGURATION_NOT_FOUND MCP_CONTENT_TYPE_INVALID
    MCP_CONTROL_INVALID_RESPONSE MCP_CONTROL_LIMITER_UNAVAILABLE MCP_CONTROL_RATE_LIMITED
    MCP_CONTROL_TIMEOUT MCP_CONTROL_UNAVAILABLE MCP_HEADERS_TOO_LARGE MCP_HEADER_NOT_ALLOWED
    MCP_METHOD_NOT_ALLOWED MCP_OAUTH_ADMISSION_CLOSED MCP_OAUTH_CLIENT_UNSUPPORTED
    MCP_OAUTH_CONTRACT_MISMATCH MCP_OAUTH_KEY_REQUIRED MCP_OAUTH_PLATFORM_UNAVAILABLE
    MCP_PERMIT_REQUIRED MCP_PROVIDER_IO_REQUIRES_RUNTIME MCP_REQUEST_INVALID
    MCP_REQUEST_METADATA_INVALID MCP_REQUEST_METADATA_UNSUPPORTED MCP_REQUEST_TOO_LARGE
    MCP_RUNTIME_IO_CONTRACT_MISMATCH MCP_RUNTIME_IO_UNSUPPORTED MCP_RUNTIME_PREPARATION_REQUIRED
    MCP_WORKLOAD_IDENTITY_UNAVAILABLE MCP_WORKLOAD_TOKEN_INVALID MCP_WORKLOAD_TOKEN_REQUIRED
    OAUTH_AUDIENCE_MISMATCH OAUTH_AUTHORIZATION_SERVER_AMBIGUOUS OAUTH_CLIENT_INCOMPATIBLE
    OAUTH_DISCOVERY_FAILED OAUTH_DNS_FAILED OAUTH_ISSUER_MISMATCH OAUTH_NON_PUBLIC_ENDPOINT
    OAUTH_REDIRECT_NOT_ALLOWED OAUTH_RESOURCE_MISMATCH OAUTH_RESPONSE_TIMEOUT
    OAUTH_RESPONSE_TOO_LARGE OAUTH_UNEXPECTED_SCOPE OAUTH_UNTRUSTED_ENDPOINT
    REAUTHORIZATION_REQUIRED RESUME_OUTCOME_UNKNOWN REVISION_CONFLICT REVISION_REQUIRED
    REVOCATION_FAILED REVOCATION_OUTCOME_UNKNOWN RUNTIME_IO_CLAIM_EXPIRED
    RUNTIME_IO_CONFIG_MISMATCH RUNTIME_IO_GRANT_MISMATCH RUNTIME_IO_NOT_FOUND
    RUNTIME_IO_RESULT_MISMATCH RUNTIME_IO_STALE TASK_ADMISSION_NOT_VISIBLE
    TASK_BINDING_MISMATCH TASK_NOT_FOUND TASK_SUBJECT_MISMATCH TOKEN_EXCHANGE_FAILED
    TOKEN_EXCHANGE_OUTCOME_UNKNOWN TOOLS_EMPTY USER_DENIED WAIT_BINDING_MISMATCH
    WAIT_CANCELLED WAIT_EXPIRED WAIT_NOT_ACTIONABLE WAIT_NOT_DURABLE WAIT_NOT_FOUND
""".split()
)
_CONFIGURATION_CODES = frozenset(
    {
        "MCP_OAUTH_CHECKPOINT_REQUIRED",
        "MCP_OAUTH_KERNEL_REQUIRED",
        "MCP_OAUTH_BROKER_UNAVAILABLE",
        "MCP_OAUTH_RUNTIME_UNSUPPORTED",
    }
)


def configuration_code(value):
    if isinstance(value, str):
        code = value.partition(":")[0]
        if code in _CONFIGURATION_CODES:
            return code
    return None


def broker_reason(value) -> str:
    if isinstance(value, str) and value in _BROKER_CODES:
        return value
    return configuration_code(value) or "BROKER_REJECTED"


_PHASES = frozenset(
    """
    lookup_credential ensure_authorization discovery_resource discovery_metadata
    register_client token_exchange refresh revoke prepare_connection connect initialize
    catalog validate claim_dispatch call_tool serialize_reply finish_dispatch teardown
""".split()
)
_REASONS = frozenset(
    """
    TIMEOUT TRANSPORT_ERROR HTTP_STATUS INVALID_JSON RESOURCE_MISMATCH RPC_ERROR TOOL_ERROR
    RECEIPT_UNCONFIRMED UNKNOWN
""".split()
)
_OAUTH_ERRORS = frozenset(
    """
    invalid_request invalid_client invalid_grant unauthorized_client unsupported_grant_type
    invalid_scope invalid_token insufficient_scope invalid_target access_denied
    unsupported_response_type server_error temporarily_unavailable
""".split()
)


def negotiate(value: str) -> tuple[str, ...]:
    advertised = {item.strip() for item in value.split(",")}
    return tuple(item for item in _EXTENSIONS if item in advertised)


def diagnostic_fields(data) -> dict:
    """Ignore bad details rather than invalidating a valid control operation."""
    if not isinstance(data, dict):
        return {}
    result = {}
    for key, allowed in (("phase", _PHASES), ("reason", _REASONS), ("oauth_error", _OAUTH_ERRORS)):
        value = data.get(key)
        if isinstance(value, str) and value in allowed:
            result[key] = value
    status = data.get("http_status")
    if type(status) is int and 100 <= status <= 599:
        result["http_status"] = status
    rpc = data.get("rpc_code")
    if type(rpc) is int and -(2**31) <= rpc < 2**31:
        result["rpc_code"] = rpc
    return result


def oauth_error(response):
    """An authorization server may include private descriptions; only keep the enum."""
    if len(response.content) > 8192:
        return None
    try:
        return _oauth_code(response.json())
    except (ValueError, RecursionError):
        return None


def _oauth_code(value):
    code = value.get("error") if isinstance(value, dict) else None
    return code if isinstance(code, str) and code in _OAUTH_ERRORS else None
