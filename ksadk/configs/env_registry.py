from __future__ import annotations

from ksadk.configs.env_registry_a2a import A2A_ENV_VAR_REGISTRY_ITEMS
from ksadk.configs.env_registry_pcm import PCM_ENV_VAR_REGISTRY_ITEMS
from ksadk.configs.env_registry_studio import STUDIO_ENV_VAR_REGISTRY_ITEMS
from ksadk.configs.env_var_spec import EnvVarSpec

_ENV_VAR_REGISTRY_ITEMS: tuple[EnvVarSpec, ...] = (
    EnvVarSpec(
        "KSADK_COMPONENT_ENV",
        "cloud",
        "Opt-in knowledge and Memory component routing; pre adds X-KSC-CUSTOM-SOURCE before signing.",
        "",
    ),
    EnvVarSpec("KSADK_CHAT_PREFERRED_TRANSPORT", "agui", "Preferred available chat transport: ag-ui or responses; existing endpoints remain available."),
    EnvVarSpec("KSADK_HARNESS_SERVICE_URL", "harness", "Opt-in external Harness service base URL."),
    EnvVarSpec("KSADK_HARNESS_SERVICE_TOKEN", "harness", "External Harness service access credential.", sensitive=True),
    EnvVarSpec("KSADK_HARNESS_SERVICE_WORKSPACE", "harness", "Existing absolute local workspace mount for the Harness service adapter."),
    EnvVarSpec("KSADK_HARNESS_SERVICE_CA_FILE", "harness", "CA file used to verify the Harness service TLS certificate."),
    EnvVarSpec("KSADK_HARNESS_SERVICE_DURABLE_APPROVALS", "harness", "Enable the external service durable approval contract only when supported.", "0"),
    EnvVarSpec(
        "KSADK_TRAFFIC_SOURCE",
        "cloud",
        "Cloud resource request X-Traffic-Source header.",
        "agentkit",
    ),
    *STUDIO_ENV_VAR_REGISTRY_ITEMS,
    EnvVarSpec("KSADK_KERNEL_STREAM_HEARTBEAT_SECONDS", "server",
               "Transport-only authenticated Kernel SSE heartbeat interval; positive finite seconds.", "15"),
    EnvVarSpec("KSADK_A2A_INBOUND_ADMISSION_SECONDS", "a2a", "Bounded recovery of the same inbound Task's Kernel command admission.", "60"),
    EnvVarSpec("KSADK_A2A_CHECKPOINT_READY_SECONDS", "a2a", "Wait for a pending native checkpoint before publishing managed approval.", "45"),
    EnvVarSpec("KSADK_A2A_INVOCATION_SECONDS", "a2a", "Default whole managed invocation budget; explicit RemoteAgentSpec timeout wins.", "600"),
    EnvVarSpec("KSADK_DB_CONNECT_SECONDS", "sessions", "Database connect budget in seconds.", "2"),
    EnvVarSpec("KSADK_DB_READ_ACQUIRE_SECONDS", "sessions", "Database read acquire budget in seconds.", "3"),
    EnvVarSpec("KSADK_DB_READ_SQL_SECONDS", "sessions", "Database read sql budget in seconds.", "8"),
    EnvVarSpec("KSADK_DB_WRITE_ACQUIRE_SECONDS", "sessions", "Database write acquire budget in seconds.", "3"),
    EnvVarSpec("KSADK_DB_EVENT_OBSERVE_RECOVERY_SECONDS", "sessions", "Admitted A2A event read recovery budget in seconds.", "60"),
    EnvVarSpec("KSADK_DB_CHECKPOINT_READ_OPERATION_SECONDS", "sessions", "Native checkpoint read budget including the saver queue and one transient read retry.", "45"),
    EnvVarSpec("KSADK_DB_WRITE_SQL_SECONDS", "sessions",
               "Database write sql budget in seconds.", "15"),
    EnvVarSpec("KSADK_DB_WRITE_OPERATION_SECONDS", "sessions",
               "Database write operation budget in seconds.", "30"),
    EnvVarSpec("KSADK_HISTORY_EVENT_PAGE_BYTES", "sessions",
               "Raw HTTP event page byte target; whole facts are preserved.", "524288"),
    EnvVarSpec("KSADK_DB_LOCK_SECONDS", "sessions", "Database lock budget in seconds.", "2"),
    EnvVarSpec("KSADK_DB_CLEANUP_SECONDS", "sessions", "Database cleanup budget in seconds.", "2"),
    EnvVarSpec("KSADK_DB_REPLAY_OPERATION_SECONDS", "sessions", "Database replay operation budget in seconds.", "60"),
    EnvVarSpec("KSADK_DB_REPLAY_SQL_SECONDS", "sessions", "Database replay sql budget in seconds.", "10"),
    EnvVarSpec("KSADK_HISTORY_REQUEST_SECONDS", "server", "Finite metadata/history HTTP deadline in seconds.", "15"),
    EnvVarSpec("BUDGET_TIMEOUT", "server", "Compatibility alias of KSADK_HISTORY_REQUEST_SECONDS."),
    EnvVarSpec("KSADK_HISTORY_INITIAL_EVENTS", "sessions", "Initial history projection window (32–256 events).", "256"),
    EnvVarSpec("KSADK_HISTORY_READ_CONCURRENCY", "sessions", "Concurrent PostgreSQL history transfers per process (1–32).", "4"),
    EnvVarSpec(
        "AGENTENGINE_CHANNEL_URL",
        "studio",
        "Channel service HTTPS base URL used by Studio and Channel Connector defaults.",
    ),
    EnvVarSpec(
        "KSADK_MEMORY_POSTGRES_DSN",
        "memory",
        "Harness memory PostgreSQL DSN.",
        sensitive=True,
        documented=False,
    ),
    EnvVarSpec(
        "KSADK_OTEL_ENDPOINT",
        "harness",
        "Optional Harness trace export endpoint.",
        documented=False,
    ),
    EnvVarSpec(
        "KSADK_OTEL_SERVICE_NAME",
        "harness",
        "Harness trace service name.",
        "ksadk-harness",
        documented=False,
    ),
    EnvVarSpec(
        "KSADK_SANDBOX_API_KEY",
        "sandbox",
        "Legacy Skill MCP forwarded sandbox credential.",
        sensitive=True,
        documented=False,
    ),
    EnvVarSpec(
        "KSADK_SKILL_MANIFEST_TTL",
        "skills",
        "Skill manifest cache TTL in seconds.",
        "60",
        documented=False,
    ),
    EnvVarSpec(
        "KSADK_AGENT_EVAL",
        "evaluation",
        "Enable internal Agent evaluation integration.",
        "0",
        documented=False,
    ),
    EnvVarSpec("KSADK_ADK_RESUMABLE", "runners", "Enable ADK invocation resume support.", "false"),
    EnvVarSpec("KSADK_ADK_SESSION_BACKEND", "sessions", "ADK-native session backend selector."),
    EnvVarSpec("KSADK_ADK_SESSION_PATH", "sessions", "ADK-native SQLite session database path."),
    EnvVarSpec(
        "KSADK_ADK_SESSION_URL", "sessions", "ADK-native database session URL.", sensitive=True
    ),
    *A2A_ENV_VAR_REGISTRY_ITEMS,
    EnvVarSpec(
        "KSADK_EVAL_JUDGE_API_KEY",
        "eval",
        "API key for the LLM Judge evaluation backend.",
        sensitive=True,
    ),
    EnvVarSpec(
        "KSADK_A2UI_GENERATION_TIMEOUT_SECONDS",
        "agui",
        "A2UI structured-generation deadline in seconds; values are clamped to 1 through 120.",
        "20",
    ),
    EnvVarSpec(
        "KSADK_AICP_ENDPOINT_MODE",
        "platform",
        "AICP endpoint selection mode: auto, detect, inner, or public.",
    ),
    EnvVarSpec(
        "KSADK_ALLOWED_SUFFIXES", "builders", "Internal code package allowed suffix constant."
    ),
    EnvVarSpec(
        "KSADK_ATTACHMENT_OCR_RUNTIME_REQUIREMENTS",
        "builders",
        "Internal bundled attachment OCR requirement constant.",
    ),
    EnvVarSpec(
        "KSADK_ATTACHMENT_RUNTIME_REQUIREMENTS",
        "builders",
        "Internal bundled attachment requirement constant.",
    ),
    EnvVarSpec(
        "KSADK_BUILD_ENABLE_ATTACHMENT_OCR",
        "builders",
        "Include local attachment OCR dependencies in source builds.",
        "false",
    ),
    EnvVarSpec(
        "KSADK_BUILD_ENABLE_MCP",
        "builders",
        "Include LangChain MCP adapter dependencies in source/container builds.",
        "false",
    ),
    EnvVarSpec(
        "KSADK_BUILD_ENABLE_POSTGRES_SESSION",
        "builders",
        "Include asyncpg dependency for PostgreSQL session backend in source/container builds.",
        "false",
    ),
    EnvVarSpec(
        "KSADK_BUILD_PIP_INSTALL_TIMEOUT_SECONDS",
        "builders",
        "pip install timeout seconds for source builds.",
        "2700",
    ),
    EnvVarSpec(
        "KSADK_BUILTIN_TOOLS_MODE",
        "toolsets",
        "Built-in tool injection mode: off, dispatcher, focused, or deferred.",
        "off",
    ),
    EnvVarSpec(
        "KSADK_BUILTIN_TOOLS_PROFILE",
        "toolsets",
        "Built-in tool profile selector, such as default or coding.",
        "default",
    ),
    EnvVarSpec(
        "KSADK_CHECKPOINT_BACKEND", "sessions", "LangGraph checkpoint backend selector.", "local"
    ),
    EnvVarSpec("KSADK_CHECKPOINT_PATH", "sessions", "Local SQLite checkpoint database path."),
    EnvVarSpec(
        "KSADK_CODEX_USE_PROXY",
        "codex",
        "Codex proxy override: 1 forces the local Responses-to-Chat proxy and "
        "0 forces direct mode.",
    ),
    EnvVarSpec(
        "KSADK_CODEX_SANDBOX",
        "codex",
        "Codex sandbox mode: read_only (default, no writes) / workspace_write "
        "(write inside workspace) / full_access (write anywhere).",
    ),
    EnvVarSpec(
        "KSADK_CODEX_APPROVAL",
        "codex",
        "Codex approval mode: deny_all (default for read_only) / auto_review "
        "(auto-approve with review log).",
    ),
    EnvVarSpec(
        "KSADK_CODEX_HOME",
        "codex",
        "Explicit Codex home directory override for the native runtime.",
    ),
    EnvVarSpec(
        "KSADK_CODEX_ISOLATE_HOME",
        "codex",
        "Isolate native Codex state under the project workspace; set to 0 for debugging only.",
        "1",
    ),
    EnvVarSpec(
        "KSADK_DSH_BIN",
        "plugins",
        (
            "Optional absolute path to the managed DSH command; must match the pinned "
            "toolchain version."
        ),
    ),
    EnvVarSpec(
        "KSADK_DSH_HOME",
        "plugins",
        (
            "Directory containing isolated DSH Profiles; defaults to "
            ".agentkit/dsh-homes/<pinned DSH version> in the workspace. "
            "An existing explicit home requires a compatible version receipt before Core starts."
        ),
    ),
    EnvVarSpec(
        "KSADK_DSH_PROFILE",
        "plugins",
        "DSH Profile name used by Studio and the plugin bridge; defaults to the web profile.",
        "web",
    ),
    EnvVarSpec(
        "KSADK_COMMAND_", "sandbox", "Internal prefix for command policy environment controls."
    ),
    EnvVarSpec(
        "KSADK_COMMAND_CWD",
        "sandbox",
        "Current working directory exported to command policy checks.",
    ),
    EnvVarSpec(
        "KSADK_COMPACT_MICROCOMPACT_COLD_ROUNDS",
        "runtime",
        "Groups older than this many rounds are compacted by L3 microcompact.",
        "3",
    ),
    EnvVarSpec(
        "KSADK_COMPACT_MICROCOMPACT_ENABLED",
        "runtime",
        "Enable L3 microcompact deterministic cold-group compression in compaction pipeline.",
        "true",
    ),
    EnvVarSpec(
        "KSADK_COMPACT_SNIP_ENABLED",
        "runtime",
        "Enable L2 snip deterministic redundancy removal in compaction pipeline.",
        "true",
    ),
    *PCM_ENV_VAR_REGISTRY_ITEMS,
    EnvVarSpec(
        "KSADK_E2B_KILL_TIMEOUT_SECONDS", "sandbox",
        "Maximum wait for an E2B background-command kill RPC, in seconds.", "10",
    ),
    EnvVarSpec(
        "KSADK_DEPLOYMENT_MODE",
        "runtime",
        "Deployment-mode ownership declaration.",
        documented=False,
    ),
    EnvVarSpec(
        "KSADK_EVAL_COMMIT",
        "evaluation",
        "Source commit recorded by evaluation runs.",
        documented=False,
    ),
    EnvVarSpec(
        "KSADK_CORE_RUNTIME_REQUIREMENTS",
        "builders",
        "Internal bundled core requirement constant.",
    ),
    EnvVarSpec("KSADK_ENABLE_MCP_TOOLS", "mcp_runtime", "Enable ADK MCP tool injection.", "1"),
    EnvVarSpec("KSADK_EVENTS_TABLE", "sessions", "Internal SQLite events table constant."),
    EnvVarSpec("KSADK_FEISHU_APP_ID", "cli", "Feishu helper app id used by OpenClaw diagnostics."),
    EnvVarSpec("KSADK_FEISHU_RESULT_PATH", "cli", "Feishu helper result file path."),
    EnvVarSpec(
        "KSADK_GLOBAL_CONFIG_ENV_KEYS",
        "cli",
        "Internal marker for env vars injected from global config.",
    ),
    EnvVarSpec(
        "KSADK_HOSTED_UI_GUIDELINES",
        "web",
        "Internal hosted-A2UI guideline constant; not a supported environment override.",
    ),
    EnvVarSpec("KSADK_KB", "knowledge_base", "AICP knowledge-base connection prefix."),
    EnvVarSpec(
        "KSADK_KB_ACCESS_KEY", "knowledge_base", "Knowledge-base API access key.", sensitive=True
    ),
    EnvVarSpec("KSADK_KB_DATASET_ID", "knowledge_base", "Knowledge-base dataset id."),
    EnvVarSpec("KSADK_KB_DATASET_IDS", "knowledge_base", "Knowledge-base dataset IDs (comma-separated for multi-select)."),
    EnvVarSpec(
        "KSADK_KB_ENDPOINT", "knowledge_base", "Knowledge-base API endpoint.", "aicp.api.ksyun.com"
    ),
    EnvVarSpec("KSADK_KB_REGION", "knowledge_base", "Knowledge-base region.", "cn-beijing-6"),
    EnvVarSpec(
        "KSADK_KB_RERANKING_ENABLE", "knowledge_base", "Enable knowledge-base reranking.", "false"
    ),
    EnvVarSpec(
        "KSADK_KB_SCORE_THRESHOLD", "knowledge_base", "Knowledge-base score threshold.", "0.0"
    ),
    EnvVarSpec(
        "KSADK_KB_SEARCH_METHOD",
        "knowledge_base",
        "Knowledge-base search method.",
        "intelligence_search",
    ),
    EnvVarSpec(
        "KSADK_KB_SECRET_KEY", "knowledge_base", "Knowledge-base API secret key.", sensitive=True
    ),
    EnvVarSpec(
        "KSADK_KB_SESSION_TOKEN",
        "knowledge_base",
        "Knowledge-base STS session token.",
        sensitive=True,
    ),
    EnvVarSpec("KSADK_KB_TOP_K", "knowledge_base", "Knowledge-base retrieval result count.", "5"),
    EnvVarSpec(
        "KSADK_KB_INSTRUCTION",
        "knowledge_base",
        "Per-knowledge-base custom instruction prefix (KSADK_KB_INSTRUCTION_<dataset_id>).",
    ),
    EnvVarSpec(
        "KSADK_CHECKPOINT_DSN",
        "sessions",
        "Framework-agnostic PostgreSQL checkpoint DSN.",
        sensitive=True,
    ),
    EnvVarSpec(
        "KSADK_LANGGRAPH_CHECKPOINT_DSN",
        "sessions",
        "LangGraph PostgreSQL checkpoint DSN.",
        sensitive=True,
    ),
    EnvVarSpec(
        "KSADK_LANGGRAPH_AUTO_CHECKPOINT",
        "sessions",
        (
            "Automatically bind storage to an unconfigured LangGraph graph: use effective "
            "PostgreSQL configuration, otherwise local SQLite. Preserve existing savers "
            "and explicit opt-out; PostgreSQL failures never fall back to local storage."
        ),
        "false",
    ),
    EnvVarSpec(
        "KSADK_HARNESS_STATE_DIR",
        "harness",
        "Runtime server durable state directory (checkpoints and receipts).",
    ),
    EnvVarSpec(
        "KSADK_LANGGRAPH_POSTGRES_REQUIREMENTS",
        "builders",
        "Internal bundled LangGraph PostgreSQL checkpointer requirement constant.",
    ),
    EnvVarSpec(
        "KSADK_LANGGRAPH_RECURSION_LIMIT",
        "sessions",
        (
            "Fallback LangGraph recursion limit carried by the hosted runner when the "
            "graph's own with_config does not set one. Must be explicit: astream_events "
            "otherwise fills LangChain's default 25, which overrides the graph-level "
            "setting on the streaming path."
        ),
        "50",
    ),
    EnvVarSpec(
        "KSADK_LOCAL_PROCESS_ADDRESS_SPACE_BYTES",
        "skills",
        "Local-process RLIMIT_AS address-space bytes.",
        "1073741824",
    ),
    EnvVarSpec(
        "KSADK_LOCAL_PROCESS_CONTROLS",
        "skills",
        "Internal marker injected by the local Skill runtime backend.",
        documented=False,
    ),
    EnvVarSpec(
        "KSADK_LOCAL_PROCESS_CPU_SECONDS",
        "skills",
        "Local-process RLIMIT_CPU seconds.",
        "120",
    ),
    EnvVarSpec(
        "KSADK_LOCAL_PROCESS_ENV_ALLOWLIST",
        "skills",
        "Additional environment names allowed into local Skill commands.",
    ),
    EnvVarSpec(
        "KSADK_LOCAL_PROCESS_MAX_FILE_BYTES",
        "skills",
        "Local-process RLIMIT_FSIZE bytes per file.",
        "67108864",
    ),
    EnvVarSpec(
        "KSADK_LOCAL_PROCESS_MAX_OPEN_FILES",
        "skills",
        "Local-process RLIMIT_NOFILE descriptor count.",
        "256",
    ),
    EnvVarSpec(
        "KSADK_LOCAL_PROCESS_MAX_OUTPUT_BYTES",
        "skills",
        "Maximum captured bytes for each local-process output stream.",
        "1048576",
    ),
    EnvVarSpec(
        "KSADK_LOCAL_PROCESS_MAX_PROCESSES",
        "skills",
        "Local-process RLIMIT_NPROC per-UID process count.",
        "64",
    ),
    EnvVarSpec(
        "KSADK_LOCAL_PROCESS_WALL_SECONDS",
        "skills",
        "Local-process hard wall-clock command limit.",
        "900",
    ),
    EnvVarSpec(
        "KSADK_LOCAL_SKILLS_DIR", "skills", "Local directory containing extracted Skill packages."
    ),
    EnvVarSpec(
        "KSADK_SKILL_SANDBOX_PROTOCOL",
        "skills",
        "Sandbox Skill delivery protocol. Only pinned_v1 is supported.",
        "pinned_v1",
    ),
    EnvVarSpec(
        "KSADK_SKILL_EVENT_FILE",
        "skills",
        "Internal per-run sandbox Skill event file.",
        documented=False,
    ),
    EnvVarSpec(
        "KSADK_SKILL_OUTPUT_TEXT_MAX_BYTES",
        "skills",
        "Maximum text artifact bytes returned by the Skill runtime agent.",
        "65536",
    ),
    EnvVarSpec("KSADK_LTM", "memory", "AICP long-term-memory connection prefix."),
    EnvVarSpec(
        "KSADK_LTM_ACCESS_KEY", "memory", "Long-term-memory API access key.", sensitive=True
    ),
    EnvVarSpec("KSADK_LTM_AGENT_ID", "memory", "Long-term-memory agent id."),
    EnvVarSpec("KSADK_LTM_APP_NAME", "memory", "Long-term-memory application name override."),
    EnvVarSpec(
        "KSADK_LTM_AUTO_SAVE",
        "memory",
        "Auto-save completed conversation turns to SDK long-term memory.",
        "true when KSADK_LTM_BACKEND=sdk and KSADK_LTM_NAMESPACE is set",
    ),
    EnvVarSpec("KSADK_LTM_BACKEND", "memory", "Long-term-memory backend selector.", "local"),
    EnvVarSpec("KSADK_LTM_ENDPOINT", "memory", "Long-term-memory API endpoint."),
    EnvVarSpec(
        "KSADK_LTM_HTTP_TOKEN", "memory", "HTTP long-term-memory bearer token.", sensitive=True
    ),
    EnvVarSpec(
        "KSADK_LTM_HTTP_URL", "memory", "HTTP long-term-memory service URL.", sensitive=True
    ),
    EnvVarSpec("KSADK_LTM_INDEX", "memory", "Long-term-memory index name."),
    EnvVarSpec("KSADK_LTM_NAMESPACE", "memory", "Long-term-memory memory collection id."),
    EnvVarSpec(
        "KSMEM_MEMORY_ID",
        "memory",
        "Platform Ksmem instance id; aliases KSADK_LTM_NAMESPACE and selects the SDK backend.",
    ),
    EnvVarSpec("KSADK_LTM_REGION", "memory", "Long-term-memory region.", "cn-beijing-6"),
    EnvVarSpec("KSADK_LTM_SCENE_ID", "memory", "Long-term-memory scene id.", "_sys_general"),
    EnvVarSpec("KSADK_KSMEM_SCENE_ID", "memory", "KSmem scene id fallback after KSADK_LTM_SCENE_ID."),
    EnvVarSpec("KSMEM_SCENE_ID", "memory", "Platform KSmem scene id fallback."),
    EnvVarSpec("MEM0_BASE_URL", "memory", "Mem0 gateway base URL; required with API key and memory id.", sensitive=True),
    EnvVarSpec("MEM0_API_KEY", "memory", "Mem0 gateway API credential.", sensitive=True),
    EnvVarSpec("MEM0_MEMORY_ID", "memory", "Mem0 instance id; required for the mem0 backend."),
    EnvVarSpec("MEM0_USER_ID", "memory", "Mem0 user id fallback when the invocation supplies no user id."),
    EnvVarSpec("KSADK_LTM_SCHEME", "memory", "Long-term-memory API scheme.", "https"),
    EnvVarSpec(
        "KSADK_LTM_SECRET_KEY", "memory", "Long-term-memory API secret key.", sensitive=True
    ),
    EnvVarSpec(
        "KSADK_LTM_SESSION_TOKEN",
        "memory",
        "Long-term-memory STS session token.",
        sensitive=True,
    ),
    EnvVarSpec("KSADK_LTM_TOP_K", "memory", "Long-term-memory retrieval result count.", "5"),
    EnvVarSpec(
        "KSADK_MCP_RUNTIME_REQUIREMENTS",
        "builders",
        "Internal bundled MCP adapter runtime requirement constant.",
    ),
    EnvVarSpec(
        "KSADK_MCP_KEY",
        "mcp_runtime",
        "MCP service API key (also reused by ksyun web search provider).",
        sensitive=True,
    ),
    EnvVarSpec(
        "KSADK_MCP_SERVERS", "mcp_runtime", "JSON array of MCP server configs.", sensitive=True
    ),
    EnvVarSpec(
        "KSADK_TUNNEL_PEER_SECRET",
        "mcp_runtime",
        "Optional peer HMAC secret override, at least 32 bytes; otherwise derived from "
        "the declared tunnel token and runtime ID.",
        sensitive=True,
    ),
    EnvVarSpec(
        "KSADK_TUNNEL_PEER_SERVICE",
        "mcp_runtime",
        "Headless service for tunnel peer discovery; defaults to the runtime ID plus -headless.",
    ),
    EnvVarSpec(
        "KSADK_TUNNEL_PEER_PORT",
        "mcp_runtime",
        "Internal peer WebSocket listener port.",
        "8092",
    ),
    EnvVarSpec("KSADK_TUNNEL_TOKEN", "mcp_runtime", "Required application token for tool tunnel registration.", sensitive=True),
    EnvVarSpec(
        "KSADK_MCP_OAUTH_PROJECTION",
        "configs",
        "OAuth connection settings injected by the platform into the managed runtime.",
        documented=False,
    ),
    EnvVarSpec(
        "KSADK_MCP_OAUTH_CONFIG_FILE",
        "configs",
        "OAuth configuration file for an explicitly configured local runtime.",
        documented=False,
    ),
    EnvVarSpec("KSADK_MEMORY_BACKEND", "memory", "Generic memory backend selector.", "memory"),
    EnvVarSpec("KSADK_MEMORY_PREFIX", "memory", "Generic memory key prefix.", "ksadk:memory:"),
    EnvVarSpec("KSADK_MEMORY_TTL", "memory", "Generic memory default TTL seconds."),
    EnvVarSpec("KSADK_MEMORY_URL", "memory", "Generic memory backend URL.", sensitive=True),
    EnvVarSpec(
        "KSADK_MODEL_PROFILE_MAP",
        "models",
        "JSON object mapping model profile refs to provider model ids.",
        sensitive=True,
    ),
    EnvVarSpec(
        "KSADK_MODEL_STREAMING",
        "models",
        "Enable streaming model responses when supported (unset = auto).",
    ),
    EnvVarSpec(
        "KSADK_MODEL_CAPABILITY_FILE",
        "models",
        "Provider capability declaration file produced by the model matrix.",
    ),
    EnvVarSpec(
        "KSADK_MODEL_GATEWAY_METADATA_FILE",
        "models",
        "Platform-provided model metadata consumed before measured capability probes.",
    ),
    EnvVarSpec(
        "KSADK_MODEL_WIRE_API",
        "models",
        "Direct SDK model wire protocol: chat or responses.",
        "chat",
    ),
    EnvVarSpec(
        "KSADK_MODEL_COMPAT_RULE",
        "models",
        "Explicit model endpoint compatibility profile override.",
    ),
    EnvVarSpec(
        "KSADK_DELEGATION_DECISION_MAX_OUTPUT_TOKENS",
        "harness",
        "Maximum output-token budget for a delegation decision turn.",
    ),
    EnvVarSpec(
        "KSADK_RUN_STALL_WARN_SECONDS",
        "studio",
        "Seconds without run progress before Studio emits a stall warning; <=0 disables it.",
        "60",
    ),
    EnvVarSpec(
        "KSADK_RUN_STALL_DUMP_SECONDS",
        "studio",
        "Seconds without run progress before Studio captures a diagnostic dump.",
        "120",
    ),
    EnvVarSpec(
        "KSADK_RUN_STALL_MAX_DUMPS",
        "studio",
        "Maximum diagnostic dumps retained for one continuously stalled run.",
        "5",
    ),
    EnvVarSpec(
        "KSADK_MODEL_PROXY_AGENTS",
        "model_proxy",
        "Comma-separated agent allowlist for the experimental model proxy.",
    ),
    EnvVarSpec(
        "KSADK_MODEL_PROXY_DENY",
        "model_proxy",
        "Comma-separated agent denylist that disables the model proxy.",
    ),
    EnvVarSpec(
        "KSADK_MODEL_PROXY_ENABLED",
        "model_proxy",
        "Enable the experimental model proxy globally.",
        "0",
    ),
    EnvVarSpec(
        "KSADK_MODEL_PROXY_MODELS",
        "model_proxy",
        "Comma-separated model allowlist for the experimental model proxy.",
    ),
    EnvVarSpec(
        "KSADK_PERSISTENCE_PROBE_CACHE_TTL",
        "sessions",
        "PostgreSQL persistence readiness cache TTL seconds.",
        "30",
    ),
    EnvVarSpec(
        "KSADK_PERSISTENCE_PROBE_TIMEOUT",
        "sessions",
        "PostgreSQL persistence readiness timeout seconds.",
        "5",
    ),
    EnvVarSpec("KSADK_PG_EVENTS_TABLE", "sessions", "Internal PostgreSQL events table constant."),
    EnvVarSpec(
        "KSADK_PG_SESSIONS_TABLE", "sessions", "Internal PostgreSQL sessions table constant."
    ),
    EnvVarSpec("KSADK_PG_STATES_TABLE", "sessions", "Internal PostgreSQL states table constant."),
    EnvVarSpec(
        "KSADK_POSTGRES_SESSION_REQUIREMENTS",
        "builders",
        "Internal bundled PostgreSQL session runtime requirement constant.",
    ),
    EnvVarSpec(
        "KSADK_PROJECT_DIR", "sessions", "Project root used for local session/workspace state."
    ),
    EnvVarSpec(
        "KSADK_PROXY_TOKEN", "model_proxy", "Local Codex proxy bearer token.", sensitive=True
    ),
    EnvVarSpec(
        "KSADK_PROXY_UPSTREAM_BASE",
        "model_proxy",
        "Override URL for the Codex proxy upstream provider.",
    ),
    EnvVarSpec(
        "KSADK_PROXY_UPSTREAM_KEY",
        "model_proxy",
        "Override credential for the Codex proxy upstream provider.",
        sensitive=True,
    ),
    EnvVarSpec(
        "KSADK_PUBLIC_SKILL_ALLOWLIST",
        "skills",
        "Comma-separated public Skill names to load; empty loads all public skills.",
    ),
    EnvVarSpec(
        "KSADK_PUBLIC_SKILL_SPACE_IDS",
        "skills",
        "Comma-separated public Skill Space ids appended after user spaces.",
    ),
    EnvVarSpec(
        "KSADK_RESOURCE_IAM_ENDPOINT",
        "platform_resources",
        "Operator-owned IAM endpoint used to authorize Studio platform-resource bindings.",
    ),
    EnvVarSpec(
        "KSADK_RESPONSES_SESSION_HEADER",
        "runners",
        "Header name for remote Responses session propagation.",
    ),
    EnvVarSpec(
        "KSADK_RUNTIME_IMAGE_SOURCE_COMMIT",
        "runtime",
        "Build-injected source commit for Runtime image provenance.",
        documented=False,
    ),
    EnvVarSpec(
        "KSADK_RUNTIME_IMAGE_WHEEL_SHA256",
        "runtime",
        "Build-injected wheel digest for Runtime image provenance.",
        documented=False,
    ),
    EnvVarSpec(
        "KSADK_RUNTIME_PORT", "cli", "Runtime HTTP port exported to template runtimes.", "8080"
    ),
    EnvVarSpec(
        "KSADK_RUNTIME_REQUIREMENTS", "builders", "Internal bundled runtime requirements constant."
    ),
    EnvVarSpec(
        "KSADK_RUNTIME_STATE_DIR",
        "runtime",
        "Internal Runtime state directory override.",
        documented=False,
    ),
    EnvVarSpec(
        "KSADK_ALLOW_POD_PROCESS_TOOLS",
        "sandbox",
        "Explicit opt-in required before pod_process sandbox tools are enabled.",
        "false",
    ),
    EnvVarSpec(
        "KSADK_MAX_TURNS",
        "runtime",
        "Maximum conversation turns before runtime circuit breaker opens.",
        "0",
    ),
    EnvVarSpec(
        "KSADK_MAX_TOOL_CALLS",
        "runtime",
        "Maximum tool calls before runtime circuit breaker opens.",
        "0",
    ),
    EnvVarSpec(
        "KSADK_MAX_CONSECUTIVE_TOOL_FAILURES",
        "runtime",
        "Maximum consecutive failed tool results before runtime circuit breaker opens.",
        "0",
    ),
    EnvVarSpec(
        "KSADK_MAX_CONSECUTIVE_APPROVAL_DENIALS",
        "runtime",
        "Maximum consecutive approval denials before runtime circuit breaker opens.",
        "0",
    ),
    EnvVarSpec(
        "KSADK_MAX_CONSECUTIVE_COMPACT_FAILURES",
        "runtime",
        "Maximum consecutive compaction failures before runtime circuit breaker opens.",
        "0",
    ),
    EnvVarSpec(
        "KSADK_MAX_CONSECUTIVE_SEMANTIC_FAILURES",
        "runtime",
        "Consecutive semantic LLM compaction failures before using extractive; "
        "0 disables the breaker to avoid permanent disable from transient failures.",
        "0",
    ),
    EnvVarSpec(
        "KSADK_SAFE_", "tools", "Internal prefix for tool safety policy environment controls."
    ),
    EnvVarSpec(
        "KSADK_SANDBOX_ALLOW_INTERNET_ACCESS",
        "sandbox",
        "Allow remote sandbox internet access.",
        "true",
    ),
    EnvVarSpec("KSADK_SANDBOX_BACKEND", "sandbox", "Generic sandbox backend selector.", "e2b"),
    EnvVarSpec(
        "KSADK_SANDBOX_IDLE_TTL_SECONDS",
        "sandbox",
        "Idle TTL seconds before sandbox registry reclaims inactive sessions; "
        "0 disables idle reclamation.",
        "300",
    ),
    EnvVarSpec(
        "KSADK_SANDBOX_MAX_SESSIONS", "sandbox", "Maximum active sandbox registry sessions.", "0"
    ),
    EnvVarSpec(
        "KSADK_SANDBOX_SESSION_ID", "sandbox", "Explicit sandbox registry session id override."
    ),
    EnvVarSpec(
        "KSADK_SANDBOX_STARTUP_RETRY_ATTEMPTS",
        "sandbox",
        "Sandbox startup readiness retry attempts.",
        "6",
    ),
    EnvVarSpec(
        "KSADK_SANDBOX_STARTUP_RETRY_DELAY",
        "sandbox",
        "Sandbox startup readiness initial retry delay seconds.",
        "0.2",
    ),
    EnvVarSpec(
        "KSADK_SANDBOX_SWEEP_INTERVAL_SECONDS",
        "sandbox",
        "Background sweep interval seconds for sandbox registry; "
        "0 disables the background sweeper.",
        "60",
    ),
    EnvVarSpec(
        "KSADK_SANDBOX_SYNC_MAX_FILE_BYTES",
        "sandbox",
        "Maximum single file size for workspace sync into sandbox.",
        "2097152",
    ),
    EnvVarSpec(
        "KSADK_SANDBOX_SYNC_MAX_FILES",
        "sandbox",
        "Maximum file count for workspace sync into sandbox.",
        "2000",
    ),
    EnvVarSpec(
        "KSADK_SANDBOX_SYNC_MAX_TOTAL_BYTES",
        "sandbox",
        "Maximum total bytes for workspace sync into sandbox.",
        "26214400",
    ),
    EnvVarSpec("KSADK_SANDBOX_TEMPLATE_ID", "sandbox", "Sandbox console template id."),
    EnvVarSpec("KSADK_SANDBOX_TIMEOUT", "sandbox", "Sandbox session timeout seconds.", "900"),
    EnvVarSpec(
        "KSADK_SANDBOX_TTL_SECONDS",
        "sandbox",
        "Hard TTL seconds for sandbox registry sessions; "
        "falls back to KSADK_SANDBOX_TIMEOUT when explicitly configured.",
        "600",
    ),
    EnvVarSpec(
        "KSADK_SANDBOX_TYPE", "sandbox", "Sandbox type: aio, code, browser, or private.", "aio"
    ),
    EnvVarSpec(
        "KSADK_SELECTED_SKILL_NAMES",
        "skills",
        "Comma-separated Skill names selected by the outer agent.",
    ),
    EnvVarSpec("KSADK_SESSIONS_TABLE", "sessions", "Internal SQLite sessions table constant."),
    EnvVarSpec(
        "KSADK_SESSION_BACKEND", "sessions", "Conversation session backend selector.", "local"
    ),
    EnvVarSpec(
        "KSADK_SESSION_CONNECT_TIMEOUT",
        "sessions",
        "Legacy alias of KSADK_DB_CONNECT_SECONDS.",
        "2",
    ),
    EnvVarSpec(
        "KSADK_SESSION_DSN", "sessions", "Conversation session database DSN.", sensitive=True
    ),
    EnvVarSpec("KSADK_SESSION_NAMESPACE", "sessions", "Conversation session namespace."),
    EnvVarSpec(
        "KSADK_AGENT_ID",
        "platform",
        "Stable AgentEngine agent identity used only as a fallback checkpoint namespace.",
    ),
    EnvVarSpec(
        "KSADK_ENABLE_KERNEL",
        "kernel",
        (
            "Per-Agent ZIP or Container deployment opt-in read by AgentEngine Server: "
            "1/true/yes/on or 0/false/no/off (case-insensitive); missing means "
            "ordinary mode unless bound to an A2A Space. This is not the trusted AGENT_KERNEL_ENABLED "
            "runtime switch. Managed A2A retains its existing admission rules."
        ),
        "false",
    ),
    EnvVarSpec(
        "KSADK_AGENT_KERNEL",
        "kernel",
        (
            "Opt in to Agent Kernel ingress locally; managed deployment may use "
            "AGENT_KERNEL_ENABLED instead."
        ),
        "false",
    ),
    EnvVarSpec("KSADK_SESSION_PATH", "sessions", "Conversation local SQLite database path."),
    EnvVarSpec(
        "KSADK_SESSION_PG_CONNECT_TIMEOUT",
        "sessions",
        "Legacy alias of KSADK_DB_CONNECT_SECONDS.",
        "2",
    ),
    EnvVarSpec(
        "KSADK_SKILLS_MODE", "skills", "Skill loading mode: auto, local, or sandbox.", "auto"
    ),
    EnvVarSpec(
        "KSADK_SKILL_ALLOW_HASH_MISMATCH",
        "skills",
        "Allow loading legacy Skill archives when ContentHash verification fails.",
        "false",
    ),
    EnvVarSpec(
        "KSADK_SKILL_ARTIFACT_PROJECT",
        "skills",
        "Default artifact project name for the minimal Skill Runtime agent.",
        "ksadk-artifact",
    ),
    EnvVarSpec(
        "KSADK_SKILL_CACHE_DIR", "skills", "Skill package download and extraction cache directory."
    ),
    EnvVarSpec(
        "KSADK_SKILL_MANIFEST_LIMIT",
        "skills",
        "Maximum remote Skill manifests injected into agent instructions.",
        "30",
    ),
    EnvVarSpec(
        "KSADK_SKILL_MANIFEST_TIMEOUT",
        "skills",
        "Remote Skill manifest listing timeout seconds.",
        "5",
    ),
    EnvVarSpec(
        "KSADK_SKILL_OUTPUT_DIR",
        "skills",
        "Output directory exposed to local Skill workflow scripts.",
    ),
    EnvVarSpec(
        "KSADK_SKILL_ROOT_DIR",
        "skills",
        "Root directory of the Skill currently executed by the local workflow runner.",
    ),
    EnvVarSpec(
        "KSADK_SKILL_RUNTIME_AGENT_PATH", "skills", "Local process Skill Runtime agent path."
    ),
    EnvVarSpec(
        "KSADK_SKILL_RUNTIME_ALLOW_INTERNET_ACCESS",
        "skills",
        "Allow remote Skill Runtime internet access.",
        "true",
    ),
    EnvVarSpec(
        "KSADK_SKILL_RUNTIME_BACKEND", "skills", "Skill Runtime backend selector.", "disabled"
    ),
    EnvVarSpec("KSADK_SKILL_RUNTIME_TEMPLATE_ID", "skills", "Skill Runtime backend template id."),
    EnvVarSpec(
        "KSADK_SKILL_RUNTIME_TIMEOUT", "skills", "Skill Runtime workflow timeout seconds.", "900"
    ),
    EnvVarSpec(
        "KSADK_SKILL_SERVICE", "skills", "Skill Service AICP connection environment prefix."
    ),
    EnvVarSpec(
        "KSADK_SKILL_SERVICE_ACCESS_KEY", "skills", "Skill Service KOP access key.", sensitive=True
    ),
    EnvVarSpec("KSADK_SKILL_SERVICE_ACCOUNT_ID", "skills", "Skill Service tenant account id."),
    EnvVarSpec(
        "KSADK_SKILL_SERVICE_API_VERSION", "skills", "Skill Service KOP API version.", "2024-06-12"
    ),
    EnvVarSpec("KSADK_SKILL_SERVICE_ENDPOINT", "skills", "Skill Service AICP endpoint override."),
    EnvVarSpec("KSADK_SKILL_SERVICE_REGION", "skills", "Skill Service KOP region.", "cn-beijing-6"),
    EnvVarSpec("KSADK_SKILL_SERVICE_SCHEME", "skills", "Skill Service AICP URL scheme override."),
    EnvVarSpec(
        "KSADK_SKILL_SERVICE_SECRET_KEY", "skills", "Skill Service KOP secret key.", sensitive=True
    ),
    EnvVarSpec(
        "KSADK_SKILL_SERVICE_SIGN_SERVICE", "skills", "Skill Service KOP signing service.", "aicp"
    ),
    EnvVarSpec(
        "KSADK_SKILL_SERVICE_TOKEN", "skills", "Skill Service bearer token.", sensitive=True
    ),
    EnvVarSpec("KSADK_SKILL_SERVICE_URL", "skills", "Skill Service API base URL."),
    EnvVarSpec("KSADK_SKILL_SPACE_IDS", "skills", "Comma-separated Skill Space ids."),
    EnvVarSpec(
        "KSADK_SKILL_WORKDIR", "skills", "Working directory for the minimal Skill Runtime agent."
    ),
    EnvVarSpec("KSADK_STATES_TABLE", "sessions", "Internal SQLite states table constant."),
    EnvVarSpec("KSADK_STM_BACKEND", "sessions", "Short-term-memory session backend selector."),
    EnvVarSpec("KSADK_STM_DB_PATH", "sessions", "Legacy short-term-memory SQLite path."),
    EnvVarSpec(
        "KSADK_STM_DB_URL", "sessions", "Legacy short-term-memory database URL.", sensitive=True
    ),
    EnvVarSpec("KSADK_STM_PATH", "sessions", "Short-term-memory SQLite path."),
    EnvVarSpec("KSADK_STM_URL", "sessions", "Short-term-memory database URL.", sensitive=True),
    EnvVarSpec("KSADK_TENANT_ID", "sessions", "Tenant id used for session namespace scoping."),
    EnvVarSpec(
        "KSADK_TERMINAL_EXEC_SUBCOMMAND_ALLOWLIST",
        "terminal",
        "Comma-separated remote terminal exec prefixes appended to the default allowlist; "
        "use * to allow all.",
    ),
    EnvVarSpec(
        "KSADK_TOOL_APPROVAL_MODE",
        "tools",
        "Built-in tool approval mode: ask, risk, or full.",
        "risk",
    ),
    EnvVarSpec(
        "KSADK_TOOL_RESULT_DIR", "tools", "Directory used to persist oversized tool results."
    ),
    EnvVarSpec(
        "KSADK_TOOL_RESULT_MAX_CHARS",
        "tools",
        "Maximum inline characters for budgeted tool outputs.",
    ),
    EnvVarSpec(
        "KSADK_TOOL_RESULT_PERSIST_THRESHOLD_CHARS",
        "tools",
        "Character threshold for persisting tool outputs.",
    ),
    EnvVarSpec(
        "KSADK_TOOL_RESULT_PREVIEW_CHARS",
        "tools",
        "Preview character count for persisted tool outputs.",
    ),
    EnvVarSpec("KSADK_UPDATED_AT", "configs", "Internal config update timestamp field."),
    EnvVarSpec("KSADK_VERSION", "configs", "Internal config version field."),
    EnvVarSpec(
        "KSADK_UI_BUNDLE_PATH", "web", "Custom agent UI bundle path relative to project root."
    ),
    EnvVarSpec("KSADK_UI_PATH", "web", "Custom agent UI mount path."),
    EnvVarSpec("KSADK_UI_PROFILE", "web", "Agent UI profile selector, such as builtin or custom."),
    EnvVarSpec("KSADK_UI_URL", "web", "External custom agent UI URL."),
    EnvVarSpec(
        "KSADK_WEB_CACHE_DIR", "web", "Directory used by hosted Web UI static asset sync cache."
    ),
    EnvVarSpec(
        "KSADK_WEB_PACKAGE", "web", "KsADK Web npm package name.", "@kingsoftcloud/ksadk-web"
    ),
    EnvVarSpec("KSADK_WEB_RELEASE_URL", "web", "Optional KsADK Web tarball URL fallback."),
    EnvVarSpec(
        "KSADK_WEB_SEARCH_API_KEY", "web", "HTTP web search provider API key.", sensitive=True
    ),
    EnvVarSpec("KSADK_WEB_SEARCH_BASE_URL", "web", "HTTP web search provider base URL."),
    EnvVarSpec(
        "KSADK_WEB_SEARCH_PROVIDER",
        "web",
        "Web search provider selector, such as fake, http, or ksyun.",
    ),
    EnvVarSpec(
        "KSADK_WEB_SEARCH_SCOPE",
        "web",
        "ksyun provider search scope: webpage/document/scholar/podcast/video.",
        "webpage",
    ),
    EnvVarSpec(
        "KSADK_WEB_SSRF_POLICY_JSON", "web", "JSON policy overrides for web_fetch SSRF checks."
    ),
    EnvVarSpec("KSADK_WEB_TARBALL_NAME", "web", "KsADK Web fallback tarball file name."),
    EnvVarSpec(
        "KSADK_WEB_VERSION",
        "web",
        "Optional build assertion; must match the reviewed Web source manifest.",
        "",
    ),
    EnvVarSpec(
        "KSADK_WORKING_SET_MAX_FILES",
        "runtime",
        "Maximum recent files recorded in compaction working set metadata.",
        "5",
    ),
    EnvVarSpec(
        "KSADK_USER_BACKEND_URL", "web", "User-facing backend URL used by hosted UI integrations."
    ),
    EnvVarSpec(
        "KSADK_WORKFLOW_PROMPT", "skills", "Prompt text exposed to local Skill workflow scripts."
    ),
    EnvVarSpec(
        "KSADK_WORKSPACE_ID", "sessions", "Workspace id used for session namespace scoping."
    ),
    EnvVarSpec(
        "CLOUD_MONITOR_APP_KEY",
        "tracing",
        "Deprecated: CloudMonitor AppKey translated to Ksc-Appkey OTLP header only when "
        "both CLOUD_MONITOR_OTLP_TRACES_HEADERS and CLOUD_MONITOR_OTLP_HEADERS are absent. "
        "Server should inject OTLP headers directly.",
        sensitive=True,
    ),
    EnvVarSpec(
        "CLOUD_MONITOR_OTLP_ENDPOINT",
        "tracing",
        "CloudMonitor generic OTLP HTTP endpoint; KsADK derives /v1/traces when no "
        "traces endpoint is set.",
    ),
    EnvVarSpec(
        "CLOUD_MONITOR_OTLP_HEADERS",
        "tracing",
        "CloudMonitor OTLP HTTP headers including Ksc-Appkey, comma-separated and URL-encoded.",
        sensitive=True,
    ),
    EnvVarSpec(
        "CLOUD_MONITOR_OTLP_PROTOCOL",
        "tracing",
        "CloudMonitor generic OTLP protocol; KsADK supports http/protobuf.",
    ),
    EnvVarSpec(
        "CLOUD_MONITOR_OTLP_TRACES_ENDPOINT",
        "tracing",
        "CloudMonitor OTLP HTTP traces endpoint; takes precedence over the generic endpoint.",
    ),
    EnvVarSpec(
        "CLOUD_MONITOR_OTLP_TRACES_HEADERS",
        "tracing",
        "CloudMonitor OTLP HTTP traces headers; takes precedence over generic headers.",
        sensitive=True,
    ),
    EnvVarSpec(
        "CLOUD_MONITOR_OTLP_TRACES_PROTOCOL",
        "tracing",
        "CloudMonitor traces protocol; takes precedence over the generic protocol.",
    ),
    EnvVarSpec(
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "tracing",
        "Generic OTLP HTTP endpoint used to derive the traces endpoint.",
    ),
    EnvVarSpec(
        "OTEL_EXPORTER_OTLP_HEADERS",
        "tracing",
        "Generic OTLP HTTP headers, comma-separated and URL-encoded.",
        sensitive=True,
    ),
    EnvVarSpec(
        "OTEL_EXPORTER_OTLP_PROTOCOL",
        "tracing",
        "Generic OTLP protocol; KsADK auto HTTP exporter supports http/protobuf.",
    ),
    EnvVarSpec(
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "tracing",
        "OTLP HTTP traces endpoint; takes precedence over the generic endpoint.",
    ),
    EnvVarSpec(
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
        "tracing",
        "OTLP HTTP traces headers; takes precedence over generic headers.",
        sensitive=True,
    ),
    EnvVarSpec(
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
        "tracing",
        "OTLP traces protocol; takes precedence over the generic protocol.",
    ),
    EnvVarSpec(
        "OTEL_RESOURCE_ATTRIBUTES",
        "tracing",
        "OpenTelemetry resource attributes in key=value comma-separated form.",
    ),
    EnvVarSpec("OTEL_SERVICE_NAME", "tracing", "OpenTelemetry service name."),
    EnvVarSpec(
        "OPENCLAW_CONFIG_PATCH_JSON",
        "openclaw",
        "OpenClaw configuration patch JSON supplied at deployment time.",
        sensitive=True,
    ),
    EnvVarSpec(
        "KSADK_OTLP_MAX_EXPORT_BATCH_SIZE",
        "tracing",
        "Maximum spans exported per OTLP batch to avoid oversized collector requests.",
        "64",
    ),
    EnvVarSpec(
        "KSADK_HARNESS_SPEC",
        "harness",
        "Path to the HarnessSpec JSON consumed by `python -m ksadk.harness.rpc`.",
    ),
    EnvVarSpec(
        "KSADK_MODEL_REQUEST_IDLE_TIMEOUT_SECONDS",
        "studio",
        "Idle timeout in seconds for a single managed model request before failover.",
        "60",
    ),
)

ENV_VAR_REGISTRY: tuple[EnvVarSpec, ...] = tuple(
    sorted(_ENV_VAR_REGISTRY_ITEMS, key=lambda spec: spec.name)
)
_ENV_SENSITIVITY_BY_NAME = {spec.name: spec.sensitive for spec in ENV_VAR_REGISTRY}


def is_sensitive_env_var(name: str) -> bool:
    normalized = str(name or "").strip().upper()
    if _ENV_SENSITIVITY_BY_NAME.get(normalized, False):
        return True
    if normalized.startswith("OTEL_EXPORTER_OTLP_") and normalized.endswith("_HEADERS"):
        return True
    return any(
        token in normalized
        for token in ("KEY", "TOKEN", "SECRET", "PASSWORD", "AUTHORIZATION", "SIGNATURE")
    )


def iter_env_vars() -> tuple[EnvVarSpec, ...]:
    return ENV_VAR_REGISTRY
