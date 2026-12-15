"""MCP source selection and conversion of existing SDK payloads."""

from typing import Any, Dict, Optional
from uuid import UUID


def is_console_id(value: str) -> bool:
    try:
        return str(UUID(value)) == value.lower()
    except ValueError:
        return False


class MCPActions:
    """Helpers shared by the MCP methods on AgentEngineClient."""

    def _configure_mcp(self, source: str, endpoint: str | None, base_url: str | None) -> None:
        if source not in ("auto", "engine", "console"):
            raise ValueError("mcp_source 必须为 auto、console 或 engine")
        if not self._allow_env_fallback and (source == "console" or endpoint):
            raise ValueError("隔离模式只允许使用指定的 Engine 服务")
        self._mcp_source = source
        self._mcp_endpoint = (endpoint or "").strip() or base_url
        self._console_mcp = None
        # Never infer the logical preproduction route from a normalized physical region.
        self._mcp_regions: dict[str, str] = {}

    def _console_client(self):
        from ksadk.api.mcp_console import ConsoleMCPClient

        if self._console_mcp is None:
            self._console_mcp = ConsoleMCPClient(
                region=self.logical_region,
                dry_run=self.dry_run,
                access_key=self._auth.access_key_id,
                secret_key=self._auth.secret_access_key,
                timeout=self.timeout,
                management_endpoint=self._mcp_endpoint,
            )
        return self._console_mcp

    def _use_console_mcp(
        self, source: str | None, *, mcp_id: str | None = None, data: dict | None = None
    ) -> bool:
        selected = self._mcp_source if source is None else source
        if selected not in ("auto", "engine", "console"):
            raise ValueError("source 必须为 auto、console 或 engine")
        if selected == "engine":
            return False
        if not self._allow_env_fallback:
            if selected == "console":
                raise ValueError("隔离模式只允许使用指定的 Engine 服务")
            return False
        if mcp_id is not None:
            return (
                selected == "console"
                or is_console_id(mcp_id)
                or mcp_id.lower() in self._mcp_regions
            )
        if data is not None:
            kind = (
                data.get("DeploymentType")
                or data.get("deployment_type")
                or data.get("artifact_type")
            )
            if not kind:
                kind = (
                    "Container"
                    if "ContainerConfig" in data
                    else self._infer_mcp_deployment_type(data)
                )
            if kind and str(kind).strip().lower() not in ("container", "code"):
                raise ValueError("MCP 部署类型必须是 Code 或 Container")
            if kind and str(kind).strip().lower() == "container":
                if selected == "console":
                    raise ValueError("控制台 MCP 仅支持 Code 部署")
                return False
        return True

    def _console_create_payload(self, data: dict) -> dict:
        # Whitelist console fields. Never forward per-object KS3 credentials or Engine metadata.
        code = data.get("CodeConfig") or {}
        resource = data.get("Resource") or {}
        advanced = data.get("Advanced") or {}
        access = data.get("Access") or {}
        if not all(isinstance(v, dict) for v in (code, resource, advanced, access)):
            raise ValueError("MCP 配置必须使用键值映射")
        if data.get("scaling") or data.get("Scaling"):
            raise ValueError("控制台 MCP 暂不支持 scaling，请使用 source='engine'")
        if data.get("enable_auth") or str(access.get("AuthType") or "None").lower() != "none":
            raise ValueError("控制台 MCP 暂不支持自定义认证，请使用 source='engine'")
        env = data.get(
            "environment_variables", data.get("env_vars", advanced.get("EnvironmentVariables"))
        )
        if isinstance(env, list):
            pairs = {}
            for item in env:
                if (
                    not isinstance(item, dict)
                    or not isinstance(item.get("Key"), str)
                    or item["Key"] in pairs
                ):
                    raise ValueError("EnvironmentVariables 需要唯一的 Key 和字符串 Value")
                pairs[item["Key"]] = item.get("Value")
            env = pairs
        network = data.get("Network", data.get("network"))
        if network is not None and not isinstance(network, dict):
            raise ValueError("network 必须使用键值映射")
        return {
            "name": data.get("Name") or data.get("name"),
            "name_en": data.get("NameEn") or data.get("name_en"),
            "description": data.get("Description") or data.get("description"),
            "region": data.get("Region") or data.get("region") or self.logical_region,
            "artifact_path": code.get("Path") or data.get("artifact_path"),
            "resources": self._to_snake_case(resource) if resource else data.get("resources"),
            "network": self._to_snake_case(self._normalize_network_payload(network))
            if network
            else {},
            "environment_variables": env,
        }

    @staticmethod
    def _looks_like_nested_mcp_payload(data: Dict[str, Any]) -> bool:
        return any(
            key in data
            for key in (
                "DeploymentType",
                "CodeConfig",
                "ContainerConfig",
                "Resource",
                "Scaling",
                "Access",
                "Advanced",
                "Network",
            )
        )

    @staticmethod
    def _normalize_mcp_memory(memory: Any, default: int = 2) -> int:
        raw = str(memory or "").strip()
        if not raw:
            return default
        lowered = raw.lower()
        if lowered.endswith("gi"):
            raw = raw[:-2]
        return int(float(raw))

    @staticmethod
    def _normalize_mcp_deployment_type(
        value: Optional[str], default: Optional[str] = None
    ) -> Optional[str]:
        raw = str(value or default or "").strip()
        if not raw:
            return None
        return "Container" if raw.lower() == "container" else "Code"

    def _infer_mcp_deployment_type(
        self, data: Dict[str, Any], default: Optional[str] = None
    ) -> Optional[str]:
        explicit = self._normalize_mcp_deployment_type(
            data.get("deployment_type") or data.get("artifact_type"),
            default=default,
        )
        if explicit:
            return explicit
        if data.get("container_config") or data.get("image_credential"):
            return "Container"
        artifact_path = str(data.get("artifact_path") or "").strip()
        if artifact_path.startswith("ks3://") or data.get("ks3"):
            return "Code"
        return default

    def _build_mcp_code_config(self, data: Dict[str, Any]) -> Dict[str, Any]:
        ks3 = data.get("ks3") or {}
        code_config: Dict[str, Any] = {
            "Path": str(data.get("artifact_path") or ""),
        }
        if ks3.get("access_key") is not None:
            code_config["AccessKey"] = ks3.get("access_key")
        if ks3.get("secret_key") is not None:
            code_config["SecretKey"] = ks3.get("secret_key")
        if ks3.get("region") is not None or data.get("region") is not None:
            code_config["Region"] = self._normalize_payload_region(
                ks3.get("region") or data.get("region") or self.logical_region
            )
        if ks3.get("bucket") is not None:
            code_config["Bucket"] = ks3.get("bucket")
        return code_config

    def _build_mcp_container_config(self, data: Dict[str, Any]) -> Dict[str, Any]:
        container = data.get("container_config") or {}
        artifact = str(data.get("artifact_path") or container.get("image_addr") or "").strip()
        ic = data.get("image_credential", {}) or {}
        return self._build_container_config_payload(
            artifact=artifact,
            image_credential=ic,
            container=container,
        )

    def _build_mcp_resource(self, data: Dict[str, Any]) -> Dict[str, Any]:
        resources = data.get("resources", {}) or {}
        return {
            "Cpu": int(float(resources.get("cpu", 1))),
            "Memory": self._normalize_mcp_memory(resources.get("memory", "2Gi"), default=2),
        }

    @staticmethod
    def _build_mcp_scaling(data: Dict[str, Any]) -> Dict[str, Any]:
        scaling = data.get("scaling", {}) or {}
        return {
            "MinReplicas": int(scaling.get("min_replicas", 1)),
            "MaxReplicas": int(scaling.get("max_replicas", 5)),
            "QpsPerInstance": int(scaling.get("concurrency", 20)),
        }

    @staticmethod
    def _build_mcp_advanced(data: Dict[str, Any]) -> Dict[str, Any]:
        metadata = data.get("metadata", {}) or {}
        return {
            "McpVariable": metadata.get("mcp_variable", "mcp"),
            "Tools": metadata.get("tools", []) or [],
        }
