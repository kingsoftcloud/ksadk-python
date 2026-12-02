from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from typing import Any

from ksadk.server import RuntimeAppConfig, configure_runtime_app, create_runtime_app

app = create_runtime_app(RuntimeAppConfig(), configure_runtime_app)

# Master added CheckAgentDatabaseAccess. Removing that single POST reproduces
# both previous fingerprints; all existing routes remain in this baseline.
_ROUTE_MANIFEST_SHA256 = "8d82a1b2fe40e856c51beca868345c66a768602659c717c54692a09d223b4ba1"
_OPENAPI_OPERATIONS_SHA256 = "586ec7ca17a2b24d96f7af3af04711a844e4c9ac91b675136a1ef83c942f8714"
_HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
_RECEIPT_PATHS = {
    "/agentengine/api/v1/GetToolReceiptClaim",
    "/agentengine/api/v1/ReconcileToolReceiptClaim",
}
_AGUI_PATHS = {"/agentengine/agui", "/agentengine/agui/health"}
_INTERACTION_PATHS = {"/agentengine/api/v1/SubmitInteraction"}
_VIEW_PATHS = {"/_ksadk/harness/v1/views/{sha256}"}


def _flatten_routes(routes: Iterable[Any]) -> Iterable[Any]:
    for route in routes:
        original_router = getattr(route, "original_router", None)
        if original_router is not None:
            yield from _flatten_routes(original_router.routes)
        else:
            yield route


def _route_manifest() -> list[list[str]]:
    manifest: list[list[str]] = []
    for route in _flatten_routes(app.routes):
        path = getattr(route, "path_format", getattr(route, "path", ""))
        name = getattr(route, "name", "")
        methods = sorted(getattr(route, "methods", ()) or ())
        if methods:
            manifest.extend([method, path, name] for method in methods)
        else:
            manifest.append(["WS", path, name])
    return manifest


def _openapi_operations() -> list[list[str]]:
    operations: list[list[str]] = []
    for path, path_item in app.openapi()["paths"].items():
        for method, operation in path_item.items():
            if method.lower() in _HTTP_METHODS:
                operations.append([method.upper(), path, operation.get("operationId", "")])
    return operations


def _without_agui(routes: Iterable[list[str]]) -> list[list[str]]:
    """Keep the legacy baseline stable; assert additive routes separately.

    AG-UI is an intentional optional transport and is excluded from the stable
    default HTTP contract unless explicitly configured on RuntimeAppConfig.
    Internal Harness views likewise have their own exact route assertion.
    """
    return [
        route
        for route in routes
        if route[1] not in _AGUI_PATHS | _RECEIPT_PATHS | _INTERACTION_PATHS | _VIEW_PATHS
    ]


def _sha256(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def test_runtime_route_manifest_preserves_legacy_contract() -> None:
    manifest = _route_manifest()
    legacy_manifest = _without_agui(manifest)
    agui_manifest = [route for route in manifest if route[1] in _AGUI_PATHS]

    # Distinct static routes can register in import order; wildcard ordering
    # remains asserted separately below. Hash the exact route/name set.
    assert len(legacy_manifest) == 77, json.dumps(manifest, indent=2, ensure_ascii=False)
    assert _sha256(sorted(legacy_manifest)) == _ROUTE_MANIFEST_SHA256, json.dumps(
        legacy_manifest, indent=2, ensure_ascii=False
    )
    assert legacy_manifest[-9:] == [
        ["DELETE", "/api/{proxy_path}", "custom_api_proxy"],
        ["GET", "/api/{proxy_path}", "custom_api_proxy"],
        ["OPTIONS", "/api/{proxy_path}", "custom_api_proxy"],
        ["PATCH", "/api/{proxy_path}", "custom_api_proxy"],
        ["POST", "/api/{proxy_path}", "custom_api_proxy"],
        ["PUT", "/api/{proxy_path}", "custom_api_proxy"],
        ["GET", "/health", "health_check"],
        ["GET", "/list-apps", "list_apps"],
        ["GET", "/{requested_path}", "serve_agent_ui_static"],
    ]
    assert [route for route in legacy_manifest if route[1].startswith("/agent-kernel/v1/")] == [
        ["POST", "/agent-kernel/v1/SubmitAgentControl", "submit_agent_control"],
        ["POST", "/agent-kernel/v1/GetAgentStatus", "get_agent_status"],
        ["GET", "/agent-kernel/v1/SubscribeSessionEvents", "subscribe_session_events"],
        ["GET", "/agent-kernel/v1/health", "kernel_health"],
    ]
    assert agui_manifest in (
        [],
        [
            ["POST", "/agentengine/agui", "langgraph_agent_endpoint"],
            ["GET", "/agentengine/agui/health", "health"],
        ],
    )


def test_runtime_openapi_operations_preserve_legacy_contract() -> None:
    operations = _openapi_operations()
    legacy_operations = _without_agui(operations)
    agui_operations = [operation for operation in operations if operation[1] in _AGUI_PATHS]
    legacy_paths = {
        path: path_item
        for path, path_item in app.openapi()["paths"].items()
        if path not in _AGUI_PATHS | _RECEIPT_PATHS | _INTERACTION_PATHS | _VIEW_PATHS
    }

    assert len(legacy_paths) == 50
    assert len(legacy_operations) == 56
    assert _sha256(sorted(legacy_operations)) == _OPENAPI_OPERATIONS_SHA256, json.dumps(
        legacy_operations, indent=2, ensure_ascii=False
    )
    assert agui_operations in (
        [],
        [
            ["POST", "/agentengine/agui", "langgraph_agent_endpoint"],
            ["GET", "/agentengine/agui/health", "health_agentengine_agui_health_get"],
        ],
    )


def test_mainline_receipt_routes_are_additive_and_authenticated_contracts() -> None:
    assert [route for route in _route_manifest() if route[1] in _RECEIPT_PATHS] == [
        ["POST", "/agentengine/api/v1/GetToolReceiptClaim", "get_tool_receipt_claim_action"],
        [
            "POST",
            "/agentengine/api/v1/ReconcileToolReceiptClaim",
            "reconcile_tool_receipt_claim_action",
        ],
    ]


def test_harness_view_routes_are_additive_without_changing_legacy_routes() -> None:
    assert [route for route in _route_manifest() if route[1] in _VIEW_PATHS] == [
        ["GET", "/_ksadk/harness/v1/views/{sha256}", "get_view"],
        ["HEAD", "/_ksadk/harness/v1/views/{sha256}", "get_view"],
    ]
    assert not _VIEW_PATHS.intersection(app.openapi()["paths"])


def test_canonical_interaction_route_is_additive_without_changing_legacy_routes() -> None:
    assert [route for route in _route_manifest() if route[1] in _INTERACTION_PATHS] == [
        ["POST", "/agentengine/api/v1/SubmitInteraction", "submit_interaction_action"],
    ]
    properties = app.openapi()["components"]["schemas"]["SubmitInteractionActionRequest"][
        "properties"
    ]
    assert "InteractionAction" in properties and "CheckpointId" not in properties
