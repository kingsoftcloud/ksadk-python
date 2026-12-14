"""AICP management API for code-deployed MCP services."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import requests

from ksadk.api.client import AgentEngineAPIError, AgentEngineClient, DryRunExit
from ksadk.common.aicp_env import (
    DEFAULT_AICP_REGION,
    INNER_AICP_ENDPOINT,
    INTERNAL_AICP_ENDPOINT,
    PUBLIC_AICP_ENDPOINT,
)
from ksadk.common.auth import AWSV4Auth
from ksadk.common.cloud_headers import build_cloud_headers

API_VERSION = "2025-11-14"
CODE_MCP_TYPE = "ProxyRuntime"

_NETWORK_FIELDS = {
    "vpc_id": "VpcId",
    "subnet_id": "SubnetId",
    "security_group_id": "SecurityGroupId",
    "availability_zone": "AvailabilityZone",
}

_SENSITIVE_MESSAGE = re.compile(
    r"https?://\S*[?@]|(?:authorization|cookie|signature|credential|password|"
    r"secret(?:[_-]?key)?|access[_-]?key(?:[_-]?id)?|api[_-]?key|token)"
    r"""["']?\s*[:=]|\bbearer\s+\S""",
    re.IGNORECASE,
)


def _redact_message(value: Any, secrets: tuple[str, ...]) -> str:
    text = str(value)
    # Never print a signed URL or a partially masked authentication header.
    if _SENSITIVE_MESSAGE.search(text):
        return "<redacted>"
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
            text = text.replace(secret, "<redacted>")
    return text


def _environment_values(server: Mapping[str, Any]) -> tuple[str, ...]:
    values: Any = server
    for key in ("McpRuntimeConfig", "Advanced", "EnvironmentVariables"):
        values = values.get(key) if isinstance(values, Mapping) else None
    if not isinstance(values, list):
        return ()
    return tuple(
        item["Value"]
        for item in values
        if isinstance(item, Mapping) and isinstance(item.get("Value"), str) and item["Value"]
    )


def normalize_management_endpoint(endpoint: str | None) -> str | None:
    """Validate an explicit management base URL without including it in errors."""
    url = (endpoint or "").strip()
    if not url:
        return None

    error = (
        "--management-endpoint 必须是包含主机的 HTTP(S) URL，且不能包含用户凭证、查询参数或片段。"
    )
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ValueError(error) from None
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or not re.fullmatch(r"(?:\[[^\[\]]+\]|[\w.-]+)(?::[0-9]+)?", parts.netloc)
        or parts.username is not None
        or port == 0
        or any(char.isspace() for char in url)
        or re.search(r'[\x00-\x1f\x7f\\?#<>"{}|^`]|%(?![0-9a-fA-F]{2})', url)
    ):
        raise ValueError(error)
    prepared = requests.PreparedRequest()
    try:
        prepared.prepare_url(url, params=None)
    except requests.RequestException:
        raise ValueError(error) from None
    return prepared.url


def _resource_count(value: Any, field: str) -> int:
    raw = str(value).strip().lower().removesuffix("gi") if field == "Memory" else str(value)
    try:
        parsed = float(raw)
    except ValueError:
        parsed = 0
    if not parsed.is_integer() or parsed < 1:
        raise ValueError(f"MCP {field} 必须是正整数")
    return int(parsed)


def _build_create_payload(data: Mapping[str, Any], *, require_artifact: bool = True) -> dict:
    name = str(data.get("name") or "").strip()
    if not 1 <= len(name) <= 64:
        raise ValueError("MCP 服务名称长度必须为 1–64 个字符")
    name_en = str(data.get("name_en") or "").strip()
    if not name_en:
        name_en = re.sub(r"[^a-z0-9]+", "-", name.lower())[:50].strip("-")
        if not name_en:
            suffix = hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]
            name_en = f"mcp-{suffix}"
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,48}[A-Za-z0-9])?", name_en):
        raise ValueError("MCP 英文名称须为 1–50 个字母、数字或连字符，且首尾为字母或数字")

    if str(data.get("artifact_type", "Code")).lower() != "code":
        raise ValueError("控制台 MCP 只支持 KS3 代码包部署")
    if data.get("enable_auth"):
        raise ValueError("控制台代码 MCP 暂不支持通过 CLI 配置 --enable-auth")
    artifact = str(data.get("artifact_path") or "").strip()
    if require_artifact:
        parsed = urlsplit(artifact)
        if (
            parsed.scheme != "ks3"
            or not parsed.hostname
            or not parsed.path.strip("/")
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("控制台代码 MCP 需要 ks3://bucket/path 代码包路径")

    resources = data.get("resources") or {}
    if not isinstance(resources, Mapping):
        raise ValueError("MCP resources 必须是包含 cpu 或 memory 的键值映射")
    environment = data.get("environment_variables")
    if environment is None:
        environment = {}
    if not isinstance(environment, Mapping) or any(
        not isinstance(key, str) or not key.strip() or not isinstance(value, str)
        for key, value in environment.items()
    ):
        raise ValueError("MCP 环境变量必须为非空字符串键到字符串值的映射")

    payload: dict[str, Any] = {
        "McpServerName": name,
        "McpServerNameEn": name_en,
        "McpType": CODE_MCP_TYPE,
        "ServiceProtocol": "StreamableHTTP",
        "McpRuntimeConfig": {
            "CodeFrom": "Ks3",
            "LocalUpload": False,
            "Ks3Config": {"Path": artifact},
            "Resource": {
                "Cpu": _resource_count(resources.get("cpu", 1), "Cpu"),
                "Memory": _resource_count(resources.get("memory", "2Gi"), "Memory"),
            },
            "Advanced": {
                "EnvironmentVariables": [
                    {"Key": key, "Value": value} for key, value in environment.items()
                ],
            },
        },
    }
    description = data.get("description")
    if description:
        payload["Description"] = description

    network = data.get("network") or {}
    access = ["Public"] if network.get("enable_public_access", True) else []
    if network.get("enable_vpc_access"):
        network_payload = {
            remote: network[local]
            for local, remote in _NETWORK_FIELDS.items()
            if network.get(local)
        }
        if not all(network_payload.get(key) for key in ("VpcId", "SubnetId", "SecurityGroupId")):
            raise ValueError("开启 VPC 访问时必须同时提供 VpcId、SubnetId、SecurityGroupId")
        payload["NetworkConfig"] = network_payload
        access.append("Internal")
    if not access:
        raise ValueError("控制台代码 MCP 至少需要一种访问方式（公网或 VPC）")
    payload["AccessType"] = ",".join(access)
    return payload


def validate_console_mcp_create(data: Mapping[str, Any], *, require_artifact: bool = True) -> None:
    """Check console create options before building or uploading code."""
    _build_create_payload(data, require_artifact=require_artifact)


def _tool_names(raw: Any) -> list[str]:
    """Console detail can encode MCP tool descriptors as a JSON string."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return []
    if not isinstance(raw, list):
        return []
    names = []
    for tool in raw:
        if isinstance(tool, dict):
            tool = tool.get("name") or tool.get("Name")
        if isinstance(tool, str) and tool.strip():
            names.append(tool)
    return names


def _normalize_mcp(server: Mapping[str, Any], region: str) -> dict:
    # Optional URLs must not prevent saving a newly allocated McpServerId.
    endpoint = url = None
    for field in ("BaseUrl", "InternalBaseUrl"):
        try:
            url = normalize_management_endpoint(str(server.get(field) or ""))
        except ValueError:
            continue
        if not url:
            continue
        parts = urlsplit(url)
        path = parts.path.rstrip("/")
        endpoint_path = path.removesuffix("/mcp")
        endpoint = urlunsplit(parts._replace(path=endpoint_path))
        url = urlunsplit(parts._replace(path=endpoint_path + "/mcp"))
        break

    return {
        "mcp_id": server["McpServerId"],
        "name": server.get("McpServerName") or server.get("McpServerNameEn"),
        "name_en": server.get("McpServerNameEn"),
        "status": server.get("McpStatus") or "UNKNOWN",
        "status_message": server.get("McpStatusMsg"),
        "region": server.get("Region") or region,
        "endpoint": endpoint or None,
        "mcp_endpoint": url or None,
        "enable_auth": server.get("EnableAuth"),
        "created_at": server.get("CreateTime"),
        "updated_at": server.get("UpdateTime"),
        "tools": _tool_names(server.get("Tools")),
    }


class ConsoleMCPClient:
    """Create and manage the same code-based MCP records shown in the console."""

    def __init__(
        self,
        *,
        region: str = DEFAULT_AICP_REGION,
        dry_run: bool = False,
        access_key: str | None = None,
        secret_key: str | None = None,
        timeout: float = 60,
        management_endpoint: str | None = None,
    ):
        self._management_endpoint = normalize_management_endpoint(management_endpoint)
        self.logical_region = region
        self.dry_run = dry_run or AgentEngineClient._is_global_dry_run_enabled()
        self.access_key = access_key
        self.secret_key = secret_key
        self.timeout = timeout
        self._base_urls: dict[bool, str] = {}
        # A subsequent status request may echo values without returning the runtime config.
        self._created_env: dict[str, tuple[str, ...]] = {}

    async def __aenter__(self) -> ConsoleMCPClient:
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.close()

    async def close(self) -> None:
        self._created_env.clear()

    def _base_url(self, *, pre: bool) -> str:
        if self._management_endpoint:
            return self._management_endpoint
        if pre in self._base_urls:
            return self._base_urls[pre]
        mode = os.getenv("KSADK_AICP_ENDPOINT_MODE", "").strip().lower()
        endpoints = {
            "inner": f"http://{INNER_AICP_ENDPOINT}/",
            "internal": f"http://{INTERNAL_AICP_ENDPOINT}/",
            "public": f"https://{PUBLIC_AICP_ENDPOINT}/",
        }
        url = endpoints.get(mode)
        if not url:
            preferred = endpoints["inner"]
            # Preview and preprod use the preferred inner endpoint without probing.
            url = (
                preferred
                if pre or self.dry_run or AgentEngineClient._is_connectable(preferred)
                else endpoints["public"]
            )
        self._base_urls[pre] = url
        return url

    async def _action(
        self, method: str, action: str, payload: Mapping[str, Any], *, region: str | None = None
    ) -> tuple[dict, dict]:
        logical_region = region or self.logical_region
        if self.dry_run:
            return self._request(method, action, payload, logical_region)
        return await asyncio.to_thread(self._request, method, action, payload, logical_region)

    def _request(
        self, method: str, action: str, payload: Mapping[str, Any], logical_region: str
    ) -> tuple[dict, dict]:
        region = AgentEngineClient._normalize_control_region(logical_region)
        pre = logical_region.strip().lower() == "pre-online"
        base_url = self._base_url(pre=pre)
        params: dict[str, Any] = {"Action": action, "Version": API_VERSION}
        fields = {**payload, "Region": region}
        body = fields if method == "POST" else None
        if method == "GET":
            params.update(fields)
        headers = build_cloud_headers({"Accept": "application/json"})
        if self._management_endpoint:
            # AWS4Auth otherwise derives Host by splitting the authority at the first colon.
            endpoint = urlsplit(base_url)
            default_port = 443 if endpoint.scheme == "https" else 80
            headers["Host"] = (
                endpoint.netloc.rsplit(":", 1)[0]
                if endpoint.port == default_port
                else endpoint.netloc
            )
        if body is not None:
            headers["Content-Type"] = "application/json"
        if pre:
            source = AgentEngineClient._resolve_custom_source(logical_region) or "pre"
            headers["X-KSC-CUSTOM-SOURCE"] = source
        url = f"{base_url}?{urlencode(params)}"

        if self.dry_run:
            if action == "CreateMcpServer" and body is not None:
                env = body["McpRuntimeConfig"]["Advanced"]["EnvironmentVariables"]
                for item in env:
                    item["Value"] = "<redacted>"
            raise DryRunExit(
                payload={
                    "method": method,
                    "url": url,
                    "action": action,
                    "headers": headers,
                    "body": body,
                }
            )

        auth = AWSV4Auth(
            access_key_id=self.access_key or "",
            secret_access_key=self.secret_key or "",
            region=region,
            service="aicp",
        )
        details: dict[str, Any] = {"service": "mcp_console", "action": action}
        if not auth.is_enabled:
            raise AgentEngineAPIError(
                "MissingCredentials",
                "请配置金山云 AK/SK",
                details={**details, "remote_error_code": "MissingCredentials"},
            )
        try:
            response = requests.request(
                method,
                url,
                json=body,
                headers=headers,
                auth=auth.get_auth(),
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise AgentEngineAPIError(
                "TransportError",
                f"{action} 请求失败（{type(exc).__name__}）",
                details=details,
            ) from None

        details["http_status"] = response.status_code
        try:
            result = response.json()
        except ValueError:
            result = None
        ok = 200 <= response.status_code < 300
        credentials = (auth.access_key_id, auth.secret_access_key)
        values = _environment_values(payload) or self._created_env.get(
            str(payload.get("McpServerId") or "").lower(), ()
        )
        request_id = (getattr(response, "headers", None) or {}).get("X-Ksc-Request-Id")
        if isinstance(result, dict):
            request_id = result.get("RequestId") or result.get("RequestID") or request_id
        if request_id:
            details["request_id"] = _redact_message(request_id, credentials)
        if not isinstance(result, dict):
            raise AgentEngineAPIError(
                "InvalidResponse" if ok else response.status_code,
                f"{action} 未返回有效的 JSON 对象",
                details=details,
            )

        error = result.get("Error")
        code = result.get("Code")
        if error or code not in (None, 0, "0", 200, "200") or not ok:
            error = error if isinstance(error, dict) else {}
            remote_code = error.get("Code") or code
            if remote_code is not None:
                if not isinstance(remote_code, int):
                    remote_code = _redact_message(remote_code, credentials)
                details["remote_error_code"] = str(remote_code)
            message = _redact_message(
                error.get("Message") or result.get("Message") or f"{action} 请求失败",
                credentials + values,
            )
            if remote_code == "InnerAccountCanOnlyAccessThroughIntranet":
                message += "。内部账号请使用可访问 inner 域名的网络。"
            raise AgentEngineAPIError(remote_code or response.status_code, message, details=details)

        servers = result.get("McpServers")
        if not isinstance(servers, list):
            servers = [result.get("McpServer")]
        for server in servers:
            if isinstance(server, dict) and server.get("McpStatusMsg"):
                server_id = str(server.get("McpServerId") or "").lower()
                known_values = values or self._created_env.get(server_id, ())
                server["McpStatusMsg"] = _redact_message(
                    server["McpStatusMsg"],
                    credentials + known_values + _environment_values(server),
                )
        return result, details

    async def create_mcp(self, data: Mapping[str, Any]) -> dict:
        payload = _build_create_payload(data)
        result, details = await self._action(
            "POST", "CreateMcpServer", payload, region=data.get("region")
        )
        server = result.get("McpServer")
        if not isinstance(server, dict) or not server.get("McpServerId"):
            raise AgentEngineAPIError(
                "InvalidResponse",
                "创建响应缺少 McpServerId，请在控制台核对是否已创建",
                details=details,
            )
        if values := _environment_values(payload):
            self._created_env[str(server["McpServerId"]).lower()] = values
        return _normalize_mcp(server, data.get("region") or self.logical_region)

    async def _list_code_mcps(self, *, region: str | None = None) -> tuple[list[dict], dict]:
        result, details = await self._action("GET", "DescribeMcpServers", {}, region=region)
        servers = result.get("McpServers")
        # The list contract returns one regional collection. Empty collections can be null.
        if "McpServers" not in result or (servers is not None and not isinstance(servers, list)):
            raise AgentEngineAPIError(
                "InvalidResponse",
                "查询响应缺少 McpServers 列表",
                details=details,
            )
        records = [
            _normalize_mcp(server, region or self.logical_region)
            for server in (servers or [])
            if isinstance(server, dict)
            and server.get("McpType") == CODE_MCP_TYPE
            and server.get("McpServerId")
        ]
        return records, details

    async def list_mcps(
        self, region: str | None = None, page: int = 1, page_size: int = 20
    ) -> dict:
        servers, _ = await self._list_code_mcps(region=region)
        start = (page - 1) * page_size
        return {"mcps": servers[start : start + page_size], "total": len(servers)}

    async def get_mcp(self, mcp_id: str, *, region: str | None = None) -> dict:
        result, details = await self._action(
            "GET", "GetMcpServerDetail", {"McpServerId": mcp_id}, region=region
        )
        server = result.get("McpServer")
        if (
            not isinstance(server, dict)
            or str(server.get("McpServerId") or "").lower() != mcp_id.lower()
        ):
            raise AgentEngineAPIError(
                404,
                "未找到指定的 MCP 服务",
                details=details,
            )
        if server.get("McpType") != CODE_MCP_TYPE:
            raise AgentEngineAPIError(
                "UnsupportedMcpType",
                "该 MCP 服务不属于代码部署类型",
                details=details,
            )
        return _normalize_mcp(server, region or self.logical_region)

    async def get_mcp_by_name(self, name: str, *, region: str | None = None) -> dict:
        servers, details = await self._list_code_mcps(region=region)
        matches = [server for server in servers if name in (server["name"], server["name_en"])]
        if not matches:
            raise AgentEngineAPIError(
                404, "未找到同名的代码 MCP 服务", details={**details, "name_not_found": True}
            )
        if len(matches) > 1:
            raise AgentEngineAPIError(
                "AmbiguousMcpName", "存在多个同名的 MCP 服务，请指定 MCP ID", details=details
            )
        # The regional list can omit detail-only fields.
        return await self.get_mcp(matches[0]["mcp_id"], region=region)

    async def delete_mcp(self, mcp_id: str, *, region: str | None = None) -> bool:
        if not self.dry_run:
            await self.get_mcp(mcp_id, region=region)
        result, details = await self._action(
            "POST", "DeleteMcpServer", {"McpServerId": mcp_id}, region=region
        )
        if result.get("Result") is True:
            self._created_env.pop(mcp_id.lower(), None)
            return True
        raise AgentEngineAPIError(
            "DeleteUnconfirmed",
            "服务端未确认删除",
            details=details,
        )
