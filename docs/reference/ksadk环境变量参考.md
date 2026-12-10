# KSADK 环境变量参考

本文档面向部署、运行、运维和 SDK 集成排障。它不是业务代码 `.env` 模板；业务方自己的变量，例如 `APP_ENV`、`DB_URL`、`CUSTOM_API_KEY`，只要不是 KsADK / 平台运行时读取的变量，都属于业务自定义变量，不在本文逐项维护。

本文档覆盖 `ksadk/` 中已经注册或常见可配置的运行时变量，由 `tests/test_config_env_registry.py` 保证 `ENV_VAR_REGISTRY` 注册项与文档一致。测试专用变量、PID/marker/cache 等进程内部临时变量、镜像构建脚本内部常量不会逐项列入表格；如果要排查这些高级项，以对应脚本源码和模板 README 为准。

## 1. 阅读规则

| 字段 | 含义 |
| --- | --- |
| 变量 | 环境变量名。 |
| 作用层级 | 主要读取方：CLI、本地运行时、云端 Runtime、Runner、Sandbox、Skill Runtime、平台服务等。 |
| 是否必传 | `是` 表示该场景启用时必须设置；`条件必传` 表示只有选择某个 backend/能力时才必传；`否` 表示有默认值或可不启用。 |
| 默认值 | 未设置时的 SDK 行为。`未设置` 表示没有默认值。`代码常量` 表示源码内部表名/依赖列表，不建议用户改。 |
| 别名/兼容 | 可替代变量、旧变量或 fallback 链路。优先使用表中第一列变量。 |
| 敏感 | 是否包含 token、secret、DSN、API key。敏感变量只能通过本地 shell、CI Secret、K8S Secret 或平台 Secret 注入。 |
| 配置方/来源 | 一般由谁提供或注入。 |
| 是否业务自定义 | `否` 表示 KsADK/平台读取；`是` 表示业务方可自由定义，本文只说明边界。 |
| 说明 | 用途、取值、注意事项。 |

## 2. 常见场景必传清单

### 2.1 本地运行普通 Agent

KsADK 管理的云资源请求统一携带 `X-Traffic-Source`，默认值为 `agentkit`。
设置 `KSADK_TRAFFIC_SOURCE` 可覆盖来源，例如 `export KSADK_TRAFFIC_SOURCE=agentkit-studio`。
未设置、空字符串或仅空格时使用默认值；其他值须为可打印 ASCII，控制字符会被拒绝。
来源用于请求归因，不参与身份认证；现有 `X-Ksc-Source` 和鉴权头保持原有语义。

覆盖知识库、记忆库、沙箱创建/重连及后续 SDK 操作、Skill Service、AgentEngine/KOP、
A2A 内部控制面和云评测数据集客户端。知识库和记忆库通过金山云 SDK 的 `CustomHeaders`
在签名前注入，E2B 通过连接参数 `headers` 注入。隔离资源 Worker 从父进程初始化消息的
`trafficSource` 字段接收来源快照，不依赖继承父进程环境；修改配置后须重新创建客户端/激活 Worker。
通用网页请求、用户自建 HTTP 客户端和第三方模型请求不受此配置影响。

设置 `KSADK_COMPONENT_ENV=pre` 后，知识库、KSmem 请求及 mem0 插件配置的
`extraHeaders` 会加入 `X-KSC-CUSTOM-SOURCE: pre`；忽略大小写和两侧空格。
未设置、空值或其他值不自动注入该路由头，鉴权头和调用方显式传入的路由头保持不变。
知识库和 KSmem 在签名前注入；隔离资源 Worker 通过初始化消息传递环境快照，
环境改变后需重新创建客户端或激活 Worker，mem0 需重新生成插件配置。
此规则不扩展到沙箱、Skill、AgentEngine/KOP 或其他客户端；
`X-Traffic-Source` 的来源归因行为保持不变。
SDK 不再生成或特殊处理 `X-Ksadk-Component-Env`；调用方显式传入时按普通请求头保留。
mem0 插件配置同样只使用 `X-KSC-CUSTOM-SOURCE` 表示预发路由，升级后需重新生成配置。

| 变量 | 是否必传 | 别名/兼容 | 敏感 | 配置方/来源 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `OPENAI_API_KEY` | 条件必传 | 部分 OpenAI 兼容实现也支持 `MODEL_API_KEY` | 是 | 开发者 / 模型网关 Secret | 使用 OpenAI 兼容模型时需要。 |
| `OPENAI_BASE_URL` | 条件必传 | `OPENAI_API_BASE` | 否 | 开发者 / 模型网关 | OpenAI 兼容接口 base url。 |
| `OPENAI_MODEL_NAME` | 条件必传 | `MODEL_NAME` | 否 | 开发者 | 默认模型名。 |
| `KSYUN_REGION` | 否 | 无 | 否 | 开发者 / 平台 | 本地 CLI 默认 `cn-beijing-6`。跨环境建议显式设置。 |
| `KSADK_TRAFFIC_SOURCE` | 否 | 无 | 否 | 开发者 / 平台 | 云资源请求的 `X-Traffic-Source`，默认 `agentkit`。可通过全局配置的 `cloud` 分组保存，部署时自动转发。 |

### 2.2 CLI 构建、发布、部署到金山云

| 变量 | 是否必传 | 别名/兼容 | 敏感 | 配置方/来源 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `KSYUN_ACCESS_KEY` | 是 | `KS3_ACCESS_KEY` | 是 | 开发者 / CI Secret | 金山云 API / KS3 / KOP 签名 AK。 |
| `KSYUN_SECRET_KEY` | 是 | `KS3_SECRET_KEY` | 是 | 开发者 / CI Secret | 金山云 API / KS3 / KOP 签名 SK。 |
| `KSYUN_ACCOUNT_ID` | 条件必传 | 无 | 否 | 开发者 / 平台账号 | 创建/查询/删除资源、权限预检查、个人版 KCR 用户名兜底等场景需要。 |
| `KSYUN_REGION` | 否 | 无 | 否 | 开发者 / 平台 | 默认 `cn-beijing-6`。 |
| `AGENTENGINE_SERVER_URL` | 否 | 无 | 否 | 平台 / 开发者 | 覆盖 AgentEngine Server 地址。公网账号通常留空使用产品默认地址；专用地址必须由平台运维方提供，不要写入项目文件。 |
| `AGENTENGINE_API_VERSION` | 否 | 无 | 否 | 平台 / 开发者 | 覆盖 KOP API version。 |
| `AGENTENGINE_SIGN_SERVICE` | 否 | 无 | 否 | 平台 / 开发者 | 覆盖 KOP signing service。 |
| `KSADK_AICP_ENDPOINT_MODE` | 否 | 无 | 否 | 平台 / 开发者 | AICP endpoint 选择策略，支持 `auto/detect/internal/inner/public`。内网环境可显式设为 `inner`，跳过自动探测。 |

未绑定 Space 的 ZIP 和镜像 Agent 默认不启用 Kernel；需要时，在创建或更新 Agent 的环境变量中提交
`KSADK_ENABLE_KERNEL=1`，由 Server 完成 SDK 合同、实际能力和平台依赖检查。
合法开启值为 `1/true/yes/on`，关闭值为 `0/false/no/off`，忽略大小写和首尾空格；
空字符串或其他值会报配置错误。它只表达部署意愿，不能替代 Operator 注入的
`AGENT_KERNEL_ENABLED`，也不会单独改变本地 `ksadk web` 的运行模式。

更新省略环境变量会保留原配置；CLI 删除本地 `.env` 中的一行不会删除远端旧值。
已启用的实例本次不支持在线关闭，需要使用关闭配置新建 Agent；已有普通 Agent
开启时若需要更换原 Session 数据库，也会明确拒绝原地切换。托管 A2A 保留原自动
准入规则，显式关闭与其要求冲突时会报错。

### 2.3 ADK Runner 注入远端 MCP tools

| 变量 | 是否必传 | 别名/兼容 | 敏感 | 配置方/来源 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `KSADK_ENABLE_MCP_TOOLS` | 否 | 无 | 否 | 开发者 / 平台 | 默认 `1`，设为 `0/false/no/off` 禁用自动注入。 |
| `KSADK_MCP_KEY` | 否 | 无 | 是 | 开发者 / 平台 Secret | MCP 服务 API key；ksyun web search provider 未配 `KSADK_WEB_SEARCH_API_KEY` 时也回退到此。 |
| `KSADK_MCP_SERVERS` | 条件必传 | 无 | 是 | 开发者 / 平台 Secret | JSON 数组，配置 MCP server url、api_key、tool_filter、tool_name_prefix。可能包含 token。 |

### 2.4 Skill Runtime 本地模式

| 变量 | 是否必传 | 别名/兼容 | 敏感 | 配置方/来源 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `KSADK_SKILLS_MODE` | 否 | 无 | 否 | 开发者 / Runner 环境 | `auto/local/sandbox`。本地调试可显式设为 `local`。 |
| `KSADK_LOCAL_SKILLS_DIR` | 条件必传 | `KSADK_SKILL_CACHE_DIR` 可作为 fallback | 否 | 开发者 | 本地已解压 Skill 包目录；目录下每个 skill 应包含 `SKILL.md`。 |
| `KSADK_SKILL_RUNTIME_BACKEND` | 否 | 无 | 否 | 开发者 | 本地进程模式设为 `local_process`。 |
| `KSADK_SKILL_RUNTIME_AGENT_PATH` | 条件必传 | 默认使用 SDK 内置 agent | 否 | 开发者 | `local_process` backend 的 agent 入口。 |
| `KSADK_SKILL_SANDBOX_PROTOCOL` | 否 | `pinned_v1` | 否 | 平台 / 开发者 | 沙箱 Skill 交付协议。默认且仅支持 `pinned_v1`；其他值会在创建沙箱前被拒绝。 |

### 2.5 Skill Runtime 远程 Sandbox / E2B 模式

| 变量 | 是否必传 | 别名/兼容 | 敏感 | 配置方/来源 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `KSADK_SANDBOX_TEMPLATE_ID` | 是 | `KSADK_SKILL_RUNTIME_TEMPLATE_ID` | 否 | 沙箱控制台 / 沙箱团队 | 新部署优先使用。AIO template 是 Skill Runtime 默认推荐。 |
| `E2B_API_URL` | 是 | 无 | 否 | 沙箱团队 / Secret 配置 | E2B 兼容 manager endpoint。 |
| `E2B_API_KEY` | 是 | 无 | 是 | 沙箱团队 / Secret 配置 | E2B SDK 原生 API key，不能写入代码、文档示例明文、测试 fixture 或日志。 |
| `KSADK_SANDBOX_BACKEND` | 否 | 无 | 否 | 平台 / 开发者 | 默认 `e2b`。后续可扩展其他 backend。 |
| `KSADK_E2B_KILL_TIMEOUT_SECONDS` | 否 | 无 | 否 | 平台 / 开发者 | E2B 后台命令终止 RPC 的最大等待秒数，默认 `10`，最小 `0.1`；超时保留未确认结果。 |
| `KSADK_SANDBOX_TYPE` | 否 | 无 | 否 | 平台 / 开发者 | `aio/code/browser/private`，默认 `aio`。 |
| `KSADK_SANDBOX_TIMEOUT` | 否 | `KSADK_SKILL_RUNTIME_TIMEOUT` | 否 | 平台 / 开发者 | Sandbox 会话超时秒数，默认 `900`（透传 E2B 服务端，上限 86400）。 |
| `KSADK_SANDBOX_ALLOW_INTERNET_ACCESS` | 否 | `KSADK_SKILL_RUNTIME_ALLOW_INTERNET_ACCESS` | 否 | 平台 / 开发者 | 是否允许 sandbox 出网，默认 `true`。 |
| `KSADK_SKILLS_MODE` | 否 | 无 | 否 | Runner 环境 | `auto` 下检测到 sandbox backend/template 会注入 `execute_skills`；也可显式设为 `sandbox`。 |
| `KSADK_SKILL_RUNTIME_BACKEND` | 否 | 无 | 否 | Runner 环境 | 显式设为 `e2b` 会走远程 backend；显式 `disabled` 会禁止 Skill Runtime 注入。未设置且存在 `KSADK_SANDBOX_TEMPLATE_ID` 时自动使用 `e2b`。 |

### 2.6 Skill Center / Skill Service

| 变量 | 是否必传 | 别名/兼容 | 敏感 | 配置方/来源 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `KSADK_SKILL_SERVICE_URL` | 条件必传 | 无 | 否 | 平台 / Skill Service | 配置后 Runtime agent 才会从 Skill Center 拉取 skill。直连 REST 使用 `/agentengine/skill/api/v1`；AICP KOP endpoint 由平台环境解析或显式注入。 |
| `KSADK_SKILL_SERVICE_ENDPOINT` | 否 | 无 | 否 | 平台 / Skill Service | 未设置 `KSADK_SKILL_SERVICE_URL` 时的 AICP endpoint 覆盖，只写 host/path，不含 scheme。 |
| `KSADK_SKILL_SERVICE_SCHEME` | 否 | 无 | 否 | 平台 / Skill Service | 未设置 `KSADK_SKILL_SERVICE_URL` 时的 AICP URL scheme 覆盖；内网 endpoint 默认会使用 `http`。 |
| `KSADK_SKILL_SPACE_IDS` | 条件必传 | `SKILL_SPACE_ID` | 否 | Agent 创建/更新时注入 / Runner 环境 | 逗号分隔 space id；单 space 兼容变量为 `SKILL_SPACE_ID`。 |
| `SKILL_SPACE_ID` | 条件必传 | `KSADK_SKILL_SPACE_IDS` | 否 | 兼容旧/单 space 注入 | 单个 Skill Space id。新部署优先 `KSADK_SKILL_SPACE_IDS`。 |
| `KSADK_SKILL_SERVICE_ACCOUNT_ID` | 条件必传 | `KSYUN_ACCOUNT_ID` | 否 | 平台 / 租户上下文 | Skill Service 租户隔离 header。KOP 或直连 REST 租户视图通常需要。 |
| `KSADK_SKILL_SERVICE_ACCESS_KEY` | 条件必传 | `KSYUN_ACCESS_KEY`、`KS3_ACCESS_KEY` | 是 | 平台 Secret | AICP KOP 签名 AK。直连 REST 或 bearer token 模式不需要。 |
| `KSADK_SKILL_SERVICE_SECRET_KEY` | 条件必传 | `KSYUN_SECRET_KEY`、`KS3_SECRET_KEY` | 是 | 平台 Secret | AICP KOP 签名 SK。直连 REST 或 bearer token 模式不需要。 |
| `KSADK_SKILL_SERVICE_TOKEN` | 条件必传 | 无 | 是 | 平台 Secret | Bearer token 模式使用；KOP 签名模式通常不使用。 |
| `KSADK_SKILL_SERVICE_REGION` | 否 | `KSYUN_REGION` | 否 | 平台 / 开发者 | 默认 `cn-beijing-6`。 |
| `KSADK_SKILL_SERVICE_API_VERSION` | 否 | 无 | 否 | 平台 / 开发者 | 默认 `2024-06-12`；不要复用 Sandbox KOP 的 `2026-04-01`。 |
| `KSADK_SKILL_SERVICE_SIGN_SERVICE` | 否 | 无 | 否 | 平台 / 开发者 | 默认 `aicp`。 |
| `KSADK_SKILL_MANIFEST_LIMIT` | 否 | 无 | 否 | 平台 / 开发者 | 外层 Agent instruction 最多注入的远端 skill manifest 数量，默认 `30`。 |
| `KSADK_SKILL_MANIFEST_TIMEOUT` | 否 | 无 | 否 | 平台 / 开发者 | 拉取远端 skill manifest 的超时秒数，默认 `5`。 |
| `KSADK_SELECTED_SKILL_NAMES` | 否 | 无 | 否 | Runner / Runtime agent | `execute_skills` 选中的 skill 名称列表，Runtime agent 优先按它下载；通常由 SDK 自动注入。 |
| `KSADK_SKILL_CACHE_DIR` | 否 | 无 | 否 | Runtime agent | Skill archive 下载和解压缓存目录。 |
| `KSADK_SKILL_WORKDIR` | 否 | 无 | 否 | Runtime agent | workflow 工作目录。 |
| `KSADK_SKILL_ARTIFACT_PROJECT` | 否 | 无 | 否 | Runtime agent | 最小 artifact workflow 默认项目名，默认 `ksadk-artifact`。 |

### 2.7 知识库、记忆库、会话存储

| 变量 | 是否必传 | 别名/兼容 | 敏感 | 配置方/来源 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `KSADK_KB_DATASET_ID` | 条件必传 | 优先使用 `KSADK_KB_DATASET_IDS` | 否 | 平台 / 开发者 | 单个知识库 ID；多选变量未设置或为空时使用。 |
| `KSADK_KB_DATASET_IDS` | 条件必传 | `KSADK_KB_DATASET_ID` | 否 | 平台 / 开发者 | 逗号分隔的知识库 ID；启用知识库时两者至少配置一个。 |
| `KSADK_KB_ACCESS_KEY` | 条件必传 | `KSYUN_ACCESS_KEY`、`KSYUN_ACCESS_KEY_ID` | 是 | 平台 Secret | SDK 知识库 backend AK。 |
| `KSADK_KB_SECRET_KEY` | 条件必传 | `KSYUN_SECRET_KEY`、`KSYUN_SECRET_ACCESS_KEY` | 是 | 平台 Secret | SDK 知识库 backend SK。 |
| `KSADK_KB_SESSION_TOKEN` | 否 | `KSYUN_SESSION_TOKEN` | 是 | 平台 Secret | SDK 知识库 backend 的 STS 临时会话 token。 |
| `KSADK_KB_ENDPOINT` | 否 | 无 | 否 | 平台 / 开发者 | 默认 `aicp.api.ksyun.com`。 |
| `KSADK_KB_REGION` | 否 | 无 | 否 | 平台 / 开发者 | 默认 `cn-beijing-6`。 |
| `KSADK_KB_SCHEME` | 否 | 无 | 否 | 平台 / 开发者 | KB endpoint 协议。内网 endpoint 默认 `http`，其他默认 `https`。 |
| `KSADK_KB_AMBIENT_POLICY` | 否 | 无 | 否 | 平台 / 开发者 | runtime 自动注入知识库上下文策略：`on_demand/always/disabled`。 |
| `KSADK_LTM_BACKEND` | 否 | 无 | 否 | 开发者 | 长期记忆 backend，默认 `local`，可选 `http/sdk`。 |
| `KSADK_LTM_HTTP_URL` | 条件必传 | 无 | 是 | 平台 Secret | `KSADK_LTM_BACKEND=http` 时需要。 |
| `KSADK_LTM_HTTP_TOKEN` | 条件必传 | 无 | 是 | 平台 Secret | HTTP LTM 鉴权 token。 |
| `KSADK_LTM_ACCESS_KEY` | 条件必传 | `KSYUN_ACCESS_KEY`、`KSYUN_ACCESS_KEY_ID` | 是 | 平台 Secret | SDK LTM AK。 |
| `KSADK_LTM_SECRET_KEY` | 条件必传 | `KSYUN_SECRET_KEY`、`KSYUN_SECRET_ACCESS_KEY` | 是 | 平台 Secret | SDK LTM SK。 |
| `KSADK_LTM_SESSION_TOKEN` | 否 | `KSYUN_SESSION_TOKEN` | 是 | 平台 Secret | SDK LTM backend 的 STS 临时会话 token。 |
| `KSADK_LTM_AMBIENT_POLICY` | 否 | 无 | 否 | 平台 / 开发者 | runtime 自动注入长期记忆上下文策略：`on_demand/always/disabled`。 |
| `KSADK_MEMORY_BACKEND` | 否 | 无 | 否 | 开发者 | 轻量 KV/消息历史 MemoryManager backend，默认 `memory`。 |
| `KSADK_MEMORY_URL` | 条件必传 | 无 | 是 | 开发者 / Secret | `KSADK_MEMORY_BACKEND=redis` 等远端 backend 连接 URL。 |
| `KSADK_SESSION_BACKEND` | 否 | `AGENTENGINE_SESSION_BACKEND`、`KSADK_STM_BACKEND` | 否 | 平台 / 开发者 | 会话 backend，默认 `local`。ADK/STM 也会把它作为兜底。 |
| `KSADK_SESSION_DSN` | 条件必传 | `KSADK_STM_URL`、`KSADK_STM_DB_URL`、`KSADK_ADK_SESSION_URL` | 是 | 平台 Secret | `postgres` / `database` backend 时必传。ADK/STM 也会把它作为兜底。 |
| `KSADK_SESSION_PATH` | 否 | `KSADK_STM_PATH`、`KSADK_STM_DB_PATH` | 否 | 本地运行时 | 本地 SQLite 会话库路径。 |
| `KSADK_SESSION_NAMESPACE` | 否 | `KSADK_WORKSPACE_ID`、`AGENTENGINE_WORKSPACE_ID`、`KSADK_TENANT_ID`、`AGENTENGINE_TENANT_ID` | 否 | 平台 / 开发者 | 会话命名空间。 |

### 2.8 可观测性和 OTLP

| 变量 | 是否必传 | 别名/兼容 | 敏感 | 配置方/来源 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `CLOUD_MONITOR_APP_KEY` | 否 | 一个版本的过渡 fallback | 是 | 旧平台 Secret | 已废弃；仅当 traces 与通用 headers 变量都整体缺失时翻译为 `Ksc-Appkey`。 |
| `CLOUD_MONITOR_OTLP_ENDPOINT` | 条件必传 | 无 | 否 | 平台 / 开发者 | CloudMonitor 通用 OTLP HTTP endpoint。 |
| `CLOUD_MONITOR_OTLP_PROTOCOL` | 否 | 无 | 否 | 平台 / 开发者 | CloudMonitor 通用协议，当前支持 `http/protobuf`。 |
| `CLOUD_MONITOR_OTLP_HEADERS` | 条件必传（与 traces headers 二选一） | 旧 AppKey fallback | 是 | 平台 | CloudMonitor 通用 headers，必须包含 `Ksc-Appkey`。 |
| `CLOUD_MONITOR_OTLP_TRACES_ENDPOINT` | 否 | 无 | 否 | 平台 / 开发者 | traces 专用 endpoint，优先于通用 endpoint。 |
| `CLOUD_MONITOR_OTLP_TRACES_PROTOCOL` | 否 | 无 | 否 | 平台 / 开发者 | traces 专用协议，优先于通用 protocol。 |
| `CLOUD_MONITOR_OTLP_TRACES_HEADERS` | 条件必传（与通用 headers 二选一） | 无 | 是 | 平台 | traces 专用 headers，优先于通用 headers；设置后必须包含 `Ksc-Appkey`。 |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | 条件必传 | 无 | 否 | 平台 / 开发者 | 通用 OTLP HTTP backend endpoint；未设置 traces 专用 endpoint 时，KsADK 会派生 `/v1/traces`。 |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | 否 | 无 | 否 | 平台 / 开发者 | 通用 OTLP 协议；KsADK 自动 HTTP exporter 当前支持 `http/protobuf`。 |
| `OTEL_EXPORTER_OTLP_HEADERS` | 否 | 无 | 是 | 平台 / 开发者 | 通用 OTLP headers，逗号分隔，值按 URL encoding；可能包含 `Authorization`。 |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | 否 | 无 | 否 | 平台 / 开发者 | traces 专用 endpoint；设置后优先于通用 endpoint。 |
| `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL` | 否 | 无 | 否 | 平台 / 开发者 | traces 专用 OTLP 协议；设置后优先于通用 protocol。 |
| `OTEL_EXPORTER_OTLP_TRACES_HEADERS` | 否 | 无 | 是 | 平台 / 开发者 | traces 专用 OTLP headers；设置后优先于通用 headers。 |
| `OTEL_SERVICE_NAME` | 否 | 无 | 否 | 平台 / 开发者 | OTel service name。 |
| `OTEL_RESOURCE_ATTRIBUTES` | 否 | 无 | 否 | 平台 / 开发者 | OTel resource attributes。 |
| `KSADK_OTLP_MAX_EXPORT_BATCH_SIZE` | 否 | 无 | 否 | 平台 / 开发者 | OTLP 单次 export 最大 span 数，默认 `64`，用于避免 collector 请求过大。 |

## 3. 通用模型与 LLM 变量

| 变量 | 作用层级 | 是否必传 | 默认值 | 别名/兼容 | 敏感 | 配置方/来源 | 是否业务自定义 | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `OPENAI_API_KEY` | 本地运行时 / Runtime 镜像 / OpenClaw / Hermes | 条件必传 | 未设置 | `LLM_API_KEY`、`MODEL_API_KEY`、部分 OpenClaw 场景使用 `OPENCLAW_MODEL_API_KEY` | 是 | 开发者 / Secret | 否 | OpenAI 兼容接口 API key。 |
| `OPENAI_BASE_URL` | 本地运行时 / Runtime 镜像 / OpenClaw / Hermes | 条件必传 | 未设置 | `OPENAI_API_BASE`、`LLM_API_BASE`、`MODEL_API_BASE`、部分 OpenClaw 场景使用 `OPENCLAW_MODEL_BASE_URL` | 否 | 开发者 / 平台 | 否 | OpenAI 兼容接口 base url。 |
| `OPENAI_MODEL_NAME` | 本地运行时 / Runtime 镜像 | 条件必传 | 未设置 | `LLM_MODEL`、`MODEL_NAME`、Hermes fallback 读取 `OPENAI_FALLBACK_MODEL_NAME` | 否 | 开发者 / 平台 | 否 | 默认模型名。 |
| `OPENAI_CONTEXT_LENGTH` | Hermes / 模型配置 | 否 | 未设置 | `MODEL_CONTEXT_LENGTH`、`HERMES_CONTEXT_LENGTH` | 否 | 开发者 / 平台 | 否 | 模型上下文长度提示。 |
| `OPENAI_FALLBACK_MODEL_NAME` | Hermes / 模型配置 | 否 | 未设置 | `HERMES_FALLBACK_MODEL` | 否 | 开发者 / 平台 | 否 | Hermes fallback 模型名 fallback。 |
| `AGENTENGINE_MODEL_POLICY_JSON` | Runtime / 模型策略 | 否 | 内置 v1 默认策略 | 无 | 否 | 平台 / 开发者 | 否 | 运行时模型策略 JSON，统一声明 `primary` / `multimodal` / `fallback` 三档与每个模型的 `reasoning` / `options`，覆盖 `OPENAI_MODEL_NAME` / `OPENCLAW_*` / `HERMES_*` 默认语义。0.6.6 起 v1 默认策略为 `primary=glm-5.2` / `multimodal=kimi-k2.7-code` / `fallback=deepseek-v4-pro`；0.6.7 起每个模型 `reasoning:true`，catalog 输出含 `reasoning` 字段。 |
| `LLM_API_KEY` | Serverless / 兼容模型配置 | 条件必传 | 未设置 | `OPENAI_API_KEY`、`MODEL_API_KEY` | 是 | 平台 Secret / 开发者 | 否 | Serverless 平台兼容模型 API key。 |
| `LLM_API_BASE` | Serverless / 兼容模型配置 | 条件必传 | 未设置 | `OPENAI_BASE_URL`、`MODEL_API_BASE` | 否 | 平台 / 开发者 | 否 | Serverless 平台兼容模型 endpoint。 |
| `LLM_MODEL` | Serverless / OpenClaw | 条件必传 | 未设置 | `OPENAI_MODEL_NAME`、`MODEL_NAME` | 否 | 平台 / 开发者 | 否 | Serverless/OpenClaw 兼容模型名。 |
| `MODEL_API_KEY` | OpenClaw / 兼容模型配置 | 条件必传 | 未设置 | `OPENAI_API_KEY` | 是 | 开发者 / Secret | 否 | 兼容 OpenClaw 模型配置。 |
| `MODEL_API_BASE` | OpenClaw / 兼容模型配置 | 条件必传 | 未设置 | `OPENAI_BASE_URL` | 否 | 开发者 / 平台 | 否 | 兼容 OpenClaw 模型 endpoint。 |
| `MODEL_BASE_URL` | CLI model / 兼容模型配置 | 否 | 未设置 | `OPENAI_BASE_URL`、`OPENAI_API_BASE`、`MODEL_API_BASE` | 否 | 开发者 / 平台 | 否 | 部分 CLI model 命令和历史配置读取的 base url。 |
| `MODEL_NAME` | 本地运行时 / OpenClaw | 条件必传 | 未设置 | `OPENAI_MODEL_NAME` | 否 | 开发者 / 平台 | 否 | 旧版模型名变量。 |
| `COZE_WORKLOAD_IDENTITY_API_KEY` | Coze 导出项目兼容 | 条件必传 | 未设置 | 未设置时可由 `OPENAI_API_KEY` 自动补齐 | 是 | 开发者 / Secret | 否 | 部分 Coze 导出项目依赖 `coze_coding_dev_sdk`，SDK 会尝试从 OpenAI 兼容配置补齐。 |
| `COZE_INTEGRATION_BASE_URL` | Coze 导出项目兼容 | 条件必传 | 未设置 | 未设置时可由 `OPENAI_BASE_URL` 自动补齐 | 否 | 开发者 / 平台 | 否 | Coze integration endpoint。 |
| `COZE_INTEGRATION_MODEL_BASE_URL` | Coze 导出项目兼容 | 条件必传 | 未设置 | 未设置时可由 `OPENAI_BASE_URL` 自动补齐 | 否 | 开发者 / 平台 | 否 | Coze model endpoint。 |
| `COZE_MODEL_NAME` | Coze 导出项目兼容 | 条件必传 | 未设置 | 通常跟随业务导出项目 | 否 | 开发者 / 平台 | 否 | Coze 导出项目模型名。 |

### 3.1 Harness 模型配置

以下变量由 Harness 模型调用层读取，其他框架的模型配置仍按各自接口生效。

| 变量 | 作用层级 | 是否必传 | 默认值 | 别名/兼容 | 敏感 | 配置方/来源 | 是否业务自定义 | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `KSADK_MODEL_PROFILE_MAP` | Harness / 模型标识解析 | 否 | 未设置；使用 Profile 名称 | 无 | 是 | 开发者 / 部署配置 | 否 | JSON 对象，将完整的 `model-profile://<name>@<version>` 引用映射为供应商模型标识；未命中映射时使用 Profile 名称，无供应商前缀的标识补为 `openai/<name>`。映射不应包含凭证；模型地址和密钥仍通过 `OPENAI_BASE_URL`、`OPENAI_API_KEY` 等连接配置提供。该变量按敏感配置处理。 |
| `KSADK_MODEL_STREAMING` | Harness / 模型调用 | 否 | 未设置；无能力声明时默认非流式 | 无 | 否 | 开发者 / 部署配置 | 否 | `1/true/yes/on` 请求流式，其他非空值显式关闭；Reasoner 构造参数优先。未显式设置时，可根据能力声明切换为受支持的流式模式；声明不支持流式或流式工具调用时会降级为非流式。 |
| `KSADK_MODEL_CAPABILITY_FILE` | Harness / 模型能力声明 | 否 | 未设置；不加载文件声明 | 无 | 否 | 开发者 / 部署配置 | 否 | 指向包含 `declarations` 列表的模型能力 JSON 文件，供运行时选择受支持的调用模式。文件首次使用时加载并在进程内缓存；路径不存在或不是文件时不加载声明，文件读取失败或 JSON 无效时会报错。声明文件不得包含密钥或敏感连接信息。 |

## 4. 金山云账号、KOP、KS3 与镜像仓库

| 变量 | 作用层级 | 是否必传 | 默认值 | 别名/兼容 | 敏感 | 配置方/来源 | 是否业务自定义 | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `KSYUN_ACCESS_KEY` | CLI / KOP / KS3 / Skill Service fallback | 条件必传 | 未设置 | `KS3_ACCESS_KEY` | 是 | 开发者 / CI Secret / K8S Secret | 否 | 金山云 AK。启用云端资源操作、KS3、KOP 签名时需要。 |
| `KSYUN_SECRET_KEY` | CLI / KOP / KS3 / Skill Service fallback | 条件必传 | 未设置 | `KS3_SECRET_KEY` | 是 | 开发者 / CI Secret / K8S Secret | 否 | 金山云 SK。 |
| `KSYUN_ACCOUNT_ID` | CLI / KOP / 权限预检查 / Skill Service fallback | 条件必传 | 未设置 | 无 | 否 | 平台账号 / 开发者 | 否 | 账号 ID。资源管理、租户隔离、个人版 KCR 用户名兜底等场景需要。 |
| `KSYUN_REGION` | CLI / KOP / KS3 / Skill Service fallback | 否 | `cn-beijing-6` | 无 | 否 | 开发者 / 平台 | 否 | 区域。跨环境、预发、生产联调建议显式设置。 |
| `KS_ACCESS_KEY_ID` | 旧 KingsoftCloudConfig | 条件必传 | 未设置 | 建议迁移到 `KSYUN_ACCESS_KEY` | 是 | 兼容旧配置 | 否 | 早期 SDK settings 读取的 AK；不与 `KSYUN_ACCESS_KEY` 自动互通。 |
| `KS_SECRET_ACCESS_KEY` | 旧 KingsoftCloudConfig | 条件必传 | 未设置 | 建议迁移到 `KSYUN_SECRET_KEY` | 是 | 兼容旧配置 | 否 | 早期 SDK settings 读取的 SK；不与 `KSYUN_SECRET_KEY` 自动互通。 |
| `KS_REGION` | 旧 KingsoftCloudConfig | 否 | `cn-beijing-6` | 建议迁移到 `KSYUN_REGION` | 否 | 兼容旧配置 | 否 | 早期 SDK settings 读取的 region；不与 `KSYUN_REGION` 自动互通。 |
| `KS3_ACCESS_KEY` | KS3 / 兼容 fallback | 条件必传 | 未设置 | `KSYUN_ACCESS_KEY` | 是 | 开发者 / Secret | 否 | KS3 专用 AK 兼容变量。 |
| `KS3_SECRET_KEY` | KS3 / 兼容 fallback | 条件必传 | 未设置 | `KSYUN_SECRET_KEY` | 是 | 开发者 / Secret | 否 | KS3 专用 SK 兼容变量。 |
| `KS3_REGION` | KS3 / 附件存储 | 否 | 回退 `KSYUN_REGION`，最终 `cn-beijing-6` | `KSYUN_REGION` | 否 | 开发者 / 平台 | 否 | KS3 bucket 所在区域；未显式设置时回退到 `KSYUN_REGION`，再回退到 `cn-beijing-6`。 |
| `KS3_BUCKET` | 构建上传 / 版本发布 / 附件存储 | 条件必传 | 未显式设置时附件存储回退为 `agentengine-<account_id>-<region>` | 无 | 否 | 开发者 / 平台 | 否 | 自定义 KS3 bucket。附件存储未设置时会按账号和 region 自动派生 bucket 名，需保证该 bucket 已存在且可写。 |
| `KS3_ENDPOINT_MODE` | KS3 上传 | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | KS3 endpoint 选择策略。 |
| `KS3_ENDPOINT_PROBE_TIMEOUT_SECONDS` | KS3 上传 | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | KS3 endpoint 探测超时。 |
| `KS3_UPLOAD_TIMEOUT_SECONDS` | KS3 上传 | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | KS3 上传超时。 |
| `KCR_REGISTRY` | 镜像构建 / MCP / Serverless | 条件必传 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | 镜像仓库地址，通常为 `<registry>/<namespace>`，例如 `agenthzzqy-vpc.ksyunkcr.com/testagent-pub` 或第三方 registry/namespace。 |
| `KCR_ENDPOINT` | 镜像构建 / MCP / Serverless | 否 | `hub.kce.ksyun.com` | 无 | 否 | 开发者 / 平台 | 否 | KCR endpoint。 |
| `KCR_USERNAME` | 镜像构建 / MCP / Serverless | 条件必传 | 未设置 | 个人版 KCR 可回退 `KSYUN_ACCOUNT_ID` | 否 | 开发者 / 平台 | 否 | 镜像仓库访问凭证用户名。企业版 KCR 和第三方镜像仓库必须显式设置；个人版 KCR 可留空并使用 `KSYUN_ACCOUNT_ID` 作为用户名兜底。 |
| `KCR_PASSWORD` | 镜像构建 / MCP / Serverless | 条件必传 | 未设置 | 无 | 是 | 开发者 / Secret | 否 | 镜像仓库访问凭证密码或 token。 |

## 5. 通用 Sandbox Runtime

| 变量 | 作用层级 | 是否必传 | 默认值 | 别名/兼容 | 敏感 | 配置方/来源 | 是否业务自定义 | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `KSADK_SANDBOX_BACKEND` | Sandbox backend factory | 否 | `e2b` | 无 | 否 | 平台 / 开发者 | 否 | 通用 sandbox backend。首版支持 `e2b`。 |
| `KSADK_SANDBOX_TYPE` | Sandbox spec | 否 | `aio` | 无 | 否 | 沙箱控制台 / 平台 | 否 | `aio/code/browser/private`。Skill Runtime 默认推荐 `aio`。 |
| `KSADK_SANDBOX_TEMPLATE_ID` | Sandbox spec / Skill Runtime E2B backend | 条件必传 | 未设置 | `KSADK_SKILL_RUNTIME_TEMPLATE_ID` | 否 | 沙箱控制台 / 沙箱团队 | 否 | 远程 sandbox 执行时必传。新部署优先使用。 |
| `KSADK_SANDBOX_TIMEOUT` | Sandbox spec | 否 | `900` | `KSADK_SKILL_RUNTIME_TIMEOUT` | 否 | 平台 / 开发者 | 否 | Sandbox 会话超时秒数（透传 E2B 服务端，上限 86400）。 |
| `KSADK_SANDBOX_ALLOW_INTERNET_ACCESS` | Sandbox spec | 否 | `true` | `KSADK_SKILL_RUNTIME_ALLOW_INTERNET_ACCESS` | 否 | 平台 / 开发者 | 否 | 是否允许 sandbox 出网。 |
| `KSADK_SANDBOX_STARTUP_RETRY_ATTEMPTS` | E2B Sandbox backend | 否 | `6` | 无 | 否 | 平台 / 开发者 | 否 | 沙箱创建后 readiness 探测最大重试次数，用于兜底短暂 `NotFoundException` / `FileNotFoundException`。 |
| `KSADK_SANDBOX_STARTUP_RETRY_DELAY` | E2B Sandbox backend | 否 | `0.2` | 无 | 否 | 平台 / 开发者 | 否 | 沙箱 readiness 首次重试间隔秒数，后续指数退避，单次 sleep 上限 1 秒。 |
| `KSADK_SANDBOX_SWEEP_INTERVAL_SECONDS` | Sandbox registry | 否 | `60` | 无 | 否 | 平台 / 开发者 | 否 | 后台 sweep 间隔秒数；周期回收过期/空闲 sandbox 避免按秒计费泄漏；`0` 禁用后台 sweep。 |
| `KSADK_SANDBOX_TTL_SECONDS` | Sandbox registry | 否 | `600` | `KSADK_SANDBOX_TIMEOUT` | 否 | 平台 / 开发者 | 否 | sandbox registry 会话硬 TTL 秒数；未显式设置时继承 `KSADK_SANDBOX_TIMEOUT`，两者均未设置时默认 `600`；到期后被后台 sweep 或下次 get_or_create 回收。 |
| `KSADK_SANDBOX_IDLE_TTL_SECONDS` | Sandbox registry | 否 | `300` | 无 | 否 | 平台 / 开发者 | 否 | sandbox registry 会话空闲 TTL 秒数；距上次使用超过该值即回收；`0` 禁用空闲回收。 |
| `KSADK_SANDBOX_MAX_SESSIONS` | Sandbox registry | 否 | `0` | 无 | 否 | 平台 / 开发者 | 否 | sandbox registry 最大并发会话数；`0` 表示不限制。 |
| `KSADK_SANDBOX_SESSION_ID` | Sandbox registry | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | 显式指定 sandbox registry 会话 id，用于跨工具调用复用同一 sandbox。 |
| `KSADK_SANDBOX_SYNC_MAX_FILES` | Sandbox workspace sync | 否 | `2000` | 无 | 否 | 平台 / 开发者 | 否 | workspace 同步到 sandbox 时的最大文件数。 |
| `KSADK_SANDBOX_SYNC_MAX_FILE_BYTES` | Sandbox workspace sync | 否 | `2097152`（2 MiB） | 无 | 否 | 平台 / 开发者 | 否 | workspace 同步到 sandbox 时的单文件最大字节数。 |
| `KSADK_SANDBOX_SYNC_MAX_TOTAL_BYTES` | Sandbox workspace sync | 否 | `26214400`（25 MiB） | 无 | 否 | 平台 / 开发者 | 否 | workspace 同步到 sandbox 时的总字节数上限。 |
| `KSADK_ALLOW_POD_PROCESS_TOOLS` | Sandbox backend / pod_process tools | 否 | `false` | 无 | 否 | 平台 / 开发者 | 否 | 显式开启 pod_process sandbox backend 内置工具；未开启时 pod_process 工具不会被注入。仅在可信运行时内启用。 |
| `KSADK_COMMAND_` | Command policy（内部前缀） | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | 命令策略环境控制内部前缀；派生变量例如 `KSADK_COMMAND_CWD`，未逐项枚举。 |
| `KSADK_COMMAND_CWD` | Command policy | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | 命令执行策略校验时使用的当前工作目录。 |
| `E2B_API_URL` | E2B SDK | 条件必传 | 未设置 | 无 | 否 | 沙箱团队 / Secret 配置 | 否 | E2B 兼容 manager endpoint。使用 E2B backend 时必传。 |
| `E2B_API_KEY` | E2B SDK | 条件必传 | 未设置 | 无 | 是 | 沙箱团队 / Secret 配置 | 否 | E2B API key。严禁写入代码、文档明文、测试 fixture、日志。 |

## 6. Skill Runtime 与 Skill Center

| 变量 | 作用层级 | 是否必传 | 默认值 | 别名/兼容 | 敏感 | 配置方/来源 | 是否业务自定义 | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `KSADK_SKILLS_MODE` | ADK Runner | 否 | `auto` | 无 | 否 | 开发者 / 平台 | 否 | `auto/local/sandbox`。`auto` 会根据 sandbox template 或本地 skill 目录自动选择。 |
| `KSADK_LOCAL_SKILLS_DIR` | ADK Runner / Runtime agent | 条件必传 | 未设置 | `KSADK_SKILL_CACHE_DIR` 可作为 Runner 本地扫描 fallback | 否 | 开发者 | 否 | 本地 skill 目录。 |
| `KSADK_SKILL_RUNTIME_BACKEND` | Skill Runtime factory | 否 | `disabled`；未设置且存在 `KSADK_SANDBOX_TEMPLATE_ID` 时自动走 `e2b` | 无 | 否 | 开发者 / 平台 | 否 | `disabled/local_process/e2b`。显式 `disabled` 会阻止自动注入。 |
| `KSADK_SKILL_RUNTIME_TEMPLATE_ID` | Skill Runtime E2B backend | 否 | 未设置 | `KSADK_SANDBOX_TEMPLATE_ID` | 否 | 旧部署 / 兼容 | 否 | 兼容变量。新部署不要优先使用。 |
| `KSADK_SKILL_RUNTIME_TIMEOUT` | Skill Runtime command | 否 | `900` | `KSADK_SANDBOX_TIMEOUT` 在 E2B 会话层优先 | 否 | 开发者 / 平台 | 否 | workflow 命令超时秒数。 |
| `KSADK_SKILL_RUNTIME_ALLOW_INTERNET_ACCESS` | Skill Runtime E2B backend | 否 | `true` | `KSADK_SANDBOX_ALLOW_INTERNET_ACCESS` 优先 | 否 | 旧部署 / 兼容 | 否 | 兼容变量。 |
| `KSADK_SKILL_RUNTIME_AGENT_PATH` | local_process backend | 条件必传 | SDK 内置 `ksadk/skills/runtime/agent.py` | 无 | 否 | 开发者 | 否 | 本地进程 backend 的 agent 路径。 |
| `KSADK_LOCAL_PROCESS_WALL_SECONDS` | local_process backend / 通用本地命令 | 否 | `900` | 无 | 否 | 可信宿主 / 平台 | 否 | 单条 Skill 命令墙钟时间硬上限。调用方传入的更短 timeout 仍生效，不能通过请求调大。 |
| `KSADK_LOCAL_PROCESS_CPU_SECONDS` | local_process 子进程 | 否 | `120` | 无 | 否 | 可信宿主 / 平台 | 否 | Linux `RLIMIT_CPU` 秒数。 |
| `KSADK_LOCAL_PROCESS_ADDRESS_SPACE_BYTES` | local_process 子进程 | 否 | `1073741824` | 无 | 否 | 可信宿主 / 平台 | 否 | Linux `RLIMIT_AS` 地址空间字节数；不是 Pod 内存隔离。 |
| `KSADK_LOCAL_PROCESS_MAX_PROCESSES` | local_process 子进程 | 否 | `64` | 无 | 否 | 可信宿主 / 平台 | 否 | Linux `RLIMIT_NPROC`；按 UID 计数，同 UID 进程会共享该约束。 |
| `KSADK_LOCAL_PROCESS_MAX_OPEN_FILES` | local_process 子进程 | 否 | `256` | 无 | 否 | 可信宿主 / 平台 | 否 | `RLIMIT_NOFILE` 打开文件描述符上限。 |
| `KSADK_LOCAL_PROCESS_MAX_FILE_BYTES` | local_process 子进程 | 否 | `67108864` | 无 | 否 | 可信宿主 / 平台 | 否 | `RLIMIT_FSIZE` 单文件上限；不限制许多小文件的聚合大小。 |
| `KSADK_LOCAL_PROCESS_MAX_OUTPUT_BYTES` | local_process 子进程 | 否 | `1048576` | 无 | 否 | 可信宿主 / 平台 | 否 | stdout 和 stderr 各自的捕获上限；超限终止命令并记录截断/超限状态。 |
| `KSADK_LOCAL_PROCESS_ENV_ALLOWLIST` | local_process Skill 脚本环境 | 否 | 空 | 无 | 否 | 可信宿主 / 平台 | 否 | 逗号分隔的额外环境变量名。脚本默认只得到 `PATH/LANG/LC_ALL/TZ/SYSTEMROOT/CI` 与 Runtime 生成的工作流变量，不继承 `HOME`、配置目录或 Agent Secret。不得列入 `KSADK_LOCAL_PROCESS_*` 控制变量。 |
| `KSADK_SKILL_SERVICE_URL` | Runtime agent / Skill Service client | 条件必传 | 未设置 | 无 | 否 | Skill Service / 平台 | 否 | 配置后从 Skill Center 拉取技能。支持直连 REST 和 AICP KOP endpoint。 |
| `KSADK_SKILL_SERVICE_ENDPOINT` | Runtime agent / AICP resolver | 否 | 按 `KSADK_AICP_ENDPOINT_MODE` 自动选择 | 无 | 否 | Skill Service / 平台 | 否 | 未设置 `KSADK_SKILL_SERVICE_URL` 时覆盖 Skill Service AICP endpoint。 |
| `KSADK_SKILL_SERVICE_SCHEME` | Runtime agent / AICP resolver | 否 | 内网 endpoint 为 `http`，公网默认 `https` | 无 | 否 | Skill Service / 平台 | 否 | 未设置 `KSADK_SKILL_SERVICE_URL` 时覆盖 Skill Service AICP URL scheme。 |
| `KSADK_SKILL_SPACE_IDS` | Runner / Runtime agent | 条件必传 | 未设置 | `SKILL_SPACE_ID` | 否 | Agent 创建/更新 / 平台注入 | 否 | 逗号分隔 Skill Space id。 |
| `KSADK_PUBLIC_SKILL_ALLOWLIST` | Runtime agent | 否 | 未设置 | 无 | 否 | 平台 / Skill Service | 否 | 逗号分隔 public skill 名称白名单；未设置时加载 public space 下全部 active skills。 |
| `KSADK_PUBLIC_SKILL_SPACE_IDS` | Runner / Runtime agent | 否 | 未设置 | 无 | 否 | 平台 / Skill Service | 否 | 逗号分隔官方公共 Skill Space id，会追加在用户 space 之后。 |
| `SKILL_SPACE_ID` | Runtime agent / 兼容 | 条件必传 | 未设置 | `KSADK_SKILL_SPACE_IDS` | 否 | 旧部署 / 单 space 注入 | 否 | 单 space 兼容变量。 |
| `KSADK_SKILL_SERVICE_ACCOUNT_ID` | Skill Service client | 条件必传 | 未设置 | `KSYUN_ACCOUNT_ID` | 否 | 平台租户上下文 | 否 | 租户隔离 account id。 |
| `KSADK_SKILL_SERVICE_ACCESS_KEY` | Skill Service KOP signing | 条件必传 | 未设置 | `KSYUN_ACCESS_KEY`、`KS3_ACCESS_KEY` | 是 | Secret | 否 | AICP KOP endpoint 签名 AK。 |
| `KSADK_SKILL_SERVICE_SECRET_KEY` | Skill Service KOP signing | 条件必传 | 未设置 | `KSYUN_SECRET_KEY`、`KS3_SECRET_KEY` | 是 | Secret | 否 | AICP KOP endpoint 签名 SK。 |
| `KSADK_SKILL_SERVICE_TOKEN` | Skill Service bearer auth | 条件必传 | 未设置 | 无 | 是 | Secret | 否 | Bearer token 模式。 |
| `KSADK_SKILL_SERVICE_REGION` | Skill Service KOP signing | 否 | `cn-beijing-6` | `KSYUN_REGION` | 否 | 平台 / 开发者 | 否 | KOP 签名 region。 |
| `KSADK_SKILL_SERVICE_API_VERSION` | Skill Service KOP action | 否 | `2024-06-12` | 无 | 否 | Skill Service / 平台 | 否 | Skill Center KOP API 版本。 |
| `KSADK_SKILL_SERVICE_SIGN_SERVICE` | Skill Service KOP signing | 否 | `aicp` | 无 | 否 | Skill Service / 平台 | 否 | KOP signing service。 |
| `KSADK_SKILL_MANIFEST_LIMIT` | ADK Runner | 否 | `30` | 无 | 否 | 平台 / 开发者 | 否 | 外层 Agent instruction 最多注入的远端 skill manifest 数量。 |
| `KSADK_SKILL_MANIFEST_TIMEOUT` | Skill Service client | 否 | `5` | 无 | 否 | 平台 / 开发者 | 否 | 拉取远端 skill manifest 的超时秒数。 |
| `KSADK_SELECTED_SKILL_NAMES` | Runtime agent | 否 | 未设置 | 无 | 否 | Runner / Runtime agent | 否 | `execute_skills` 选中的 skill 名称列表，Runtime agent 优先按它下载。 |
| `KSADK_SKILL_ALLOW_HASH_MISMATCH` | Runtime agent / PackageStore | 否 | `false` | 无 | 否 | 调试 / 兼容旧包 | 否 | 允许 ContentHash 校验失败后以 unverified cache 加载旧 skill 包；生产不建议开启。 |
| `KSADK_SKILL_CACHE_DIR` | Runtime agent / PackageStore | 否 | 系统临时目录下 `ksadk-skill-cache` | 无 | 否 | Runtime agent | 否 | Skill archive 下载与解压缓存。 |
| `KSADK_SKILL_WORKDIR` | Runtime agent / local_process backend | 否 | 直接运行 agent 时为系统临时目录下 `ksadk-skill-workflow`；backend 未配置时使用系统临时父目录 | 无 | 否 | Runtime agent / 开发者 | 否 | 直接运行 agent 时是 workflow 工作目录；`local_process` backend 配置时是调用方持有的请求父目录。backend 每次在其下创建唯一请求目录，将其中 `work/` 注入 agent，并在产物交付后删除请求目录，不复用旧工作目录。 |
| `KSADK_SKILL_OUTPUT_DIR` | Runtime agent workflow | 否 | `KSADK_SKILL_WORKDIR/artifacts` | 无 | 否 | Runtime agent | 否 | 传给本地 skill workflow 脚本的产物输出目录。 |
| `KSADK_SKILL_OUTPUT_TEXT_MAX_BYTES` | Runtime agent | 否 | `65536` | 无 | 否 | 平台 / 开发者 | 否 | 返回给外层 Agent 的文本产物总字节上限；取值限制在 `0` 到 `1048576`。 |
| `KSADK_SKILL_ROOT_DIR` | Runtime agent workflow | 否 | 当前执行 skill 根目录 | 无 | 否 | Runtime agent | 否 | 传给本地 skill workflow 脚本的 skill 根目录。 |
| `KSADK_SKILL_ARTIFACT_PROJECT` | Runtime agent | 否 | `ksadk-artifact` | 无 | 否 | Runtime agent | 否 | 最小 artifact workflow 项目目录名。 |
| `KSADK_WORKFLOW_PROMPT` | Runtime agent workflow | 否 | 当前 workflow prompt | 无 | 否 | Runtime agent | 否 | 传给本地 skill workflow 脚本的用户请求文本。 |

`local_process` 的静态检查、环境过滤、墙钟和 `rlimit` 只降低同容器执行可信/半可信 Skill 时的常见风险。它仍标记 `isolated=false`，与 Agent 共享文件系统、网络、UID 和容器资源，不阻止动态绕过、`setsid` 逃逸或直接读取所有可见绝对路径。Linux launcher 会如实记录已应用、部分支持或失败的限制；限制设置失败时不执行 Skill 命令。E2B backend 不使用这些变量。

## 7. MCP Runtime

| 变量 | 作用层级 | 是否必传 | 默认值 | 别名/兼容 | 敏感 | 配置方/来源 | 是否业务自定义 | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `KSADK_ENABLE_MCP_TOOLS` | ADK Runner | 否 | `1` | 无 | 否 | 开发者 / 平台 | 否 | 控制远端 MCP tools 自动注入。 |
| `KSADK_MCP_KEY` | MCP runtime | 否 | 未设置 | 无 | 是 | 开发者 / 平台 Secret | 否 | MCP 服务 API key；ksyun web search provider 未配 `KSADK_WEB_SEARCH_API_KEY` 时也回退到此。 |
| `KSADK_MCP_SERVERS` | MCP runtime | 条件必传 | 未设置 | 无 | 是 | 开发者 / 平台 Secret | 否 | JSON 数组。可能包含 MCP server api_key。 |
| `KSADK_TUNNEL_PEER_SECRET` | ADK / LangGraph Runtime | 否 | 从 tunnel token 与 Runtime ID 自动派生 | 无 | 是 | 部署平台（可选覆盖） | 否 | 覆盖自动派生的 Pod 间 HMAC 密钥，至少 32 字节；同一 Runtime 各副本必须一致。 |
| `KSADK_TUNNEL_PEER_SERVICE` | ADK / LangGraph Runtime | 否 | Runtime ID 加 -headless | 无 | 否 | 部署平台 | 否 | 集群内发现副本的 headless Service 名称。 |
| `KSADK_TUNNEL_PEER_PORT` | ADK / LangGraph Runtime | 否 | 8092 | 无 | 否 | 部署平台 | 否 | 内部副本间 WebSocket 监听端口，需允许同 Runtime 的 Pod 互访。 |
| `KSADK_TUNNEL_TOKEN` | ADK / LangGraph Runtime | 启用隧道时提供 | 未设置 | 无 | 是 | 开发者 / 平台 Secret | 否 | 云端校验 Connector 注册的共享凭证。网关 API Key 单独配置。 |

## 8. 会话、短期记忆和长期记忆

| 变量 | 作用层级 | 是否必传 | 默认值 | 别名/兼容 | 敏感 | 配置方/来源 | 是否业务自定义 | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `KSADK_SESSION_BACKEND` | Sessions | 否 | `local` | `AGENTENGINE_SESSION_BACKEND`、`KSADK_STM_BACKEND` | 否 | 开发者 / 平台 | 否 | 会话存储 backend。ADK/STM 也会把它作为兜底。 |
| `KSADK_SESSION_DSN` | Sessions | 条件必传 | 未设置 | `KSADK_STM_URL`、`KSADK_STM_DB_URL`、`KSADK_ADK_SESSION_URL` | 是 | Secret | 否 | PostgreSQL DSN。`postgres` / `database` backend 时必传。ADK/STM 也会把它作为兜底。 |
| `KSADK_SESSION_PATH` | Sessions | 否 | 项目目录下本地 sqlite 路径 | `KSADK_STM_PATH`、`KSADK_STM_DB_PATH` | 否 | 开发者 / 本地运行时 | 否 | 本地 SQLite 会话路径。 |
| `KSADK_SESSION_CONNECT_TIMEOUT` | Sessions | 否 | `2` | `KSADK_SESSION_PG_CONNECT_TIMEOUT` | 否 | 开发者 / 平台 | 否 | `KSADK_DB_CONNECT_SECONDS` 的兼容别名；标准变量优先。 |
| `KSADK_SESSION_PG_CONNECT_TIMEOUT` | Sessions 旧兼容 | 否 | `2` | `KSADK_SESSION_CONNECT_TIMEOUT` | 否 | 兼容旧部署 | 否 | 旧 PostgreSQL session 连接超时变量。新部署优先 `KSADK_DB_CONNECT_SECONDS`。 |
| `KSADK_SESSION_NAMESPACE` | Sessions | 否 | 未设置 | `KSADK_WORKSPACE_ID`、`AGENTENGINE_WORKSPACE_ID`、`KSADK_TENANT_ID`、`AGENTENGINE_TENANT_ID` | 否 | 平台 | 否 | 会话 namespace。 |
| `KSADK_PERSISTENCE_PROBE_CACHE_TTL` | Sessions | 否 | `30` | 无 | 否 | 开发者 / 平台 | 否 | PostgreSQL 持久化 readiness 探测结果的缓存秒数。 |
| `KSADK_PERSISTENCE_PROBE_TIMEOUT` | Sessions | 否 | `5` | 无 | 否 | 开发者 / 平台 | 否 | PostgreSQL 持久化 readiness 探测的超时秒数。 |
| `KSADK_CHECKPOINT_BACKEND` | LangGraph checkpoint | 否 | `local` | `local` 等价本地 SQLite；也支持 `sqlite`、`memory`、`postgres` | 否 | 开发者 / 平台 | 否 | 自动绑定开启且没有有效 PG 配置时的后端选择；已有 PG 配置优先。显式 `postgres` 而缺少 PG 地址时报告配置缺失，不当作无配置回退。 |
| `KSADK_CHECKPOINT_PATH` | LangGraph checkpoint | 否 | 项目目录下 `.agentengine/ui/checkpoints.sqlite` | 无 | 否 | 开发者 / 本地运行时 | 否 | 本地 SQLite checkpoint 文件路径。 |
| `KSADK_HARNESS_STATE_DIR` | Harness / Runtime server | 否 | 未设置；无默认持久目录 | 无；CLI `--state-dir` 优先 | 否 | 开发者 / 部署配置 | 否 | 保存 Run 索引与工具回执，并在未配置 `KSADK_CHECKPOINT_DSN` 时使用目录内的 SQLite checkpoint。目录与 checkpoint DSN 均未设置时，checkpoint 回退到内存，不提供重启恢复。目录应按部署隔离并配置持久存储，不应打入 Agent Bundle。 |
| `KSADK_CHECKPOINT_DSN` | LangGraph checkpoint | 条件必传 | 未设置 | 无 | 是 | Secret | 否 | 框架无关的 PostgreSQL checkpoint DSN。 |
| `KSADK_LANGGRAPH_CHECKPOINT_DSN` | LangGraph checkpoint | 否 | 未设置 | 无 | 是 | Secret | 否 | 框架专用 PG 地址，优先于通用 `KSADK_CHECKPOINT_DSN`；两者均未设置时可回退有效 session PG 地址。 |
| `KSADK_LANGGRAPH_AUTO_CHECKPOINT` | LangGraph checkpoint | 否 | `false` | `1` / `true` / `yes` / `on` 开启 | 否 | 开发者 / 平台 | 否 | 唯一的自动绑定开关。保留已有 saver 和 `checkpointer=False`；开启且图未配置 saver 时，框架专用 PG 优先于通用 checkpoint PG，再复用有效 Session PG（包括 Kernel 选中的平台兜底 PG）。非 Kernel 模式无 PG 时保留本地 SQLite 行为；云端 PG Kernel 不降级 SQLite。PG 托管仍要求入口导出 factory 和 prepare-state hook；PG 初始化失败不换库。 |
| `KSADK_LANGGRAPH_RECURSION_LIMIT` | LangGraph checkpoint | 否 | `50` | 无 | 否 | SDK / 平台 | 否 | 图自身 `with_config` 未设置 recursion_limit 时，托管 runner 在调用 config 中显式携带的兜底步数上限。必须显式携带：LangChain `astream_events` 会以库默认 25 填充 config，并在 Pregel 合并时覆盖图级设置，导致业务侧 `with_config` 在流式路径上失效。 |
| `KSADK_AGENT_ID` | 平台身份 | 否 | 未设置 | `AGENTENGINE_AGENT_ID` 优先 | 否 | Operator / 平台 | 否 | 稳定 Agent 身份；仅作为未配置 `KSADK_SESSION_NAMESPACE` 时 checkpoint namespace 的 fallback。 |
| `KSADK_ENABLE_KERNEL` | Agent 部署 / Server | 否 | `false` | 无 | 否 | Agent 开发者 | 否 | ZIP 和镜像 Agent 的 Kernel 申请开关；合法真值、假值及更新限制见 2.2。Server 校验通过后由 Operator 注入实际运行开关，不能绕过合同、能力或存储检查。 |
| `KSADK_AGENT_KERNEL` | Agent Kernel | 否 | `false` | `AGENT_KERNEL_ENABLED` | 否 | 本地调试 / Operator | 否 | 启用 Kernel ingress。本地灰度使用该变量；托管部署由 Operator 投射 `AGENT_KERNEL_ENABLED`。 |
| `KSADK_TENANT_ID` | Sessions | 否 | 未设置 | `AGENTENGINE_TENANT_ID` | 否 | 平台 | 否 | 租户 id。 |
| `KSADK_WORKSPACE_ID` | Sessions | 否 | 未设置 | `AGENTENGINE_WORKSPACE_ID` | 否 | 平台 | 否 | workspace id。 |
| `KSADK_STM_BACKEND` | 旧 STM / Sessions fallback | 否 | 未设置 | `KSADK_SESSION_BACKEND` | 否 | 兼容旧部署 | 否 | 旧变量。新部署优先 `KSADK_SESSION_BACKEND`，但 ADK/STM 仍可读。 |
| `KSADK_STM_PATH` | 旧 STM / Sessions fallback | 否 | 未设置 | `KSADK_SESSION_PATH` | 否 | 兼容旧部署 | 否 | 旧变量。 |
| `KSADK_STM_DB_PATH` | 旧 STM / Sessions fallback | 否 | 未设置 | `KSADK_SESSION_PATH` | 否 | 兼容旧部署 | 否 | 旧变量。 |
| `KSADK_STM_URL` | 旧 STM / Sessions fallback | 条件必传 | 未设置 | `KSADK_SESSION_DSN` | 是 | 兼容旧部署 | 否 | 旧变量。ADK/STM 仍可读。 |
| `KSADK_STM_DB_URL` | 旧 STM / Sessions fallback | 条件必传 | 未设置 | `KSADK_SESSION_DSN` | 是 | 兼容旧部署 | 否 | 旧变量。ADK/STM 仍可读。 |
| `KSADK_ADK_SESSION_BACKEND` | ADK Memory | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | ADK 原生 session backend。 |
| `KSADK_ADK_SESSION_PATH` | ADK Memory | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | ADK 原生 session sqlite 路径。 |
| `KSADK_ADK_SESSION_URL` | ADK Memory | 条件必传 | 未设置 | `KSADK_SESSION_DSN` | 是 | Secret | 否 | ADK 原生 session 数据库 URL。统一 session DSN 也可兜底。 |
| `KSADK_ADK_RESUMABLE` | ADK Runner resume | 否 | `false` | 无 | 否 | 开发者 / 平台 | 否 | 显式启用 ADK invocation resume。平台 checkpoint 恢复仍要求共享 database session backend。 |
| `KSADK_MEMORY_BACKEND` | MemoryManager | 否 | `memory` | 无 | 否 | 开发者 / 平台 | 否 | 轻量 KV/消息历史 backend。当前内置 `memory`，注册 Redis backend 后可用 `redis`。 |
| `KSADK_MEMORY_URL` | MemoryManager | 条件必传 | 未设置 | 无 | 是 | Secret | 否 | 远端 MemoryManager backend 连接 URL，例如 Redis URL。 |
| `KSADK_MEMORY_PREFIX` | MemoryManager | 否 | `ksadk:memory:` | 无 | 否 | 开发者 / 平台 | 否 | MemoryManager key prefix。 |
| `KSADK_MEMORY_TTL` | MemoryManager | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | MemoryManager 默认 TTL 秒数。 |
| `KSADK_LTM_BACKEND` | Long-term memory | 否 | `local` | 无 | 否 | 开发者 / 平台 | 否 | LTM backend。 |
| `KSADK_LTM_HTTP_URL` | HTTP LTM | 条件必传 | 未设置 | 无 | 是 | Secret | 否 | HTTP LTM URL。 |
| `KSADK_LTM_HTTP_TOKEN` | HTTP LTM | 条件必传 | 未设置 | 无 | 是 | Secret | 否 | HTTP LTM token。 |
| `KSADK_LTM_ACCESS_KEY` | SDK LTM | 条件必传 | 未设置 | `KSYUN_ACCESS_KEY`、`KSYUN_ACCESS_KEY_ID` | 是 | Secret | 否 | SDK LTM AK。 |
| `KSADK_LTM_SECRET_KEY` | SDK LTM | 条件必传 | 未设置 | `KSYUN_SECRET_KEY`、`KSYUN_SECRET_ACCESS_KEY` | 是 | Secret | 否 | SDK LTM SK。 |
| `KSADK_LTM_SESSION_TOKEN` | SDK LTM | 否 | 未设置 | `KSYUN_SESSION_TOKEN` | 是 | Secret | 否 | SDK LTM STS 临时会话 token。 |
| `KSADK_LTM_REGION` | SDK LTM | 否 | `cn-beijing-6` | 无 | 否 | 平台 / 开发者 | 否 | SDK LTM region。 |
| `KSADK_LTM_ENDPOINT` | SDK LTM | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | SDK LTM endpoint。 |
| `KSADK_LTM_SCHEME` | SDK LTM | 否 | `https` | 无 | 否 | 平台 / 开发者 | 否 | SDK LTM scheme。 |
| `KSADK_LTM_INDEX` | LTM | 否 | 未设置 | 无 | 否 | 开发者 | 否 | LTM index。 |
| `KSADK_LTM_NAMESPACE` | LTM | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | LTM 记忆库 ID；环境变量名保持不变，请填写新版 SDK 的 `MemoryCollectionId`。 |
| `KSMEM_MEMORY_ID` | SDK LTM / OpenClaw / Hermes | 条件必传 | 未设置 | `KSADK_LTM_NAMESPACE` 优先 | 否 | 平台 | 否 | 平台选择 Ksmem 后注入的实例 ID；未显式配置 LTM backend/namespace 时自动选择 `sdk` 并作为 `MemoryCollectionId`。 |
| `KSADK_LTM_AGENT_ID` | LTM | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | LTM agent id。 |
| `KSADK_LTM_SCENE_ID` | LTM | 否 | `_sys_general` | 无 | 否 | 平台 / 开发者 | 否 | LTM scene id；新版记忆库保存必传，未设置时使用通用场景 `_sys_general`。 |
| `KSADK_LTM_APP_NAME` | LTM | 否 | 未设置 | 无 | 否 | 开发者 | 否 | LTM application name 覆盖。 |
| `KSADK_LTM_TOP_K` | LTM | 否 | `5` | 无 | 否 | 开发者 | 否 | LTM 返回条数。 |
| `KSADK_LTM_AUTO_SAVE` | Conversations runtime | 否 | SDK LTM 已绑定时为 `true` | 无 | 否 | 平台 / 开发者 | 否 | 是否在每轮完成后 best-effort 镜像 user/assistant 文本到记忆库。只接受布尔语义：`true/false`、`1/0`、`on/off`。 |
| `KSADK_LTM_AMBIENT_ENABLED` | Conversations runtime | 否 | `true` | 无 | 否 | 平台 / 开发者 | 否 | 是否允许 runtime 自动加载长期记忆上下文。 |
| `KSADK_LTM_AMBIENT_POLICY` | Conversations runtime | 否 | `on_demand` | 无 | 否 | 平台 / 开发者 | 否 | 长期记忆 ambient context 策略：`on_demand/always/disabled`。 |
| `KSADK_KSMEM_SCENE_ID` | SDK 长期记忆 | 否 | 未设置 | `KSADK_LTM_SCENE_ID` 优先 | 否 | 平台 / 开发者 | 否 | KSmem 场景 ID 兼容值，优先于 `KSMEM_SCENE_ID`。 |
| `KSMEM_SCENE_ID` | SDK 长期记忆 | 否 | `_sys_general` | 上述两个场景变量优先 | 否 | 平台 / 开发者 | 否 | 平台注入的 KSmem 场景 ID。 |
| `MEM0_MEMORY_ID` | SDK mem0 backend | 条件必传 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | mem0 实例 ID；与 `MEM0_BASE_URL`、`MEM0_API_KEY` 同时非空才自动选择 mem0；显式 backend 与 KSmem 绑定优先。 |
| `MEM0_API_KEY` | SDK mem0 / OpenClaw memory backend | 条件必传 | 未设置 | 无 | 是 | 平台 Secret | 否 | SDK mem0 后端或 mem0 插件使用；SDK 请求用户 ID 优先，MEM0_USER_ID 仅作兜底。 |
| `MEM0_USER_ID` | SDK mem0 / OpenClaw memory backend | 条件必传 | 未设置 | 无 | 否 | 平台 / 用户上下文 | 否 | SDK mem0 后端或 mem0 插件使用；SDK 请求用户 ID 优先，MEM0_USER_ID 仅作兜底。 |
| `MEM0_BASE_URL` | SDK mem0 / OpenClaw memory backend | 条件必传 | 未设置 | 无 | 否 | 平台 | 否 | SDK mem0 后端或 mem0 插件使用；SDK 请求用户 ID 优先，MEM0_USER_ID 仅作兜底。 |
| `MEMORY_BACKEND_MANIFEST` | OpenClaw memory backend | 条件必传 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | OpenClaw memory backend manifest，声明 `backend_type` 及其连接配置；视 `backend_type` 不同，对应 backend 专有变量（例如 `mem0` 的 `MEM0_*`）条件必传。 |

## 9. 知识库

| 变量 | 作用层级 | 是否必传 | 默认值 | 别名/兼容 | 敏感 | 配置方/来源 | 是否业务自定义 | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `KSADK_KB` | Knowledge base | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | AICP knowledge-base 连接配置前缀。 |
| `KSADK_KB_DATASET_ID` | Knowledge base | 条件必传 | 未设置 | 优先使用 `KSADK_KB_DATASET_IDS` | 否 | 平台 / 开发者 | 否 | 单个知识库 ID；多选变量未设置或为空时使用。两者都未设置时不启用知识库，显式调用 `KnowledgeBaseClient.from_env()` 会报配置错误。 |
| `KSADK_KB_DATASET_IDS` | Knowledge base | 条件必传 | 未设置 | `KSADK_KB_DATASET_ID` | 否 | 平台 / 开发者 | 否 | 多个知识库 ID，以逗号分隔，去除各项首尾空格并忽略空项。非空时优先于单 ID 变量；第一个有效 ID 同时作为兼容的单 ID。没有有效 ID 时会报配置错误。 |
| `KSADK_KB_INSTRUCTION` / `KSADK_KB_INSTRUCTION_<dataset_id>` | Knowledge base | 否 | 未设置；无自定义指令 | 无 | 否 | 平台资源绑定 / 开发者 | 否 | `KSADK_KB_INSTRUCTION` 是注册表中的变量族名称；实际读取的键必须带知识库 ID 后缀。只为已选择的知识库读取对应值，去除首尾空格后非空才加入知识库上下文的 `instructions` 映射。无后缀的键或仅以 `_` 结尾的前缀不会被读取。 |
| `KSADK_KB_ACCESS_KEY` | Knowledge base | 条件必传 | 未设置 | `KSYUN_ACCESS_KEY`、`KSYUN_ACCESS_KEY_ID` | 是 | Secret | 否 | KB AK。 |
| `KSADK_KB_SECRET_KEY` | Knowledge base | 条件必传 | 未设置 | `KSYUN_SECRET_KEY`、`KSYUN_SECRET_ACCESS_KEY` | 是 | Secret | 否 | KB SK。 |
| `KSADK_KB_SESSION_TOKEN` | Knowledge base | 否 | 未设置 | `KSYUN_SESSION_TOKEN` | 是 | Secret | 否 | KB STS 临时会话 token。 |
| `KSADK_KB_ENDPOINT` | Knowledge base | 否 | `aicp.api.ksyun.com` | 无 | 否 | 平台 / 开发者 | 否 | KB endpoint。 |
| `KSADK_KB_REGION` | Knowledge base | 否 | `cn-beijing-6` | 无 | 否 | 平台 / 开发者 | 否 | KB region。 |
| `KSADK_KB_SCHEME` | Knowledge base | 否 | 内网 endpoint 默认 `http`，其他默认 `https` | 无 | 否 | 平台 / 开发者 | 否 | KB endpoint scheme。 |
| `KSADK_KB_SEARCH_METHOD` | Knowledge base | 否 | `intelligence_search` | 无 | 否 | 开发者 | 否 | 检索方法。 |
| `KSADK_KB_TOP_K` | Knowledge base | 否 | `5` | 无 | 否 | 开发者 | 否 | 返回条数。 |
| `KSADK_KB_SCORE_THRESHOLD` | Knowledge base | 否 | `0.0` | 无 | 否 | 开发者 | 否 | 分数阈值。 |
| `KSADK_KB_RERANKING_ENABLE` | Knowledge base | 否 | `false` | 无 | 否 | 开发者 | 否 | 是否启用 reranking。 |
| `KSADK_KB_AMBIENT_ENABLED` | Conversations runtime | 否 | `true` | 无 | 否 | 平台 / 开发者 | 否 | 是否允许 runtime 自动加载知识库上下文。 |
| `KSADK_KB_AMBIENT_POLICY` | Conversations runtime | 否 | `on_demand` | 无 | 否 | 平台 / 开发者 | 否 | 知识库 ambient context 策略：`on_demand/always/disabled`。 |
| `KSYUN_SECRET_ID` | Knowledge base fallback | 否 | 未设置 | `KSYUN_ACCESS_KEY` | 是 | 兼容旧配置 | 否 | 代码中作为 KB AK 的旧 fallback，建议使用 `KSADK_KB_ACCESS_KEY` 或 `KSYUN_ACCESS_KEY`。 |

托管资源绑定会把所选知识库投影为 `KSADK_KB_DATASET_IDS`，同时保留首个 ID 的
`KSADK_KB_DATASET_ID`；检索策略中的 `custom_instruction` 投影为对应的
`KSADK_KB_INSTRUCTION_<dataset_id>`。自定义指令用于补充知识库上下文，不应包含凭证。

部署时，shell 中上述非空值会按 `KSADK_` 前缀转发到 Runtime，包括带知识库 ID 后缀的
指令变量；项目 `.env` 与显式 `--env/--env-file` 也可提供这些键。通用部署的优先级为
显式参数高于 shell，shell 高于项目 `.env`，项目 `.env` 高于全局配置；`.env` 文件本身
不会打包进制品。需要使用含连字符 ID 的指令键时，可通过 `.env` 或显式环境变量映射设置。

## 10. CLI、构建、部署和 UI 行为

| 变量 | 作用层级 | 是否必传 | 默认值 | 别名/兼容 | 敏感 | 配置方/来源 | 是否业务自定义 | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `AGENTENGINE_SERVER_URL` | CLI / API client | 否 | 产品默认地址 | 无 | 否 | 平台 / 开发者 | 否 | 覆盖 AgentEngine Server 地址。公网账号通常留空；如需专用 endpoint，使用平台运维方显式提供的值，不要写入项目文件或公开文档。 |
| `AGENTENGINE_API_VERSION` | CLI / API client | 否 | 内置版本 | 无 | 否 | 平台 / 开发者 | 否 | 覆盖 AgentEngine API version。 |
| `KSADK_A2A_ACCOUNT_ID` | A2A Runtime | 条件必传 | 未设置 | 无 | 否 | 部署层 / 平台 | 否 | Runtime 归属账号 id（ar-* agent 的 account），v2 inbound 身份校验需要。 |
| `KSADK_A2A_AGENT_ID` | A2A Runtime | 条件必传 | 未设置 | 无 | 否 | 部署层 / 平台 | 否 | 已注册 A2A Agent 的 id，注册后由 reconciler 注入；当前平台生成 `a2a-agent-*`，调用方应按不透明字符串传递。v2 完整 inbound JSON-RPC 装配需要此值，v1 discovery-only card 不依赖它。 |
| `KSADK_A2A_API_KEY` | A2A Runtime | 否 | 未设置 | 无 | 是 | Secret | 否 | A2A product-key 网关的 API Key；调用方未显式传 `api_key` 时官方 A2A 客户端读取此值做请求鉴权。 |
| `KSADK_A2A_AGENT_NAME` | A2A Runtime | 否 | fallback `AGENTENGINE_MANAGED_RUNTIME_NAME` → `KSADK_A2A_RUNTIME_ID` | 无 | 否 | 部署层 / 平台 | 否 | AgentCard 展示名称；普通 Code runtime 无 `AGENTENGINE_MANAGED_RUNTIME_NAME` 时由部署层用 `agents.name` 注入。 |
| `KSADK_A2A_AGENT_VERSION` | A2A Runtime | 否 | `0.1.0` | 无 | 否 | 部署层 / 平台 | 否 | AgentCard 业务版本，区别于 runtime 镜像版本（`AGENTENGINE_MANAGED_RUNTIME_VERSION`）。 |
| `KSADK_A2A_SPACE_ID` | A2A Runtime | 条件必传 | 未设置 | 无 | 否 | 部署层 / 平台 | 否 | Runtime Agent 当前选择的主 Space ID。`A2ASpaceClient.from_env()` 优先读取此值；ID 按不透明字符串处理，不依赖固定前缀。 |
| `KSADK_A2A_SPACE_IDS` | A2A Runtime | 否 | 未设置 | `KSADK_A2A_SPACE_ID` 缺失时兼容读取 | 否 | 部署层 / 平台 | 否 | 兼容旧部署的 Space ID JSON 数组，最多 100 个。仅在数组恰有一个元素时自动选择；多 Space 必须显式传 `space_id`，且服务端 membership 才是授权事实。 |
| `KSADK_A2A_CONTROL_PLANE_URL` | A2A Runtime | 条件必传 | 未设置 | 无 | 否 | 部署层 / 平台 | 否 | Runtime internal A2A Action 基地址；不自动探测、不回退 `AGENTENGINE_SERVER_URL`。 |
| `KSADK_A2A_ENABLE_PUBLIC_EGRESS` | A2A Runtime | 否 | 由 `Network.EnablePublicAccess` 最终值派生；未注入时 SDK 按 `false` fail-closed | 无 | 否 | 部署层 / 平台 | 否 | 只控制 `external_public`；CreateAgent 的 `Network.EnablePublicAccess` 缺省为 `true`。`external_vpc` 由独立 VPC policy 决定。 |
| `KSADK_A2A_EVENT_OUTBOX_PATH` | A2A Runtime | 否 | `.agentengine/a2a_event_outbox.sqlite3` | 无 | 否 | 部署层 / 平台 | 否 | A2A Task event durable outbox 的 SQLite 路径；生产部署应放在 Runtime 可写持久卷，不保存 permit、JWT 或 credential。 |
| `KSADK_A2A_INBOUND_ENABLED` | A2A Runtime | 否 | `true` | 无 | 否 | 部署层 | 否 | 仅接受 `true/false`；`false` 表示只调用远端，不提供入站服务。 |
| `KSADK_A2A_PUBLIC_TOOL_POLICY_FILE` | A2A Runtime | 否 | 未设置 | 无 | 否 | 部署层 | 否 | 公共工具活动披露策略 JSON 文件路径；未设置时使用默认限制策略。 |
| `KSADK_A2A_DATABASE_DSN` | A2A Runtime | 是 | 未设置 | 无 | 是 | Operator / AgentKernel Store Secret | 否 | A2A task/context/checkpoint/resume 共用 PostgreSQL DSN；managed 模式下与 `AGENT_KERNEL_STORE_DSN` 复用同一个 `agentKernel.storeSecretRef`，通过 Kubernetes `SecretKeyRef` 注入。SDK 自动把普通 PostgreSQL scheme 规范化为 `postgresql+asyncpg`。 |
| `KSADK_A2A_GATEWAY_PUBLIC_KEY_FILE` | A2A Runtime | 是 | 未设置 | 无 | 否（公钥） | 部署层投影 | 否 | 用于验证 Gateway 转发断言的公钥文件路径。 |
| `KSADK_A2A_AGENT_REGISTRATION_ID` | A2A Runtime | 条件必传 | 未设置 | 无 | 否 | 部署层 | 否 | 入站启用时必传的 `a2a-agent-*` 注册身份；只调用远端时可省略。 |
| `KSADK_A2A_INTERNAL_BASE_URL` | A2A Runtime | 条件必传 | `http://localhost:8080` | 无 | 否 | 部署层 / 平台 | 否 | AgentCard `base_url` 用的内网 HTTP(S) origin；必须是绝对 origin（`scheme://host[:port]`），无 path/query/fragment、无尾 `/`。server 侧会重写为 gateway 地址。 |
| `KSADK_A2A_RUNTIME_ID` | A2A Runtime | 条件必传 | 未设置 | 无 | 否 | 部署层 / 平台 | 否 | 托管 Agent runtime 资源 id（`ar-*`，即 `agents.id`）。v1 discovery-only card 只要此值非空即挂载，部署期注入、注册前可用。 |
| `KSADK_A2A_MANAGED_BOOTSTRAP_ENABLED` | A2A Runtime | 否 | `false` | 无 | 否 | Operator | 否 | 完整 managed A2A composition 的平台就绪标记。仅当 `agentKernel.managedA2a`、PostgreSQL Store Secret、Gateway 公钥和 workload identity 均可投影时由 Operator 设置为 `true`；用户不可配置。 |
| `KSADK_A2A_TENANT_ID` | A2A Runtime | 否 | fallback `KSADK_A2A_ACCOUNT_ID` | 无 | 否 | 部署层 / 平台 | 否 | Runtime 租户 id；未注入时回退到 account id。 |
| `KSADK_A2A_TOKEN_DIR` | A2A Runtime | 否 | `/var/run/secrets/agentengine/a2a` | 无 | 否 | 部署层 / token sidecar | 否 | audience JWT 目录，包含 `a2a-registry.jwt`、`a2a-task-sink.jwt`、`credential-broker.jwt`、`a2a-gateway.jwt`；文件必须为 regular、非 symlink、`0400`、最大 16 KiB。 |
| `KSADK_A2A_ACCESS_KEY` | A2A Runtime / KOP | 条件必传 | 未设置 | 无 | 是 | 部署层 / 平台 | 否 | A2A KOP 签名 access key；未设置时回退 `KSYUN_ACCESS_KEY`。 |
| `KSADK_A2A_SECRET_KEY` | A2A Runtime / KOP | 条件必传 | 未设置 | 无 | 是 | 部署层 / 平台 | 否 | A2A KOP 签名 secret key；未设置时回退 `KSYUN_SECRET_KEY`。 |
| `KSADK_A2A_SERVICE` | A2A Runtime / KOP | 否 | `aicp` | 无 | 否 | 部署层 / 平台 | 否 | A2A KOP 签名 service 名称。 |
| `KSADK_A2A_SERVICE_URL` | A2A Runtime / KOP | 否 | 自动探测（inner 优先，回落 public） | 无 | 否 | 部署层 / 平台 | 否 | A2A 控制面 service URL（KOP 公网 API）；未设置时按 AICP 探测默认值。 |
| `KSADK_A2A_SERVICE_TOKEN` | A2A Runtime / KOP | 否 | 未设置 | 无 | 是 | 部署层 / 平台 | 否 | A2A 控制面 Bearer token；平台注入或留空走 AK/SK 签名。 |
| `KSADK_A2A_SERVICE_ENDPOINT` | A2A Runtime / KOP | 否 | 未设置 | 无 | 否 | 部署层 / 平台 | 否 | A2A service endpoint hostname，配合 `KSADK_A2A_SERVICE_SCHEME` 构造 base URL。 |
| `KSADK_A2A_SERVICE_SCHEME` | A2A Runtime / KOP | 否 | `https` | 无 | 否 | 部署层 / 平台 | 否 | A2A service URL scheme（`http`/`https`）。 |
| `KSADK_A2A_SERVICE_REGION` | A2A Runtime / KOP | 否 | 回退 `KSYUN_REGION` → `cn-beijing-6` | 无 | 否 | 部署层 / 平台 | 否 | A2A KOP 签名 region。 |
| `KSADK_EVAL_JUDGE_API_KEY` | 评测 / LLM Judge | 条件必传 | 未设置 | 无 | 是 | 开发者 / 平台 | 否 | LLM Judge 评测后端的 API key。 |
| `KSADK_A2UI_GENERATION_TIMEOUT_SECONDS` | A2UI / AG-UI Runtime | 否 | `20` | 无 | 否 | 平台 / 开发者 | 否 | A2UI 结构化生成的超时秒数；有效值会被限制在 `1` 到 `120`。 |
| `KSADK_AICP_ENDPOINT_MODE` | AICP resolver | 否 | `auto` | 无 | 否 | 平台 / 开发者 | 否 | AICP endpoint 选择策略，支持 `auto/detect/internal/inner/public`。内网环境可显式设为 `inner`，跳过自动探测。 |
| `AGENTENGINE_MODEL_ALLOWLIST` | CLI model / OpenClaw | 否 | 未设置 | `OPENCLAW_MODEL_ALLOWLIST` | 否 | 平台 / 开发者 | 否 | 模型列表过滤。OpenClaw 场景优先使用 `OPENCLAW_MODEL_ALLOWLIST`。 |
| `AGENTENGINE_UI_DIR` | 本地 Web UI / Sessions | 否 | 未设置 | 无 | 否 | 本地开发者 | 否 | 本地 UI 静态目录覆盖，主要用于 Web/文件上传本地调试。 |
| `KSADK_UI_PROFILE` | 本地 Web UI / Runtime bootstrap | 否 | `builtin` | 无 | 否 | 开发者 / 平台 | 否 | Agent UI profile。`custom` 时 runtime 会暴露自定义 UI bootstrap 信息。 |
| `KSADK_UI_PATH` | 本地 Web UI / Runtime bootstrap | 否 | `/` | 无 | 否 | 开发者 / 平台 | 否 | 自定义 UI 挂载路径，例如 `/research`。 |
| `KSADK_UI_URL` | Runtime bootstrap | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | 外部自定义 UI URL。 |
| `KSADK_UI_BUNDLE_PATH` | Runtime bootstrap | 否 | 自动探测 `research-ui/dist` | 无 | 否 | 开发者 / 平台 | 否 | 自定义 UI 静态 bundle 相对项目路径。 |
| `KSADK_WEB_VERSION` | Hosted Web UI static sync | 否 | 来源清单中的版本 | 可显式设置已发布版本 | 否 | 构建环境 / 发版负责人 | 否 | 默认构建保留来源清单中的版本及摘要校验；显式传入本地 `KSADK_WEB_TARBALL` 时，以该包实际版本为准，不与默认清单比对。 |
| `KSADK_WEB_PACKAGE` | Hosted Web UI static sync | 否 | `@kingsoftcloud/ksadk-web` | 无 | 否 | 构建环境 / 开发者 | 否 | 本地 UI static 同步使用的 npm 包名。 |
| `KSADK_WEB_TARBALL` | Web static / Studio / wheel 构建 | 否 | 未设置 | 无 | 否 | 本地开发者 | 否 | 显式本地 npm `.tgz` 路径。无需匹配默认来源 SHA256，也无需私有 `SOURCE_CANDIDATE.json`；仍校验包名、目录结构及安全解包，记录实际摘要并标记本地来源。同步、验证和打包使用同一路径。未配置时保持默认来源校验。 |
| `KSADK_WEB_TARBALL_NAME` | Hosted Web UI static sync | 否 | 根据 `KSADK_WEB_VERSION` 派生 | 无 | 否 | 构建环境 | 否 | 历史参数，当前来源清单构建不读取；本地归档使用 `KSADK_WEB_TARBALL`，默认缓存为 `.cache/ksadk-web`。 |
| `KSADK_WEB_RELEASE_URL` | Hosted Web UI static sync | 否 | 未设置 | 无 | 否 | 构建环境 / 开发者 | 否 | 历史参数，当前来源清单构建不读取；本地归档使用 `KSADK_WEB_TARBALL`，默认缓存为 `.cache/ksadk-web`。 |
| `KSADK_WEB_CACHE_DIR` | Hosted Web UI static sync | 否 | `.cache/ksadk-web` | 无 | 否 | 构建环境 / 开发者 | 否 | 历史参数，当前来源清单构建不读取；本地归档使用 `KSADK_WEB_TARBALL`，默认缓存为 `.cache/ksadk-web`。 |
| `AGENTENGINE_CHANNEL_URL` | Studio / Channel Connector | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | 独立 Channel 服务的 HTTPS 基地址；Studio 会据此建立管理 API 和出站 WSS 连接。 |
| `KSADK_CHANNEL_WORKSPACE_ID` | Studio / Channel Connector | 否 | 由 Studio 工作区稳定生成 | 无 | 否 | 开发者 / Studio | 否 | 本地 Connector workspace 标识，用于隔离账号和 Agent 绑定。 |
| `KSADK_CHANNEL_API_TOKEN` | Studio / Channel API | 条件必传 | 未设置 | 无 | 是 | 开发者 / Secret | 否 | Channel 管理 API 的 Bearer token；只通过受保护配置注入，不写入 Agent spec、日志或 Git。 |
| `KSADK_CODEX_APPROVAL` | Codex runtime | 否 | 由沙箱策略决定 | 无 | 否 | 开发者 / Studio | 否 | Codex 审批模式；只读场景默认拒绝写操作，Studio 可按轮次传入审批等级。 |
| `KSADK_CODEX_HOME` | Codex runtime | 否 | 自动隔离到工作区 | 无 | 否 | 开发者 | 否 | 显式覆盖原生 Codex 的 HOME 目录；普通用户无需设置。 |
| `KSADK_CODEX_ISOLATE_HOME` | Codex runtime | 否 | `1` | 无 | 否 | 开发者 / 测试 | 否 | 默认隔离 Codex 状态；仅调试时可设为 `0` 复用进程 HOME。 |
| `KSADK_CODEX_SANDBOX` | Codex runtime | 否 | `read_only` | 无 | 否 | 开发者 / Studio | 否 | Codex 沙箱模式：`read_only`、`workspace_write` 或 `full_access`。 |
| `KSADK_CODEX_USE_PROXY` | Codex runtime | 否 | 自动探测 | 无 | 否 | 开发者 / 平台 | 否 | `1` 强制启用本地 Responses-to-Chat proxy，`0` 强制直连；未设置时仅对自定义上游进行保守探测。 |
| `KSADK_DSH_HOME` | Studio 插件桥接 | 否 | `<workspace>/.agentkit/dsh-homes/0.1.5-rc.1` | 无 | 否 | 开发者 / Studio | 否 | 受管理 DSH Profile 的隔离目录。显式设置后 Studio 不会改写该目录；旧版 `.agentkit/dsh-home` 目录会保留，不会原地升级。 |
| `KSADK_DSH_PROFILE` | Studio 插件桥接 | 否 | `web` | 无 | 否 | 开发者 / Studio | 否 | 选择 DSH Profile 名称；Studio 默认使用 `web` profile，与 `KSADK_DSH_HOME` 一起用于发现已安装插件。 |
| `KSADK_DSH_BIN` | Studio 插件桥接 | 否 | 受管理固定工具链 | 无 | 否 | DSH 核心开发 / CI | 否 | 显式指定 DSH 命令路径，仅用于验证固定版本工具链；版本不匹配会拒绝执行。 |
| `KSADK_STUDIO_NO_SECURITY` | AgentKit Studio | 否 | `0` | 无 | 否 | 测试环境 | 否 | 仅受控自动化测试可设为 `1`；正常启动必须保留 loopback session 与 CSRF 校验。 |
| `KSADK_STUDIO_CHANNEL_DEFAULT` | AgentKit Studio | 否 | `1` | 无 | 否 | 开发者 / Studio | 否 | Studio HTTP 服务可用后是否后台默认激活官方 Channel UI bundle；设为 `0`、`false`、`no` 或 `off` 可关闭。失败不会阻塞 Studio 主页面。 |
| `KSADK_STUDIO_SESSION_TOKEN` | AgentKit Studio | 否 | 随机生成 | 无 | 是 | CLI / 测试 Secret | 否 | 显式指定本地浏览器 session token；正常启动由 CLI 随机生成并写入启动 URL。 |
| `KSADK_STUDIO_TRACE_CONTENT` | AgentKit Studio | 否 | `1` | 无 | 否 | 开发者 / Studio 设置 | 否 | 是否保存 Trace 事件正文；设为 `0` 时只保留排障所需元数据。 |
| `KSADK_TEAMS_SERVER_URL` | Studio Teams | 否 | 空，使用本地团队存储 | 无 | 否 | 开发者 / 工作区配置 | 否 | 显式连接兼容 Teams 协议的服务端；未设置时保留本地模式。 |
| `KSADK_TEAMS_ACCESS_TOKEN` | Studio Teams | 按服务端鉴权要求 | 空 | 未设置时使用已配置的请求签名 | 是 | 本地 Secret / 环境变量 | 否 | 配置远端团队服务的 Bearer 凭据，不写入源码或日志。 |
| `KSADK_TEAMS_NODE_KIND` | Studio Teams | 否 | `local` | 无 | 否 | 执行节点配置 | 否 | 节点注册时报告的类型，应匹配服务端支持的节点类型。 |
| `KSADK_TEAMS_NODE_NAME` | Studio Teams | 否 | 系统主机名 | 无 | 否 | 执行节点配置 | 否 | 发送给已配置团队服务的节点显示名称；可设置不包含主机信息的名称。 |
| `KSADK_PROXY_UPSTREAM_BASE` | Codex model proxy | 否 | `OPENAI_BASE_URL` / `OPENAI_API_BASE` | 无 | 否 | 开发者 / 平台 | 否 | Codex proxy 上游 base URL 覆盖。 |
| `KSADK_PROXY_UPSTREAM_KEY` | Codex model proxy | 否 | `OPENAI_API_KEY` | 无 | 是 | 开发者 / 平台 | 否 | Codex proxy 上游凭据覆盖。 |
| `KSADK_PROXY_TOKEN` | Codex model proxy | 否 | 运行时生成 | 无 | 是 | SDK 内部 | 否 | 本地回环 proxy 与 Codex 子进程之间的 bearer token；通常不应手动设置。 |
| `AGENTENGINE_BASE_INSTRUCTIONS` | Codex ManagedRuntime 声明式创建 | 否 | 内置中文编码助手指令 | 无 | 否 | 控制台 / Server | 否 | 服务端生成 `agentengine.yaml` 时写入 `prompt`。本地 `ksadk web` 直接读取 YAML，不需要设置此变量。 |
| `AGENTENGINE_MANAGED_RUNTIME_NAME` | Codex Runtime 镜像 | 是（平台注入） | 未设置 | 无 | 否 | AgentEngine Server | 否 | 服务端 catalog 解析后的 Runtime 名称；镜像启动时必须与挂载 YAML 的 `runtime.name` 一致。 |
| `AGENTENGINE_MANAGED_RUNTIME_VERSION` | Codex Runtime 镜像 | 是（平台注入） | 未设置 | 无 | 否 | AgentEngine Server | 否 | catalog 解析后的 Runtime 版本；镜像启动时同时校验已安装的 `openai-codex` 版本。 |
| `AGENTENGINE_MANIFEST_PROTOCOL` | Codex Runtime 镜像 | 是（平台注入） | `runtime-manifest/v1`（旧 bundle 兼容） | 无 | 否 | AgentEngine Server | 否 | 内联 manifest 协议版本。当前只支持 `runtime-manifest/v1`。 |
| `AGENTENGINE_MANIFEST_SHA256` | Codex Runtime 镜像 | 是（平台注入） | 未设置 | 无 | 否 | AgentEngine Server | 否 | 服务端规范化 `agentengine.yaml` 的 SHA-256；镜像启动时校验挂载内容。 |
| `KSADK_MODEL_PROXY_ENABLED` | Model proxy | 否 | `0` | 无 | 否 | 开发者 / 平台 | 否 | 启用实验性模型协议转换层。 |
| `KSADK_MODEL_PROXY_AGENTS` | Model proxy | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | 逗号分隔的 agent allowlist。 |
| `KSADK_MODEL_PROXY_MODELS` | Model proxy | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | 逗号分隔的 model allowlist。 |
| `KSADK_MODEL_PROXY_DENY` | Model proxy | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | 逗号分隔的 denylist；用于紧急关闭代理。 |
| `KSADK_GLOBAL_CONFIG_ENV_KEYS` | CLI | 否 | 未设置 | 无 | 否 | CLI 内部 | 否 | CLI 启动时记录哪些环境变量由 `~/.agentengine/settings.json` 补入，用于区分用户显式环境变量和全局配置默认值。 |
| `KSADK_HOSTED_UI_GUIDELINES` | Hosted A2UI（内部常量） | 否 | 代码常量 | 无 | 否 | SDK 内部 | 否 | Hosted A2UI 的内置生成与设计指引；它不是受支持的环境变量，不应通过部署配置覆盖。 |
| `KSADK_RESOURCE_IAM_ENDPOINT` | Studio 平台资源授权 | 否 | 根据 AgentEngine Server 地址选择公网或内网 IAM | 无 | 否 | 平台运维 | 否 | 覆盖知识库、记忆库和 Skill Space 绑定前身份校验使用的 IAM endpoint。仅使用平台运维提供的地址，不要写入项目文件。 |
| `KSYUN_IAM_URL` | 身份反查 | 否 | `https://iam.api.ksyun.com` | 无 | 否 | CLI | 否 | 覆盖 IAM endpoint，用于 AK/SK 反查子账号 user uuid。专用 endpoint 仅在平台运维方明确提供时配置，不要写入项目文件。 |
| `AGENTENGINE_LOCAL_RUNTIME_VENV_REEXEC` | 本地 runtime CLI | 否 | 自动判断 | 无 | 否 | 本地开发者 / 测试 | 否 | 控制本地 runtime 是否在虚拟环境中 re-exec。普通用户通常无需设置。 |
| `AGENTENGINE_WEB_VENV_REEXEC` | 本地 Web CLI | 否 | 自动判断 | 无 | 否 | 本地开发者 / 测试 | 否 | 控制本地 Web 命令是否在虚拟环境中 re-exec。普通用户通常无需设置。 |
| `AGENTENGINE_DEBUG` | CLI | 否 | 未设置 | 无 | 否 | 开发者 | 否 | 开启更详细错误输出。 |
| `AGENTENGINE_GLOBAL_DRY_RUN` | CLI / API client | 否 | 未设置 | 无 | 否 | 开发者 / 测试 | 否 | 全局 dry-run 开关。 |
| `AGENTENGINE_OUTPUT_MODE` | CLI | 否 | `pretty` | 无 | 否 | 开发者 / CI | 否 | 输出模式，影响 JSON/pretty 渲染。 |
| `AGENTENGINE_NO_COLOR` | CLI | 否 | 未设置 | `NO_COLOR` | 否 | 开发者 / CI | 否 | 禁用彩色输出。 |
| `SESSION_TITLE_MODEL` | Conversations runtime | 否 | 未设置 | 默认模型配置 | 否 | 开发者 / 平台 | 否 | 会话标题生成模型覆盖。 |
| `COMPACTION_DISABLE_SEMANTIC` | Conversations runtime | 否 | `false` | 无 | 否 | 开发者 / 平台 | 否 | 禁用语义压缩摘要。 |
| `COMPACTION_SUMMARY_TIMEOUT_MS` | Conversations runtime | 否 | `45000` | 无 | 否 | 开发者 / 平台 | 否 | 语义压缩摘要超时毫秒数。 |
| `COMPACTION_SUMMARY_MAX_GROUPS` | Conversations runtime | 否 | `12` | 无 | 否 | 开发者 / 平台 | 否 | 单次语义压缩最大分组数。 |
| `COMPACTION_SUMMARY_MODEL` | Conversations runtime | 否 | 默认模型配置 | 无 | 否 | 开发者 / 平台 | 否 | 语义压缩摘要模型覆盖。 |
| `PORT` | Runtime image / Web | 否 | `8080` | `KSADK_RUNTIME_PORT` 在部分模板中转写 | 否 | 平台 / Runtime 镜像 | 否 | 容器监听端口。业务服务也可能读取同名变量；此时属于业务自定义。 |
| `HOST` | MCP / Web runtime | 否 | `0.0.0.0` | 无 | 否 | Runtime 镜像 | 否 | MCP/Web 服务监听地址。 |
| `LOG_LEVEL` | Runtime image | 否 | `INFO` | 无 | 否 | 开发者 / 平台 | 否 | 模板运行时日志级别。 |
| `CODE_PATH` | Runtime image | 否 | `/app/code` | 无 | 否 | Runtime 镜像 | 否 | 代码包解压/挂载目录。 |
| `PIP_INDEX_URL` | 构建 / Runtime image | 否 | pip 默认 | `UV_INDEX_URL` | 否 | 开发者 / 平台 | 否 | Python 依赖安装源。 |
| `UV_INDEX_URL` | 构建 / Runtime image | 否 | uv 默认 | `PIP_INDEX_URL` | 否 | 开发者 / 平台 | 否 | uv 依赖安装源。 |
| `KSADK_BUILD_PIP_INSTALL_TIMEOUT_SECONDS` | Code Builder | 否 | `2700` | 无 | 否 | 构建环境 / 开发者 | 否 | 源码构建时 `pip install` 总超时秒数。 |
| `KSADK_BUILD_ENABLE_ATTACHMENT_OCR` | Code Builder / Container Builder | 否 | `false` | 无 | 否 | 构建环境 / 开发者 | 否 | 是否把平台本地 OCR 依赖打进代码包。不开启不影响多模态模型直接消费 `input_image`。 |
| `KSADK_BUILD_ENABLE_MCP` | Code Builder / Container Builder | 否 | `false` | 无 | 否 | 构建环境 / 开发者 | 否 | 强制把 `mcp` / `langchain-mcp-adapters` 打进包。通常会根据项目 import 或非空 `KSADK_MCP_SERVERS` 自动启用；`[]` 不会启用。 |
| `KSADK_BUILD_ENABLE_POSTGRES_SESSION` | Code Builder / Container Builder | 否 | `false` | 无 | 否 | 构建环境 / 开发者 | 否 | 强制把 `asyncpg` 打进包。通常会根据 `KSADK_SESSION_BACKEND=postgres`、`KSADK_SESSION_DSN` 或 PostgreSQL DSN 自动启用。 |
| `KSADK_RUNTIME_PORT` | Runtime image / CLI | 否 | `8080` | 无 | 否 | 平台 | 否 | 模板运行时 HTTP 端口。 |
| `KSADK_PROJECT_DIR` | Sessions / Web | 否 | 当前工作目录 | 无 | 否 | 本地运行时 | 否 | 本地 session/workspace 状态 project root。 |
| `KSADK_RESPONSES_SESSION_HEADER` | RemoteRunner | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | 远端 Responses session 透传 header 名称。 |
| `KSADK_TERMINAL_EXEC_SUBCOMMAND_ALLOWLIST` | Terminal exec | 否 | 默认常见只读命令 | 无 | 否 | 平台 / 开发者 | 否 | 追加允许远程 terminal exec 透传的命令前缀，多个前缀用逗号、分号或换行分隔；例如 `config,openclaw config`。设置为 `*` 时允许全部远程 exec 命令。 |
| `KSADK_TOOL_APPROVAL_MODE` | Built-in tools / Conversations runtime | 否 | `off` | 无 | 否 | 平台 / 开发者 | 否 | 内置工具审批模式；`strict` 时中高风险工具需要审批。 |
| `KSADK_FEISHU_APP_ID` | OpenClaw diagnostics | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | 飞书辅助 app id。 |
| `KSADK_FEISHU_RESULT_PATH` | OpenClaw diagnostics | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | 飞书辅助结果路径。 |
| `KSADK_WORKSPACE_FILES_ENABLED` | Hermes/OpenClaw workspace files | 否 | 镜像内通常默认 `1` | `OPENCLAW_WORKSPACE_FILES_ENABLED` | 否 | Runtime 镜像 / 平台 | 否 | 工作区文件服务开关。 |
| `KSADK_WORKSPACE_ROOT` | Hermes/OpenClaw workspace files | 否 | 镜像工作目录 | `OPENCLAW_WORKSPACE_DIR`、`HERMES_WORKDIR` | 否 | Runtime 镜像 / 平台 | 否 | 工作区根目录。 |
| `KSADK_MAX_TURNS` | Conversations runtime | 否 | `0` | 无 | 否 | 平台 / 开发者 | 否 | 单次会话最大轮次熔断阈值；`0` 表示不限制。 |
| `KSADK_MAX_TOOL_CALLS` | Conversations runtime | 否 | `0` | 无 | 否 | 平台 / 开发者 | 否 | 单次会话工具调用上限熔断阈值；`0` 表示不限制。 |
| `KSADK_MAX_CONSECUTIVE_TOOL_FAILURES` | Conversations runtime | 否 | `0` | 无 | 否 | 平台 / 开发者 | 否 | 连续工具失败达到阈值后触发 runtime 熔断；`0` 表示不限制。 |
| `KSADK_MAX_CONSECUTIVE_APPROVAL_DENIALS` | Conversations runtime | 否 | `0` | 无 | 否 | 平台 / 开发者 | 否 | 连续审批拒绝达到阈值后触发 runtime 熔断；`0` 表示不限制。 |
| `KSADK_MAX_CONSECUTIVE_COMPACT_FAILURES` | Conversations runtime | 否 | `0` | 无 | 否 | 平台 / 开发者 | 否 | 连续压缩失败达到阈值后触发 runtime 熔断；`0` 表示不限制。 |
| `KSADK_MAX_CONSECUTIVE_SEMANTIC_FAILURES` | Conversations runtime | 否 | `0` | 无 | 否 | 平台 / 开发者 | 否 | semantic LLM 摘要连续失败达到阈值后跳过 semantic 改用 extractive；`0` 禁用熔断（默认关闭 opt-in，避免临时失败永久禁用 semantic）。 |
| `KSADK_COMPACT_SNIP_ENABLED` | Conversations runtime | 否 | `true` | 无 | 否 | 平台 / 开发者 | 否 | compaction pipeline L2 snip 确定性去重开关；只作用于 candidate 投影，不删 transcript。 |
| `KSADK_COMPACT_MICROCOMPACT_ENABLED` | Conversations runtime | 否 | `true` | 无 | 否 | 平台 / 开发者 | 否 | compaction pipeline L3 microcompact 冷组压缩开关；只作用于 candidate 投影。 |
| `KSADK_COMPACT_MICROCOMPACT_COLD_ROUNDS` | Conversations runtime | 否 | `3` | 无 | 否 | 平台 / 开发者 | 否 | L3 microcompact 视为冷组的轮次阈值（尾部 N 组保留）。 |
| `KSADK_WORKING_SET_MAX_FILES` | Conversations runtime | 否 | `5` | 无 | 否 | 平台 / 开发者 | 否 | compaction working set metadata 记录的最近文件数上限（只记路径不读内容）。 |
| `KSADK_BUILTIN_TOOLS_MODE` | ADK Runner / Built-in tools | 否 | `off` | 无 | 否 | 平台 / 开发者 | 否 | 内置工具注入模式：`off/dispatcher/focused/deferred`。 |
| `KSADK_BUILTIN_TOOLS_PROFILE` | ADK Runner / Built-in tools | 否 | `default` | 无 | 否 | 平台 / 开发者 | 否 | 内置工具 profile 选择器，例如 `default/coding`。 |
| `KSADK_TOOL_RESULT_MAX_CHARS` | Built-in tools / Conversations runtime | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | 工具结果内联返回的最大字符数；超出按 budget 策略持久化或截断。 |
| `KSADK_TOOL_RESULT_PERSIST_THRESHOLD_CHARS` | Built-in tools / Conversations runtime | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | 工具结果达到该字符数时转为持久化存储。 |
| `KSADK_TOOL_RESULT_PREVIEW_CHARS` | Built-in tools / Conversations runtime | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | 持久化工具结果回显的预览字符数。 |
| `KSADK_TOOL_RESULT_DIR` | Built-in tools / Conversations runtime | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | 持久化超限工具结果的目录。 |
| `KSADK_SAFE_` | Tool safety policy（内部前缀） | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | 工具安全策略环境控制内部前缀；派生变量未逐项枚举。 |
| `KSADK_WEB_SEARCH_PROVIDER` | Built-in web tools | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | web search provider 选择器：`fake`（演示桩）、`http`（自定义 REST 搜索后端）、`ksyun`（金山云星流 AI搜索，复用 `KSADK_MCP_KEY`/`KSC_AIPRO_API_KEY` 凭证）。 |
| `KSADK_WEB_SEARCH_BASE_URL` | Built-in web tools | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | `http` provider 的 base URL；`ksyun` provider 默认 `https://search.aipro.ksyun.com/v1/aisearch/search`，可覆盖。 |
| `KSADK_WEB_SEARCH_API_KEY` | Built-in web tools | 条件必传 | 未设置 | 无 | 是 | 平台 Secret | 否 | `http` provider 的 API key；`ksyun` provider 未设时回退到 `KSADK_MCP_KEY`/`KSC_AIPRO_API_KEY`。 |
| `KSADK_WEB_SEARCH_SCOPE` | Built-in web tools | 否 | `webpage` | 无 | 否 | 平台 / 开发者 | 否 | `ksyun` provider 的搜索范围：`webpage`/`document`/`scholar`/`podcast`/`video`。 |
| `KSADK_WEB_SSRF_POLICY_JSON` | Built-in web tools | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | `web_fetch` SSRF 校验的 JSON 策略覆盖。 |
| `KSADK_USER_BACKEND_URL` | Hosted UI | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | hosted UI 集成使用的用户面 backend URL。 |

## 11. 可观测性

!!! new "标准 OTLP 双写"
    `setup_tracing()` 只消费标准主路 `OTEL_EXPORTER_OTLP_*` 和平台次路 `CLOUD_MONITOR_OTLP_*`。两个 exporter 共享同一批 OTel spans，不再存在 Langfuse SDK callback 通路。托管 Agent 通过 CLI 或控制台创建时默认开启；只有显式 `--no-observability` 或在控制台关闭才禁用。平台托管的 endpoint、headers 和 protocol 不应通过业务 `--env` 覆盖。

| 变量 | 作用层级 | 是否必传 | 默认值 | 别名/兼容 | 敏感 | 配置方/来源 | 是否业务自定义 | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `LANGCHAIN_TRACING_V2` | LangChain tracing | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | LangChain v2 tracing 开关。 |
| `LANGCHAIN_VERBOSE` | Runtime image | 否 | `true` | 无 | 否 | 开发者 / 平台 | 否 | 模板运行时 LangChain verbose 开关。 |
| `CLOUD_MONITOR_APP_KEY` | CloudMonitor tracing | 否 | 未设置 | 一个版本的过渡 fallback | 是 | 旧平台 Secret | 否 | 已废弃；仅当 traces 和通用 headers 变量都整体缺失时翻译为 `Ksc-Appkey`。 |
| `CLOUD_MONITOR_OTLP_ENDPOINT` | CloudMonitor tracing | 条件必传 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | CloudMonitor 通用 OTLP HTTP endpoint；未设置 traces endpoint 时会派生 `/v1/traces`。 |
| `CLOUD_MONITOR_OTLP_PROTOCOL` | CloudMonitor tracing | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | CloudMonitor 通用 OTLP 协议，当前支持 `http/protobuf`。 |
| `CLOUD_MONITOR_OTLP_HEADERS` | CloudMonitor tracing | 条件必传（与 traces headers 二选一） | 未设置 | 旧 AppKey fallback | 是 | 平台 | 否 | CloudMonitor OTLP 通用 headers，逗号分隔且 RFC 3986 encoded；必须包含 `Ksc-Appkey`。 |
| `CLOUD_MONITOR_OTLP_TRACES_ENDPOINT` | CloudMonitor tracing | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | CloudMonitor traces 专用 endpoint，优先于通用 endpoint。 |
| `CLOUD_MONITOR_OTLP_TRACES_HEADERS` | CloudMonitor tracing | 条件必传（与通用 headers 二选一） | 未设置 | 无 | 是 | 平台 | 否 | CloudMonitor traces 专用 OTLP headers，优先于通用 headers；设置后必须包含 `Ksc-Appkey`，否则 fail closed。 |
| `CLOUD_MONITOR_OTLP_TRACES_PROTOCOL` | CloudMonitor tracing | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | CloudMonitor traces 专用协议，优先于通用 protocol。 |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | OTel | 条件必传 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | 通用 OTLP HTTP backend endpoint；未设置 traces 专用 endpoint 时，KsADK 会派生 `/v1/traces`。 |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | OTel | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | 通用 OTLP 协议；KsADK 自动 HTTP exporter 当前支持 `http/protobuf`。 |
| `OTEL_EXPORTER_OTLP_HEADERS` | OTel | 否 | 未设置 | 无 | 是 | 平台 / 开发者 | 否 | 通用 OTLP headers，逗号分隔，值按 URL encoding；可能包含 `Authorization`。 |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | OTel | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | traces 专用 endpoint；设置后优先于通用 endpoint。 |
| `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL` | OTel | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | traces 专用 OTLP 协议；设置后优先于通用 protocol。 |
| `OTEL_EXPORTER_OTLP_TRACES_HEADERS` | OTel | 否 | 未设置 | 无 | 是 | 平台 / 开发者 | 否 | traces 专用 OTLP headers；设置后优先于通用 headers。 |
| `OTEL_SERVICE_NAME` | OTel | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | service name。 |
| `OTEL_RESOURCE_ATTRIBUTES` | OTel | 否 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | resource attributes。 |
| `KSADK_OTLP_MAX_EXPORT_BATCH_SIZE` | OTel | 否 | `64` | 无 | 否 | 平台 / 开发者 | 否 | OTLP 单次 export 最大 span 数，用于避免 collector 请求过大。 |

## 12. Hermes 和 OpenClaw 常见运行时变量

Hermes / OpenClaw 有大量镜像启动和安全策略变量，本文只列常见运行时可配置项。`*_PID`、`*_MARKER`、`*_CACHE_DIR`、`*_SPEC`、`*_PLUGIN_ID`、`*_PATCH_ROOTS`、`*_READY_STATUSES` 等主要是脚本内部状态或模板常量，未逐项列出。完整模板变量以 `agentengine-images` 仓库内 Hermes / OpenClaw / OpenClaw 用户镜像模板的 README 和 bootstrap 脚本为准（原 `deploy/hermes/`、`deploy/openclaw/`、`deploy/openclaw-user-template/` 已迁出本仓库）。

| 变量 | 作用层级 | 是否必传 | 默认值 | 别名/兼容 | 敏感 | 配置方/来源 | 是否业务自定义 | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `HERMES_MODEL_PROVIDER` | Hermes | 否 | `custom` | 无 | 否 | 开发者 / 平台 | 否 | Hermes 模型 provider。 |
| `HERMES_CONTEXT_LENGTH` | Hermes | 否 | `OPENAI_CONTEXT_LENGTH` / `MODEL_CONTEXT_LENGTH` | 无 | 否 | 开发者 / 平台 | 否 | 上下文长度。 |
| `HERMES_COMPRESSION_MODEL` | Hermes | 否 | `OPENAI_MODEL_NAME` | 无 | 否 | 开发者 / 平台 | 否 | 压缩模型。 |
| `HERMES_COMPRESSION_BASE_URL` | Hermes | 否 | `OPENAI_BASE_URL` | 无 | 否 | 开发者 / 平台 | 否 | 压缩模型 endpoint。 |
| `HERMES_COMPRESSION_PROVIDER` | Hermes | 否 | `HERMES_MODEL_PROVIDER` | 无 | 否 | 开发者 / 平台 | 否 | 压缩模型 provider。 |
| `HERMES_COMPRESSION_CONTEXT_LENGTH` | Hermes | 否 | `HERMES_CONTEXT_LENGTH` | 无 | 否 | 开发者 / 平台 | 否 | 压缩模型上下文长度。 |
| `HERMES_COMPRESSION_TIMEOUT` | Hermes | 否 | `120` | 无 | 否 | 开发者 / 平台 | 否 | 压缩请求超时秒数。 |
| `HERMES_FALLBACK_MODEL` | Hermes | 否 | `deepseek-v4-pro` | `OPENAI_FALLBACK_MODEL_NAME` | 否 | 开发者 / 平台 | 否 | fallback 模型。 |
| `HERMES_DEFAULT_MODEL` | Hermes | 否 | `glm-5.2` | `OPENAI_MODEL_NAME` | 否 | 开发者 / 平台 | 否 | Hermes 默认模型，由模型策略 `primary` 派生。 |
| `HERMES_MODEL_CATALOG_JSON` | Hermes | 否 | 由模型策略自动生成 | 无 | 否 | 平台 / 开发者 | 否 | 覆盖 Hermes 模型 catalog；默认从 `AGENTENGINE_MODEL_POLICY_JSON` 派生，0.6.7 起输出含 `reasoning` 字段。 |
| `HERMES_FALLBACK_BASE_URL` | Hermes | 否 | `OPENAI_BASE_URL` | 无 | 否 | 开发者 / 平台 | 否 | fallback endpoint。 |
| `HERMES_FALLBACK_PROVIDER` | Hermes | 否 | `custom` | 无 | 否 | 开发者 / 平台 | 否 | fallback 模型 provider。 |
| `HERMES_HOSTED_RUNTIME` | Hermes | 否 | `1` | 无 | 否 | Runtime 镜像 / 平台 | 否 | 标识 Hermes 以 hosted runtime 模式运行。 |
| `HERMES_HOME` | Hermes | 否 | `${HERMES_STATE_DIR}` | 无 | 否 | Runtime 镜像 | 否 | Hermes 状态根目录。 |
| `HERMES_STATE_DIR` | Hermes | 否 | `${HOME}/.hermes` | 无 | 否 | Runtime 镜像 | 否 | Hermes 状态目录。 |
| `HERMES_WORKDIR` | Hermes | 否 | 镜像默认值 | 无 | 否 | Runtime 镜像 | 否 | Hermes 工作目录。 |
| `HERMES_RUN_DIR` | Hermes | 否 | `${HERMES_HOME}/run` | 无 | 否 | Runtime 镜像 | 否 | Hermes 运行时 PID/socket 目录。 |
| `HERMES_SESSION_DIR` | Hermes | 否 | `${HERMES_HOME}/sessions` | 无 | 否 | Runtime 镜像 | 否 | Hermes 会话目录。 |
| `MCPORTER_HOME` | Hermes | 否 | `${HERMES_HOME}/mcporter` | 无 | 否 | Runtime 镜像 | 否 | MCPorter 状态目录。 |
| `XDG_CONFIG_HOME` | Hermes | 否 | `${HERMES_HOME}/xdg/config` | 无 | 否 | Runtime 镜像 | 否 | XDG config 目录覆盖。 |
| `XDG_CACHE_HOME` | Hermes | 否 | `${HERMES_HOME}/xdg/cache` | 无 | 否 | Runtime 镜像 | 否 | XDG cache 目录覆盖。 |
| `XDG_STATE_HOME` | Hermes | 否 | `${HERMES_HOME}/xdg/state` | 无 | 否 | Runtime 镜像 | 否 | XDG state 目录覆盖。 |
| `AGENT_BROWSER_HOME` | Hermes browser | 否 | `/usr/local/lib/node_modules/agent-browser` | 无 | 否 | Runtime 镜像 | 否 | browser agent 安装目录。 |
| `AGENT_BROWSER_EXECUTABLE_PATH` | Hermes/OpenClaw browser | 否 | `/usr/bin/chromium` 或自动探测 | `OPENCLAW_BROWSER_EXECUTABLE_PATH` | 否 | Runtime 镜像 / 开发者 | 否 | 浏览器可执行文件路径覆盖。 |
| `AGENT_BROWSER_STATE_DIR` | Hermes browser | 否 | `${HERMES_HOME}/browser` | 无 | 否 | Runtime 镜像 | 否 | browser agent 状态目录。 |
| `AGENT_BROWSER_RUN_DIR` | Hermes browser | 否 | `${AGENT_BROWSER_STATE_DIR}/run` | 无 | 否 | Runtime 镜像 | 否 | browser agent 运行目录。 |
| `AGENT_BROWSER_SESSION_DIR` | Hermes browser | 否 | `${AGENT_BROWSER_STATE_DIR}/sessions` | 无 | 否 | Runtime 镜像 | 否 | browser agent 会话目录。 |
| `AGENT_BROWSER_SOCKET_DIR` | Hermes browser | 否 | `${AGENT_BROWSER_RUN_DIR}` | 无 | 否 | Runtime 镜像 | 否 | browser agent socket 目录。 |
| `AGENT_BROWSER_ARTIFACTS_DIR` | Hermes browser | 否 | `${AGENT_BROWSER_STATE_DIR}/artifacts` | 无 | 否 | Runtime 镜像 | 否 | browser agent 产物目录。 |
| `AGENT_BROWSER_LOG_DIR` | Hermes browser | 否 | `${AGENT_BROWSER_STATE_DIR}/logs` | 无 | 否 | Runtime 镜像 | 否 | browser agent 日志目录。 |
| `API_SERVER_ENABLED` | Hermes API server | 否 | `true` | 无 | 否 | Runtime 镜像 / 开发者 | 否 | Hermes 内置 API server 开关。 |
| `API_SERVER_HOST` | Hermes API server | 否 | `127.0.0.1` | 无 | 否 | Runtime 镜像 / 开发者 | 否 | Hermes 内置 API server host。 |
| `API_SERVER_PORT` | Hermes API server | 否 | `8642` | 无 | 否 | Runtime 镜像 / 开发者 | 否 | Hermes 内置 API server port。 |
| `API_SERVER_KEY` | Hermes API server | 条件必传 | 未设置 | `HERMES_API_SERVER_KEY` | 是 | Secret | 否 | Hermes API server 鉴权 key。 |
| `TAVILY_API_KEY` | Hermes / OpenClaw web search | 条件必传 | 未设置 | `OPENCLAW_TAVILY_API_KEY` | 是 | Secret | 否 | Tavily 搜索 key。 |
| `FIRECRAWL_API_KEY` | Hermes web/search skill | 条件必传 | 未设置 | 无 | 是 | Secret | 否 | bundled web/search skill 使用 Firecrawl 时需要。 |
| `EXA_API_KEY` | Hermes web/search skill | 条件必传 | 未设置 | 无 | 是 | Secret | 否 | bundled web/search skill 使用 Exa 时需要。 |
| `PARALLEL_API_KEY` | Hermes web/search skill | 条件必传 | 未设置 | 无 | 是 | Secret | 否 | bundled web/search skill 使用 Parallel 时需要。 |
| `BROWSERBASE_API_KEY` | Hermes browser skill | 条件必传 | 未设置 | 无 | 是 | Secret | 否 | browser skill 使用 Browserbase 时需要。 |
| `BROWSER_USE_API_KEY` | Hermes browser skill | 条件必传 | 未设置 | 无 | 是 | Secret | 否 | browser-use 云服务模式需要。 |
| `CAMOFOX_URL` | Hermes browser skill | 条件必传 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | browser skill 使用 Camofox 服务时的 endpoint。 |
| `KDOCS_OPEN_BROWSER` | Hermes kdocs skill | 否 | `0` | 无 | 否 | 开发者 | 否 | kdocs token 获取脚本是否自动打开浏览器。 |
| `HERMES_DASHBOARD_HOST` | Hermes | 否 | `127.0.0.1` | 无 | 否 | Runtime 镜像 / 开发者 | 否 | Dashboard 监听 host。 |
| `HERMES_DASHBOARD_PORT` | Hermes | 否 | `9119` | 无 | 否 | Runtime 镜像 / 开发者 | 否 | Dashboard 端口。 |
| `HERMES_UI_LOCALE` | Hermes | 否 | `zh` | `LANG`、`LC_ALL` | 否 | Runtime 镜像 / 开发者 | 否 | UI 语言。 |
| `HERMES_API_SERVER_KEY` | Hermes CLI | 条件必传 | 未设置 | `API_SERVER_KEY` | 是 | Secret | 否 | Hermes API server 鉴权 key。 |
| `HERMES_IMAGE` | Hermes CLI | 否 | CLI 内置镜像 | `HERMES_DOCKER_IMAGE` | 否 | 开发者 / CI | 否 | Hermes 镜像覆盖。 |
| `HERMES_RESOURCE` | Hermes CLI | 否 | 未设置 | 无 | 否 | 开发者 / 平台 | 否 | Hermes 资源规格覆盖。 |
| `OPENCLAW_GATEWAY_AUTH_MODE` | OpenClaw | 条件必传 | 模板默认值 | 无 | 否 | 平台 / 开发者 | 否 | Gateway 鉴权模式。 |
| `OPENCLAW_GATEWAY_TOKEN` | OpenClaw | 条件必传 | 未设置 | 无 | 是 | Secret | 否 | token 模式鉴权 token。 |
| `OPENCLAW_GATEWAY_PASSWORD` | OpenClaw | 条件必传 | 未设置 | 无 | 是 | Secret | 否 | password 模式鉴权密码。 |
| `OPENCLAW_GATEWAY_PORT` | OpenClaw | 否 | 模板默认值 | 无 | 否 | Runtime 镜像 / 平台 | 否 | Gateway 端口。 |
| `OPENCLAW_GATEWAY_BIND` | OpenClaw | 否 | `lan` | 无 | 否 | Runtime 镜像 / 平台 | 否 | gateway 绑定模式。 |
| `OPENCLAW_GATEWAY_TRUSTED_PROXY_USER_HEADER` | OpenClaw | 条件必传 | 模板默认值 | `OPENCLAW_TRUSTED_PROXY_USER_HEADER` | 否 | 平台 | 否 | trusted-proxy 用户 header。 |
| `OPENCLAW_TRUSTED_PROXIES` | OpenClaw | 否 | 模板默认值 | 无 | 否 | 平台 | 否 | trusted-proxy 允许代理列表。 |
| `OPENCLAW_INTERNAL_TRUSTED_PROXY_USER` | OpenClaw | 否 | `openclaw-backend` | 无 | 否 | Runtime 镜像 / 平台 | 否 | 内部 loopback 请求用户。 |
| `OPENCLAW_INTERNAL_TRUSTED_PROXY_USER_HEADER` | OpenClaw | 否 | `OPENCLAW_TRUSTED_PROXY_USER_HEADER` | 无 | 否 | Runtime 镜像 / 平台 | 否 | 内部 loopback 用户 header。 |
| `OPENCLAW_ALLOWED_ORIGINS` | OpenClaw | 否 | 模板默认值 | 无 | 否 | 平台 / 开发者 | 否 | CORS allowed origins，支持列表/JSON。 |
| `OPENCLAW_ALLOW_INSECURE_AUTH` | OpenClaw | 否 | `false` | 无 | 否 | 开发者 / 测试 | 否 | 允许不安全鉴权配置，生产不要开启。 |
| `OPENCLAW_DISABLE_DEVICE_AUTH` | OpenClaw | 否 | `false` | 无 | 否 | 开发者 / 测试 | 否 | 禁用设备鉴权。 |
| `OPENCLAW_MODEL_API_KEY` | OpenClaw | 条件必传 | 未设置 | `OPENAI_API_KEY` / `MODEL_API_KEY` | 是 | Secret | 否 | OpenClaw 模型 API key。 |
| `OPENCLAW_MODEL_BASE_URL` | OpenClaw | 条件必传 | 未设置 | `OPENAI_BASE_URL` / `MODEL_API_BASE` | 否 | 平台 / 开发者 | 否 | OpenClaw 模型 endpoint。 |
| `OPENCLAW_DEFAULT_MODEL` | OpenClaw | 否 | `glm-5.2` | `OPENAI_MODEL_NAME` / `MODEL_NAME` | 否 | 平台 / 开发者 | 否 | OpenClaw 默认模型，由模型策略 `primary` 派生。 |
| `OPENCLAW_FALLBACK_MODEL` | OpenClaw | 否 | `deepseek-v4-pro` | 无 | 否 | 平台 / 开发者 | 否 | OpenClaw fallback 模型，由模型策略 `fallback` 派生。 |
| `OPENCLAW_IMAGE_MODEL` | OpenClaw | 否 | `kimi-k2.7-code` | 无 | 否 | 平台 / 开发者 | 否 | OpenClaw 多模态/图像模型，由模型策略 `multimodal` 派生。 |
| `OPENCLAW_MODEL_PROVIDER_ID` | OpenClaw | 否 | `ksyun` | 无 | 否 | 平台 / 开发者 | 否 | OpenClaw 模型 provider id。 |
| `OPENCLAW_MODEL_API` | OpenClaw | 否 | `openai-completions` | 无 | 否 | 平台 / 开发者 | 否 | OpenClaw 模型 API 类型。 |
| `OPENCLAW_MODEL_CATALOG_JSON` | OpenClaw | 否 | 由模型策略自动生成 | 无 | 否 | 平台 / 开发者 | 否 | 覆盖模型 catalog；默认从 `AGENTENGINE_MODEL_POLICY_JSON` 派生，0.6.7 起输出含 `reasoning` 字段。 |
| `OPENCLAW_MODEL_ALLOWLIST` | OpenClaw | 否 | 未设置 | `AGENTENGINE_MODEL_ALLOWLIST` | 否 | 平台 / 开发者 | 否 | OpenClaw 模型白名单。 |
| `OPENCLAW_MODEL_API_KEY_SECRET_SOURCE` | OpenClaw | 否 | 模板默认值 | 无 | 否 | 平台 | 否 | 模型 API key secret 来源，例如 env/file。 |
| `OPENCLAW_MODEL_API_KEY_SECRET_PROVIDER` | OpenClaw | 否 | 模板默认值 | 无 | 否 | 平台 | 否 | 模型 API key secret provider 标识。 |
| `OPENCLAW_MODEL_API_KEY_SECRET_ID` | OpenClaw / safe exec | 条件必传 | 未设置 | 无 | 是 | Secret 配置 | 否 | file/secret-provider 模式下的模型或 web-search key 引用 ID。 |
| `OPENCLAW_MODEL_API_KEY_SECRET_FILE_PATH` | OpenClaw | 条件必传 | 模板默认值 | 无 | 是 | Secret 挂载 | 否 | file secret 模式下的 key 文件路径。 |
| `OPENCLAW_BROWSER_ENABLED` | OpenClaw | 否 | 安全策略决定 | 无 | 否 | 平台 / 开发者 | 否 | 是否启用浏览器能力。 |
| `OPENCLAW_BROWSER_NO_SANDBOX` | OpenClaw | 否 | `true` | 无 | 否 | Runtime 镜像 / 平台 | 否 | Chromium no-sandbox 开关。 |
| `OPENCLAW_BROWSER_HEADLESS` | OpenClaw | 否 | `true` | 无 | 否 | Runtime 镜像 / 平台 | 否 | 浏览器 headless 开关。 |
| `OPENCLAW_BROWSER_EXECUTABLE_PATH` | OpenClaw | 否 | 自动探测 | `OPENCLAW_BROWSER_EXECUTABLE` | 否 | Runtime 镜像 / 平台 | 否 | 浏览器可执行文件路径。 |
| `OPENCLAW_BROWSER_SSRF_POLICY_JSON` | OpenClaw | 否 | 模板默认策略 | 无 | 否 | 平台 / 开发者 | 否 | 浏览器 SSRF 策略 JSON。 |
| `OPENCLAW_WEB_FETCH_ENABLED` | OpenClaw | 否 | 模板默认值 | 无 | 否 | 平台 / 开发者 | 否 | web fetch 能力开关。 |
| `OPENCLAW_WEB_SEARCH_PROVIDER` | OpenClaw | 否 | 模板默认值 | 无 | 否 | 平台 / 开发者 | 否 | web search provider。 |
| `OPENCLAW_WEB_SEARCH_BASE_URL` | OpenClaw | 条件必传 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | web search endpoint。 |
| `OPENCLAW_WEB_SEARCH_MODEL` | OpenClaw | 条件必传 | 未设置 | 无 | 否 | 平台 / 开发者 | 否 | web search 模型名。 |
| `OPENCLAW_WEB_SEARCH_API_KEY` | OpenClaw | 条件必传 | 未设置 | 无 | 是 | Secret | 否 | web search API key。 |
| `OPENCLAW_WEB_SEARCH_API_KEY_SECRET_SOURCE` | OpenClaw | 否 | 模板默认值 | 无 | 否 | 平台 | 否 | web search key secret 来源。 |
| `OPENCLAW_WEB_SEARCH_API_KEY_SECRET_PROVIDER` | OpenClaw | 否 | 模板默认值 | 无 | 否 | 平台 | 否 | web search key secret provider 标识。 |
| `OPENCLAW_WEB_SEARCH_API_KEY_SECRET_ID` | OpenClaw | 条件必传 | 未设置 | 无 | 是 | Secret 配置 | 否 | web search key 引用 ID。 |
| `OPENCLAW_TAVILY_API_KEY` | OpenClaw web search | 条件必传 | 未设置 | `TAVILY_API_KEY` | 是 | Secret | 否 | OpenClaw Tavily 搜索 key。 |
| `OPENCLAW_WEB_SAFE_SEARCH_MODE` | OpenClaw safe exec | 否 | `bing` | 无 | 否 | 平台 / 开发者 | 否 | safe web search 模式，支持默认 Bing RSS 或模型搜索。 |
| `OPENCLAW_WEB_SAFE_SEARCH_MODEL` | OpenClaw safe exec | 条件必传 | 未设置 | `OPENCLAW_WEB_SEARCH_MODEL` / 默认模型 | 否 | 平台 / 开发者 | 否 | safe web search 模型名覆盖。 |
| `OPENCLAW_WEB_SAFE_SEARCH_BASE_URL` | OpenClaw safe exec | 条件必传 | 未设置 | `OPENCLAW_WEB_SEARCH_BASE_URL` / 模型 base url | 否 | 平台 / 开发者 | 否 | safe web search 模型 endpoint。 |
| `OPENCLAW_WEB_SAFE_SEARCH_API` | OpenClaw safe exec | 否 | `OPENCLAW_MODEL_API` 或 `openai-completions` | 无 | 否 | 平台 / 开发者 | 否 | safe web search 模型 API 类型。 |
| `OPENCLAW_WEB_SAFE_SEARCH_API_KEY` | OpenClaw safe exec | 条件必传 | 模型 key fallback | 无 | 是 | Secret | 否 | safe web search 专用 API key。 |
| `OPENCLAW_WEB_SAFE_SEARCH_SECRET_SOURCE` | OpenClaw safe exec | 否 | `OPENCLAW_MODEL_API_KEY_SECRET_SOURCE` | 无 | 否 | 平台 | 否 | safe web search key secret 来源。 |
| `OPENCLAW_WEB_SAFE_SEARCH_SECRET_FILE_PATH` | OpenClaw safe exec | 条件必传 | 未设置 | 无 | 是 | Secret 挂载 | 否 | safe web search file secret 路径。 |
| `OPENCLAW_WEB_SAFE_SEARCH_SECRET_ID` | OpenClaw safe exec | 条件必传 | 未设置 | 无 | 是 | Secret 配置 | 否 | safe web search key 引用 ID。 |
| `OPENCLAW_WEB_SAFE_SEARCH_ENDPOINT` | OpenClaw safe exec | 否 | `https://cn.bing.com/search?format=rss&q={query}` | 无 | 否 | 平台 / 开发者 | 否 | safe web search HTTP endpoint。 |
| `OPENCLAW_WEB_SAFE_READER_ENDPOINT` | OpenClaw safe exec | 否 | `https://r.jina.ai/` | 无 | 否 | 平台 / 开发者 | 否 | safe web reader endpoint。 |
| `OPENCLAW_WEB_SAFE_UNRESTRICTED` | OpenClaw safe exec | 否 | `false` | `OPENCLAW_EXEC_UNSAFE_MODE` 派生 | 否 | 开发者 / 测试 | 否 | 放宽 safe web SSRF 限制，生产不要开启。 |
| `OPENCLAW_WORKSPACE_FILES_ENABLED` | OpenClaw | 否 | 模板默认值 | `KSADK_WORKSPACE_FILES_ENABLED` | 否 | Runtime 镜像 / 平台 | 否 | workspace files 服务开关。 |
| `OPENCLAW_WORKSPACE_DIR` | OpenClaw | 否 | 模板默认值 | `KSADK_WORKSPACE_ROOT` | 否 | Runtime 镜像 / 平台 | 否 | workspace 目录。 |
| `OPENCLAW_WORKSPACE_FILES_PORT` | OpenClaw workspace files | 否 | 模板默认值 | 无 | 否 | Runtime 镜像 / 平台 | 否 | workspace files 服务端口。 |
| `OPENCLAW_WORKSPACE_FILES_PROXY_URL` | OpenClaw workspace files | 否 | 未设置 | 无 | 否 | Runtime 镜像 / 平台 | 否 | workspace files 代理地址。 |
| `OPENCLAW_PRESET_SKILLS_DIR` | OpenClaw bootstrap | 否 | `/opt/openclaw/preset-skills` | 无 | 否 | Runtime 镜像 / 平台 | 否 | 预置 skills 目录。 |
| `OPENCLAW_DEFAULT_EXTENSIONS_DIR` | OpenClaw bootstrap | 否 | `/opt/openclaw/default-extensions` | 无 | 否 | Runtime 镜像 / 平台 | 否 | 默认 extensions 目录。 |
| `OPENCLAW_GATEWAY_INTERNAL_HOST` | OpenClaw runtime proxy | 否 | `127.0.0.1` | 无 | 否 | Runtime 镜像 / 平台 | 否 | runtime proxy 连接内部 gateway 的 host。 |
| `OPENCLAW_GATEWAY_INTERNAL_PORT` | OpenClaw runtime proxy | 否 | `18080` | 无 | 否 | Runtime 镜像 / 平台 | 否 | runtime proxy 连接内部 gateway 的端口。 |
| `OPENCLAW_GATEWAY_PROXY_BASE_URL` | OpenClaw runtime proxy | 否 | 自动生成 | 无 | 否 | Runtime 镜像 / 平台 | 否 | runtime proxy HTTP base url 覆盖。 |
| `OPENCLAW_GATEWAY_PROXY_WS_URL` | OpenClaw runtime proxy | 否 | 自动生成 | 无 | 否 | Runtime 镜像 / 平台 | 否 | runtime proxy WebSocket url 覆盖。 |
| `OPENCLAW_GATEWAY_HANDOFF_GRACE_SECONDS` | OpenClaw gateway supervisor | 否 | `5` | 无 | 否 | Runtime 镜像 / 平台 | 否 | gateway handoff 等待秒数。 |
| `OPENCLAW_GATEWAY_LOCAL_RESTART_MAX` | OpenClaw gateway supervisor | 否 | `3` | 无 | 否 | Runtime 镜像 / 平台 | 否 | gateway 本地重启最大次数。 |
| `OPENCLAW_GATEWAY_LOCAL_RESTART_WINDOW_SECONDS` | OpenClaw gateway supervisor | 否 | `120` | 无 | 否 | Runtime 镜像 / 平台 | 否 | gateway 本地重启计数窗口。 |
| `OPENCLAW_GATEWAY_LOCAL_RESTART_BACKOFF_SECONDS` | OpenClaw gateway supervisor | 否 | `1` | 无 | 否 | Runtime 镜像 / 平台 | 否 | gateway 本地重启退避秒数。 |
| `OPENCLAW_EXEC_STRICT_MODE` | OpenClaw | 否 | `false` | `OPENCLAW_EXEC_SAFE_MODE` | 否 | 平台 / 开发者 | 否 | 收紧 exec/fs 策略。 |
| `OPENCLAW_EXEC_HOST` | OpenClaw | 否 | `gateway` | 无 | 否 | 平台 / 开发者 | 否 | exec tool host 策略。 |
| `OPENCLAW_EXEC_SECURITY` | OpenClaw | 否 | `full` 或 profile 默认 | 无 | 否 | 平台 / 开发者 | 否 | exec 安全级别：`full/allowlist/deny` 等。 |
| `OPENCLAW_EXEC_ASK` | OpenClaw | 否 | `off` | 无 | 否 | 平台 / 开发者 | 否 | exec 询问策略。 |
| `OPENCLAW_EXEC_ASK_FALLBACK` | OpenClaw | 否 | profile 默认 | 无 | 否 | 平台 / 开发者 | 否 | 询问失败时的 fallback 策略。 |
| `OPENCLAW_EXEC_AUTO_ALLOW_SKILLS` | OpenClaw | 否 | `false` | 无 | 否 | 平台 / 开发者 | 否 | 是否自动允许预置 skill 调用 exec。 |
| `OPENCLAW_EXEC_DEFAULT_ALLOWLIST_ENABLED` | OpenClaw | 否 | profile 默认 | 无 | 否 | 平台 / 开发者 | 否 | 是否启用默认 exec allowlist。 |
| `OPENCLAW_EXEC_ALLOWLIST` | OpenClaw | 否 | 未设置 | `OPENCLAW_EXEC_DEFAULT_ALLOWLIST` | 否 | 平台 / 开发者 | 否 | exec allowlist 覆盖。 |
| `OPENCLAW_FS_WORKSPACE_ONLY` | OpenClaw | 否 | profile 默认 | 无 | 否 | 平台 / 开发者 | 否 | 文件系统访问限制到 workspace。 |
| `OPENCLAW_ELEVATED_ENABLED` | OpenClaw | 否 | `false` | 无 | 否 | 平台 / 开发者 | 否 | elevated tool 开关。 |
| `OPENCLAW_PRESET_SKILLS_ALLOWLIST` | OpenClaw | 否 | 模板默认值 | 无 | 否 | Runtime 镜像 / 平台 | 否 | 预置 skills allowlist。 |
| `OPENCLAW_PRESET_PLUGINS_ALLOWLIST` | OpenClaw | 否 | 模板默认值 | 无 | 否 | Runtime 镜像 / 平台 | 否 | 预置 plugins allowlist。 |
| `OPENCLAW_RUNTIME_PROXY_ENABLED` | OpenClaw | 否 | 模板默认值 | 无 | 否 | Runtime 镜像 / 平台 | 否 | runtime proxy 开关。 |
| `OPENCLAW_RESPONSES_API_ENABLED` | OpenClaw | 否 | 模板默认值 | 无 | 否 | 平台 / 开发者 | 否 | Responses API 兼容入口开关。 |
| `OPENCLAW_THINKING_DEFAULT` | OpenClaw | 否 | `off` | 无 | 否 | 平台 / 开发者 | 否 | 默认 thinking effort。 |
| `OPENCLAW_VERBOSE_DEFAULT` | OpenClaw | 否 | `off` | 无 | 否 | 平台 / 开发者 | 否 | 默认 verbose 行为。 |
| `OPENCLAW_TYPING_MODE` | OpenClaw | 否 | `instant` | 无 | 否 | 平台 / 开发者 | 否 | UI typing 展示模式。 |
| `OPENCLAW_UI_LOCALE` | OpenClaw | 否 | 模板默认值 | `LANG`、`LC_ALL` | 否 | Runtime 镜像 / 开发者 | 否 | OpenClaw UI 语言。 |
| `OPENCLAW_CHANNEL_BOOTSTRAP_JSON` | OpenClaw | 否 | 未设置 | 无 | 是 | 平台 Secret / 部署配置 | 否 | channel 启动配置，可能包含登录/连接 token。 |
| `OPENCLAW_CONFIG_PATCH_JSON` | OpenClaw | 否 | 未设置 | 无 | 是 | 平台 Secret / 部署配置 | 否 | openclaw 配置 patch，可能包含 secret。 |
| `OPENCLAW_BOOTSTRAP_ONLY` | OpenClaw | 否 | `false` | 无 | 否 | Runtime 镜像 / 开发者 | 否 | 只执行 bootstrap，不启动 gateway。 |
| `OPENCLAW_STATE_DIR` | OpenClaw | 否 | `/home/node/.openclaw` | 无 | 否 | Runtime 镜像 | 否 | OpenClaw 状态目录。 |
| `OPENCLAW_TEMPLATE_DIR` | OpenClaw user template | 否 | `/opt/openclaw-template` | 无 | 否 | Runtime 镜像 | 否 | user template 根目录。 |
| `OPENCLAW_TEMPLATE_ENV_STRICT` | OpenClaw user template | 否 | `1` | 无 | 否 | Runtime 镜像 / 开发者 | 否 | user bootstrap 是否严格校验环境变量。 |
| `OPENCLAW_IMAGE` | OpenClaw CLI | 否 | CLI 内置镜像 | `OPENCLAW_DOCKER_IMAGE` | 否 | 开发者 / CI | 否 | OpenClaw 镜像覆盖。 |
| `OPENCLAW_RESOURCE` | OpenClaw CLI | 否 | CLI 默认规格 | 无 | 否 | 开发者 / 平台 | 否 | OpenClaw 资源规格快捷配置。 |
| `OPENCLAW_CPU` | OpenClaw CLI | 否 | CLI 默认规格 | 无 | 否 | 开发者 / 平台 | 否 | OpenClaw CPU 规格覆盖。 |
| `OPENCLAW_MEMORY` | OpenClaw CLI | 否 | CLI 默认规格 | 无 | 否 | 开发者 / 平台 | 否 | OpenClaw memory 规格覆盖。 |
| `OPENCLAW_RUNTIME_NPM_REGISTRY` | OpenClaw bootstrap | 否 | 镜像默认值 | 无 | 否 | Runtime 镜像 / 平台 | 否 | OpenClaw npm registry 覆盖。 |
| `OPENCLAW_RUNTIME_PIP_INDEX_URL` | OpenClaw bootstrap | 否 | 镜像默认值 | 无 | 否 | Runtime 镜像 / 平台 | 否 | OpenClaw pip index 覆盖。 |
| `OPENCLAW_RUNTIME_PIP_TRUSTED_HOST` | OpenClaw bootstrap | 否 | `mirrors.aliyun.com` | `PIP_TRUSTED_HOST` | 否 | Runtime 镜像 / 平台 | 否 | OpenClaw pip trusted-host 覆盖。 |
| `OPENCLAW_RUNTIME_UV_INDEX_URL` | OpenClaw bootstrap | 否 | `OPENCLAW_RUNTIME_PIP_INDEX_URL` | 无 | 否 | Runtime 镜像 / 平台 | 否 | OpenClaw uv index 覆盖。 |
| `OPENCLAW_RUNTIME_PLAYWRIGHT_DOWNLOAD_HOST` | OpenClaw bootstrap | 否 | `https://npmmirror.com/mirrors/playwright` | `PLAYWRIGHT_DOWNLOAD_HOST` | 否 | Runtime 镜像 / 平台 | 否 | Playwright 浏览器下载源覆盖。 |
| `OPENCLAW_RUNTIME_PUPPETEER_DOWNLOAD_BASE_URL` | OpenClaw bootstrap | 否 | `https://npmmirror.com/mirrors/chrome-for-testing` | `PUPPETEER_DOWNLOAD_BASE_URL` | 否 | Runtime 镜像 / 平台 | 否 | Puppeteer chrome-for-testing 下载源覆盖。 |
| `OPENCLAW_RUNTIME_PUPPETEER_DOWNLOAD_HOST` | OpenClaw bootstrap | 否 | `https://npmmirror.com/mirrors` | `PUPPETEER_DOWNLOAD_HOST` | 否 | Runtime 镜像 / 平台 | 否 | Puppeteer 下载 host 覆盖。 |
| `OPENCLAW_RUNTIME_CLAWHUB_SITE` | OpenClaw bootstrap | 否 | `https://cn.clawhub-mirror.com` | `CLAWHUB_SITE` | 否 | Runtime 镜像 / 平台 | 否 | ClawHub 站点地址覆盖。 |
| `OPENCLAW_RUNTIME_CLAWHUB_REGISTRY` | OpenClaw bootstrap | 否 | `CLAWHUB_SITE` 推导值 | `CLAWHUB_REGISTRY` | 否 | Runtime 镜像 / 平台 | 否 | ClawHub 插件仓库地址覆盖。 |
| `OPENCLAW_NPM_REGISTRY` | OpenClaw user template examples | 否 | `https://registry.npmmirror.com` | `OPENCLAW_RUNTIME_NPM_REGISTRY` | 否 | 镜像构建 / 开发者 | 否 | user template 示例中安装插件依赖的 npm registry。 |
| `PIP_TRUSTED_HOST` | Runtime image | 否 | 镜像或 bootstrap 设置 | `OPENCLAW_RUNTIME_PIP_TRUSTED_HOST` | 否 | Runtime 镜像 / 平台 | 否 | pip trusted-host。 |
| `PLAYWRIGHT_DOWNLOAD_HOST` | Runtime image | 否 | 镜像或 bootstrap 设置 | `OPENCLAW_RUNTIME_PLAYWRIGHT_DOWNLOAD_HOST` | 否 | Runtime 镜像 / 平台 | 否 | Playwright 浏览器下载源。 |
| `PUPPETEER_DOWNLOAD_BASE_URL` | Runtime image | 否 | 镜像或 bootstrap 设置 | `OPENCLAW_RUNTIME_PUPPETEER_DOWNLOAD_BASE_URL` | 否 | Runtime 镜像 / 平台 | 否 | Puppeteer 下载 base url。 |
| `PUPPETEER_DOWNLOAD_HOST` | Runtime image | 否 | 镜像或 bootstrap 设置 | `OPENCLAW_RUNTIME_PUPPETEER_DOWNLOAD_HOST` | 否 | Runtime 镜像 / 平台 | 否 | Puppeteer 下载 host。 |
| `KDOCS_TOKEN` | OpenClaw / Hermes kdocs skill | 条件必传 | 未设置 | 推荐迁移到 mcporter 配置 | 是 | 用户授权 / Secret | 否 | kdocs skill 运行态 token。Hermes 新流程优先 mcporter。 |
| `KDOCS_SKILL_REPO` | Hermes/OpenClaw image build | 否 | `https://github.com/kdocs-app/kdocs-skill.git` | 无 | 否 | 镜像构建 / 开发者 | 否 | 构建镜像时覆盖 kdocs skill 源仓库。 |
| `PLUGIN_API_KEY` | OpenClaw user template 示例 | 条件必传 | 未设置 | 无 | 是 | 业务扩展 Secret | 是 | user template 示例插件使用的业务 token，不属于 KsADK 标准契约。 |
| `DEMO_CHANNEL_API_KEY` | OpenClaw user template 示例 | 条件必传 | 未设置 | 无 | 是 | 业务扩展 Secret | 是 | user template 示例 channel 使用的业务 token，不属于 KsADK 标准契约。 |

## 13. 内部常量和表名

这些变量名由源码作为常量导出或用于内部表名/依赖集合，一般不需要用户配置。

| 变量 | 作用层级 | 是否必传 | 默认值 | 别名/兼容 | 敏感 | 配置方/来源 | 是否业务自定义 | 说明 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `KSADK_ALLOWED_SUFFIXES` | builders | 否 | 代码常量 | 无 | 否 | SDK 内部 | 否 | 代码打包允许后缀集合。 |
| `KSADK_ATTACHMENT_RUNTIME_REQUIREMENTS` | builders | 否 | 代码常量 | 无 | 否 | SDK 内部 | 否 | 附件运行时内置依赖集合。 |
| `KSADK_ATTACHMENT_OCR_RUNTIME_REQUIREMENTS` | builders | 否 | 代码常量 | 无 | 否 | SDK 内部 | 否 | 附件 OCR 运行时内置依赖集合。 |
| `KSADK_BUILD_ENABLE_ATTACHMENT_OCR` | builders | 否 | `false` | 无 | 否 | 构建环境 / 开发者 | 否 | 是否把平台本地 OCR 依赖打进代码包。 |
| `KSADK_BUILD_ENABLE_MCP` | builders | 否 | `false` | 无 | 否 | 构建环境 / 开发者 | 否 | 强制加入 MCP adapter 构建依赖。 |
| `KSADK_BUILD_PIP_INSTALL_TIMEOUT_SECONDS` | builders | 否 | `2700` | 无 | 否 | 构建环境 / 开发者 | 否 | 源码构建时 pip install 的超时秒数。 |
| `KSADK_BUILD_ENABLE_POSTGRES_SESSION` | builders | 否 | `false` | 无 | 否 | 构建环境 / 开发者 | 否 | 强制加入 PostgreSQL session 构建依赖。 |
| `KSADK_CORE_RUNTIME_REQUIREMENTS` | builders | 否 | 代码常量 | 无 | 否 | SDK 内部 | 否 | 核心运行时内置依赖集合。 |
| `KSADK_LANGGRAPH_POSTGRES_REQUIREMENTS` | builders | 否 | 代码常量 | 无 | 否 | SDK 内部 | 否 | LangGraph PostgreSQL checkpointer 内置依赖集合。 |
| `KSADK_MCP_RUNTIME_REQUIREMENTS` | builders | 否 | 代码常量 | 无 | 否 | SDK 内部 | 否 | MCP adapter 可选运行时内置依赖集合。 |
| `KSADK_POSTGRES_SESSION_REQUIREMENTS` | builders | 否 | 代码常量 | 无 | 否 | SDK 内部 | 否 | PostgreSQL session 可选运行时内置依赖集合。 |
| `KSADK_RUNTIME_REQUIREMENTS` | builders | 否 | 代码常量 | 无 | 否 | SDK 内部 | 否 | 完整运行时内置依赖集合。 |
| `KSADK_SKILL_SERVICE` | skills | 否 | 代码调用前缀 | 无 | 否 | SDK 内部 | 否 | Skill Service AICP 连接配置前缀，用于解析 `KSADK_SKILL_SERVICE_ENDPOINT` / `KSADK_SKILL_SERVICE_SCHEME` / `KSADK_SKILL_SERVICE_REGION`；一般不需要用户单独设置。 |
| `KSADK_EVENTS_TABLE` | sessions | 否 | `ksadk_events` | 无 | 否 | SDK 内部 | 否 | 本地 SQLite events 表名。 |
| `KSADK_SESSIONS_TABLE` | sessions | 否 | `ksadk_sessions` | 无 | 否 | SDK 内部 | 否 | 本地 SQLite sessions 表名。 |
| `KSADK_STATES_TABLE` | sessions | 否 | `ksadk_states` | 无 | 否 | SDK 内部 | 否 | 本地 SQLite states 表名。 |
| `KSADK_PG_EVENTS_TABLE` | sessions | 否 | `ksadk_events` | 无 | 否 | SDK 内部 | 否 | PostgreSQL events 表名。 |
| `KSADK_PG_SESSIONS_TABLE` | sessions | 否 | `ksadk_sessions` | 无 | 否 | SDK 内部 | 否 | PostgreSQL sessions 表名。 |
| `KSADK_PG_STATES_TABLE` | sessions | 否 | `ksadk_states` | 无 | 否 | SDK 内部 | 否 | PostgreSQL states 表名。 |
| `KSADK_UPDATED_AT` | configs | 否 | 写入部署环境时生成 | 无 | 否 | SDK 内部 | 否 | serverless 部署更新触发时间戳。 |
| `KSADK_VERSION` | configs | 否 | 代码常量 | 无 | 否 | SDK 内部 | 否 | SDK version 导出名。 |

## 14. 兼容、历史和不推荐变量

| 变量 | 状态 | 替代变量 | 说明 |
| --- | --- | --- | --- |
| `KSADK_ENABLE_SANDBOX_TOOLS` | master 旧 sandbox tools 开关，当前 Skill Runtime 重构后不再推荐 | `KSADK_SKILLS_MODE` + `KSADK_SKILL_RUNTIME_BACKEND` | master 分支仍存在。新实现不再默认注入 `execute_python/execute_bash/execute_javascript`。 |
| `KSADK_SANDBOX_TOOL_ID` | 早期 Skills 草案变量，不作为当前契约 | `KSADK_SANDBOX_TEMPLATE_ID` | 只保留在历史设计草案中。 |
| `KSADK_SANDBOX_HOST` | 早期/草案变量，不作为当前实现契约 | `E2B_API_URL` 或未来 provider endpoint | 当前通用 sandbox E2B backend 不读取。 |
| `KSADK_SANDBOX_REGION` | 早期/草案变量，不作为当前实现契约 | `KSADK_SANDBOX_TYPE` / provider 自身 region | 当前通用 sandbox E2B backend 不读取。 |
| `KSADK_SKILLS_DIR` | 早期/草案变量，不作为当前实现契约 | `KSADK_LOCAL_SKILLS_DIR` 或 `KSADK_SKILL_CACHE_DIR` | 当前 Runner/agent 不读取。 |
| `KSADK_SKILL_RUNTIME_ENDPOINT` | 早期/草案变量，不作为当前实现契约 | `E2B_API_URL` | E2B SDK 使用原生变量。 |
| `KSADK_SKILL_RUNTIME_API_KEY` | 早期/草案变量，不作为当前实现契约 | `E2B_API_KEY` | E2B SDK 使用原生变量。 |
| `KSADK_SKILL_RUNTIME_REGION` | 早期/草案变量，不作为当前实现契约 | 无 | 当前 E2B backend 不读取。 |
| `KSADK_SKILL_RUNTIME_TEMPLATE_ID` | 兼容变量 | `KSADK_SANDBOX_TEMPLATE_ID` | 仍可用，但新部署优先通用 sandbox 变量。 |
| `KSADK_SKILL_RUNTIME_ALLOW_INTERNET_ACCESS` | 兼容变量 | `KSADK_SANDBOX_ALLOW_INTERNET_ACCESS` | 通用 sandbox 变量优先。 |
| `KSADK_STM_*` | 旧短期记忆变量 | `KSADK_SESSION_*` | 仍作为 fallback。 |
| `AGENTENGINE_SESSION_BACKEND` / `AGENTENGINE_TENANT_ID` / `AGENTENGINE_WORKSPACE_ID` | 平台兼容变量 | `KSADK_SESSION_BACKEND` / `KSADK_TENANT_ID` / `KSADK_WORKSPACE_ID` | 仍作为 fallback。 |
| `OPENAI_API_BASE` | OpenAI 旧变量 | `OPENAI_BASE_URL` | 仍作为兼容。 |
| `MODEL_NAME` | 旧模型名变量 | `OPENAI_MODEL_NAME` | 仍作为兼容。 |
| `MODEL_API_KEY` / `MODEL_API_BASE` | OpenClaw/模型兼容变量 | `OPENAI_API_KEY` / `OPENAI_BASE_URL` 或 OpenClaw 专用变量 | 按运行时模板选择。 |
| `LLM_API_KEY` / `LLM_API_BASE` / `LLM_MODEL` | Serverless/OpenClaw 兼容变量 | `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL_NAME` | 仍作为 fallback。 |
| `KINGSOFT_DOCS_TOKEN` | Hermes kdocs 旧变量，不推荐 | mcporter 内的 kdocs token | 只允许一次性迁移到 mcporter，不再建议写入环境变量或 `.env`。 |

## 15. 业务自定义变量边界

| 类型 | 是否业务自定义 | 是否写入本文 | 说明 |
| --- | --- | --- | --- |
| 业务代码读取的变量，例如 `APP_ENV`、`DATABASE_URL`、`REDIS_URL`、`MY_SERVICE_TOKEN` | 是 | 否 | 由业务方自己定义，KsADK 不做含义约束。 |
| Agent 依赖的第三方工具变量，例如某业务 API token | 是 | 否 | 可以通过部署环境注入，但不属于 KsADK 标准契约。 |
| SDK/镜像内置扩展读取的第三方 token，例如 `TAVILY_API_KEY`、`FIRECRAWL_API_KEY`、`MEM0_API_KEY` | 否 | 部分写入 | 只有被 KsADK runtime、Hermes/OpenClaw 模板或内置 skill 明确读取的变量才列入本文。 |
| 平台或 SDK 读取的变量，例如 `KSADK_*`、`KSYUN_*`、`E2B_*`、`OPENAI_*`、`OTEL_*` | 否 | 是 | 本文维护常见和核心变量。 |
| 镜像模板内部变量，例如大量 `OPENCLAW_*` / `HERMES_*` 高级开关 | 否 | 部分写入 | 本文只列常见运行时可配置项，完整列表以对应模板 README/bootstrap 为准。 |

## 16. 配置建议

- 新部署优先使用通用变量：`KSADK_SANDBOX_TEMPLATE_ID`、`KSADK_SANDBOX_TIMEOUT`、`KSADK_SANDBOX_ALLOW_INTERNET_ACCESS`。
- Skill Runtime 兼容变量 `KSADK_SKILL_RUNTIME_TEMPLATE_ID` 仅用于迁移期。
- E2B backend 必须使用 SDK 原生 `E2B_API_URL` / `E2B_API_KEY`。
- Secret 不要写入代码、仓库文档、测试 fixture、日志、snapshot；使用 Secret 注入。
- 平台注入 Skill Space 时优先用 `KSADK_SKILL_SPACE_IDS`，单 space 兼容才使用 `SKILL_SPACE_ID`。
- `KSYUN_ACCESS_KEY` / `KSYUN_SECRET_KEY` 是多个服务的 fallback。生产 sandbox 中建议使用更窄权限的 `KSADK_SKILL_SERVICE_ACCESS_KEY` / `KSADK_SKILL_SERVICE_SECRET_KEY`。


## 17. Teams 云端执行协同

以下变量由可信部署配置提供，不用于浏览器输入。仅设置签发者不会开启云执行；启用时地址、冻结目标、Provider 和签发者必须完整，缺少任意项会拒绝启动。云端执行状态使用原有共享 PostgreSQL。

| 变量 | 是否必传 | 配置方/来源 | 默认值与含义 |
| --- | --- | --- | --- |
| `KSADK_TEAMS_RUNTIME_SERVER_URL` | 开启云执行时必传 | 部署控制面 | Teams API 基础地址；未配置时不启用云执行。 |
| `KSADK_TEAMS_RUNTIME_TARGET` | 开启云执行时必传 | 部署控制面 | 冻结的 CloudTarget JSON；与部署和已加载构建对应。 |
| `KSADK_TEAMS_RUNTIME_PROVIDER_REF` | 开启云执行时必传 | 部署控制面 | 执行 Provider 标识，与冻结目标绑定。 |
| `KSADK_TEAMS_PERMIT_ISSUER` | 云执行必传；Studio 可选 | 可信身份配置 | Permit 的预期签发者。Studio 默认 `agentengine-server`，云执行不自动填默认值。 |
| `KSADK_TEAMS_RUNTIME_STATE_DIR` | 否 | Runtime 运维配置 | 默认 `/tmp/ksadk-teams`，存放每次执行隔离的工作区，不替代数据库中的执行权威状态。 |

这些是 SDK 标准变量，没有兼容别名，不属于业务自定义变量。身份、凭据、冻结目标与共享数据库应使用同一部署的可信配置；工作区文件目录不能充当重建或接管执行身份的依据。

### A2A Gateway 附加 CA

`KSADK_A2A_GATEWAY_CA_FILE` 可选，指定用于 A2A 数据面 HTTPS 的 PEM CA 文件。它在标准公共信任根上增加指定 CA，独立于 `KSADK_A2A_CONTROL_PLANE_CA_FILE` 指定的控制面 CA；未设置时沿用标准公共信任根。文件不可读或内容无效时启动失败，不关闭 TLS 校验，也不自动降级为 HTTP。


## 会话数据库预算与大历史读取

下列预算限制存储操作和清理阶段，不限制整个 Agent 的执行时间。各值为正有限秒数，非法值回退默认值。

| 配置 | 默认值 | 作用 |
| --- | --- | --- |
| `KSADK_DB_CONNECT_SECONDS` | 2 | connect 阶段预算 |
| `KSADK_DB_READ_ACQUIRE_SECONDS` | 3 | read acquire 阶段预算，允许 2 秒 connect 及调度余量 |
| `KSADK_DB_READ_SQL_SECONDS` | 8 | read sql 阶段预算 |
| `KSADK_DB_WRITE_ACQUIRE_SECONDS` | 3 | write acquire 阶段预算 |
| `KSADK_DB_EVENT_OBSERVE_RECOVERY_SECONDS` | 60 | 已准入 A2A 的内部事件只读恢复预算；从原游标继续，不重发任务 |
| `KSADK_DB_WRITE_SQL_SECONDS` | 15 | write sql 阶段预算 |
| `KSADK_DB_WRITE_OPERATION_SECONDS` | 30 | write operation 阶段预算 |
| `KSADK_DB_CHECKPOINT_READ_OPERATION_SECONDS` | 45 | 原生检查点整次读取，包含 saver 锁等待和至多一次瞬态纯读重试；每条 SQL 仍使用读取 SQL 预算 |
| `KSADK_DB_LOCK_SECONDS` | 2 | lock 阶段预算 |
| `KSADK_DB_CLEANUP_SECONDS` | 2 | cleanup 阶段预算 |
| `KSADK_DB_REPLAY_OPERATION_SECONDS` | 60 | replay operation 阶段预算 |
| `KSADK_DB_REPLAY_SQL_SECONDS` | 10 | replay sql 阶段预算 |
| `KSADK_HISTORY_REQUEST_SECONDS` | 15 | 元数据/历史 HTTP 总预算（正有限秒数）；启动时读取；不限制 RunAgent/SSE |
| `BUDGET_TIMEOUT` | 未设置 | 上述配置的兼容别名；显式设置标准变量时以标准变量为准 |
| `KSADK_HISTORY_INITIAL_EVENTS` | 256 | 初始投影窗口，范围 32–256 条 |
| `KSADK_HISTORY_EVENT_PAGE_BYTES` | 524288 | 原始事件 HTTP 页字节目标，范围 64 KiB～4 MiB；保留完整事实 |
| `KSADK_HISTORY_READ_CONCURRENCY` | 4 | 每进程 PG 历史传输并发，范围 1–32 |

完整 replay 使用独立预算；普通分页不会隐式恢复全部会话。数据库恢复不会覆盖尚有未持久化事件的内存会话。

历史 HTTP 预算与单次数据库读取预算独立。可信 `X-AgentEngine-Remaining-Ms` 只能缩短本地上限；公开请求不能扩大预算。调大 Runtime 历史预算时，还须协调 Server/Gateway 的上限，不能只改某一层。非法值（包括空值、零、负数、NaN、Infinity）记录警告并回退 15 秒。

默认数据库读 acquire/SQL/cleanup 为 1/5/2 秒，SDK 历史 HTTP 为 15 秒。共享历史查询跟随该 HTTP 配置，预留最多 1 秒给序列化（默认共享查询 14 秒），不再另设 2.4 秒短上限；最后一个等待者取消仍会取消并清理共享查询。断线后纯读取重试与持久化恢复探测使用 read acquire + SQL（默认 6 秒），仍受原请求截止时间约束，不再硬编码 2 秒。`KSADK_PERSISTENCE_PROBE_TIMEOUT` 默认为 5 秒，非法值回退。

`AGENT_KERNEL_LEASE_TTL_SECONDS` 的 SDK 未配置默认值为 90 秒，与平台投影默认值对齐；续租约每 30 秒一次。该设置决定所有权失效/接管时间，不是模型执行时长，也不改变 fence 校验。已有显式配置仍优先。队列默认 100、历史读并发默认 4、初始窗口 256、16 MiB 读取上限及缓存大小/TTL 保持原值。

Kernel 续聊只查询 continuation 元数据；managed A2A 的根事件按当前 run 查询。数据库超时、锁等待和瞬时连接故障使用 0.5–30 秒退避恢复，保留 fencing 和幂等命令身份。provider 启动结果不确定时先收口原 run，不重复执行外部副作用。确定性坏历史继续隔离，新命令返回 `session_quarantined`；健康信息分别提供 recovering/quarantined session 数量与 ID。

## 18. Studio Native 与 Harness 运行控制

以下变量由开发者或可信启动配置提供，均非业务自定义变量，也没有兼容别名。启动时的 Native 选择不会迁移已有会话：已有 Managed 会话继续使用其原执行引擎；Native 会话仍须遵守冻结 Build 和身份边界。

| 变量 | 是否必传 | 默认值与含义 |
| --- | --- | --- |
| `KSADK_STUDIO_NATIVE_DEFAULT` | 否 | 普通 Studio 默认 `1`；显式 Agent 选择或注入兼容执行宿主时默认 `0`。仅接受精确的 `0/1`。`1` 为新会话选择 Native，`0` 使用 Managed 兼容模式。 |
| `KSADK_STUDIO_NATIVE_AGENT_IDS` | 否 | 逗号分隔的精确 Agent ID；兼容模式下仅这些 Agent 选择 Native。未显式设置 DEFAULT 时，提供此变量会关闭普通 Native 默认选择。 |
| `KSADK_STUDIO_NATIVE_DURABLE` | 否 | 普通 Native 默认 `1`，显式兼容选择默认 `0`。仅接受 `0/1`；`1` 使用 SQLite 账本，`0` 使用进程内账本，后者不能跨进程恢复。必须同时启用 Native。 |
| `KSADK_STUDIO_TEAMS_DEFAULT` | 否 | 默认 `1`，HTTP 启动后发现 Teams 能力；`0/false/no/off` 关闭默认发现。 |
| `KSADK_HARNESS_SPEC` | Harness RPC 场景必传 | `python -m ksadk.harness.rpc` 读取的 HarnessSpec JSON 文件路径。 |
| `KSADK_MODEL_GATEWAY_METADATA_FILE` | 否 | 未设置；模型网关能力元数据文件，在实测探针前读取。文件只应包含能力元数据，不应包含密钥。 |
| `KSADK_MODEL_WIRE_API` | 否 | 默认 `chat`；直接 SDK 模型请求的协议，可选 `chat/responses`。 |
| `KSADK_MODEL_COMPAT_RULE` | 否 | 未设置；显式端点兼容规则，优先级为调用参数、此变量、按端点和模型推断。 |
| `KSADK_MODEL_REQUEST_IDLE_TIMEOUT_SECONDS` | 否 | 单次模型请求的空闲秒数；未设置时取 `min(180, max(60, run超时秒数 // 10))`，最终限制在 `1..run超时秒数`。持续输出仍受完整运行超时约束。 |
| `KSADK_REASONING_ONLY_ACTION_BUDGET_CHARS` | 否 | 默认 `8192`；工具可用时，仅输出推理而无动作的字符预算，限制在 `1024..65536`，无效值使用默认值。 |
| `KSADK_DELEGATION_DECISION_MAX_OUTPUT_TOKENS` | 否 | 默认 `2048`；Managed Harness 委派决策轮的最大输出 token，非正整数或无效值使用默认值。 |
| `KSADK_RUN_STALL_WARN_SECONDS` | 否 | 默认 `60`；Studio 连续无进展达到此秒数时记录警告，`<=0` 关闭停滞监测。 |
| `KSADK_RUN_STALL_DUMP_SECONDS` | 否 | 默认 `120`；无进展达到此秒数后按此间隔捕获诊断。 |
| `KSADK_RUN_STALL_MAX_DUMPS` | 否 | 默认 `5`；同一次持续停滞最多保留的诊断次数。 |


### Managed A2A 分阶段等待上限

| 变量 | 默认秒数 | 配置方/来源 | 用途 |
| --- | ---: | --- | --- |
| `KSADK_A2A_PREPARE_SECONDS` | 30 | 业务或部署环境，可选 | 策略核对、准备和绑定控制 RPC |
| `KSADK_A2A_CONTROL_SECONDS` | 25 | 业务或部署环境，可选 | Managed 控制面 HTTP |
| `KSADK_A2A_CONNECT_SECONDS` | 30 | 业务或部署环境，可选 | 数据流握手（含响应头），数据面 HTTP 连接 / 池 / 写入 |
| `KSADK_A2A_FIRST_EVENT_SECONDS` | 300 | 业务或部署环境，可选 | 首个远端事件 |
| `KSADK_A2A_IDLE_SECONDS` | 300 | 业务或部署环境，可选 | 远端事件间隔 |
| `KSADK_A2A_TRANSPORT_READ_SECONDS` | 300 | 业务或部署环境，可选 | 数据面 HTTP 流读取 |
| `KSADK_A2A_NATIVE_TRIGGER_SECONDS` | 15 | 业务或部署环境，可选 | 真实 LangGraph 工具身份的持久化确认 |

这些配置接受正有限秒数，非法值告警并使用默认值；没有兼容别名。每阶段仍受原始 invocation 绝对截止时间约束，不会因审批恢复或重连重置整体时间。历史 HTTP 的短请求预算不作用于远端模型生成。非 Managed 通用客户端和显式 `A2AInvocationTimeouts` 参数保留各自语义。详细分层关系、完整回放和取消语义见 [历史读取与数据库预算配置](../历史读取与数据库预算配置.md)。


### Kernel SSE 传输心跳

`KSADK_KERNEL_STREAM_HEARTBEAT_SECONDS` 默认 15 秒，为可选业务/部署环境配置，无兼容别名；必须为正有限数，非法值告警后使用默认。只发送 SSE 注释心跳，不写 session event、不产生 cursor、不修改 checkpoint。Hosted 每次心跳仍验证原许可，过期即停止，不能靠心跳延长授权。

`KSADK_HISTORY_EVENT_PAGE_BYTES`：原始事件 HTTP 页的字节目标，默认 524288，范围 65536～4194304；保留单条完整事实，按实际返回数/游标继续读取。内部查询与完整 replay 不受此分页目标影响。


`KSADK_A2A_INBOUND_ADMISSION_SECONDS` 默认 60 秒，必须为正有限值。这是接收方对同一平台 task、原消息及幂等 Kernel 命令的准入恢复总时钟；临时未就绪或丢失回执时，重新取得同一命令的 accepted/duplicate 回执，不重新发送 A2A 消息、不创建远端 task。权限、协议、目标/命令身份漂移等错误立即失败，取消传播；结果仍不确定时保留未知状态。

`KSADK_A2A_CHECKPOINT_READY_SECONDS` 默认 45 秒。在发布 A2A 审批/输入等待前，等同一次 native checkpoint 后台写入完成并出现可恢复的 pending state，只读轮询、不执行图或工具；不可恢复错误立即失败，取消传播。到期仍明确拒绝，不凭空宣称持久化成功。

`KSADK_A2A_INVOCATION_SECONDS` 默认 600 秒，统一用于 LangGraph、ADK 与 Codex 托管调用的整次 invocation；显式 RemoteAgentSpec.timeout_seconds 优先。准入、检查点准备及网络各阶段消耗同一次剩余时间，恢复旧调用不会刷新原 deadline。首事件/空闲仍默认 300 秒，不修改授权 TTL。该总期限适用于长工具研究，不用于历史 HTTP 读取。

## 0.8.8 Harness 服务与聊天传输

| 变量 | 说明 |
| --- | --- |
| `KSADK_CHAT_PREFERRED_TRANSPORT` | `ag-ui` / `responses`：优先选择可用的聊天传输，其他端点继续可用。 |
| `KSADK_HARNESS_SERVICE_URL` | 显式指定外部 Harness 服务地址；不设置时沿用现有运行路径。 |
| `KSADK_HARNESS_SERVICE_TOKEN` | 服务访问凭据，必须通过私密环境注入。 |
| `KSADK_HARNESS_SERVICE_WORKSPACE` | 已存在的本地工作区绝对路径，用于服务适配器挂载。 |
| `KSADK_HARNESS_SERVICE_CA_FILE` | 验证服务 TLS 证书所需的可信 CA 文件。 |
| `KSADK_HARNESS_SERVICE_DURABLE_APPROVALS` | 仅服务支持持久化审批协议时设置 `1`，默认关闭。 |
