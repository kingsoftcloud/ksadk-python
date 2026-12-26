# 更新日志

本文件记录 **KsADK Agent Runtime Platform** 的重要变更。

格式参考 [Keep a Changelog](https://keepachangelog.com/en/1.0.0/)，
版本遵循 [Semantic Versioning](https://semver.org/spec/v2.0.0.html)。

版本节记录变更范围；实际发布状态与日期以 GitHub Release 和 PyPI 记录为准，候选条目不代表制品已公开发布。


## [未发布]

## [0.9.0]

### 自定义 Agent 与迁移

- 最低 Python 版本保持 3.12。主发行包和兼容发行包使用同一套运行代码，继续支持 LangGraph、Google ADK、LangChain 和 DeepAgents。
- Studio 已独立交付。两套 CLI 的 `studio` 命令仅提示官网下载地址，不迁移或清理旧工作区。移除桌面应用、DSH、Codex、插件管理和 Harness/Teams 产品入口，保留 Hermes 和 OpenClaw 的构建部署兼容。
- 本地 ACP 可通过 `ksadk[acp]` 选装。在 POSIX 系统上用 `python -m ksadk.acp ./my_agent` 运行受信任的 LangGraph 项目。
- 切换版本前先排空运行、审批、表单和授权回调。保留一致的历史与检查点备份，避免旧进程接管新版本的在途任务。

### 会话、工具与附件

- 统一 RunAgent、AG-UI 和 Kernel 新聊天的 LangGraph 输入。保留字符串 `payload["input"]`，分段和本轮附件分别通过 `input_parts`、`current_attachments` 和 `current_attachment_results` 读取。审批和表单按原恢复流程处理。
- 改进历史分页、思考内容读取、工具卡片顺序及检查点恢复。提供与配套 Web 和服务端协作的 AG-UI 回复标识。支持向追踪记录传递已验证的业务身份。
- 优化 OAuth MCP 连接与工具目录访问，减少并发启动时的重复数据库查询。保留授权校验和工具派发保护，结果未知时不自动重发。
- PostgreSQL 完整模型历史读取在借连接前限制并发，给写入与短读保留容量。等待计入回放时限。保留增量读取、历史顺序和单连接池兼容，强化事务超时、取消和连接归还处理。
- 内置页面使用已发布的 Web 0.3.28，支持 AG-UI 图文附件、历史翻页时保留流式内容、表单恢复和按回复点赞。回复生成期间，按回车只保留草稿，结束后需手动发送。共享 Hosted UI 需单独升级，旧运行时按能力回退。具体切换流程见 0.9.0 升级指南。

## [0.8.10]

### 连续审批与对话恢复

- 内置 Web 与 Studio 使用 0.3.26。已提交审批在重连后保持只读，后续审批单独处理。流式回复按批次显示，保留工具结果和计划更新的顺序。

- 记录已接收审批对应的运行、交互和版本，区分等待输入、运行取消和最终结果。重试已处理的审批不会决定下一项操作。批量工具审批提供脱敏预览和截断提示。
- 按作用域和消息片段选择 LangGraph 本轮回答，避免将内部分类、未采用的子图输出或继承的上一轮回答重新公开。回放时保留工具结果和计划进度。

### 代码 MCP 与部署包

- 新建 Code 类型 MCP 默认进入控制台，可按 ID 或名称查状态、分页列出及按 ID 删除。历史 Engine 资源可用 `--source engine` 查询。控制台代码服务暂不支持原地更新。
- 兼容控制台以 JSON 字符串或数组返回的工具清单。修复显式配置入口时工具名遗漏，构建结果优先使用实际探测到的名称。
- `--management-endpoint` 仅覆盖本次命令的控制台管理地址。部署前可用 `--dry-run` 预览，代码、地域或存储桶发生变化时会重新校验制品，避免复用不匹配的 ZIP。
- 生成 Code 部署包的 `ksadk/BUILD-INFO.json` 时，按唯一所属发行包解析 `ksadk_runtime_common` 和兼容包的安装来源。缺失或歧义元数据保留未知状态，不阻断构建。

### 长期记忆

- 新增 `mem0` 网关后端，支持记忆写入与检索；显式 backend 优先，保留既有 KSmem 绑定优先级，三个 mem0 连接变量齐备时才自动选择新后端。
- Harness 的 `MemoryPolicy.provider_ref` 支持 `local-sqlite`、`sdk`、`http`、`mem0`；禁用策略保持关闭，未知 provider 或缺少必需 mem0 配置时明确失败。
- 普通 Runtime 补齐记忆召回与受策略控制的轮次保存，同步 I/O 移到线程执行；Responses 终态后有界排空事件流，使保存和 handle 清理能够完成。
- 对齐记忆写入与召回的用户分区，保留现有存储、namespace 与云端用户 ID 编码；不会把旧数据自动迁入另一后端。
- mem0 错误日志保留状态分类，不记录可能包含记忆正文或凭证的响应体。

### 本地调试与 Sandbox

- 恢复 RuntimeAdapter 项目的 `run --interactive`，复用规范运行时事件、工具结果和取消；待审批/恢复交互明确提示并请求取消，不自动批准；支持正文与思考替换事件以及 `--no-stream`，保留本地 Web 和非交互入口。
- 保留社区修复：Sandbox 会话 timeout 默认 900 秒，Registry 硬 TTL 在未显式配置 timeout 时默认 600 秒；统一配置登记、环境变量文档和 workspace 同步上限说明。

### 历史与思考展示

- 修复 AG-UI 把权威思考快照重复追加为新文本的问题；按条目和内容片段保留追加、替换及完成语义，保留不同模型轮次的真实思考。改写通过限定当前思考消息的快照扩展传递，不覆盖完整会话。
- 缩小 PostgreSQL 历史首页的初始查询范围。遇到可能跨边界的连续文本片段时，在同一快照内扩大读取，保持正文完整、翻页游标和工具卡片顺序。
- 新增 `timeline-v1` 稀疏历史协议：思考正文独立分页、合并相邻文本增量并保留工具顺序；只返回可公开思考，保留用户与快照隔离。
- 保留原始历史、`items-v1` 和不支持时间线后端的回退；不改写旧事件、不新增数据库迁移。Web 0.3.26 按能力协商启用思考按需读取；配套 Web 修复分组历史顺序、思考快照消费和同轮重复助手图标，并保持审批恢复后用户输入的位置。
- 切换会话和刷新时，继续读取只含内部记录的历史页，恢复最近一轮可见消息。隐藏 LangGraph 内部快照，保留正常消息、工具结果、审批和远程 Agent 卡片的顺序。修复 Markdown 下载链接展示和复制。
- 发送图片、文件或使用 plan / goal 时，内置 Web 会提示本轮使用 RunAgent。多段输入保留同一用户轮次和会话归属。
- PostgreSQL 减少内部快照的重复存储，轮询时跳过正被占用的激活记录。检查点加载超时后，可在剩余读取预算内恢复。默认写入和锁等待时限保持不变。

### A2A 并发调用

- 修复 LangGraph A2A 原生工具确认读取占用事件通知锁、思考/进度逐事件唤醒查询造成的发布阻塞；保留并发提交期间的唤醒，避免长输出叠加历史读取时误报 `A2A_NATIVE_TRIGGER_NOT_PERSISTED`。
- 工具确认只读取当前运行的工具开始/完成及权威快照事实，不走完整回放游标；原生确认按 15 秒无发布进展及单次读取上限判断超时，持续排空的思考/正文积压不会被当成丢失；保留调用 ID/图命名空间核对、歧义拒绝和原生审批，不自动重发远端调用。

- 修复 Codex A2A 在原生流已确认中断、句柄已清理时误报未运行的竞态；Kernel 继续完成取消终态和待审批/待输入清理。没有原生中断确认的调用仍不算取消成功，不重发远端任务。

### 文档与交付

- 补充 mem0/KSmem 接入、环境变量、升级保留数据及 TUI 使用说明；新增回归纳入公开导出和 CI。
- 主包与兼容发行包共同准备为 0.8.10，最低 Python 保持 3.12，升级到已发布的 Web 0.3.26；保留既有聊天、Tunnel、AG-UI/A2UI、A2A、OAuth/API key MCP 和会话恢复入口，SDK 构建固定使用已验证的 Web npm 制品，不由 Python workflow 发布 npm。

## [0.8.9]

### 会话、历史与模型上下文

- 新增长会话 `items-v1` 快照分页与大内容分块读取，保留旧消息投影和原始事件读取；已有 PostgreSQL 历史按需补齐索引与分块信息，不删除历史记录。
- 修复 Responses 重连到已受理 Kernel 运行、稀疏事件回放连续性，以及 Kernel 领取命令期间的用量投影。
- 修复 LangGraph 最终答案流、压缩后模型上下文和恢复顺序；支持 DeepAgents v3 流式结果及委派工具响应，并完善 ADK/LangGraph 用量累计。
- 修复 LangGraph 直接调用工具时原生工具名未进入结果事件及会话历史的问题，保留原调用 ID、执行结果和既有历史投影。
- 修复托管 AG-UI 使用前端运行 ID 停止生成时未定位到 Kernel 运行的问题；取消只解析同租户、实例、会话的原始受理记录，旧运行引用不会停止后续任务。
- 历史中的 legacy progress 事件继续保留用于回放，仅在模型输入与摘要准备时过滤；流结束后的标题更新不再重新加载完整 transcript。

### 授权恢复

- 修复 OAuth 拒绝后重新授权时完成回执早于状态快照到达的竞态，保留较新回执等待下一次状态确认，避免丢失恢复唤醒；保持旧回执、签名、会话归属及工具副作用去重校验。
- OAuth 端点路径遵循经过 issuer、HTTPS 和同源校验的服务方元数据，兼容带资源路径的授权地址；本地重新授权和 token 刷新会更新元数据、复用注册客户端，并按事务快照处理回调，保留资源、PKCE 与回调归属校验。

### 资源、界面与文档

- 多知识库资源绑定支持附加 dataset 与独立检索指令，保留单知识库配置摘要的稳定性。
- 内置 Web 固定为已发布的 `@kingsoftcloud/ksadk-web@0.3.22`，主包与兼容发行包共同准备为 0.8.9；候选准备不触发 npm/PyPI 发布。
- 保留公开 API 手册与 Tunnel/OAuth MCP 中英文导航；补充历史分页接口说明和新增能力回归测试。

### 依赖

- DeepAgents extra 的最低版本由 `0.6.2` 提升到 `0.6.8`。部署已有 DeepAgents Agent 前请同步项目依赖约束。

## [0.8.8]

### 新增与修复

- 知识库与 KSmem 支持 `KSADK_COMPONENT_ENV=pre` 组件路由；隔离资源 Worker 传递初始化快照，签名前加入路由头，其他云客户端沿用既有环境选择。
- mem0 插件配置增加 `extraHeaders`，传递来源及组件路由；要求目标插件支持该字段，旧 `openclaw-mem0` 1.0.6 不兼容。

- 统一社区 Tunnel 与内部工具隧道：同一 Connector 支持 MCP 和自定义 HTTP API、ADK 与 LangGraph，并补齐多 Pod 路由、弹性 peer 发现、断线与在途调用恢复。失败或结果不确定的业务调用不自动重放。
- 隧道通过导出 Agent 的 `enable_tunnel=True` 启用；企业 Connector 与云端使用同版 SDK。旧 YAML/CLI 配置和旧协议包迁移到统一入口，原文档 URL 保留迁移说明。
- 修复 Code/Container 构建器为 Tunnel 强制追加旧 MCP `<2` 上限的问题；保留 MCP 1.26 支持，并允许使用 SDK 已验证的 MCP 2.3 依赖组合。
- Code 包保留 Node 插件的 `.mjs` 入口及相对导入资产，避免从 wheel 打包托管运行时时遗漏插件文件。
- 构建时通过真实 MCP `list_tools()` 探测工具；修复 OAuth 授权后等待恢复、原生 ToolNode 绑定及 MCP 1.x/2.x HTTP 客户端选择和字段差异。
- 修复 MCP 2 的 OAuth HTTP 403 分类和工具结果字段别名；隔离后台 GET 拒绝与业务 POST 结果，保留调用结果不确定时禁止自动重放的边界。
- 修复 AG-UI 原生 session 身份、恢复与 Hosted admission 归属校验，支持配置首选聊天传输。
- 同步 Harness 服务装配、平台资源、历史与 Memory 上下文支持；保留既有 A2A、AG-UI、A2UI、OAuth 与 API key MCP 能力。

- 修复云端长期记忆的 `AgentUserId` 格式；仅在 AICP 请求边界编码，保留本地 SQLite/PostgreSQL 已有 Agent × User 命名空间和历史记录，所有云端操作使用一致身份。
- 补齐 API key MCP 的 MCP 1.x/2.3 客户端选择、RunAgent 回退与无 Kernel Agent 的接入边界。

### 依赖、构建与验证

- MCP 核心兼容窗口为 `>=1.26.0`；开发测试使用 FastMCP 4.x 与 MCP 2.x，独立矩阵验证 MCP 1.26/2.3。OpenTelemetry 组件随所选 ADK/FastMCP 成组解析，保留旧 ADK 的兼容安装窗口。
- 旧 ADK 1.34.3 / 2.5.0 明确搭配 MCP 1.x（最低 1.26）；ADK 2.14.x 与 MCP 2.3 独立验证，避免上游遗漏版本上限导致安装成功但工具导入失败。
- 不再依赖不兼容 MCP 2.x 的 `langchain-mcp-adapters`，原生 MCP ToolNode 使用 SDK 适配。
- 保留社区 Dependabot 的受控依赖升级策略；公开导出补齐新回归和共享 fixture，排除旧 Tunnel 重复协议与退休的 Studio 测试。
- SDK 本地发布证据升级为 schema v3，移除已迁出的 Studio 浏览器状态，避免空测试列表误报通过。该变化不代表独立 Studio 已完成浏览器验收。
- 主包与兼容发行包版本同为 0.8.8；Web 保持官方 0.3.18。实际发布状态与日期以 GitHub Release 和 PyPI 记录为准；本条记录版本变更，不触发正式发布。

## [0.8.7] - 2026-11-12

主包 `ksadk` 与兼容发行包 `agentengine-sdk-python` 同步为 `0.8.7`；最低 Python 版本继续为 3.12，Web companion 固定为已发布的 `@kingsoftcloud/ksadk-web@0.3.18`。

### 运行时与兼容

- 对齐内部运行时与公开 0.8.6 的有效修复，保留既有 SDK 入口和历史升级记录；内部主干继续维护，公开同步经筛选导出与 PR 审核。
- 默认安装显式包含 ADK 数据库会话所需的 SQLAlchemy 与 SQLite 驱动；避免 ADK 2.14 将数据库依赖改为可选后，已配置的 SQLite 会话静默退回内存。
- MCP OAuth 支持代码声明的惰性工具、按连接隔离的凭据交付、持久等待与恢复、跨平台 vault 锁及 callback 归属校验；本地与托管场景沿用各自授权边界。授权失败或结果不确定时不会绕过审批或自动重放业务副作用。
- 保留新版 AG-UI、A2UI 官方契约资源和交互恢复；框架原生工具身份、取消、已提交输入以及终态冲突继续由运行时明确处理。
- LangGraph 流式输出与历史回放按消息和 part 身份对齐，保留 reasoning、正文、工具位置及 usage；较旧 Runtime 继续使用兼容读取路径。
- PostgreSQL 启动复用已安装 schema，修复旧版本数据库的互斥和会话退休语义；孤儿会话隔离及有界修复不影响健康会话。

### 保留的公开修复

- Studio 在工作区与 Agent 身份确认后挂载聊天，保留新草稿与已确认会话 URL；切换 Agent 不沿用旧会话，bootstrap 刷新失败不改变已确认归属。
- DSH 工具链探测移出 HTTP 事件循环；Linux 插件进程组保守区分活进程与僵尸，并保留强制终止收尾。
- 取消发生在 wake 清理期间时仍回收所属模型调用；显式空输出兼容重试仅修复无工具调用的输出上限，不覆盖策略拒绝、用户取消或上下文限制。
- 兼容发行包的 extras 引用自身发行名，避免安装另一份拥有同一 `ksadk` 导入目录的 SDK；两份发行包均在首次上传前完成构建审计。
- 保留内部更新的流式工具身份和失败判定，不以旧实现覆盖更严格的调用封口、恢复及安全校验。
- Skill 元数据 HTTP 错误在脱敏后保留安全的状态分类，资源 worker 正确处理 401/403 的绑定撤销；对象下载失败保持可恢复，不因临时下载链接拒绝而撤销整个绑定。
- Studio 的浏览器交付检查保留交付入口与观察证据的边界；入口不明确或点击被阻挡时，结果保持未验证，不将不完整观察误报为交付通过或自动触发代码修复。

### 构建、测试与文档

- 公开导出补齐回归测试、进程恢复 fixture 与 PostgreSQL 测试依赖；ADK 矩阵覆盖 1.34.3、2.5.0 和当前默认解析的 2.14.0，在构建后固定并核验实际测试版本，零收集不作为进程恢复测试通过。
- 恢复可追溯的 0.8.2 历史资产并移除陈旧预期失败标记，兼容门禁实际验证当前原生 Codex 的两轮请求、角色和历史；运行时的版本校验与隔离规则保持不变。
- wheel/sdist 排除测试目录，同时保留 A2UI JSON 资源、MCP OAuth 契约与已校验的 Web/Studio 静态产物。
- 新增 0.8.7 中英文升级指南，明确本地候选安装、旧 Agent 的兼容边界、OAuth 配置和回滚前的数据备份要求。
- 公开发布基于经过审核的 GitHub main，通过受保护工作流完成来源、构建、安装和审批检查。


### 修复

- 历史正文块与当前消息的最终正文不一致时使用兼容投影，避免同轮独立消息重复显示整轮内容，或流式草稿覆盖最终修正文。
- 恢复审计统一识别 `run_resume`、`runtime_resume` 与 `continuation.resumed`，同一恢复尝试的新旧载荷只计一次；没有尝试 ID 的历史记录保持独立计数。
- 审批已拒绝、取消或不存在时，迟到批准不能新建工具执行占位；规范与历史事件按审批 ID 匹配，多条审批并存时不会错移终态；崩溃重试仅回放匹配的既有 claim 或合法回执。
- SQLite 与 PostgreSQL 的会话删除和执行占位插入使用数据库级互斥，避免删除在途 claim；SQLite 并发插入输家统一校验工具与参数摘要。
- Studio、Hosted UI、构建门禁和环境变量文档统一校验 Web 来源，修复旧依赖缺少云团队导出导致的公开预检构建失败；本版本绑定已发布 Web 0.3.18。
- 托管 DSH 工具链统一固定官方 0.1.7-rc.1 与完整 Core/HMR 依赖图，修复旧版本的实时 profile 启动错误；保留上游插件的依赖与兼容性保护。
- 公开预检与 Studio 浏览器 CI 在隔离目录初始化官方 Provider 工具链，测试 Agent 显式声明宿主进程权限；响应式和前端子检查失败会阻断验证。
- Studio 导航回归覆盖先建本地草稿、首次发送再创建服务端会话，防止迟到列表恢复旧会话；更新当前导航尺寸与固定运行时的浏览器断言。
- 恢复桌面展开导航时的收起按钮，浏览器回归验证收起、展开和刷新后的选择保留。
- 发布候选的 Web 身份校验、桌面打包子脚本和 manifest 统一使用 Web 0.3.18；默认 Make 版本会传给子进程，旧版本即使所有证据一致也会被拒绝。
- 实时审批确认使用与持久化恢复一致的公开 interaction_id，修复内部审批 ID 导致合法批准/拒绝无法恢复的问题。
- 历史正文块累计增量文本后再处理终态快照，避免长会话刷新或分页回退时重复追加整段回复。

### 文档

- 补齐工具执行占位查询、显式对账的请求、响应、鉴权和失败语义；`unknown` 不会自动重执行，对账后同键回放失败结果。



### 集成文档与已知限制

- 补充 AG-UI/A2UI、OAuth MCP、API Key MCP、A2A 与 Session/checkpoint 的中英文接入步骤和环境变量参考。
- 文档站部署与 PyPI 发布分开，保留原 Fumadocs 构建目录和线上地址。
- 复杂样式生成可能包含目录不支持的 `Card.theme`，此类结果仍会被校验拒绝；不承诺任意模型提示都能生成有效 UI。
- 配套 Web 0.3.18 的依赖安全告警仍按已披露范围保留，未通过修改 Studio 单侧依赖宣称预编译 Web 资源已经修复。

## [0.8.6] - 2026-10-15

### 升级须知

- **最低 Python 版本提高到 3.12**。请在新虚拟环境安装并验证依赖；已有 Agent 可保留原 SDK 与镜像，不会随本地升级自动重建或重新部署。
- 本版本配套 `@kingsoftcloud/ksadk-web@0.3.13`。wheel/sdist 内嵌已构建的 Web 与 Studio 静态资源，安装后无需现场构建前端；Python 依赖和 Node/Codex/DSH 工具链仍需分别安装或预缓存。
- 普通本地 Studio 默认选择 Native Harness 与 SQLite 持久化执行账本；显式 Agent 选择、自定义执行宿主和兼容模式继续按配置生效。可用 `KSADK_STUDIO_NATIVE_DEFAULT=0` 选择 Managed 兼容路径；这不改变云端既有 Agent 的执行内核。
- `agentengine-sdk-python` 兼容发行包与 `ksadk` 同步为 0.8.6，独立提供相同的 `ksadk` 导入与实现。两种发行名二选一安装，避免在同一环境覆盖共享文件。
- 修复兼容发行包的 `all` extra 回指主包的问题，改为展开自身发行名的 extras，避免额外安装另一份共享同一导入目录的 SDK。

### Native Harness 与 Studio

- 新增 Native 执行内核、事件账本、工具策略、工作区边界、上下文规划、compaction、任务验证与子 Agent 生命周期；Studio 接入 Native 模型、工具、插件能力及执行控制，保留框架原生 Provider 的独立执行语义。
- Native 工具调用按授权、审批与审计边界执行；hard deny 不因完全访问模式放行。上下文、Hook、Skill、Browser、Memory 和子 Agent 恢复需要宿主显式装配及匹配的策略，不因接口存在就自动获得生产权限。
- 增加持久化运行恢复、暂停/继续、子任务状态和验证结果投影，收紧崩溃恢复、未知副作用、模型切换和结果发布边界。Native 云端启用、多副本恢复与所有外部服务兼容性仍需目标环境单独验收。

### A2A、Kernel 与恢复

- 完善 A2A 1.0 的工具、专家调用、流式文本制品和结构化输入；按子 scope 隔离取消与失败，避免子任务终态停止根任务。
- Codex 专家等待和原生 checkpoint 支持带 fence 的持久化恢复；恢复前核对 Agent、scope 和执行归属，已提交结果可回放，结果不确定的启动不自动重发。
- checkpoint 保留类型化 envelope、时间戳、carrier 完整性与规范恢复审计；内存、SQLite、PostgreSQL 与 resilient 服务对工具执行回执进行身份、参数、输出和冲突校验。
- 通过 durable claim 防止同一工具回执键被并发重复执行；外部副作用已发生但尚未确认提交的情况仍可为 `unknown`，必须显式对账，不宣称 exactly-once，也不自动重试。

### 历史读取与数据库预算

- 历史分页优先读取有界投影，保留 session sequence、来源、epoch 和 snapshot 边界；按能力声明支持新 Runtime 协议，旧 Runtime 沿用既有游标语义。
- 新增连接、读写、锁、完整 replay 和清理预算，以及历史读取并发/初始窗口配置。普通历史请求的预算与 Agent 执行时长分离；超时或读取失败明确返回状态，不伪造空历史或已完成结果。
- PostgreSQL 连接取消、事务回滚和 pool reset 共用清理预算；reset 失败或超时会丢弃连接，不覆盖已确认的读取/提交结果或原始数据库错误。
- 持久写入结果未知时隔离不安全的本地镜像与降级缓存；确认提交结果并恢复完整快照后才允许继续使用，避免重复事件序号和错误回放。

### CLI、运行时与 Web

- Studio 增加跨工作区操作聚合、原生目录选择、可选工作区启动与无重启切换，支持会话内搜索、草稿冲突处理、快捷创建 Agent、快捷键和未决提交重试提示；链接目录通过显式授权策略控制。
- Studio 新增云端 Teams 的契约、客户端、协作界面与持久执行集成；资源绑定、permit、签名和云服务可用性仍由对应控制面及宿主负责。
- 模型配置支持完整设置页、最小配置流程，以及 Anthropic Messages、Chat Completions、Responses 的探测与执行；新增 SDK 版本和 PyPI 更新检查，完善原生 Responses 代理及有限重试预算/限流诊断。
- 本地进程资源限制成为共享 runtime 能力；运行时镜像区分经过构建验证的镜像标识与原生版本。Studio 首屏避免等待逐 Agent 发现，工作区切换、云控制面读取和静态资源缓存减少重复请求。
- LangGraph 显式图配置的 `recursion_limit` 优先于 `KSADK_LANGGRAPH_RECURSION_LIMIT`，未配置时使用默认 50；异常及断开的 SSE 进入失败终态，公开错误脱敏并保留调用身份。
- 修复托管 Agent 的 admitted session actions 调用、完整事件翻页、已接受调用的中断读取重连，以及 Agent Update 的同步响应/持久操作等待和 busy 冲突提示。
- CLI 翻页保留历史来源 epoch；来源改变时明确停止观察，避免沿用失效游标，也不会重发已受理的运行请求。
- 修复 Code 包的 framework manifest、LangGraph SQLite saver、基础运行时 rich 依赖、Unicode 附件与归档文件名，以及 Codex 原生线程指令和根运行身份。
- 云资源请求统一透传 `X-Traffic-Source`，通过 `KSADK_TRAFFIC_SOURCE` 配置，默认 `agentkit`；该字段用于来源标识，不替代鉴权。
- 配套 Web 修复历史分页与实时消息合并、草稿/Agent 切换隔离、原始提问顺序、原生工具日志、LangGraph 审批历史、输入法确认键误发送和永久订阅错误重试；工具审批统一呈现在输入框上方，保留拒绝、取消、未知及投递失败状态。
- Studio 桌面签名、更新 feed 和发布工作流补齐来源固定、完整性与安装后验证；Python/npm 发布不等于新桌面安装包或云端镜像已部署。
- Python 源码包显式排除测试目录，wheel/sdist 审计新增测试目录阻断规则；CI 补齐真实 PostgreSQL 历史/恢复测试环境与并行测试依赖，防止内部测试误入发布包或新门禁无法运行。 ADK 多版本矩阵在工具链和构建完成后固定目标版本，并在实际测试前断言版本，避免环境同步把旧版测试恢复为 lockfile 版本。
- 按既有模块体积门禁拆分历史查询、流式投影、云端路由及运行时辅助代码，保留原入口和契约；Teams 集成测试按数据库时钟签发测试 permit，覆盖宿主时钟领先的情况。

### 修复

- 修复 Studio 聊天首次加载时，迟到的会话列表或工作区身份切换清空新草稿的问题；工作区身份确定后再挂载聊天，初始对话明确登记为本地草稿，发送前保持输入与会话归属一致。
- 本地会话选择同步到地址，刷新时按原 Agent 与会话恢复；切换 Agent 时清除旧会话请求，工作区刷新失败时保留已确认的草稿归属。
- 历史正文块与当前消息的最终正文不一致时使用兼容投影，避免同轮独立消息重复显示整轮内容，或流式草稿覆盖最终修正文。
- 恢复审计统一识别 `run_resume`、`runtime_resume` 与 `continuation.resumed`，同一恢复尝试的新旧载荷只计一次；没有尝试 ID 的历史记录保持独立计数。
- 审批已拒绝、取消或不存在时，迟到批准不能新建工具执行占位；规范与历史事件按审批 ID 匹配，多条审批并存时不会错移终态；崩溃重试仅回放匹配的既有 claim 或合法回执。
- SQLite 与 PostgreSQL 的会话删除和执行占位插入使用数据库级互斥，避免删除在途 claim；SQLite 并发插入输家统一校验工具与参数摘要。
- Studio、Hosted UI、构建门禁和环境变量文档统一固定 Web 依赖版本，修复旧依赖缺少云团队导出导致的公开预检构建失败。
- Linux 关闭插件进程组时区分已退出的僵尸成员与活进程，避免无效等待完整关闭预算；活进程、隐藏或身份不明的进程组继续按原预算清理，并保留强制终止收尾。
- 托管 DSH 工具链统一固定官方 0.1.7-rc.1 与完整 Core/HMR 依赖图，修复旧版本的实时 profile 启动错误；保留上游插件的依赖与兼容性保护。
- 公开预检与 Studio 浏览器 CI 在隔离目录初始化官方 Provider 工具链，测试 Agent 显式声明宿主进程权限；响应式和前端子检查失败会阻断验证。
- Studio 导航回归覆盖先建本地草稿、首次发送再创建服务端会话，防止迟到列表恢复旧会话；更新当前导航尺寸与固定运行时的浏览器断言。
- 恢复桌面展开导航时的收起按钮，浏览器回归验证收起、展开和刷新后的选择保留。
- 发布候选的 Web 身份校验、桌面打包子脚本和 manifest 统一使用固定 Web 版本；默认 Make 版本会传给子进程，旧版本即使所有证据一致也会被拒绝。
- 实时审批确认使用与持久化恢复一致的公开 interaction_id，修复内部审批 ID 导致合法批准/拒绝无法恢复的问题。
- LangGraph 恢复后的历史工具结果按 run、scope 与调用身份去重，避免从历史快照重放原生工具事件时重新生成旧审批。
- Native 的 ArtifactRead 容量报价支持默认并行只读批次，使用真实 reducer 估算封存后的上下文预算；报价不执行工具、不写入执行事实。
- Chat 流中工具身份完整而参数未填充时，保留不完整响应分类并受既有重试预算约束，不补成可执行的空参数；身份冲突、参数改写和其他协议错误继续拒绝。
- 恢复显式启用的空流补偿：仅在没有文本、没有工具调用且因输出上限结束时允许一次兼容请求；固定输出预算不扩张，策略拒绝、用户取消和 Native 禁止隐式重试的行为保持原约束。
- Native 清理内部唤醒任务时继续传播外层取消，确保在该窗口取消的模型及子 Agent 真正停止，避免父任务恢复后一直等待子任务清理。
- 历史正文块累计增量文本后再处理终态快照，避免长会话刷新或分页回退时重复追加整段回复。

### 文档

- 补齐工具执行占位查询、显式对账的请求、响应、鉴权和失败语义；`unknown` 不会自动重执行，对账后同键回放失败结果。



## [0.8.5] - 2026-09-19

### 亮点

- **Studio 内置消息渠道**：官方 `dsh-channels-client` 随 KsADK 制品分发，Studio HTTP 服务先可用，再在后台装配默认 Channel 页面；首次打开不等待插件工具链或远端 Channel 服务。ksadk 不安装也不依赖 `agentengine-channel` Python 服务。
- **本地 Agent 与云端 Channel 闭环**：新增 Channel Connector Protocol v1（Agent Connector）。本地 ADK、LangGraph 等高代码 Agent 通过出站 WSS 接入云端 Channel，不需要开放本地端口；Studio 与独立高代码 Agent 使用同一套 Connector API。
- **本地与云端 Agent 目标明确隔离**：Channel 绑定显式使用 `ConnectorWorkspaceId` 和 Agent 身份，本地目标离线时不会静默回退到云端 Runtime，避免消息误投。
- **运行时安全边界收紧**：托管 checkpoint 缺少 `prepare_state` 时 fail-closed，hook 模式下 compaction 归属安全降级到 framework，避免恢复链路在不完整契约下继续执行。
- **LangGraph 审批恢复修复**：`checkpoint_ns` 恢复为子图寻址语义，租户和 Agent 隔离改由稳定的 `thread_id` 承担；审批状态读取统一走异步入口，读取失败不再伪装成正常完成。
- **Studio 与运行时体验持续收敛**：延续流式输出、MCP 鉴权与审批、会话互斥/恢复、运行时预热、默认模型和 Codex Runtime 升级，减少首次响应和会话切换等待。

### 新增与变更

- Connector 支持 JWT 身份校验、`register` / `invoke` / `cancel`、deadline、idempotency key、心跳、指数退避重连、有限终态缓存和取消回收；连接断开且结果未知时不自动重放可能带副作用的 Agent 调用。
- Channel API 支持多副本 owner/relay 路由和 workspace 隔离；跨副本 relay 使用 Redis Pub/Sub，不宣称 durable queue 或 exactly-once，业务重试由宿主按 `idempotency_key` 实现。
- Channels 页面从 Studio 静态路由迁移为 DSH workspace 插件；公开协议参考为 `docs/connector/channel-connector-protocol-v1.md`。默认插件激活失败时只影响 Channel 页面，不阻塞 Studio 主服务。
- 公开 `pyproject.toml` 移除未发布的 channel extra；wheel 构建不再解析 `agentengine-channel`。Web companion 固定使用 `@kingsoftcloud/ksadk-web@0.3.12`。
- harness 流式输出透传到 reasoner 包装层，live-tail canonical 事件按 seq 去重；MCP envRefs 凭据回退、Codex bearer 合并、`tool_search` 目录隐藏和 `mcp_tool_call` 审批放行保持统一。
- `tool_approval_mode=full` 时 composer 完全访问不再被 Harness 审批门重复拦截；新建会话互斥、切 Agent 回欢迎页、流式删除先取消、僵尸 RUNNING 回收和稳定排序继续生效。
- 增加 prewarm 端点与跨轮激活复用；裁剪孤儿依赖和其他平台产物；默认模型为 `deepseek-v4.1-flash`，回退 `glm-5.3-flash`；Codex Runtime 升级至 `openai-codex==0.154.0`。
- Studio 桌面打包补齐 Mach-O/Node 签名、DMG Applications 快捷方式和发布 workflow 的 Pillow、pnpm、secret 条件修复；这些是制品门禁改进，不改变 Python API。

### 修复

- 修复内置工具 digest 漂移自愈、Harness 文件工具写入用户工作区，以及 event store stat 缓存导致 SSE 投影循环全量重读的问题。
- 修复 Connector 首次 heartbeat 窗口、重复投递终态回放、跨副本 owner fencing 和错误响应泄露；断线未知结果仍保持显式不确定，不伪造成功或自动重试。
- 修复 Studio Channel 页面双路由和静态导航并存、插件发现 fan-out 阻塞首屏，以及 Vite/Teams 样式/xterm 构建测试不稳定的问题。
- 修复托管 checkpoint hook 缺失时继续执行的风险；缺少 `prepare_state` 现在返回明确的 fail-closed 错误，已有 durable checkpointer 不再错误接管 compaction。
- 修复 LangGraph/LangChain 使用托管 PostgreSQL checkpoint 时审批卡不弹的问题：移除租户 namespace 注入，保留合法子图的完整 namespace，支持嵌套子图 interrupt，并让状态读取错误显性失败。
- 修复共享 checkpoint 库中同一租户不同 Agent 复用 session ID 造成 thread 冲突的问题；thread identity 现在包含 Agent 维度。

### 验证与发布记录

- KsADK 重点 Python、Studio connector、插件生命周期、前端 Vitest 与生产 Vite 构建已通过；完整发布门禁仍以最终 workflow 日志为准。
- Channel Connector gateway、JWT、Redis 双副本、heartbeat、Studio inbound pipeline、真实 Harness 执行和浏览器 Channel workspace E2E 已在隔离临时环境通过；IM 投递和模型响应使用确定性替身，未宣称真实账号验收。

- 正式版本：`v0.8.5`，GitHub Release 已发布，PyPI 已发布 `ksadk==0.8.5`；`@kingsoftcloud/ksadk-web@0.3.12` 与本版本配套。

- 发布源：GitHub commit [`5128ff1e`](https://github.com/kingsoftcloud/ksadk-python/commit/5128ff1e57d1c37bc16f780028698da433c12a7e)，对应 tag [`v0.8.5`](https://github.com/kingsoftcloud/ksadk-python/releases/tag/v0.8.5)。wheel/sdist 均包含生成后的 Studio/Web 静态资源；发布制品应以 PyPI 文件和 Release 中同校验和的附件为准。

## [0.8.4] - 2026-09-09

### Studio 与共享会话

- Studio 使用 `@kingsoftcloud/ksadk-web@0.3.7` 的共享会话控制器、时间线和输入框；细分入口可供其他应用复用，并支持宿主自己的欢迎页面与样式。
- 修复会话历史分页、刷新后的工具结果与提问回放，统一思考流光、取消提示和审批交互；上下文入口支持悬停、点击固定、外部点击关闭和手动压缩进度。用量来自运行时，窗口容量可回退到模型目录；冷启动直接进入对话也会加载模型目录，不再依赖先打开工程资源页；未知用量不会伪造百分比。
- 统一 Studio 页面配色、Agent 表单和部署表格；复用本地身份缓存展示当前凭证身份，新部署记录保存创建人快照，历史创建人缺失时不冒充其他用户。
- 纳入社区贡献的 Studio UI 改进（PR #66，by @aibuilder-leo），保留其配色方向。

- 流传输提前结束时重新核对同一会话的持久化记录并恢复订阅，不重复执行提问；修复公共回放 ID 不一致造成的重复消息，以及多窗口重放旧审批回执影响下一条待填表单的问题。

### 插件与运行时

- 使用完整受管 DSH Core/Profile 和官方客户端运行时承载插件；Studio 直接展示插件设置入口，移除不完整的 mini runtime 与嵌套聊天页面。插件详情支持描述、图标和多插件选择。
- npm 插件名可解析到具体版本后安装；实际准入和构建仍冻结版本与摘要。Codex 官方插件通过原生宿主安装，Agent 使用已选择的插件绑定。
- 新建官方 Codex Agent 默认写入其固定的本地进程权限，快速创建与对话创建不再因空权限被拒绝；第三方 Provider 仍需逐项确认，显式撤销后的 Build 继续拒绝。
- 修复 Codex 代理调用参数、跨回合 thread 恢复、运行句柄回收和 MCP 配置传递，保留原生工具授权边界。
- 增加 Codex 插件不可变制品交付与运行时恢复：插件字节和依赖引用随版本交付，启动不再按市场最新版本重新安装。该路径需要控制面支持相应制品接口；接口不可用时明确阻断，不静默丢弃绑定。
- 新增知识库、长期记忆与 Skill Center 的官方平台资源插件：Studio 把资源连接写入 Agent Revision，Build 固化连接引用与插件摘要，Runtime 在 Activation 时按账号、区域和凭证策略装配；“已绑定”只表示配置进入版本，不替代服务端授权与运行时连通性检查。
- 修复托管 Runtime 把公开 `/v1/responses`、`/v1/chat/completions` 和兼容 RunAgent 请求误送入只接受 Server 签发 permit 的 Kernel 入口而返回 `unknown_signing_key`；专用 `/agent-kernel/v1/*` 入口继续执行 Server JWKS 校验。

### 构建与兼容性

- Git 仓库保存前端源码与依赖锁；Web 与 Studio 静态资源在构建时生成并包含在通用 `py3-none-any` wheel 中，不提交编译产物。
- 同一个基础 wheel 服务多种 Agent 框架，不为每个框架另建 wheel。基础安装已声明 ADK、LangChain 与 LangGraph 等依赖，额外能力由 extras 扩展。wheel 含页面资源，不捆绑 Python 依赖、Node/Codex/DSH 工具链、社区插件或用户凭证。
- 既有 Agent 不因本地 SDK 升级自动重建、重新部署或修改插件绑定。使用新插件交付能力需要显式构建/更新部署。

### 当前边界

- 云端插件交付需新版控制面和不可变制品存储配合；本地与离线容器验证不代表所有云环境已部署这些接口。
- 云端第三方 MCP OAuth 登录与凭证托管留待后续版本；本地登录状态不会自动复制到云端。DSH UI、Codex skills 和 MCP 工具具有不同宿主要求，不承诺任意插件在所有 Harness 上直接执行。
- 长时间闲置后的偶发连接报错尚未获得稳定复现，本次不声明该问题已修复。

## [0.8.3] - 2026-09-01

### 插件化基础

- 新增统一的 `agentengine plugin` 产品入口，但不定义第三种 KsADK 私有插件格式。DSH Bundle/Profile 是唯一默认生态；受管理的固定版本 DSH/pnpm 工具链覆盖 `create`、`validate`、`test`、`pack`，开发者无需检出或编译 DeepSeek Harness 源码。
- 新增事务化 PluginHost、能力注册与组合合同。一个真实仓外 DSH AgentProvider 已在同一受管 Profile 中通过安装、连续两轮状态延续、停用阻断、损坏升级失败回滚、重新启用旧版本继续执行以及卸载的完整 E2E。SQLite Store 与 Renderer 保持 host-owned，MCP、Skill 和 Context 只投影经过边界校验的安全数据；数据库路径和已解析 Secret 不越界。
- DSH 本地目录和 `.tgz` 安装源按 SHA-256 固化到受管不可变存储；目录使用固定 pnpm 按 npm `files` 语义打包。启用、更新和投影前发现来源或制品摘要漂移会 fail closed；升级失败恢复旧 manifest、lock、状态和可执行旧包。
- 新增 Codex App Server 插件桥接。Codex 插件的发现、详情、安装和卸载均交给 Codex 宿主，KsADK 不复制插件实现，也不接管其认证或宿主权限。
- 新增 DeepSeek Harness Profile 管理桥接。DSH Bundle 的发现、安装、启停、升级、卸载和配置预检均委托给受管理的原生 `dsh plugin`，KsADK 只保存无 Secret 的 inventory、来源摘要与配置摘要。

### Studio 自动化与会话表面

- 新增本地 Scheduler Lite：支持 once、interval、cron、IANA 时区、启停、编辑、删除、立即运行、misfire 策略、并发保护和 occurrence 历史。Studio 提供全局自动化页和 Agent 详情页自动化 Tab；浏览器纵切已通过真实本地 Kernel、Codex RuntimeAdapter + App Server 以及 KsADK Harness 生产模型客户端验证 new/follow-up、accepted、run identity、terminal 状态和刷新后历史对账；测试仅以本地确定性 HTTP 模型端替代外部模型服务。
- 冻结 `ConversationSurface`、`ConversationInput` 和 `ConversationItem` 合同，统一文本、reasoning、工具、审批、A2UI 与未知 item 的 identity-aware 归并和回放边界。
- 新增核心 Conversation Renderer 与受控 A2UI action bridge。自定义前端可以消费同一会话表面；未知类型保持安全的通用降级，不要求客户端理解某个 Provider 的私有事件。
- Hosted UI 与 Studio 固定到 `@kingsoftcloud/ksadk-web@0.3.4`。该版本在 0.3.3 的 headless Conversation v1、SSE 有界重连和统一时间线基础上，修复 item 完成被误判为整轮完成的问题，等待显式 run terminal 才解锁下一轮；“正在思考”改为持续可见的文字流光，并提供可独立运行的 GitHub Pages 演示，覆盖逐字流式、工具状态、输入框上方审批卡片与反馈卡片。只有明确的 404 才回退旧 Responses/AG-UI，畸形响应与 5xx 继续 fail closed。
- 修复基础安装把 `agentengine studio` 整体误降级为不可用的问题：Studio 所需的 `google-adk` 现在随基础包安装；LiteLLM 与 JSON 修复等仅在 `[adk]` 扩展中保留。

### 兼容与发布验证
### Skill Center MCP Server 与 Skill Runtime

- 新增 `ksadk.skills.mcp_server` 包：Skill Center 的 MCP server 实现，向 OpenClaw / Hermes 等托管运行时注入 `execute_skills`、`list_skills` 等 MCP 工具，运行时通过 `SKILL_SPACE_ID` 环境变量绑定 Skill 空间，通过 `KSADK_SKILL_SERVICE_REGION` 选择服务区域。
- 新增 `ksadk.skills.mcp_server.register.py`：MCP server 注册逻辑与凭证回退——当 `KSADK_SKILL_SERVICE_ACCESS_KEY/SECRET_KEY` 未设置但 `SKILL_SPACE_ID` 已配置时，自动回退到 `KSYUN_ACCESS_KEY/KSYUN_SECRET_KEY`，使部署时无需显式传入 Skill Service 凭证。
- 新增 `ksadk.skills.manifest_cache.py`：Skill manifest 缓存层，减少 Skill Service `ListSkillsBySpaceId` 重复请求。
- 改进 `ksadk.skills.runtime` 执行器、`local_process` backend 和 base 抽象，统一 `execute_skills` 编排和沙箱会话生命周期。
- 改进 `ksadk.toolsets.skills` 工具集集成，使 ADK Runner 能自动注入 Skill Center 工具。
- 修复 `ksadk_runtime_common.memory_backend.providers.lancedb` 的 `secrets_env` 解析，确保 `LANCEDB_API_KEY` 正确渲染到 embedding 配置。

### 兼容与尚未关闭的门禁

- 本版本只增加本地能力，不要求已发布 Agent、历史 Bundle、无来源三元组 Runtime、未启用 Kernel 或无 PostgreSQL 的单机模式升级。历史 Harness 只有命中显式登记的精确来源摘要才进入 legacy adapter；未知 v1 fail closed，新 v2 缺少就绪 DSH registration 时也不会回退旧路径。
- Codex 已覆盖真实 App Server 插件生命周期、DSH Codex Provider 的 MCP 两轮/同一 Thread、插件 inventory 与失败回滚、以及隔离 one-shot child 的取消和清理；DSH 也覆盖受管 Profile 和一个真实外部 AgentProvider 的连续多轮与完整失败回滚。上述证据不等于任意第三方 Provider 自动受支持，也不把云端持续后台任务纳入本地稳定声明。
- Claude Code、游戏插件和任意第三方插件格式尚未作为已支持生态发布。后续可以通过 Provider 或 ecosystem bridge 接入，但必须先通过权限、生命周期、ConversationSurface 和兼容性 conformance。
- `ksadk-web@0.3.4` 已通过 npm Trusted Publishing 发布；registry integrity 为 `sha512-IudZCNnWAWYJOb/s/lbr02qg17KWQ0s/419StDVZxcEcbJOVVKE4GkbGtGs/5X+WkzbXE9eOUvIEydN5QEV4LQ==`，registry tarball SHA-256 为 `0d88fb37506bae77ba863b3986b2fde4546cd74cbd3f3021eed1ecd05f15c596`。Studio 已从公开 registry 重建，Hosted UI 发布验证镜像 digest 为 `sha256:d629384e44a2e35f5dd5f7788ea16097cb49d79c582206d5fe453911fe20d66d`；真实 Studio 创建的 Codex Agent 与 0.8.2 历史 Agent 均完成多轮流式、思考、刷新回放、上下文续接和最终消息去重验证。
- 新增最终候选聚合门禁：只有最终源码提交、wheel/sdist、npm integrity、Hosted UI 镜像 digest、Helm revision，以及 Studio 新 Agent/历史 0.8.2 Agent 在 Studio 与 Hosted UI 的多轮流式证据全部一致时才输出 `passed`；本地 preflight 不再能被误当成完整发布结论。

## [0.8.2] - 2026-08-26

### 亮点

- **运行时协议地基冻结**：冻结 `AgentControlChannel/v1`、`SessionEventEnvelope/v1`、`ActivationLease/v1`、`RuntimeCapabilityMatrix/v1` 与 `Interaction/v1`，通过 schema digest 和 additive-only gate 防止下游再随意改协议。
- **可靠执行不再强制 PostgreSQL**：AgentKernelStore 支持 InMemory、SQLite 与 PostgreSQL。普通单副本 Agent 可不配置 PG；需要跨 Pod 恢复、接管和高可用时再启用 PostgreSQL，并使用 lease、fencing 与事务 CAS 保证唯一 owner。
- **Studio 打通本地创作到云端生命周期**：沿用平台既有 `CreateAgent` / `UpdateAgent` 等接口，支持构建、部署、状态、详情、会话、删除、版本选择与二次确认回滚；账号中由 CLI 部署的高代码 Agent 也可直接选择和管理。
- **前后端会话统一到真实事件流**：本地 Web UI 与 Hosted UI 固定使用 `@kingsoftcloud/ksadk-web@0.3.2`，Studio 对齐同一 Interaction / RuntimeEvent 合同，支持签名 SSE、流式正文、思考、工具、审批、附件、模型、三档审批以及 Goal / Plan 控制；普通前台聊天不依赖 Background 长任务模式。

### 新增与变更

- Gateway 的 Agent Runtime 路由统一经过 Server admission；Runtime 缺少 Server 签发 permit 时 fail closed。permit 绑定 Agent、session、action、TTL 与 durable nonce，避免伪造引用、会话放大和重放。
- worker 消费真实 RuntimeEvent 流，统一 run identity、handle digest、lease fencing、冷恢复和 resume；事件日志成为 session 状态的单一事实来源。
- Studio Agent 编辑支持 prompt、模型、Tool、MCP 与 Skill，并以原子方式回写 manifest；ADK、LangGraph、Codex 等 runtime 共用能力矩阵，不把不支持项伪装成可用。
- Studio 云端目标采用 AK/SK 在本地服务端完成签名，凭证不进入浏览器；Hermes / OpenClaw 在能力不兼容时提供简洁的官方链接入口。
- 构建输出记录 KsADK 版本、来源和 commit id；Operator 对旧制品缺少三元组时保持兼容并标记未知，不阻止旧 Runtime 启动。
- 评测完成上传、执行、结果与删除闭环；Trace token 区分完整上报、部分上报和未上报，不再把缺失值当作零。
- PyPI wheel 与 sdist 同时携带本地 Web UI 和 Studio 的已审计生产静态产物，不携带 Studio 的 React / TypeScript 可编辑源码；公开 clean export 在无前端源码时复用并校验固定静态产物。

### 修复

- 修复账号云端目标 `cloud:account:<agent_id>` 被错误截断，导致旧 CLI 高代码 Agent 在下拉列表可见却无法切换的问题。
- 修复 Studio 云端会话未保留签名流、只在结束时一次性渲染、第二轮复用错误状态、输入框残留以及会话删除不生效的问题。
- 修复长回答超过默认 200 条事件后刷新会丢失前置思考和 MCP 工具卡的问题；当前云端 Agent 目标也会跨页面刷新保留。
- 修复 deployment receipt 覆盖云端权威状态、版本回滚操作互相串扰、详情与版本列表溢出/乱码，以及表单和图标对齐问题。
- 修复对话创建模型偶发返回非严格 JSON 时无法生成 Agent Draft Patch，并对 provider 原生支持 Responses 但不支持 `web_search` 的场景按工具能力单独协商。
- 加固 Studio 模型 URL 占位符识别和工作区路径边界，阻断相似域名误判、父目录/同名前缀目录和符号链接逃逸。
- 合入社区贡献 PR #53（[@pengliang100](https://github.com/pengliang100)，commit author `pengliang3`）：过滤 LangGraph tool message 中的纯文本工具标记，保留原提交作者信息。

### 验证与发布记录

- 当前候选已在真实隔离云环境完成同一 Agent 原地更新，以及系统提示词、MCP 调用、前台 SSE、最终消息去重、刷新后思考/工具回放验证；旧制品兼容、评测、Trace、版本回滚、删除和资源清理由发布门禁分别留证，不以单一 canary 报告代替。
- Web UI：`@kingsoftcloud/ksadk-web@0.3.2`，source `2136448e038b4d8c475fa20e4722252b1ddb2ebc`，GitHub merge `4854be4fcb5584a799538536372d38b80447f81e`，npm integrity `sha512-Ytjd3pIgy6LfHCmguXUDQr/wy9ClqKjbv+J+NAzH/+UIJjhVl3y1SA2eR7WwsWSn42zxBFme/xniUZMNBV53Aw==`。
- Python：`ksadk==0.8.2` 与兼容别名 `agentengine-sdk-python==0.8.2`；最终 tag、GitHub Release、PyPI 与公开文档由受信发布 workflow 在全门禁通过后生成。

## [0.8.1] - 2026-08-10

### 亮点

- **首次交付 AgentKit Studio**：`0.8.0` 尚未包含 Studio；`0.8.1` 新增 `agentengine studio` 本地 Agent 构建与运行控制台。首版直接采用单一 React shell，统一承载 Agent、会话、构建、部署、工程资源、可观测性、运行资源和任务编排页面；React 是首次交付时的前端选型，不是从既有 vanilla Studio 迁移而来。
- **Agent 全生命周期在一个本地工作区闭环**：支持快速创建、对话构建、YAML/Agent ZIP 导入、ADK/LangGraph 项目识别，以及 Agent 配置、能力绑定、校验、构建、运行、评估、部署、回滚和操作进度查询。根路径直接进入 Agent 工作区，不引入需要单独维护的 `/chat` 前端入口。
- **对话运行升级为可暂停、可继续的人机交互状态机**：在 `0.8.0` RuntimeEvent v1、AG-UI/A2UI 和 RuntimeAdapter 基础上，打通 Responses/SSE 增量输出、持久化事件回放、切换会话与刷新恢复、暂停/继续/取消、审批提交和结构化用户输入。ADK、LangGraph 与 Codex 共用运行状态和交互投影，不要求 Studio 为每个框架维护一套私有渲染协议。
- **本地可观测性成为 Studio 的一等能力**：新增运行概览、趋势卡片、可分页筛选的 Trace 列表、Span 瀑布时间线、详情面板、Attributes/Events/Resource 浏览，以及格式化并高亮的 Raw OTLP 预览；会话运行详情可直接关联完整 Trace。
- **标准 OTLP 成为唯一远端 trace 通路**：每个 Python Agent 进程使用一个 `TracerProvider`，由两个 OTLP/HTTP `BatchSpanProcessor` 将同一批 spans 写入 Langfuse 主路（标准 `OTEL_EXPORTER_OTLP_*`）和 CloudMonitor 次路（平台 `CLOUD_MONITOR_OTLP_*`），两端保持相同的 `trace_id` / `span_id`。不再部署 CallbackHandler、Langfuse SDK exporter、Collector、sidecar、额外容器或额外 Pod。
- **托管可观测性默认开启**：`agentengine deploy`、`agentengine launch` 和 `agentengine hermes deploy` 默认请求平台可观测性；CLI 与控制台共用控制面开关，由平台注入主路和次路配置。只有显式选择 `--no-observability` 或在控制台关闭时才禁用。

### 新增

- 新增 Studio 本地控制面与版本化 API，覆盖 workspace、Agent、模板、资源目录、模型配置、凭证引用、构建、运行、会话、Trace、评估、部署和长操作；本地写请求使用随机 session token 与 CSRF 校验，凭证可从当前进程、全局配置或项目配置解析。
- 新增模型、Python Tool、MCP 与 Skill 资源管理。Python Tool 支持源码上传、只读检查、可复制示例和 schema 校验；Skill 支持候选扫描、逐项复核导入、冲突确认、文件树浏览以及 Markdown/代码高亮预览。
- 新增 Agent 外观配置和图标资源上传；Agent 本地标识默认使用带随机后缀的稳定 ID，表单统一标明必填、选填和自动生成字段，并提供文件拖放、多选、选择器、数据表、对话框与代码预览等共享 React 组件。
- 新增 Studio 会话工作区：单行紧凑会话列表、流式正文与思考/工具 activity、上下文窗口用量、附件入口、三档审批策略、`/goal` / `/plan` 命令和运行模式条。审批等级从下一轮实时生效，生成期间发送按钮切换为暂停/停止控制。
- 新增 A2UI surface 增量归并、持久化回放和交互回传，支持确认、单选、多选与自定义输入；无 A2UI surface 时，工具、审批和 RuntimeEvent 仍以克制的通用 activity 卡片展示。
- 新增运行资源与任务编排页面，将 Runtime、模型、Tool/MCP/Skill 绑定、路由约束和最近调度投影为可检查的 DAG；节点根据画布宽度自适应布局。
- 新增 AgentKit manifest、Codex Agent 构建与运行服务、资源/能力目录、操作事件流、Agent 头像资产以及本地 OTLP Trace 存储与查询能力。
- `agentengine hermes deploy` 新增可重复的 `--env KEY=VALUE` 与 `--env-file`（dotenv 或 JSON 对象），并可自动发现当前目录 `.env`；优先级为 `--env` > `--env-file` > 当前进程环境 > 自动 `.env`。显式环境参数会进入新建或更新 payload，未显式指定时更新已有 Hermes 不覆盖服务端环境配置。OpenClaw deploy 同步复用该解析规则并新增 `--env-file` 与自动 `.env` 加载。
- 新增 React Studio 专项 CI 门禁，覆盖协议归并、组件行为、TypeScript、生产构建、样式契约、桌面浏览器烟测和常见分辨率响应式烟测，并校验随 Python 包分发的静态产物与 React 源码一致。

### 变更

- Runtime 启动路径收敛到显式的 factory、adapter 和 conversation execution 边界；CLI、Web、A2A、AG-UI 与 Studio 共用同一运行时装配逻辑，减少模块级全局 runner 和重复 SSE 实现。
- Codex 从旧 runner 路径收敛到 `CodexRuntimeAdapter` 与官方 app-server transport，补齐模型代理、HOME 隔离、审批/沙箱策略、全局凭证继承、结构化交互事件和中断后的流式 transport 回收。
- Responses 输入、会话历史、运行事件、tool/approval/A2UI activity 和 usage 在服务端统一投影；`/v1/responses` 保持主要会话接口，`/v1/chat/completions` 继续作为 OpenAI-compatible 协议入口，而不是 Studio 页面路由。
- Studio 前端源码位于 `ksadk/studio/react-ui`，Python 包中的 `ksadk/studio/static` 只保存其生产构建产物；首次交付不引入另一套 vanilla Studio 前端。
- Studio 桌面布局统一适配 MacBook 14 英寸及常见 2K/4K 视口；导航、DAG 画布、会话列表、Composer、深浅色主题和 Trace 详情共享设计令牌与响应式规则。手机竖屏不属于 `0.8.1` 支持范围。
- 删除 `langfuse_exporter.py`、`runners/utils/langfuse.py`、`LANGFUSE_USE_CALLBACK` 和 Langfuse SDK callback 路径；`tracing` extra 不再安装 `langfuse`，仅保留 OpenInference 自动插桩。
- 调整 Python 包依赖边界：`langchain-openai` 仅随 `langchain`、`langgraph` 和 `deepagents` framework extras 安装，不再由基础 `ksadk` wheel 强制安装。这样 Hermes 等不使用 LangChain OpenAI adapter 的运行时可保留其已验证的 OpenAI SDK 版本；选择这些框架的生成项目仍会声明并安装同一受支持版本范围。
- `all` extra 纳入 Codex 支持；Studio 运行与测试依赖补齐 MCP、Pillow 和 Playwright，wheel/sdist 继续只打包 React 生产静态资源而不包含 Node.js 源码依赖。
- `agentengine hermes exec` 增加显式 `--agent` 目标并改为 argv 原样透传，由远端 Pod 执行最终命令策略；普通 argv 不再被猜测为 Agent 名称，`--session` 业务会话 ID 会写入 terminal start frame。
- 用户显式调用 `save_memory` 时向 SDK 记忆后端发送 `flush=True`，保证本次数据完成抽取后再返回；自动轮次保存继续使用后端默认批处理语义。
- `agentengine studio` 默认继续仅监听 loopback，但端口调整为 `8080`；可用 `--port` 覆盖。Studio 前端源码开发代理也使用同一默认端口。

### 修复与性能

- 修复通用 Runner 退化流把 `text/text_delta` 标成 commentary、再为终态另建 final-answer item 的协议错误。普通正文现在从首字符起沿同一个 final-answer item 流式输出并由终态快照完成；显式 commentary 与 reasoning 仍保持独立身份，避免答案混入思考并在结尾整段重复。
- 修复 LangGraph 回调将 ToolGateway 结果序列化为 JSON 文本时，工具审批未被识别为可恢复交互的问题；Responses 客户端现在会收到标准审批项，批准后可继续原工具调用并执行真实副作用。
- 修复 LangGraph 中 ToolGateway 审批完成后向已结束图发送原生 resume、导致副作用虽已执行却没有后续回复的问题；现在会基于已持久化的真实工具结果继续生成最终回答，同时保留原生 `interrupt()` 的 resume 语义。
- 修复 Studio 快速创建向导与模板编排 API 的请求契约，并将 ADK/LangGraph 的源码路径和入口变量完全交由服务端生成；“创建后立即构建并打开会话”现在会实际提交 Build、等待成功后再进入会话。Codex、ADK、LangGraph 三种 Runtime 均按同一流程创建和构建。
- 修复 Codex RuntimeAdapter 事件信封丢失调用方 `agent_id` / `user_id` / `invocation_id` 的问题，避免通过 `/v1/responses` 运行时因作用域校验不一致返回 500。
- 修复通用 Agent 创建与更新部署 payload 未标记敏感环境变量的问题；模型 API Key、Token、Secret 等现在按统一规则写入 `IsSensitive`，避免控制面将其按普通变量处理。
- 修复 Codex ManagedRuntime 的本地声明构建与请求组装：部署/`--dry-run` 会加载项目 YAML、计算 manifest SHA-256 并传给控制面，而不把部署参数误当作 Agent manifest。
- 修复 Codex 中断后 SDK transport 残留后台等待任务，避免事件循环退出阶段挂起。
- CloudMonitor traces 专用 endpoint、protocol 和 headers 分别优先于通用配置；`CLOUD_MONITOR_OTLP_TRACES_HEADERS` 与 `CLOUD_MONITOR_OTLP_HEADERS` 都支持 RFC 3986 percent-encoded values。
- `CLOUD_MONITOR_APP_KEY` 降级为一个版本的过渡 fallback：仅当 traces 和通用 headers 环境变量都整体缺失时才翻译为 `Ksc-Appkey`。任一 headers 变量已提供但无有效 `Ksc-Appkey` 时 fail closed，不混入旧 AppKey。
- AgentEngine 托管 runtime 在模块级 `ksadk.server.app:app` 与 `BaseRunner.run_server()` 两个真实入口都按 `KSADK_A2A_RUNTIME_ID` 挂载 discovery-only `/.well-known/agent-card.json`；卡片明确声明 `streaming=false`，不开放 JSON-RPC、REST Task 或其他 A2A 数据面路由。
- `A2ASpaceClient.from_env()` 优先读取 `KSADK_A2A_SPACE_ID`，并保留对单元素 `KSADK_A2A_SPACE_IDS` JSON 数组的兼容读取。
- A2A 核心依赖改为 `a2a-sdk[fastapi]`；PostgreSQL TaskStore 支持移到可选 `ksadk[a2a-postgres]`，discovery-only runtime 不再因 A2A 被强制安装 PostgreSQL adapter。会话系统既有 `asyncpg` 依赖保持不变。

### 兼容性、迁移与评审边界

- `0.8.1` 是 AgentKit Studio 的首次交付，不存在从 `0.8.0` Studio 或 vanilla Studio 迁移的问题。Studio 只有一个 React 前端入口；自研 UI 仍可直接消费 Responses/SSE、RuntimeEvent、AG-UI/A2UI 和运行控制 API，不要求使用 React。
- RuntimeEvent 主路径升级为 canonical `schema_version=2`：runtime、协议投影、事件存储、回放与最终输出选择统一以 v2 为唯一事实来源，不再沿用 v1 additive 演进。v1 事件转为只读兼容投影，不接受新的 v1 写入；未声明的下游消费者收到终端快照，已升级的消费者显式选择 identity-aware 的 replace 语义。
- RuntimeEvent 能力描述：`RuntimeEventVersions=[1,2]`、`RuntimeEventDefault=2`、`RuntimeEventV1ProjectionModes=["snapshot_only","identity_replace"]`、`RuntimeEventV1ProjectionDefault="snapshot_only"`。
- 本地 Web UI、Studio react-ui 与 Hosted UI 必须配套与本次 Python 发布一致的 identity-aware 版本，才能按 run/scope/item/part identity 正确归并流式与回放输出。
- 旧 `LANGFUSE_*` 凭证不再创建 SDK callback/exporter。迁移时把 Langfuse OTLP endpoint 与 Authorization header 配置到标准 `OTEL_EXPORTER_OTLP_*`。
- 新部署使用 `CLOUD_MONITOR_OTLP_TRACES_HEADERS` 或 `CLOUD_MONITOR_OTLP_HEADERS` 提供 `Ksc-Appkey`；`CLOUD_MONITOR_APP_KEY` 仅用于旧控制面的短期兼容。
- A2A 环境变量明确区分部署期 `KSADK_A2A_RUNTIME_ID` 与注册后 `KSADK_A2A_AGENT_ID`；v1 discovery card 只依赖前者。
- Codex `ksadk init` 的本地 `web`/Responses 运行与 ManagedRuntime 请求组装已验证；真实云端部署仍依赖服务端发布 Runtime catalog、对应 Linux runtime image 和内联 manifest 的公开控制面契约。该服务端能力未在本次 SDK 发布中宣称可用，SDK 不会把 Codex 静默降级为 Code 部署。

### 文档

- 同步中英文 README、Studio CLI、可观测性、环境变量、知识库与记忆库指南；新增可从左侧导航进入的 AgentKit Local Studio 指南，补充首次 Studio 交付、React 源码/构建产物边界、运行控制与交互协议、默认 OTLP 双写、显式关闭、header 优先级、旧 AppKey 边界以及 Hermes session 语义。

### 发布记录

- Python：`ksadk==0.8.1`
- 内置 Web UI：`@kingsoftcloud/ksadk-web@0.3.1`（source `b4e9f938828ef669347dadb7f0eb3f0a01747a6a`）
- AgentKit Studio：首次交付，React 单一前端随 Python wheel 分发生产构建产物
- 当前状态：内部发版候选；相对 `0.8.0` 的 Studio、Runtime、Codex、可观测性、CLI、依赖与文档变更均记录于本节
- 本地发版验证：Studio 快速创建、构建和会话入口已覆盖 Codex、ADK、LangGraph；`ksadk init -f <codex|adk|langgraph>` 生成的三套模板均已通过 `ksadk web`、`/v1/responses` 本地对话和 `ksadk deploy --dry-run` 请求规划验证。ADK、LangGraph 另已完成隔离环境中的真实部署和调用；Codex 真实云端部署待上述服务端 Runtime 上线后复验。
- PyPI、tag、GitHub Release 与公开文档站仍须通过受信 workflow 和维护者批准后发布

## [0.8.0] - 2026-07-29

### 亮点

- **统一 Runtime 基座**：冻结 `RuntimeEvent v1` 信封和六动词 `RuntimeAdapter`，补齐事件存储、按会话事件序号（`seq_id`）续订的订阅、共享 parser 与历史回放。ADK、LangGraph、A2A、Harness 和 Codex 新集成均以这一契约交换运行状态，而不是各自定义一套 SSE 语义。
- **Hosted UI 进入 AG-UI + A2UI 轨道**：在不改变 OpenAI Responses 既有请求/响应语义的前提下，增加 capability 协商后的 AG-UI transport 和 A2UI activity 投影；无法协商时仍走 Responses fallback。
- **可诊断的会话连续性**：runtime storage 成为会话状态的权威来源，补全结构化 Responses 历史投影、请求 metadata 透传、run 订阅心跳与 idle SSE 保活，刷新、续订、审批和恢复都能基于已持久化事件排查。
- **Codex 成为一等 Runtime**：支持 macOS、Windows 和 Linux 原生子进程调试；`agentengine.yaml` 即 Agent，无需 `agent.py` 或 Docker。ManagedRuntime 使用内联 manifest 部署，不把代码、凭据或开发机平台二进制打进云端制品。
- **可组合的运行形态**：加入 A2A wire 1.0 runtime、HarnessApp、CodexRuntime 和 Skill Space 路由；这些能力均保留本地与契约测试，生产环境互操作仍按各部署环境的 Runtime catalog 和凭据策略验收。

### 新增

- **事件与 adapter**：新增 RuntimeEvent schema、严格反序列化校验、RuntimeEventStore、session 级订阅、共享 projection/replay parser，以及 ADK/LangGraph 的 adapter contract tests。未知事件不能绕过事件边界进入 replay。
- **AG-UI 与 A2UI**：新增 AG-UI route group、RuntimeEvent 到 activity 的投影、A2UI core/renderer/fixture viewer 和可持久化 action 记录。审批不是另一套 UI 协议，而是事件流中的受控交互状态。
- **A2A**：新增 Agent Card、Protocol Runtime、PostgreSQL TaskStore、account + runtime 复合 owner identity、Task cancel/resume adapter、Space 内动态发现、credential provider、egress policy 与 A2A event adapter。AgentEngine 的托管 composition root 使用 Gateway 验证的五元目标绑定和受信 Card probe；它将 resume state 留在 Runtime 本地 durable storage，并为 `external_public` 提供 HTTPS-only、DNS/IP pin、禁代理、拒绝 3xx 的 NAT transport。app factory 直接装配 A2A 数据面路由；`external_vpc` 仍需单独的 VPC dialer。
- **Harness 与 Codex**：新增声明式 HarnessApp composition root，模型/MCP/tool 配置校验和默认只读 sandbox policy；新增基于官方 app-server transport 的 CodexRuntime、生命周期 phase 映射、Responses ↔ Chat 模型代理，以及 `ksadk init --framework codex`、ManagedRuntime build/deploy 契约。
- **框架与 App Factory**：新增 ADK `1.34.x`/`2.x` 兼容层及 CI matrix；server 创建改为 per-app factory/state，路由按职责拆组，WebSocket 也在请求上下文中运行。
- **CLI 与诊断**：新增 `agentengine a2a` 和 `ksadk replay <session-id>`。`replay` 只读取已持久化的 RuntimeEvent，按 `--after-seq-id` / `--before-seq-id` 定位窗口并输出 text 或 JSON transcript；它不重跑模型、工具或副作用，旧式 SessionEvent 也不在此命令的回放范围内。
- **Skills、工具与可观测性**：新增按 `space_id` 定向的 Skill Space 消费路径，并完成 tools、memory、sandbox 和 tracing adapter 的迁移，以便 Harness/runner 在同一运行边界消费它们。

### 修复与性能

- 修复 local/hosted session history 的投影和 metadata 边界，避免刷新后漏失正文、reasoning、tool、approval 或附件状态；恢复请求会先落盘 `resuming` 状态，避免 SSE 返回与持久化状态竞态。
- 修复 run-event 订阅缺少心跳、空闲 SSE 被中间网络断开、MCP API/delete error 行为漂移、Windows ADK 安装与 create-agent streaming 兼容问题。
- 修复 E2B sandbox 执行硬化、workspace 编辑工具选择、Hermes 项目创建，以及 PostgreSQL/in-memory session 后端的连续性与 fail-open 行为。
- 为 agent-scoped session/event 查询增加 covering indexes，降低多会话历史和回放场景下的数据库扫描成本。
- 托管 A2A 在 public-egress 最终投影缺失时按关闭处理；不把 Runtime reasoning、checkpoint handle 或 resume target 写入公开 A2A Task/Message metadata，取消成功后清除 Runtime-local resume state。

### 兼容性、迁移与评审边界

- OpenAI Responses 和 Chat Completions 兼容入口仍是默认基线。AG-UI/A2UI 是可选 Hosted UI 能力，不会要求现有 Responses 客户端改协议。
- 旧版 LangChain 连续性 / HITL 路径不再是 `0.8` 的兼容性承诺。新接入应使用 LangGraph、ADK 或 `RuntimeAdapter`；迁移时先验证 checkpoint、interrupt 和工具语义。
- 本次 Python 版本为 `0.8.0`，配套 Web 为 `@kingsoftcloud/ksadk-web@0.3.0`。Python release workflow 固定请求该版本，并逐文件校验 npm tarball 的 `dist-ksadk`、同步目录和 wheel 内静态资源；不会静默回退到旧 Web 版本。
- ManagedRuntime 云端运行依赖 AgentEngine Runtime catalog 启用；未配置时保持关闭，不回退到 CodeBuilder。平台控制面和生产 Runtime rollout 仍按各环境独立发布与验收。

### 文档

- 新增 Codex YAML 即 Agent、Codex ManagedRuntime、HarnessApp 与 A2A Runtime 中英文指南。
- 文档导航按开始、本地调试、运行时能力、互操作、构建部署和高级维护重组，并增加 README、站内链接和 A2A Card schema 回归门禁。

### 发布记录

- 已评审 GitHub `main` 源提交：`a76f2de7565ffe34d44a9d17257401fa805de0de`
- Tag：`v0.8.0`
- Python：`ksadk==0.8.0`
- 兼容别名：`agentengine-sdk-python==0.8.0`
- 内置 Web UI：`@kingsoftcloud/ksadk-web@0.3.0`（source `a35ee0411ee0c2a3d64730be4c8ababe4712c59a`）
- macOS / Windows / Linux Codex native smoke、CI、CodeQL、Secret Pattern Audit 和 `make public-preflight`：已通过

## [0.7.0] - 2026-07-15

### 亮点

- **Google ADK 长任务支持 invocation 级断点恢复**：KsADK 记录 ADK invocation 映射和最新工具/Agent 状态恢复点，通过共享 PostgreSQL session backend 支持 Pod 重建后继续同一个 run；控制台可按 runtime capability、checkpoint preview 和恢复风险决定是否展示恢复入口。
- **交互终端改为内容优先的 inline TUI**：`agentengine run` / `invoke` 的聊天界面不再占用 alternate screen，保留终端原生 scrollback；流式文本、工具调用和工具结果按实际到达顺序展示，并支持 `/tools` 折叠或展开工具详情。
- **PostgreSQL 会话故障不阻断 Agent**：配置 PostgreSQL 时，驱动缺失、连接或写入异常会进入进程内存降级态并记录结构化告警；驱动补齐或后台探活恢复后，新会话和后续事件自动恢复写入 PostgreSQL。
- **会话事件更易排查**：新增 `ksadk_session_events_readable` PostgreSQL 视图，将原始事件拍平为消息角色、文本、工具名称、生命周期状态和时间等字段。
- **usage 与可观测数据更准确**：LangGraph 流式 usage 会去重、聚合并优先作为当前轮权威值；Langfuse trace 保留 KsADK 已计算的 usage，避免 exporter 二次推断覆盖正确结果。

### 新增

- ADK Runner 接入 `ResumabilityConfig`、`invocation_id` 映射、递增 checkpoint、恢复审计和 runtime capability 描述；新增 `KSADK_ADK_RESUMABLE` 显式开关。
- TUI 新增 `/tools` 命令、模型选择、输入排队、处理中耗时状态、终端背景自适应和 `/clear` 原生 scrollback 清理。
- 新增 PostgreSQL 会话故障恢复 E2E 校验脚本，覆盖 LangGraph、LangChain、ADK、可读视图以及数据库中断后恢复写入。
- 公开 Fumadocs 文档站新增中英文云端部署指南，覆盖云账号配置、`launch`、`build`/`deploy`、Code/Container、KCE、VPC、持久化存储、运行时 env 和部署验证；GitHub Pages 子路径下的静态搜索索引改为显式寻址。

### 变更

- ADK checkpoint 只在共享 database session backend 下声明可跨 Pod 恢复；in-memory、local 和 SQLite backend 保留审计信息但不点亮恢复入口。Runtime bootstrap 的 Stop/Resume/checkpoint 字段改为跟随 runner 实际能力。
- 新建 Agent、Hermes、OpenClaw 和 MCP 部署时默认开启公网访问；更新已有资源时，未显式传入网络选项则不覆盖服务端现有配置，仍可通过 `--disable-public-access` 明确关闭。
- `agentengine invoke --message` 默认创建新 session，只有显式传入 session 时才复用，避免多次单次调用意外共享上下文。
- 模型上下文窗口区分 provider 返回的原始上限与扣除系统预留后的有效上限，避免 UI 展示值和运行时裁剪阈值混用。
- reasoning delta 仍实时流式返回，但每轮聚合为一条 `reasoning` 事件持久化，减少 PostgreSQL 写放大。
- 降级期间未写入 PostgreSQL 的旧事件不会自动补写；Pod 重启、迁移或请求切换到其他 Pod 时，历史上下文可能不完整，但当前 Agent 请求继续执行。
- PostgreSQL 连接池操作和关闭增加超时边界，避免数据库网络异常拖住请求或 Pod 退出。
- PostgreSQL session 创建改为数据库级幂等，多个 Pod 并发恢复或创建同一 session 时不会因唯一键竞争误触发降级。
- 公开发布流程统一为内部 `master` 经 clean export 生成公开候选，再通过 GitHub PR、Trusted Publishing 发布主包和兼容别名包；移除旧文档部署路径并补齐导出审计边界。

### 修复

- 修复 ADK 恢复能力关闭时被空消息静默转换为新任务、并发 invocation 映射串线、checkpoint ID 重启碰撞、零事件恢复异常和重复审计的问题。
- 改进 ADK Agent 名称不符合标识符规则时的启动诊断，直接提示非法值、入口位置和可用的修复名称，避免只输出 Pydantic 原始校验堆栈。
- 修复 ADK LiteLLM 非法工具参数补丁返回错误响应类型及重复包装，并补齐 MCP 结果补丁的幂等保护。
- 修复 inline TUI 中工具调用完成后被统一移动到回复末尾、历史重绘影响原生滚动、浅色终端输入区域不清晰等问题。
- 修复 Remote Runner 的 chat stream 将文本 delta 放在顶层时无法解析，导致远程回复内容缺失的问题。
- 修复 LangGraph 流式 usage chunk 重复、缺少 run id 或与最终事件并存时可能重复累计或丢失的问题。
- 修复 LangGraph checkpoint 恢复完成后仍读取源 checkpoint 快照，导致最终输出和后续 checkpoint 元数据停留在恢复前状态的问题。
- 修复 Langfuse exporter 覆盖 KsADK 权威 usage，导致 trace 中 token 数据与运行时不一致的问题。
- 修复 PostgreSQL 恢复后，降级期间创建的 session 无法继续写入 PG 的问题。
- 修复 ADK session 在健康 PostgreSQL 下不刷新其他副本新增事件的问题。
- 修复 DeepAgents 测试 fake model 对空内容 tool call 不产生 stream chunk 的兼容问题。
- 修复 `langchain.agents.create_agent()` 返回 message-state 时，LangChain Runner 丢弃流式文本、思考过程和工具调用/结果并回退为同步执行，以及将 `Command(update=...)` 内部控制对象误作最终正文的问题。
- 修复 Windows Python 3.13 安装 ADK extra 时可能从源码构建 LiteLLM 并因缺少 MSVC linker 失败的问题；显式使用 `LiteLlm` 的用户可先安装官方二进制 wheel。
- 修复 coding profile 未直接暴露 workspace 写文件工具，导致新建文件绕行 dispatcher；同时明确 read/edit 必须串行并让无效编辑参数优先返回准确诊断。
- 修复本地 `agentengine web` 缺少 `ListSessionMessages` action，导致刷新或切换 session 后历史消息无法回显的问题；历史投影保留正文、思考、工具、审批和附件信息。

## [0.6.9] - 2026-07-07

### 亮点

- **控制台会话恢复更稳**：Session 直接返回活跃 run 的结构化状态，刷新、切会话和分享链接进入时不再依赖前端全量扫描事件流来猜测是否需要重连。
- **checkpoint 恢复按钮更准**：`ListSessionCheckpoints` 返回可恢复 checkpoint 聚合结果，避免把终态、过期或禁用 checkpoint 误判成可恢复。
- **长会话历史加载更可靠**：事件列表补齐向后增量续订和向前翻页语义，in-memory、SQLite、Postgres 后端保持一致，支持从最新窗口进入再加载更早历史。
- **token usage 不再少算**：ADK、LangChain、LangGraph runner 会聚合同一轮里的多次模型调用，同时保留最后一次模型调用的 usage，便于服务端同时计算累计消耗和上下文窗口占用。
- **公开发布门禁收敛**：公开仓 CI、源码审计、产物审计、Trusted Publishing 和 GitHub Pages 部署边界继续收紧，发版依赖 GitHub 可信流水线。

### 变更

- Session 响应新增活跃 run 的模式和触发来源字段，用于替代从事件流猜测运行形态的前端逻辑。
- `run_status` 事件继续保持原 `content` 结构，新元数据写入 `metadata` / `state_delta.active_run`，避免破坏旧消费方。
- Runtime event paging 的语义明确为：`AfterSeqId` 用于向后增量，`BeforeSeqId` 用于加载更早历史。

### 修复

- 修复多次 LLM 调用只统计最后一次 usage，导致会话累计 token 消耗少算的问题。
- 修复 runtime 历史分页只靠 offset/limit，长会话首次打开、向上翻页和重连补事件容易错页的问题。
- 修复 `SubscribeRunEvents` hosted/runtime 双链路续订语义不一致，断线重连可能重复消费旧事件的问题。

## [0.6.8] - 2026-07-03

### 亮点

- **Coding Agent 内置工具升级**：内置工具从基础 toolset 升级为可组合的 coding agent 工具层，覆盖文件读取、目录浏览、搜索、单点编辑、批量编辑、命令/代码运行和 Web 访问，并能通过 dispatcher、tool search 或 direct tools 在主流框架中稳定接入。
- **Workspace 编辑体验增强**：读取文件会返回行号、读取范围和文件元数据；搜索会返回搜索范围、匹配数量、上下文行和实际搜索后端；编辑前要求先读取并校验文件状态，片段缺失或多处命中时会给出可重试诊断；新增原子批量编辑能力。
- **Web 工具主线化**：新增 `web_fetch` 和 `web_search`，`web_fetch` 带 SSRF 防护、redirect 后重复校验和 HTML 转文本；`web_search` 支持 fake/http/ksyun provider，只返回 title/url/snippet/rank，不自动抓全文。
- **分层 Compaction Pipeline**：`compact_conversation_history` 从单点 LLM 摘要升级为 L2→L3→L4→L5 分层管道，长会话成本与稳定性显著改善。L2 Snip / L3 Microcompact 是零 LLM 成本的确定性裁剪，仅作用投影层，绝不删 append-only transcript；L5 在 compact 后恢复 working set metadata（最近文件路径、激活工具、pinned state），降低模型失忆。
- **Sandbox 生命周期管理**：会话级 sandbox 支持后台清理、进程退出清理和服务关闭清理，避免空闲 sandbox 长时间占用资源；默认执行超时缩短到 10 分钟，空闲 5 分钟后回收。
- **金山云星流 AI搜索 Provider**：`web_search` 新增 `ksyun` provider，对接金山云星流平台 AI搜索（POST + `webpages` 数组），复用 `KSADK_MCP_KEY`/`KSC_AIPRO_API_KEY` 凭证，返回真实时效 `date` 字段，`KSADK_WEB_SEARCH_SCOPE` 支持 webpage/document/scholar/podcast/video。
- **Hermes / OpenClaw 默认镜像刷新**：Hermes 与 OpenClaw 的默认运行时镜像跟随最新发布版本刷新；具体镜像构建和发布仍以 agentengine-images 仓库为准，ksadk changelog 仅记录 SDK 侧默认消费语义。
- **公开仓治理对齐**：补齐公开仓所需的贡献指南、安全策略、双语 README、Issue/PR 模板、CI、CodeQL、Gitleaks、源码审计、产物审计和发布审批门禁，为统一公开主干做准备。
- **Fumadocs 文档站**：文档站从 mkdocs 迁移到 Fumadocs（docs-site/），对标 veadk github.io，发版时同步部署到 GitHub Pages。

### 新增

- 新增 `tool_dispatcher` 和 `tool_search`：模型可以先搜索工具，再通过统一 dispatcher 调用；旧的 `agentengine_tool_dispatcher` 继续兼容。
- 新增 `get_ksadk_builtin_tools()`、工具描述接口和 built-in tools profile，便于 ADK、LangChain/LangGraph、Remote Responses 等框架接入同一套内置工具。
- Workspace 工具新增批量编辑、行号读取、带上下文搜索、编辑失败诊断和大 diff 输出预算，减少 coding agent 改文件时的误改风险。
- 新增 `web_fetch`，支持公开网页抓取、HTML 转文本、大输出预算和 SSRF 防护。
- 新增分层上下文压缩管道：先做低成本的确定性裁剪和冷上下文压缩，再进入语义摘要，并在压缩后保留最近文件、激活工具和 pinned state 等工作集信息。
- 新增 sandbox 会话管理与自动回收能力，服务退出或会话空闲时会主动释放 sandbox 资源。
- 新增公开发布审计和产物审计命令，覆盖源码、wheel、sdist 和 GitHub Pages 候选内容。
- 新增 GitHub Actions：CI、CodeQL、Release Check、Secret Pattern Audit 和 Publish PyPI；PyPI 发布只由 GitHub Release 发布或手工触发，普通 push `main` 不会发版。
- 新增公开治理文件：贡献指南、安全策略、双语 README、Issue/PR 模板、Dependabot 配置和分支保护基线说明。
- 环境变量：`KSADK_SANDBOX_SWEEP_INTERVAL_SECONDS`（默认 60，0 禁用后台 sweep）、`KSADK_MAX_CONSECUTIVE_SEMANTIC_FAILURES`（默认 0 opt-in）、`KSADK_COMPACT_SNIP_ENABLED`/`KSADK_COMPACT_MICROCOMPACT_ENABLED`/`KSADK_COMPACT_MICROCOMPACT_COLD_ROUNDS`、`KSADK_WORKING_SET_MAX_FILES`、`KSADK_WEB_SEARCH_SCOPE`、`KSADK_MCP_KEY`（注册到 env_registry）。

### 变更

- 长会话压缩接入主流程，并在 checkpoint metadata 中记录压缩阶段、token 变化和工作集信息，便于审计和恢复；原始 transcript 仍保持 append-only。
- ADK 和 Remote Responses 支持 deferred tools 动态注入：模型先通过 `tool_search` 选择工具，下一轮请求再注入对应 direct tool；无法动态绑定 direct tool 的框架继续使用 dispatcher fallback。
- `run_code` 明确定位为 sandbox snippet runner，不作为 shell 替代品；`run_command` 和 `run_code` 继续走 sandbox backend，托管环境不会自动退化到 pod local process。
- semantic summary 增加可配置失败熔断；LLM 摘要失败时可回退到 extractive 摘要，避免长会话压缩因为临时模型错误而中断。
- sandbox 默认超时和空闲回收策略收紧，降低托管运行时的资源占用。
- Serverless 部署默认挂盘策略收敛：仅 Hermes / OpenClaw 默认挂盘，其他框架需显式配置挂盘路径。
- 发布候选同步 `@kingsoftcloud/ksadk-web@0.2.16` 静态资源，确保 PyPI wheel 内置 Web UI 与最新 npm 发布版本一致。
- 公开审计规则更准确，减少文档站和公开服务 endpoint 的误报，同时继续拦截内部路径、私有地址、凭证样例和不应发布的构建产物。
- 公开包元数据和 schema URL 统一指向 GitHub / GitHub Pages。
- 清理测试和示例中的本地路径、内部域名样例，避免公开仓携带开发机或内部环境信息。
- `.gitignore` 补齐公开仓规则，继续放行 `.github/`，并防止 `.pypirc` 等发布凭证误提交。

### 修复

- 修复并行工具调用场景下，压缩裁剪可能留下孤立 tool result 的问题。
- 修复 semantic summary 熔断默认值与文档不一致的问题，默认保持关闭，由用户显式启用。
- 修复真实运行事件中工具名称和参数位置不同导致 L2 裁剪无法生效的问题。
- 清理未完成的失败工具配对统计，避免 checkpoint metadata 误导排障。

### 移除

- 内部部署材料：`Makefile.openclaw`、`Makefile.promo.Dockerfile`、`.pypirc.example`、`deploy/helm/ksadk-docs/`（文档站已迁 github.io）。
- 内部文档：`docs/internal/`、`docs/archive/`、`docs/superpowers/`、`docs/preview/`、`docs/reference/OpenClaw*`、`docs/reference/assets/openclaw_*`、`docs/README.md`、`docs/release/`。
- 内部运维 skills：`skills/agentengine-cli-ops`、`skills/agentengine-cluster-debug`、`skills/agentengine-hermes-lifecycle`、`skills/agentengine-openclaw-oneclick-deploy`。
- `examples/`（已迁移到 [ksadk-samples](https://github.com/kingsoftcloud/ksadk-samples) 仓库）。
- `.env.example`（ksadk 本体不需要，各 demo 自带）。

### 文档

- 文档站从 mkdocs（public-docs/）迁移到 Fumadocs（docs-site/），对标 veadk github.io：品牌色、hero 动效、架构图 SVG、mermaid 时序图、ImageZoom、双语切换、CLI 顶层入口、best-practices 教程、llms.mdx 等。
- `docs/reference/ksadk环境变量参考.md`：补齐 0.6.8 新增环境变量（sandbox sweep/compaction pipeline/web search ksyun）。
- 发版时同步部署 Fumadocs 文档站到 GitHub Pages。

## [0.6.7] - 2026-06-26

### 亮点

- **Checkpoint/Resume 能力协议产品化**：`RuntimeCapabilities.ResumeRun` 新增 `ResumeMode`，LangGraph 声明 `time_travel`，ADK 暂声明 `forward_only`，控制台可据此区分历史回档与语义续跑能力。
- **控制台 checkpoint 查询 API**：升级 `ListSessionCheckpoints`，返回分页恢复点列表、可恢复性、终态、下一节点、阶段进度、创建时间、恢复审计字段和产物摘要。
- **长任务事件订阅重连契约**：`SubscribeRunEvents` 的 `AfterSeqId` 续订行为增加自动化覆盖，客户端可在 5 分钟服务端保护超时后重连，不重复消费已读事件。
- **CancelRun 边界收敛**：明确 KSADK 支持 detached stream 取消与 runner 协作式 `request_cancel()`，不伪装成 LangGraph 节点内强制中断。
- **自定义 UI 与本地 Web 调试产品化**：`agentengine web` 支持自动探测项目声明的 custom UI bundle，`GetAgentUiBootstrap` 返回 `CustomUI`、`RuntimeCapabilities` 和 checkpoint resume capability，便于控制台和项目自研 UI 共用同一能力协议。
- **本地 session/checkpoint 默认策略优化**：本地 `agentengine web` 默认使用 local session backend；LangGraph checkpoint 默认走 SQLite，项目 `.env` 作为本地调试默认配置来源，并规范化 checkpoint backend 配置，降低本地恢复链路对 PostgreSQL 的依赖。
- **LanceDB memory backend 支持**：新增/完善 LanceDB memory backend provider、manifest/schema/registry/render 契约，OpenClaw 可通过统一 memory backend manifest 接入 LanceDB。
- **云监控可观测性双写**：`setup_tracing()` 自动探测 `CLOUD_MONITOR_*` 环境变量，并行挂载 CloudMonitor OTLP exporter（`Ksc-Appkey` 鉴权）和 CloudMonitor Langfuse SDK CallbackHandler（独立 `TracerProvider`），与自建 Langfuse / 标准 OTLP 互不压制，单条 span 可同时上报自建集群与云监控 trace 平台。
- **UI 配置体系重构**：`deployment/ui_config.py` 迁移到顶层 `ksadk/ui_config.py`，server 端统一 `_resolve_agent_ui_spec()` 解析 custom/builtin UI，替换原 `StaticFiles` 挂载，支持按 bundle 路径路由静态文件，custom profile 的 `/chat` 路径自动修正为 `/`。

### 新增

- `ResumeRunActionRequest` 新增 `ResumeInstructionEnabled` 和 `ResumeInstruction` 字段，恢复时可附带自定义指令。
- `model_options.thinking` 为 disabled 时自动向 `extra_body` 注入 `enable_thinking=false` 和 `chat_template_kwargs.enable_thinking=false`，兼容 DeepSeek 等模型；流式输出同步过滤 reasoning 类 output item。
- `DEFAULT_MODEL_POLICY` 每个模型新增 `reasoning: true` 声明，catalog 输出暴露 `reasoning` 字段，供控制台判断模型是否支持思考能力。
- `GetAgentUiBootstrap` 返回 `RuntimeCapabilities` 和 `CheckpointResumeCapability`，控制台可据此判断 CancelRun / Checkpoint / ResumeRun / SessionContinuity 能力。
- Postgres session backend 新增 `KSADK_SESSION_CONNECT_TIMEOUT`（默认 5s），连接失败抛 `SessionBackendUnavailable`、server 返回 503 而非 500；新增 `mask_postgres_session_dsn()` 在日志中脱敏。
- Serverless 部署时将 `ui_profile` / `ui_path` / `ui_url` / `ui_bundle_path` 注入 pod env，使远端 runtime 可解析 custom UI bundle。
- `AgentEngineClient.get_client_bootstrap_config()` 新增 `ignore_dry_run` 参数，Hermes / OpenClaw CLI 在 dry-run 模式下也能拉取服务端默认配置。
- code_builder / container_builder 启动时打印的 env_keys 列表扩展至覆盖 `LANGFUSE_*` / `OTEL_EXPORTER_OTLP_*` / `CLOUD_MONITOR_*` 全部变量，`HEADERS` 类变量同样脱敏；`copytree` ignore 新增 `node_modules` / `.pytest_cache` / `.mypy_cache` / `.ruff_cache`。
- 新增独立模块 `ksadk/runtime_state.py`（`load_state()` 读取 `.agentengine.state`），避免 server 端导入 deployment 模块。
- Langfuse exporter 新增 score event 支持：OTel span 上的 `langfuse.score` event 会被转换为 Langfuse score。

### 变更

- `ListSessionCheckpoints` 成为唯一 checkpoint 列表 action；不再新增单独的 `ListCheckpoints` 正向接口，避免控制台接入两个语义重复的入口。
- checkpoint descriptor 新增 `LastResumedAt`、`ResumeCount`、`ReplayAllowed`、`ExpiresAt`、`CheckpointStatus`，并由服务端基于 `run_resume` 事件聚合恢复审计状态。
- `GetCheckpointResumePreview` 复用同一份 checkpoint descriptor，恢复确认弹窗可直接展示是否已恢复过、是否允许重复恢复、是否过期、下一节点和恢复风险。
- `ResumeRun` 在真正调用 runner 前执行同一套 checkpoint 禁用规则；过期 checkpoint、`replay_allowed=false` 且已恢复过的 checkpoint、process-local/memory checkpoint 会返回 `409 checkpoint_not_resumable`，不会只停留在 UI 禁用。
- `ResumeRun` 保持 `(SessionId, RunId)` 维度 detached resume 互斥；同一 run 重复恢复会返回 `409 resume_already_running`。
- `LangGraphRunner` checkpoint resume 优先使用 `astream(None, stream_mode="updates")`，并将 `StateSnapshot.next` 标准化为 `next_node` / `next_nodes`。
- `BaseRunner` / `ADKRunner` / `LangGraphRunner` 补齐 runtime capability 描述，默认 runner 明确声明 checkpoint/resume/cancel unsupported，ADK 暂声明 forward-only/后续桥接。
- `agentengine web` 本地启动会为 local session、SQLite checkpoint、项目 `.env`、项目 UI bundle 路径注入更一致的默认值，并支持覆盖 project UI dir。
- 本地 Web 启动兼容 Windows 无 `termios` 环境。
- 同步 `@kingsoftcloud/ksadk-web@0.2.15` 静态资源与 reasoning control 文案/配置，保证本地 UI 与 Hosted UI 的模型、思考能力、完整会话历史回显和 custom UI bootstrap 行为一致。
- Hermes dashboard open、本地 dry-run bootstrap defaults、OpenClaw terminal session 参数继续保持和 0.6.6 runtime model policy 兼容。
- LanceDB memory backend manifest 语义收敛，provider 注册、渲染、schema 字段和 OpenClaw 配置生成保持一致。
- 旧 checkpoint 预览 action 统一为 `GetCheckpointResumePreview`。
- `ListSessionCheckpoints` 新增 `OnlyResumable` / `Framework` / `Offset` / `Limit` 过滤参数和 `Total` / `Offset` / `Limit` 返回字段。
- `ResumeRun` 对终态 checkpoint 返回 noop 响应而非直接拒绝。
- server 端静态文件路由从 `StaticFiles` 挂载改为 catch-all `/{requested_path:path}` 动态解析。
- LangGraph runner checkpoint resume 改用 `astream(None, stream_mode="updates")`；checkpoint_ns 不再条件跳过空值。
- OpenClaw model policy 不再检查 `OPENCLAW_MODEL_CATALOG_JSON` 来决定是否跳过 `OPENAI_MODEL_NAME` 注入。
- OpenClaw 终端始终使用 `--session` 绑定会话，不再依赖 `OPENCLAW_TERMINAL_RESUME_ENABLED` 开关。
- Private 链接 `expires-seconds` 上限从 24 小时扩展到 365 天。
- Hermes dashboard open 传递 `region_source`，区分用户显式指定与默认 region。

### 修复

- 修复 `RunAgent(Background=true)` 完成、失败、取消时同一 `InvocationId` 可能写入重复 terminal `run_status` 的问题；`stream_responses_conversation_turn` 仍为终态主写入者，`_DetachedSSEStream` 仅在异常兜底且无已有终态时补写。
- 修复 `RunAgent(Background=true)` 起始态重复写入 `in_progress` 的问题；起始态和终态均由 conversation runtime 统一写入，server 只负责返回后台任务句柄。
- 修复长任务阶段内展示型事件刷新后丢失的问题；conversation runtime 现在持久化并订阅输出 `stage_tool_call` / `stage_tool_result`，但不会为这类展示事件生成 tool receipt，避免子事件错绑 checkpoint。
- 修复本地 `agentengine web` 因 PostgreSQL session backend 不可用导致 `CreateSession` / `ListSessions` 503 的问题，本地调试默认回落到 local session。
- 修复本地 LangGraph checkpoint backend 默认值与 demo/框架路径不一致的问题，默认使用 SQLite checkpoint 以便本地可调试恢复链路。
- 修复项目 `.env` 没有作为本地 Web 默认配置读取，导致本地调试和远端部署配置表现不一致的问题。
- 修复自定义 UI bundle 路径解析优先级不足，项目级 `research-ui/dist` 等 bundle 无法被 local web 自动探测的问题。
- 修复 checkpoint 列表和恢复入口使用不同恢复规则的问题，避免列表/预览显示不可恢复但直接 `ResumeRun` 仍能执行。
- 修复 LanceDB memory backend manifest 中 provider 字段、schema 和渲染输出不对齐的问题。

### 测试与发布

- 新增 ResumeMode、ListSessionCheckpoints 分页/审计字段、GetCheckpointResumePreview descriptor、ResumeRun 禁用规则、SubscribeRunEvents 断线续订和 CancelRun 并发边界回归测试。
- 新增本地 Web UI custom bundle 探测、local session 默认策略、SQLite checkpoint 默认策略、项目 `.env` 读取和 project UI dir 覆盖测试。
- 新增/更新 LanceDB memory backend manifest、registry、render 和 provider 契约测试。
- 新增 CloudMonitor OTLP exporter 并行双写、CloudMonitor Langfuse SDK callback 隔离 provider、token 用量归集（`_prepare_cloud_monitor_spans`）、Langfuse 鉴权 fallback、generic OTLP Langfuse endpoint 自动补 Auth 回归测试，以及本地 HTTP e2e 上报验证。
- 新增 Runner Langfuse 多 callback、disable-thinking 模型选项透传、Postgres session 超时与降级、UI 配置解析、server session app 与 FastAPI 兼容性回归测试。
- ADK event → checkpoint bridge、`run_async(invocation_id=...)` 接入和 ADK checkpoint descriptor 映射延期到 0.6.8。
- 公开发布版本从 `0.6.6` 升级到 `0.6.7`，发布候选固定同步 `@kingsoftcloud/ksadk-web@0.2.15` 静态资源，发布前继续执行 `make public-preflight`、sdist/wheel build 和 `twine check`。
- 镜像构建应固定 `KSADK_PACKAGE_SPEC=ksadk==0.6.7`，再走 staging E2E、GitHub Actions / PyPI Trusted Publishing 和环境门禁。

## [0.6.6] - 2026-06-23

### 亮点

- **统一模型策略 v1**：新增 `AGENTENGINE_MODEL_POLICY_JSON` 运行时策略契约，默认主模型为 `glm-5.2`，多模态模型为 `kimi-k2.7-code`，fallback 模型为 `deepseek-v4-pro`，为 Hermes、OpenClaw 和通用 Agent 提供同一套默认模型语义。
- **通用 Agent fallback**：conversation runtime 对超时、限流、5xx、模型不可用、权限/配额等可恢复模型错误支持 fallback 重试；普通 400 参数错误、业务错误和 tool 错误不会被吞掉。
- **运行时附件与 Hosted 附件打通**：本地 `ksadk-upload://` 与服务端 `ae-upload://` 上传文件统一解析，支持通过 KOP Action 下载 Hosted 附件内容、恢复本地缓存，并在会话/浏览器刷新后继续读取文件。
- **会话列表与事件分页增强**：Session service 新增 `count_sessions` / `count_events`，`ListSessions` 返回 `Total/Page/PageSize`，`ListSessionEvents` 支持 `Offset/Limit/Total`，便于 UI 恢复长任务和历史事件。
- **Hosted UI 稳定性与模型热切换修复**：同步 `@kingsoftcloud/ksadk-web@0.2.13` 静态资源，Hosted `RunAgent` 会随请求透传选中模型的 `ModelMetadata`，确保 reasoning、多模态输入和模型能力判断不会退回默认 catalog；同时修复连续问答后流式消息消失、快速切会话/新建会话时旧流输出回写到当前视图，以及流式 Markdown 表格渲染失败的问题。
- **Hermes 终端执行策略收敛**：抽出共享 terminal exec allowlist policy，OpenClaw/Hermes 终端命令校验共用同一匹配逻辑，简化 allowlist 配置并降低误放行风险。

### 变更

- 默认模型从 `glm-5.1` 升级为 `glm-5.2`，配置向导、项目模板、README、dry-run/help snapshot 和 `DEFAULT_MODEL_NAME` 同步更新。
- `kimi-k2.7-code` 默认模型参数补齐 `temperature=1`，并透传到 Chat Completions / Responses 的 `temperature`、`top_p`、`max_tokens`、`max_completion_tokens` 等 model options。
- OpenClaw 默认 catalog 包含 `glm-5.2`、`kimi-k2.7-code` 和 `deepseek-v4-pro`；图像场景默认优先使用 `kimi-k2.7-code`，显式 `OPENCLAW_MODEL_CATALOG_JSON` 仍保持 catalog 首项优先。
- Hermes deploy 与 OpenClaw deploy 均会注入同一模型策略 env，保留 `OPENAI_MODEL_NAME`、`MODEL_NAME`、`OPENCLAW_DEFAULT_MODEL`、`HERMES_DEFAULT_MODEL`、`HERMES_FALLBACK_MODEL` 等显式覆盖。
- Hermes 本地默认主模型更新为 `glm-5.2`，不再按 KSPMAS / `glm-5.1` 硬编码 fallback 到 `kimi-k2.6`，fallback 改由统一策略或显式 env 决定。
- OpenClaw provider catalog 合并逻辑支持在已有 `OPENCLAW_MODEL_CATALOG_JSON` 上补齐 provider metadata，避免请求级 catalog 被平台默认值覆盖。
- Native terminal session manager 中 OpenClaw 使用 `--session` 绑定业务会话，Hermes 继续使用 `--resume`。
- `AgentEngineClient` 新增 `AttachmentContent` 与 `download_attachment_content()`，并修正 `list_sessions()` 请求字段为 `PageSize`。
- runtime 上传附件会持久化 metadata、本地路径和 MIME 信息；Hosted 附件下载后会写回本地 cache，供 runner、workspace preview 和会话恢复复用。
- 本地 Web UI static 发布候选固定同步 `@kingsoftcloud/ksadk-web@0.2.13`，避免 PyPI wheel 与 npm latest 漂移。

### 修复

- 修复长期记忆 save 返回 `accepted` 时没有被视为完成 tool receipt，导致 conversation runtime 误判工具调用未完成的问题。
- 修复 ADK 短期记忆与运行时附件连续性，避免上传文件、memory context 和 runner payload 在多轮会话中丢失。
- 修复终端执行 allowlist 匹配过复杂、容易误判的问题，统一按共享策略做命令匹配与错误提示。
- 修复 Hosted UI 上传文件在本地 runtime 中只能看到 `ae-upload://` 引用、无法读取真实内容的问题。
- 修复 session/event 列表缺少总数和分页字段，导致 UI 无法稳定展示历史会话、历史事件或长任务恢复状态的问题。
- 修复 OpenClaw TUI 新建 terminal session 时误传不支持的 `--resume` 参数导致启动失败的问题。
- 修复 `agentengine hermes open --chat` 调用 dashboard open 时缺少 region source，导致命令行打开 Hosted Chat 报错的问题。
- 修复 OpenClaw 已存在 `OPENCLAW_MODEL_CATALOG_JSON` 时默认主模型可能被 catalog 首项带偏的问题，并在默认模型目录中声明 `reasoning=true` 以启用思考能力。
- 修复 Hosted Chat 关闭 thinking 后，兼容层或下游模型仍返回 reasoning 时继续展示和持久化思考内容的问题；`thinking.disabled` / `reasoning.effort=none` 会在 runtime 事件层过滤 reasoning 输出。

### 测试与发布

- 新增模型策略、fallback、流式 fallback、OpenClaw env、Hermes env、LangChain patch、附件恢复、session 分页、Hosted UI 上传文件和终端 allowlist 覆盖测试。
- 公开发布版本从 `0.6.5` 升级到 `0.6.6`，发布包固定同步 `@kingsoftcloud/ksadk-web@0.2.13` 静态资源并执行 wheel 内容检查；本次发布候选固定使用 `@kingsoftcloud/ksadk-web@0.2.13`。
- `make public-preflight` 已覆盖 secret audit、public path audit、全量 pytest、sdist/wheel build 和 `twine check`；0.6.6 wheel/sdist 检查通过。
- 这是 Hermes/OpenClaw 默认镜像重建前置版本；镜像构建应固定 `KSADK_PACKAGE_SPEC=ksadk==0.6.6`，再走 staging E2E、GitHub Actions / PyPI Trusted Publishing 和环境门禁。

## [0.6.5] - 2026-06-15

### 亮点

- **公开定位与正式发布收敛**：将项目首页、README、PyPI metadata 和公开发布说明统一为 Agent Runtime Platform 口径，并将正式发布版本推进到 `0.6.5`。
- **Hosted/local UI 真源收敛**：`@kingsoftcloud/ksadk-web@0.2.8` 已发布到 npm，本地 `agentengine web` 静态资源默认从 `@kingsoftcloud/ksadk-web@latest` 的 `dist-ksadk` 同步；共享 UI 源码只在 `ksadk-web` 维护，`ksadk-python` 源码分支不再跟踪生成的 `ksadk/server/static/**`。
- **部署环境变量边界修复**：`agentengine deploy` 和 `agentengine launch` 新增 `--env` / `--env-file`，显式传入的运行时环境变量进入部署 payload；真实 `.env` / `.env.local` 不再打入 Code、Container 或 MCP 构建上下文，`.env.example` 继续保留。
- **Sandbox 稳定性兜底**：E2B sandbox 创建后增加命令与文件系统 readiness 探测，默认对短暂 `NotFoundException` / `FileNotFoundException` 做指数退避重试，降低 Pod 内首次调用 `run_code` / `run_command` 的偶发失败。
- **会话连续性与长任务恢复增强**：runner payload 增加 `invocation_id`，LangGraph checkpoint resume 保留 `checkpoint_ns`，checkpoint event 透传业务阶段、摘要、下一步动作和状态，便于 Hosted/local UI 恢复长任务语义。
- **长期记忆查询兼容修复**：SDK LTM 查询解析兼容上游返回的 `Memory` 字段，避免记忆已写入但 `load_memory` 查询为空。
- **镜像仓库凭证语义修复**：个人版 KCR 继续允许 `KSYUN_ACCOUNT_ID` 兜底用户名；企业版 KCR 和第三方 registry 必须显式设置 `KCR_USERNAME` / `KCR_PASSWORD`，避免错误把云账号 ID 当企业镜像用户名。
- **公开门禁增强**：发布构建新增 wheel 内容检查，禁止旧 `ksadk/server/web-ui/` 源码或构建产物残留进入 PyPI wheel；源码仓库同样不再跟踪本地 UI 副本，并继续执行公开定位、敏感词扫描、PyPI metadata、README 和测试门禁。

### 发布说明

- 这是修复 0.6.3 公开页面和 PyPI 元数据口径的正式补丁版本；已发布到 PyPI 的 0.6.3 元数据不可覆盖，因此通过 0.6.5 发布修复。
- 0.6.5 通过 GitHub Release 和 PyPI Trusted Publishing 发布，发布包在构建时同步 `@kingsoftcloud/ksadk-web@latest` 静态资源。
- `@kingsoftcloud/ksadk-web@0.2.8` 已作为 npm `latest` 发布；`agentengine-hosted-ui` 和 `ksadk-python` 后续默认从 npm release 消费，不再维护共享 UI 源码或本地 tarball。

### 运行时修复

- `/v1/responses`、`/v1/chat/completions` 和 `RunAgentAction` 支持透传 `account_id` / `AccountId`，并写入 `PlatformInvocationContext`，便于 Skill、Workspace、Sandbox、Memory 等运行时能力按账号边界读取当前调用上下文。
- 新增 `get_current_invocation_context_or_default()`、`get_current_user_id()` 和 `get_current_account_id()`，工具或业务代码可在当前 turn 内安全读取用户和账号上下文；无调用上下文时返回显式默认值。
- 修复 dashboard/open/share 在全局配置注入 `KSYUN_REGION` 时可能覆盖当前 `.agentengine.state` region 的问题；命令行显式 region 仍优先。
- 修复 LangGraph checkpoint resume 丢失 namespace、checkpoint 列表缺少业务阶段字段的问题。
- 修复 LTM SDK 查询解析不能识别 `Memory` 字段的问题。
- 修复 E2B sandbox 创建后立即执行命令或写文件时可能遇到短暂 NotFound 的问题。
- 修复 Python 3.10 环境中 workspace router 误用 Python 3.11 `datetime.UTC` 的兼容性问题。

### 构建与发布修复

- `make sync-ksadk-web-static` 默认改为 `npm pack @kingsoftcloud/ksadk-web@latest`，并保留 `KSADK_WEB_RELEASE_URL` 显式 tarball 兜底。
- 新增 GitHub Actions PyPI Trusted Publishing workflow：发布前同步 KSADK Web static、执行 `make public-preflight`，再通过 OIDC 上传到 PyPI，不再依赖长期 PyPI token。
- PyPI wheel 构建前会同步 `dist-ksadk` 并把 `ksadk/server/static/index.html` 与静态资源打入 wheel；源码 checkout 缺少 static 时只提示运行同步命令，不在运行时联网拉 npm。
- `public-build-check` 在 `uv build` 和 `twine check` 之间增加 wheel 内容检查，确保旧 `ksadk/server/web-ui/` 源码、`node_modules` 和历史构建产物不会混入发布包。
- 知识库/长期记忆 SDK 依赖下限提升到 `kingsoftcloud-sdk-python>=1.5.8.94`，用于适配最新 SDK LTM/KB 返回结构与运行时打包要求。
- Code、Container、MCP 构建统一排除真实 `.env*`，只保留 `.env.example` / `.env.sample` / `.env.template` 这类模板文件。
- Container、MCP、OpenClaw、Serverless 镜像凭证解析统一企业版/个人版/第三方 registry 边界，避免生成错误鉴权 payload。

## [0.6.3] - 2026-06-09

### 亮点

- **Hosted UI 联动收敛**：与最新 gateway / server 对齐 hosted `/hosted-ui/chat/`、share link、SSE 订阅和 native terminal 代理契约；`agentengine dashboard open` 继续优先打开托管入口，本地 `agentengine web` 保持调试用途。
- **Skill Space demo 可用性修复**：补齐 `ksadk.toolsets`、Tool Gateway、Skill Runtime 和 Skill Service 相关 package 文件，安装后的 LangGraph 样例可以直接绑定 AgentEngine 内置工具。
- **更新镜像不覆盖用户配置**：OpenClaw / Hermes 更新已有实例时默认只更新镜像和必要运行时字段，不再把本地 shell 或默认值生成的 env/storage/network/memory 配置覆盖到服务端。
- **开源样例门禁增强**：`ksadk-samples` 主推 LangGraph demo 增加 Skill Space、Skill Runtime、Workspace、Sandbox、知识库和长期记忆配置说明，并加入敏感信息扫描与结构校验。

### 修复

- 修复 LangGraph runner 在工具调用后没有文本流式 chunk 时不会输出最终 answer，导致本地 Web UI 存储空 assistant message 的问题。
- 修复 Skill Service KOP/AICP client 在环境化路由下没有按 AgentEngine client 规则映射 region 与必要请求头的问题。
- 修复内置工具 dispatcher 遇到未知 include/tool name 时可能抛异常的问题，现在返回结构化 `unknown_tool` 错误，便于 Agent 继续解释。
- 修复 OpenClaw / Hermes deploy update payload 默认携带 `env_vars`、`storage`、`network` 等配置组的问题，降低客户更新公共镜像时误改生产配置的风险。

### 兼容性说明

- 新建 OpenClaw / Hermes 实例仍会发送完整 env/storage/network/UI 配置；只有更新已有实例时默认改为最小 payload。
- 更新已有 OpenClaw / Hermes 时，如需覆盖模型或环境变量，请显式传入 `--model-base-url`、`--model-api-key`、`--default-model` 或 OpenClaw 的 `--env`；如需覆盖挂盘或网络，请显式传入对应 `--storage-*` / `--enable-vpc-access` 等参数。
- `--no-storage` 在已有实例更新场景下不会删除服务端既有挂盘配置；删除挂盘属于后续需要服务端明确 API 支持的危险操作。

## [0.6.2] - 2026-06-04

### 亮点

- **Skill Runtime 重构**：补齐 Skill Space 远端发现、按需下载、`sha256` 校验、安全解压、instruction-first 加载和 workflow 型隔离执行链路，支持 `local_process` 与 E2B backend。
- **内置 Toolset 渐进式披露**：新增 `get_agentengine_tools(include=[...])` / `describe_agentengine_tools(include=[...])` 的 profile 与工具名选择能力，推荐示例默认使用 `focused + agentengine_tool_dispatcher`，避免每轮上下文暴露所有低频或高风险工具。
- **Tool Gateway 与人工确认语义**：新增统一 Tool Gateway，Workspace 写入/删除、Skill Runtime 执行、sandbox 命令/代码执行等中高风险工具可在 strict 模式返回 `approval_required`，便于 Hosted/local UI 接入人工确认。
- **Workspace 与 Sandbox 内置工具增强**：新增 Workspace 精确片段编辑、轻量 lint、sandbox direct `run_command` / `run_code`，并统一限制在 AgentEngine workspace 或 isolated sandbox backend 边界内。
- **OTel-first 可观测配置**：`setup_tracing()` 优先识别标准 `OTEL_EXPORTER_OTLP_*` HTTP traces 环境变量，业务代码可以只写 OpenTelemetry spans、events 和 attributes，再由后端路由到 Langfuse 或其他 OTLP Collector。

### 变更

- 新增 `ksadk.toolsets` 内置工具入口：`get_skill_tools()`、`get_workspace_tools()`、`get_platform_tools()`、`get_sandbox_tools()` 和聚合入口 `get_agentengine_tools()`。
- `get_agentengine_tools()` 无参保持全量工具兼容；新增 `include=["skill"|"workspace"|"platform"|"sandbox"]`、`include=["focused"]` / `include=["core"]`、以及 `include=["focused", "run_code"]` 这类按具体工具名扩展的选择方式。
- `focused/core` profile 默认只直接暴露 `list_skills`、`search_skills`、`load_skill`、`workspace_status`、`search_workspace_files`、`edit_workspace_file`、`lint_workspace_file`、`component_status`、`sandbox_status`。
- 新增 `agentengine_tool_dispatcher(action, tool_name=None, arguments=None, include=None)`，支持 `list` / `describe` / `call` KsADK 本地内置工具；dispatcher 不接远端 Tool Space 数据库，也不会递归调用自身。
- 新增 `describe_agentengine_tools()`，返回工具分组、描述、风险等级、审批需求、side effects、backend/boundary 等元信息，供 Agent Studio、demo、UI 或调试诊断展示。
- 新增 `list_skills`、`search_skills`、`load_skill`、`execute_skills`，支持按 Skill Space 查询、按 name/alias/tag/description/examples 匹配、下载并读取 `SKILL.md`，以及通过 Skill Runtime 执行 workflow。
- Skill Runtime 请求协议新增 `--request-file` JSON envelope，携带 `workflow_prompt` 和 `skill_names`；保留 `--prompt-file` 兼容，但二者不能同时使用。
- Runtime agent 改为按显式 `skill_names` 或 prompt 命中的技能元数据下载所需 Skill，不再默认拉取同一空间下全部 active Skill。
- 新增公共 Skill Space 追加机制：`KSADK_PUBLIC_SKILL_SPACE_IDS` 会追加在用户 `KSADK_SKILL_SPACE_IDS` / `SKILL_SPACE_ID` 之后，`KSADK_PUBLIC_SKILL_ALLOWLIST` 可限制公共/预置 Skill。
- Skill Service 地址解析支持 `KSADK_SKILL_SERVICE_URL`，也支持按 `KSADK_AICP_ENDPOINT_MODE`、`KSADK_SKILL_SERVICE_ENDPOINT`、`KSADK_SKILL_SERVICE_SCHEME` 自动选择内外网 AICP endpoint。
- 新增通用 sandbox 抽象与 E2B backend，优先读取 `KSADK_SANDBOX_TEMPLATE_ID`、`KSADK_SANDBOX_TIMEOUT`、`KSADK_SANDBOX_ALLOW_INTERNET_ACCESS`，兼容旧的 `KSADK_SKILL_RUNTIME_*` 变量。
- 新增 sandbox direct tools：`sandbox_status`、`run_command`、`run_code`；命令和代码只通过 configured isolated sandbox backend 执行，不退化为宿主机 shell。
- Workspace toolset 新增 `workspace_status`、`list_workspace_files`、`read_workspace_file`、`write_workspace_file`、`write_workspace_files`、`edit_workspace_file`、`lint_workspace_file`、`search_workspace_files`、`delete_workspace_file`。
- `edit_workspace_file` 支持 exact snippet replacement，并在未命中或匹配次数不符合预期时返回 `snippet_not_found` / `ambiguous_edit`；`lint_workspace_file` 支持 Python AST、JSON parse 和通用文本轻量检查。
- ADK Runner、LangGraph Runner 和 DeepAgents Runner 示例/测试接入 Skill Runtime 或 toolset 注入路径；LangGraph demo 默认改为 `focused + agentengine_tool_dispatcher` 绑定方式，并保留业务自定义 tool 与 graph node 示例。
- `component_status` 展示模型、知识库、长期记忆、Skill Space、Skill Runtime、sandbox 和 Workspace 绑定状态，帮助区分“已绑定”“可发现”“隔离执行已启用”等边界。
- 新增 `OTEL_EXPORTER_OTLP_ENDPOINT`、`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`、`OTEL_EXPORTER_OTLP_PROTOCOL`、`OTEL_EXPORTER_OTLP_TRACES_PROTOCOL`、`OTEL_EXPORTER_OTLP_HEADERS` 和 `OTEL_EXPORTER_OTLP_TRACES_HEADERS` 的自动 HTTP traces exporter 支持。
- 当只设置 `OTEL_EXPORTER_OTLP_ENDPOINT` 时，KsADK 会派生 `/v1/traces` 作为 traces endpoint；显式 `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` 优先。
- HTTP headers 支持标准 OTLP 逗号分隔格式，并对 header value 做 URL decode，例如 `Authorization=Bearer%20token`。
- `OTEL_EXPORTER_OTLP_TRACES_*` 配置优先于通用 `OTEL_EXPORTER_OTLP_*` 配置；CLI / runtime template 在只配置 OTLP 环境变量时也会初始化 tracing。
- 环境变量 registry 补齐 AICP endpoint mode、Skill Service endpoint/scheme、Sandbox、Skill Runtime、Artifact 和 OTel 相关变量登记。

### 修复

- 修复 Skill Runtime 长 prompt 通过 shell quoting 传递时不稳定的问题，改为写入 `/tmp/ksadk-workflow-request.json` 后由 runtime agent 读取。
- 修复 E2B Skill Runtime 错误信息可能泄漏 `E2B_API_KEY`、Skill Service token 或 secret 的问题，异常回传会做敏感值 redaction。
- 修复 E2B session 未稳定清理的问题，workflow 执行结束或异常后都会尝试 kill sandbox。
- 修复 public Skill Space 与用户 Skill Space 混用时的去重和 allowlist 边界，避免重复下载或加载非预期公共 Skill。
- 修复 workspace 编辑能力只能整文件覆盖的问题，新增片段级替换和轻量 lint 以降低常见代码/文本改动风险。
- 修复高风险工具直接执行缺少统一审批 envelope 的问题，Tool Gateway strict 模式下会阻止执行并返回 `approval_required`。
- 修复内置工具全量绑定导致 LangGraph demo 上下文过大的问题，默认改为 focused 工具加 dispatcher 渐进式披露。

### 兼容性说明

- `get_agentengine_tools()` 无参仍返回全量内置工具，避免破坏已有 LangGraph/LangChain/DeepAgents 项目；新示例推荐显式使用 `include=["focused", "agentengine_tool_dispatcher"]`。
- `execute_skills`、`run_command`、`run_code`、Workspace 写入/删除等能力仍可显式绑定或通过 dispatcher 调用；dispatcher 调用真实工具对象，不绕过 Tool Gateway 审批策略。
- 当前 dispatcher v1 只调度 KsADK 本地内置工具，不连接控制台 Tool Space、数据库动态工具绑定或远端 Tool Gateway 目录；这些属于后续控制面能力。
- Sandbox 新部署优先使用 `KSADK_SANDBOX_*` 通用变量；`KSADK_SKILL_RUNTIME_TEMPLATE_ID`、`KSADK_SKILL_RUNTIME_TIMEOUT`、`KSADK_SKILL_RUNTIME_ALLOW_INTERNET_ACCESS` 继续作为兼容变量保留。
- Skill Runtime 默认 backend 仍为 disabled；未显式设置 `KSADK_SKILL_RUNTIME_BACKEND` 但存在 `KSADK_SANDBOX_TEMPLATE_ID` 时会自动走 E2B。
- 显式传入 `setup_tracing(enable_langfuse=True)` 仍可强制启用 Langfuse 兼容路径；`LANGFUSE_USE_CALLBACK=true` 仍用于 LangChain / LangGraph callback-only 模式，避免 callback 与 direct OTLP 双写。
- OTel attributes 中的 `score.*` 字段只是后端无关的推荐表达，不直接依赖 Langfuse SDK，也不承诺所有后端都会自动显示为 native score。

## [0.6.1] - 2026-05-28

### 变更

- 将首个公开候选版本调整为 `0.6.1`，用于 GitHub release、PyPI 包元数据和 GitHub Pages 文档站对齐。
- README 中的 Web UI 链接改为中性“Web UI repository / Web UI 仓库”表述，避免在项目首页使用“真源”作为对外标签。
- README 保留安装、文档、仓库和运行时说明；凭证、kubeconfig、私有 registry 等审计边界继续放在安全策略、贡献指南和发布检查清单中维护。
- 公开文档补充双语框架接入与工具/Skill Runtime 页面，增加检测到 runner、ADK 工具注入和 Skill Runtime backend 的 Mermaid 架构图。

## [0.6.0] - 2026-05-27

### 亮点

- **OpenAI 输入语义对齐**：`/v1/responses` 和 `/v1/chat/completions` 对外继续保持各自协议语义，内部 runner 统一消费 Responses-style canonical 输入，并保留 legacy 输入兼容。
- **多模态会话体验修复**：Hosted UI、本地 `agentengine web` 和 `RunAgent` 对图片/文件上传统一使用 Responses content，刷新后可以正确回显附件并继续多轮追问。
- **流式会话恢复**：本地 UI 运行改为后台 detached run，刷新页面或 SSE 断开后可按同一 session / invocation 重新订阅后续事件。
- **本地 Web UI 体验收敛**：默认 sqlite session、低干扰运行状态胶囊、Workspace 预览刷新保护和会话切换行为一起收敛到更稳定的本地调试体验。

### 变更

- `/v1/responses` 对外按 OpenAI Responses 语义接收 `input_text`、`input_image`、`input_file`，内部生成 `input_content`、`input_messages` 和 legacy `input_parts`。
- `/v1/chat/completions` 保持 Chat Completions 对外语义，内部转换到 runner canonical 输入；Chat 图片块 `text` / `image_url` 会转换为 `input_text` / `input_image`。
- 非官方 Chat 文件形态只作为兼容扩展处理，不在文档中伪装成 OpenAI Chat Completions 官方能力。
- `RunAgent` 普通运行支持 `ResponsesInput`，不再只在 resume / approval 场景消费 Responses-style input item。
- LangGraph runner 与 `RuntimeContext` 透传 `input_content`、`input_messages`、`input_parts`、`current_attachments`、`current_attachment_results`、`has_current_files`，并保持旧字段兼容。
- Conversation runtime 在 `KSADK_LTM_BACKEND=sdk` 且 `KSADK_LTM_NAMESPACE` 存在时默认开启 `KSADK_LTM_AUTO_SAVE`，每轮完成后 best-effort 写入 user/assistant 文本及 `agent_id/session_id/invocation_id/model/runner_type` metadata；图片和文件只写附件摘要。
- 本地 UI 新增 `SubscribeRunEvents` action，用于按 session / invocation 从持久化事件流中恢复订阅；该能力不改变 `/v1/responses` 和 `/v1/chat/completions` 的 OpenAI-compatible 对外协议。
- `agentengine web` 在用户未显式配置 STM 时，默认给 LangGraph、LangChain、DeepAgents、ADK 启用项目级 sqlite session，路径为 `.agentengine/ui/sessions.sqlite`。
- 本地 Web UI static 同步逻辑改为先清空 `ksadk/server/static` 再复制当前构建产物，避免旧 chunk 残留造成 UI 行为漂移。
- `ksadk/server/web-ui` 和 `ksadk/server/static` 同步自 `agentengine-hosted-ui`，并新增同步契约测试，明确 Hosted UI 是当前 UI 真源。
- OpenClaw 默认 runtime 更新到 `2026.5.22`，同步 CLI、Makefile、Dockerfile、用户自定义镜像模板、控制面 bootstrap 默认值和测试断言。
- 文档补充 OpenAI 双协议边界、runner canonical 输入字段、KsADK 扩展字段，以及如何判断当前轮是否包含文件。
- 新增 ksadk 开源准备计划文档，梳理未来拆出中性 UI core、Hosted UI 真源和本地 static 派生产物的演进方向。

### 修复

- 修复 `inlineData` 图片上传后 `current_attachments` 为空，且 `attachments` 也没有值的问题。
- 修复 Responses `input_image.image_url` data URL 未稳定进入 runner payload 和会话事件回放的问题。
- 修复 Responses `input_file.file_data` / `file_url` 在会话回放中无法还原为附件展示的问题。
- 修复 conversation runtime 落库时只保存 display 文本和附件提示，导致刷新后图片变成纯文本占位的问题。
- 修复 Hosted UI 回放事件时未识别 Responses `input_file.file_data` / `input_file.file_url` 的问题。
- 修复 server responses session mirror 在 `account_id` 为空或 PostgreSQL duplicate session 错误文本变化时可能失败，导致 Hosted UI 上传图片后报“连接断开或生成出错”的问题。
- 修复刷新正在流式输出的会话时，订阅增量事件被单独构建成多条空“思考过程”消息的问题；恢复路径现在先合并完整 session events，再重建消息列表。
- 修复会话列表重复项、活动 invocation 判定过早失效、运行中会话锁住其他 session 切换等 UI 状态问题。
- 修复 Workspace 文件列表自动刷新时把当前 Markdown/HTML/文本预览强制切回编辑态的问题。
- 修复本地 web Ctrl+C 退出时暴露 Python threading shutdown 栈的问题。
- 修复 lazy chunk hash 变化后旧页面请求历史 `CodeBlock-*.js` 404 时不能自动恢复的问题。
- 修复本地 static 构建产物残留导致 `ksadk/server/static` 与 `ksadk/server/web-ui/dist` 不一致的问题。

### 兼容性说明

- OpenAI 官方字段语义保持不混写：`/v1/responses` 与 `/v1/chat/completions` 对外仍分别遵循各自协议；`attachments`、`current_attachments`、`has_current_files` 等字段仍是 KsADK runner 扩展，不属于 OpenAI 官方字段。
- `input_parts`、legacy `Messages + inlineData/fileData`、历史附件 fallback 均继续保留，避免现有业务 runner 和老客户端直接断裂。
- 非图片文件在 Hosted UI 中优先走上传引用并生成 `input_file.file_url`；Responses API 仍支持 `input_file.file_data` 作为内联文件内容。
- `KSADK_LTM_AUTO_SAVE` 是 KsADK 平台增强能力，不改变 OpenAI Responses / Chat Completions 对外协议语义；自动保存失败只记录 warning，不影响主回复。

## [0.5.9] - 2026-05-25

### 亮点

- **Responses API 官方会话语义对齐**：`/v1/responses` 支持 OpenAI Responses API 的 `conversation`、`safety_identifier`、`prompt_cache_key`、`user`、`store` 字段，并按官方语义把 `conversation` 映射为内部 session，把 `safety_identifier` 映射为最终用户标识。
- **Langfuse UserID / SessionID 修复**：直连 `/v1/responses` 时不再固定写入 `user`，Langfuse trace 会优先使用 `safety_identifier` 和 `conversation`，并兼容新旧 span attribute key。
- **运行时依赖与记忆后端兼容增强**：code mode 默认依赖升级到新版 `kingsoftcloud-sdk-python`，补齐 `ksadk_runtime_common` 记忆后端渲染和注册能力，改善 ADK memory / SDK LTM 在运行时镜像中的可用性。
- **文件上下文当前轮语义优化**：runner payload 增加 `has_current_files`、`current_attachments`、`current_attachment_results`，把“当前最新 user turn 是否带文件”和“历史有效附件 fallback”明确拆开，避免业务 agent 在追问轮次误判仍有新文件上传。
- **Skill Runtime 渐进式披露优化**：ADK 注入 Skill Runtime 时先只把远端技能 manifest 写入 agent instruction，引导模型按需调用 `execute_skills(..., skill_names=[...])`；runtime agent 再按显式 `skill_names` 或 prompt 命中的技能名下载并加载对应技能，避免每轮对话暴露完整技能包或拉取同一空间下全部 active 技能。

### 变更

- `/v1/responses` 在同时传入 `conversation` 与 legacy `session_id` 且不一致时返回 `400`，避免双会话语义冲突。
- `/v1/responses` 在同时传入 `conversation` 与 `previous_response_id` 时返回 `400`，与官方二选一语义保持一致。
- Runtime 接口文档补充 `/v1/responses` 推荐字段、legacy `session_id` 边界，以及 Hosted UI Action 与 OpenAI-compatible endpoint 的会话语义差异。
- Runner 输入、LangGraph state 和 `RuntimeContext` 透传当前轮附件字段：`has_current_files`、`current_attachments`、`current_attachment_results`；原 `attachments` / `attachment_results` 继续表示最近有效附件上下文，保持历史 fallback 兼容。
- OpenClaw bootstrap 支持通过 memory backend patch 禁用指定插件并清理插件 slot，避免 memory 配置切换后遗留旧插件配置。
- 新增 `KSADK_PUBLIC_SKILL_SPACE_IDS` 环境变量，公共 Skill Space 会追加在用户 `KSADK_SKILL_SPACE_IDS` / `SKILL_SPACE_ID` 之后，并保持去重顺序。
- `execute_skills` 新增可选 `skill_names` 参数，本地进程和 E2B Skill Runtime 后端会通过 `KSADK_SELECTED_SKILL_NAMES` 传给 runtime agent，实现远端技能按需加载。
- 开发测试依赖补充 `fastmcp`，`uv sync --extra all` 后可直接运行 MCP runtime e2e 测试。
- `agentengine openclaw deploy` 未显式传 `--name` 时优先复用本地 state 或 init 配置中的 OpenClaw 项目名，避免重复部署时生成新的随机名称。
- `agentengine agent list` 默认隐藏 OpenClaw / Hermes 专用框架实例，显式传入框架筛选时仍可查看。

### 修复

- 修复 `/v1/responses` 直连 runtime 时 Langfuse UserID 固定显示为 `user`，导致不同最终用户无法区分的问题。
- 修复 Langfuse exporter 只读取旧版 `langfuse.user_id` / `langfuse.session_id` key，导致新版 span attribute 下用户和会话信息丢失的问题。
- 修复 runtime memory backend 渲染缺少必要注册信息时，部署后可能出现 `ksadk_runtime_common` 记忆后端不可用的问题。
- 修复多轮对话中 `attachments` 使用历史 fallback 时，业务代码无法直接判断当前轮是否真正上传文件的问题。
- 修复本地 loopback MCP / FastMCP e2e 在开发机配置 `HTTP_PROXY` 时，请求被代理到本机代理端口而不是临时 MCP server 的问题；远程 MCP URL 仍保留系统代理行为。
- 修复 OpenClaw secretRef / memory backend 组合下旧插件配置不能被显式关闭的边界问题。
- 修复 OpenClaw bootstrap 测试从开发机环境继承 Langfuse / OTEL 变量后出现非确定性失败的问题。

## [0.5.8] - 2026-05-22

### 亮点

- **Hosted UI 架构重构**：重构 Web UI 的 API facade、RunEngine 状态机、SSE transport、stream protocol、capability plugin、hooks 与 Zustand stores，降低 `App.tsx` 复杂度，并为长对话、工具调用、工作区、Artifact 和原生 TUI 留出更清晰的扩展边界。
- **工作区与 HTML 预览体验升级**：工作区文件支持路径化访问、同级资源预览、Markdown / HTML / 图片 / PDF 等内容预览、Artifact 面板、zip 导出和更紧凑的文件操作布局；本地 `agentengine web` 与生产 hosted UI 的访问路径语义进一步对齐。
- **Hermes / OpenClaw 远程 TUI 稳定性增强**：托管 runtime 支持终端 WebSocket keepalive，Windows raw terminal mode 增加 ANSI OSC 过滤和 raw mode 保护，减少远程 TUI 空闲或长任务时断连、乱码和输入异常。
- **默认运行时刷新**：Hermes 默认 runtime 更新到 `2026.5.16-ksadk-v1`，OpenClaw 默认 runtime 更新到 `2026.5.20`，并同步 CLI、Makefile、Dockerfile、用户自定义镜像模板和测试断言。

### 变更

- Hosted UI 前端抽出 `src/core/api`、`src/core/run`、`src/core/stream`、`src/core/transport`、`src/core/capability` 等核心层，组件侧统一通过连接组件、hooks 和 stores 消费状态，不再把 action URL 与流式解析散落在页面组件内。
- MessageMarkdown 拆分出代码块、Mermaid、KaTeX 等 lazy chunk，新增前端契约测试、run engine 测试、SSE parser 测试、workspace 测试和 plugin registry 测试。
- Hosted UI 运行状态新增更细的 `creating-session`、`uploading-files`、`connecting`、`streaming`、`completing`、`recovering`、`error` 阶段，并支持服务端 ping / tick 更新连接活跃时间。
- `RunAgent` 增加停止接收与远端取消运行的边界区分；后端 runner 新增可选 `request_cancel()` contract，本地 server 增加取消运行 action 与 SSE heartbeat 注释帧。
- HTML / Artifact 预览改用更明确的 sandbox 与 CSP 策略；链接导航和 iframe 事件通过 `postMessage` 通道处理，避免父页面直接读取跨源 iframe DOM。
- 工作区文件服务新增预览类型识别、路径化文件读取和 sibling resource 解析，便于 agent 生成的 HTML 使用相对资源。
- Dashboard private 链接服务端默认有效期调整为 24 小时；CLI 在未显式传入 `--expires-seconds` 时交给服务端默认处理，以兼容尚未升级的控制面，OpenClaw / Hermes 默认仍进入 `/chat`。
- `agentengine create` 的快速开始提示按 Windows PowerShell / cmd.exe 与 POSIX shell 分别生成可复制命令，包含空格的项目目录会被正确 quoting。
- Docker daemon 未运行时，Windows 环境提示用户启动 Docker Desktop，不再输出 Linux `systemctl` 提示。
- Hermes 默认镜像更新为 `hub.kce.ksyun.com/agentengine-public/hermes-agent:2026.5.16-ksadk-v1`，上游 Hermes ref 保持 `v2026.5.16`。
- OpenClaw 默认镜像更新为 `hub.kce.ksyun.com/agentengine-public/openclaw:2026.5.20`，基础镜像 pin 到 `ghcr.io/openclaw/openclaw:2026.5.20-slim@sha256:db199be23add581ef18ca8c8a866af84db13586d5bfcd566c8ac73d8d106eebb`。
- `deploy/openclaw-user-template` 及示例模板默认基础镜像同步升级到 OpenClaw `2026.5.20-slim`。
- 文档补充 hosted UI 生产路由与独立部署说明；`ksadk-python` 继续保留本地 SDK UI 静态资源，生产 hosted UI 由独立服务发布。

### 修复

- 修复 Hosted UI 刷新后运行状态残留、停止接收无反馈、SSE 空闲期间误判超时、Hermes / OpenClaw 长响应缺少中间状态反馈等问题。
- 修复工作区空目录删除、文件夹删除路径归一化、HTML 相对资源预览、新窗口打开 workspace 页面触发下载或访问错误的问题。
- 修复 HTML 预览安全策略中过度放开图片外链或过度收紧导致 agent 生成页面交互不可用的边界问题。
- 修复 CLI 彩色 help 行列对齐问题，避免客户端与终端 help 文本在中文宽度下错位。
- 修复 code mode 依赖安装前环境缺少 `pip` 时不能自动 bootstrap 的问题。
- 修复 Hermes 冷启动时 runtime 目录、安全默认值和 trace 依赖初始化不完整的问题。
- 修复 Windows TUI 复制时误用 OSC52、远程 raw terminal 收到 OSC 背景色序列后残留乱码的问题。

## [0.5.7] - 2026-05-19

### 亮点

- **OpenClaw 默认运行时升级**：默认 OpenClaw 镜像升级到 `ghcr.io/openclaw/openclaw:2026.5.18-slim@sha256:5ea30d02a706c49795ed0a3c1526dec51ed90107a6859e93bf27a663105d1c28`，并适配新版 gateway dist 补丁能力扫描。
- **Hermes 默认运行时升级**：默认 Hermes 上游 ref 与镜像版本升级到 `v2026.5.16` / `2026.5.16`，补齐 OTel / Langfuse 相关运行时依赖与环境变量透传。
- **CLI 入口体验统一**：Hermes / OpenClaw 的状态、打开页面、TUI 入口和浏览器打开行为更一致，减少本地状态文件类型差异带来的误判。

### 变更

- OpenClaw 默认镜像构建改用新版 slim digest；WPS 协作插件改为通过 npm 包 `@wps365/openclaw-wpsxiezuo` 安装，不再携带本地 `openclaw-wps-xiezuo-1.6.0.tgz`。
- OpenClaw 插件预置支持默认全量安装，也可继续通过 `OPENCLAW_PRESET_PLUGINS_ALLOWLIST` 收窄预置插件集合。
- OpenClaw bootstrap 新增 2026.5.18 gateway bundle 结构对应的 `backend-self-pairing` 与 `trusted-proxy-loopback` dist patch 变体。
- Hermes runtime 启动时会在检测到 Langfuse 地址与密钥后尝试开启 trace，未提供配置时保持无凭证启动。
- `agentengine status` 可识别 `.agentengine.state` 中的 OpenClaw 类型并走对应状态查询；Hermes TUI 入口前增加状态预热，降低首次进入远端 TUI 卡住的概率。
- Hermes / OpenClaw status 统一展示 Langfuse trace 地址；`agentengine dashboard open` 默认进入 `/chat`，管理 UI 仍可通过显式 `--path` 打开。
- `agentengine web` 默认自动打开浏览器，新增并保留 `--no-open` 用于只打印 URL。
- 构建链路抽出框架依赖窗口，统一 code builder、container builder 与 deploy manager 对 ADK / LangChain / LangGraph / DeepAgents 的默认依赖补齐逻辑。

### 修复

- 修复新版 OpenClaw 上游 bundle 结构变化导致必需 dist 补丁能力未命中、镜像构建失败的问题。
- 修复 OpenClaw 工作目录下 `agentengine status` 不能自动从 `.agentengine.state` 解析 OpenClaw Agent 的问题。
- 修复 dashboard / web / status 等 CLI 入口在 Hermes 与 OpenClaw 场景下默认页面、浏览器打开策略和下一步提示不一致的问题。

## [0.5.6] - 2026-05-18

### 亮点

- **Skill Runtime / Sandbox 集成预览**：新增面向 Skill Center 的运行时消费链路，支持从 Skill Space 发现技能、按需下载技能包、校验内容哈希并加载执行。
- **通用 Sandbox 底座预览**：新增 `ksadk.sandbox` 通用抽象和 E2B backend，Skill Runtime 通过通用 sandbox session 运行，后续可扩展 Code / Browser / Private 等模板类型。
- **CLI 支持 VPC 网络参数**：`agentengine deploy`、`agentengine launch`、`agentengine openclaw deploy` 在创建和更新 Agent 时可显式传入公网 / VPC 网络配置。

### 变更

- 新增 `ksadk[skills]` extra，首版包含 E2B backend 所需依赖；沙箱团队可基于该 extra 构建 Skill Runtime AIO 镜像。
- 新增 `ksadk.skills` 与 `ksadk.skills.runtime`，包含 Skill Service client、技能包缓存、安全解压、`sha256` 校验、技能 loader、`execute_skills` 工具和镜像内最小 agent 入口。
- 新增 `deploy/skill-runtime/` 镜像交付物，约定镜像内路径 `/home/ksadk/agent.py`，优先通过 E2B SDK 连接控制台创建的 AIO 模板。
- ADK Runner 支持 Skill Runtime 自动发现：本地模式注入技能工具，sandbox 模式只注入 `execute_skills`，并识别通用 `KSADK_SANDBOX_*` 与兼容 `KSADK_SKILL_RUNTIME_*` 环境变量。
- `agentengine deploy` 与 `agentengine launch` 新增 `--enable-public-access / --disable-public-access`、`--enable-vpc-access`、`--vpc-id`、`--subnet-id`、`--security-group-id`、`--availability-zone`。
- `agentengine openclaw deploy` 新增同一组 network 参数，创建和更新 OpenClaw Agent 时都会传入 `network` payload。
- 配置文件继续支持顶层 `network` 与 `deploy.network`，CLI 显式参数优先于配置文件。
- 开启 VPC 访问或传入任一 VPC ID 字段时，CLI 会校验 `VpcId`、`SubnetId`、`SecurityGroupId` 必须同时存在；`AvailabilityZone` 为可选字段。

### 说明

- 这是 Skill Runtime / Sandbox 的集成预览版。当前保证本地 runtime pod 内 Skill Center 消费链路、sandbox backend 基础逻辑、镜像交付物和 CLI network 参数可联调；沙箱团队基于 `0.5.6` 构建 AIO template 后继续做完整业务 E2E，后续修复进入 `0.5.7`。
- Skill Center `ContentHash` 校验保持 fail closed：服务端返回的 `sha256` 与实际 zip 不一致时，KsADK 会拒绝加载该技能包。
- E2B backend 仅使用 SDK 原生 `E2B_API_URL` / `E2B_API_KEY` 环境变量，不把凭证写入代码、文档示例、测试 fixture 或日志。

## [0.5.5] - 2026-05-13

### 亮点

- **`init --from-agent` 兼容性增强**：对已有 Agent 项目做更严格的入口校验，不再盲信失效的 `agentengine.yaml` / `langgraph.json`，降低从 LangGraph、DeepAgents、ADK 等现有项目迁移到 AgentEngine 的手工改造成本。
- **DeepAgents 服务型项目自动适配**：支持 FastAPI / lifespan 中异步初始化 DeepAgents graph 的项目，自动生成 `agentengine_adapter.py` 暴露 `root_agent`，避免用户必须改业务代码或手写适配层。
- **本地调试命令更贴近用户环境**：`agentengine web`、`agentengine run`、`agentengine a2a serve` 会优先进入项目 `.venv` 执行，减少“依赖已装但 CLI 解释器看不到”的问题。
- **默认运行时刷新**：Hermes 默认 base 镜像和上游 ref 更新到 `v2026.5.7`，OpenClaw 默认 base 镜像更新到 `2026.5.7`。

### 变更

- `--from-agent` 会校验入口文件是否存在、入口变量是否为模块顶层可导出对象；函数体内的局部变量不再被误判为可导入 agent。
- `--from-agent` 支持 `src/` layout 项目，生成和加载时自动补齐项目 `src` 导入路径，不要求用户手动设置 `PYTHONPATH`。
- `--from-agent` 支持读取 `langgraph.json` 的 graph target，并在目标变量不可静态验证时自动降级到目录扫描和适配器生成。
- DeepAgents service-style 检测覆盖 `init_agent_resources()`、`create_deep_agent(...)`、`FastAPI(lifespan=...)` 和 `DeepAgentRunnable` 等常见组合；生成的 adapter 会把 AgentEngine 输入映射为服务项目常见的 `message/thread_id` 结构，并归一化输出。
- `agentengine model` / `agentengine config model` 写入当前项目 `.env`，避免误更新父目录或用户主目录下的环境文件。
- code mode 构建会合并并补齐本地运行所需依赖，降低导入已有项目后缺少运行时依赖的概率。
- OpenClaw 微信渠道连接在 web login RPC 不可用时可回退到远端 OpenClaw CLI 登录流程。
- OpenClaw / Hermes 终端 exec 参数校验收口，拒绝空参数、shell 元字符和危险 launcher，减少远端终端命令注入风险。
- OpenClaw runtime bootstrap 与 Hermes runtime 模板补齐若干本地运行和 secretRef 场景下的默认配置。
- 本地构建模板、CLI fallback 默认值和测试断言同步到 Hermes `2026.5.7` / OpenClaw `2026.5.7`，与平台侧默认配置保持一致。

### 修复

- 修复 DeepAgents 项目中 `graph = create_deep_agent(...)` 位于 `init_agent_resources()` 函数体内时，被 `--from-agent` 误识别为模块顶层 `graph` 入口，导致生成的 `agentengine.yaml` 指向不存在变量的问题。
- 修复 DeepAgents / LangGraph `src/` layout 项目在本地 loader、code-mode 入口和生成项目中导入路径不一致的问题。
- 修复服务型 DeepAgents 项目导入阶段过早加载 Daytona、Postgres、MCP 等业务外部依赖，导致 runner 未真正执行前就失败的问题。
- 修复项目 `.venv/bin/python` 为符号链接时，本地调试命令可能误判已经处于项目虚拟环境、从而跳过 re-exec 的问题。
- 修复 `agentengine model` 兼容入口可能把模型配置写到非当前项目 `.env` 的问题。
- 修复 OpenClaw runtime proxy 仅允许 TUI 模式导致远端 CLI fallback 无法复用安全终端通道的问题。

## [0.5.4] - 2026-05-05

### 亮点

- **云上 K8s 多副本会话可恢复**：新增可插拔 session backend 与 PGSQL 共享后端，支持同一 agent 的多个 pod 读取同一份平台 session 列表、turn 事件和轻量状态，用于 Hosted UI 回显与 runtime transcript replay。
- **Hosted UI 原生运行时体验升级**：Hosted UI 支持 capability-driven 原生运行时入口，OpenClaw / Hermes 可通过统一能力声明展示管理入口和安全终端入口。
- **OpenClaw / Hermes 默认运行时刷新**：OpenClaw 默认运行时升级到 `2026.5.4`，Hermes 运行时模板同步 `2026.4.30` 默认镜像与上游 ref，并补齐终端会话控制面能力。

### 变更

- 新增 `KSADK_SESSION_BACKEND` 统一选择 session backend，内置 `memory`、`local/sqlite`、`postgres`；保留 `AGENTENGINE_SESSION_BACKEND`、`KSADK_STM_BACKEND` 作为兼容别名。
- 新增 `KSADK_SESSION_DSN` 作为 PGSQL session backend 主连接串配置，兼容 `KSADK_STM_URL`、`KSADK_STM_DB_URL`；`postgres` 后端缺少 DSN 时会快速失败，不静默降级到本地存储。
- 新增 `PostgresSessionService`，保存平台 session index、turn-level events、轻量 state 与 continuity metadata；表结构包含 `tenant_id`、`workspace_id`、`agent_id`、`user_id`、`session_id` 隔离维度。
- `GetAgentUiBootstrap` 新增 `SessionBackend` 诊断信息，标记 backend 类型、是否 shared、是否 production safe 与 continuity 默认等级；诊断结果不向前端暴露 DSN。
- 修正 `local` 语义：`local` / `sqlite` 均表示本地 SQLite，`memory` 才表示纯内存；K8s 多副本生产场景推荐使用 `postgres`。
- code mode 运行时依赖补齐 `asyncpg>=0.30.0,<1.0.0`，确保部署包启用 PGSQL session backend 时具备数据库驱动。
- Hosted UI 前端协议保持兼容，`CreateSession`、`ListSessions`、`GetSession`、`ListSessionEvents`、`DeleteSession`、`RunAgent` 继续走现有 action，只切换底层 session service。
- LangGraph runner 继续把 `session_id` 映射到 `configurable.thread_id`，P0 只提供平台 transcript replay；完整 runtime checkpoint continuity 仍由业务 agent 配置共享 checkpointer / STM。
- OpenClaw Hosted UI 改为基于 runtime capabilities 选择原生 launcher / chat 入口，新增终端 session 列表、创建、附着和关闭能力。
- OpenClaw runtime proxy 与 bootstrap 同步 `2026.5.4` 默认配置，补齐终端 websocket、proxy auth、gateway token 与 password 处理。
- Hermes runtime app / Dockerfile / 测试同步当前默认镜像，新增 `/_ksadk/terminal/sessions` 控制面，支持远端终端会话的创建、复用和关闭。
- Web UI session 列表、run state 与 terminal session 工具函数补齐单测，覆盖会话恢复、终端状态和 responses 流式状态回收。

### 修复

- 修复 OpenClaw Responses API 与 remote runner 事件互操作问题，改善 responses 流式事件、终端状态事件和 session reload 的兼容性。
- 修复 OpenClaw 原生终端在 gateway token、state token、password 场景下的认证透传问题。
- 修复 Hosted UI 在 session 切换、运行中状态恢复、终端完成 / 失败事件回收时的状态残留问题。
- 修复多模态能力解析对模型目录 capability 的识别边界，避免把不支持的模型误判为可原生处理图片输入。

## [0.5.3] - 2026-04-28

### 亮点

- **Web UI 工作区文件管理重构**：右侧文件区改为可调整宽度、可全屏的工作区面板，上传入口和路径展示收敛为更轻量的布局，并保持打开文件区时左侧对话区可继续正常使用。
- **工作区文件预览能力增强**：支持在 Web UI 内预览文本、Markdown、代码、CSV/TSV、图片与 PDF 文件，便于直接查看上传文件或大模型生成的文件产物。
- **hosted UI 同步链路可移植**：`agentengine-server` 可从完整 `ksadk-python` 源码构建并同步最新 hosted UI；本地缺少 SDK 源码时会尝试从配置的源码远端拉取，避免硬编码个人路径。

### 变更

- Web UI 的工作区面板改为 workspace-relative 路径展示，移除冗余导航行，新增文件类型支持说明、紧凑文件列表、内容预览和 PDF iframe/blob 预览。
- `agentengine-server` Makefile 新增 `KSADK_SOURCE_DIR`、`KSADK_REPO_URL` 与 `sync-ksadk-source`，`sync-hosted-ui` 在源码缺失时自动尝试补齐 ksadk 源码。
- hosted UI 同步脚本在构建前自动执行 `npm ci` 或 `npm install`，降低新机器同步静态资源时的依赖缺失风险。
- code mode 打包随运行时同时携带 `ksadk_runtime_common` 源码，并补齐 `python-multipart` 依赖，覆盖上传文件处理链路。
- ADK runner 在模型不支持原生图片输入时跳过图片二进制直传，并追加明确的系统提示，避免把不支持的图片附件误传给模型。

### 修复

- 修复新版 OpenClaw gateway request stage 形态下 workspace files proxy patch 无法插入的问题，兼容 `2026.4.26` 与更早 `2026.3.28` 形态。
- 修复 hosted UI / 本地静态资源构建产物未同步到 `ksadk/server/static` 与 `agentengine-server/app/static/hosted-ui` 的发布一致性问题。

## [0.5.2] - 2026-04-27

### 亮点

- **工作区文件管理正式进入 CLI 主线**：新增 `agentengine files`，覆盖远端 workspace 的浏览、单文件上传/下载/删除、目录 `push/pull` 同步，并打通 `agentengine agent invoke --local-workspace` 的调用前同步能力。
- **Responses API 兼容显著增强**：`/v1/responses` 从薄兼容壳升级为正式 serializer，支持更接近 OpenAI 的 response object、SSE 生命周期、思考流、工具调用、工具结果和人工审核 / interrupt 渲染。
- **LangGraph custom-state 接入更稳**：`ksadk_prepare_state(payload, session_context)` 成为正式契约，`init --from-agent` 可为 custom-state / ambiguous LangGraph 项目自动生成 adapter 模板。
- **默认运行时和模型目录升级**：默认 OpenClaw 镜像升级到 `v2026.4.24`，承接上游 DeepSeek V4 Flash / V4 Pro bundled catalog、V4 Flash onboarding default、Google Meet participant plugin、realtime voice loop、浏览器自动化和模型目录启动优化；默认 Hermes / OpenClaw 托管配置同步升级到 `glm-5.1` + `kimi-k2.6` 组合。

### 变更

- `/v1/responses` 从薄兼容层升级为更完整的 Responses serializer，新增 `instructions`、`metadata` 请求字段，补齐 richer response object、官方风格 SSE 生命周期，以及 `output_text` / `session_id` 兼容扩展。
- Responses 流式输出新增 reasoning、function call、tool result 与人工审核 / interrupt 渲染，失败和中断场景分别使用 `response.failed`、`response.incomplete`。
- `agentengine invoke` / RunAgent 优先适配 responses 协议事件，同时保留旧事件名兼容，支持通过参数传入 model 和 session id。
- 新增 `agentengine files` workspace 文件管理子命令，支持 `list`、`upload`、`download`、`delete`、`push`、`pull`；输出包含逻辑路径、真实路径、文件大小、传输模式和 `created/overwritten/skipped` 同步结果，支持 `--output json`、路径逃逸保护、`100MB` 默认上传上限与 OpenClaw `action_proxy` / 常规 agent `runtime_direct` 双传输模式。
- `agentengine agent invoke --local-workspace` 支持在 Hermes 远端 native 模式启动前同步本地目录到远端 workspace，自动读取 `GetAgentUiBootstrap` 的 `WorkspaceFiles.MaxUploadBytes`，并支持 `--remote-workspace-path` 与同步进度展示。
- LangGraph / DeepAgents runner 正式化 `ksadk_prepare_state(payload, session_context)` custom-state 契约，hook 可收到完整 normalized payload 与固定 session context，返回非 `dict` 时 fail fast。
- `init --from-agent` 增加 LangGraph 状态形态静态诊断，对 custom-state / ambiguous 图自动生成 `agentengine_adapter.py` 模板并改写入口，对 messages-based 图保持原入口。
- 默认 OpenClaw / Hermes runtime 镜像更新到 `openclaw:2026.4.24` 与 `hermes-agent:2026.4.23`，同步刷新一键部署模板、Dockerfile、Makefile 和文档。
- 默认模型和模型目录进一步升级：Hermes 默认模型保持 `glm-5.1`，自动补齐 `HERMES_CONTEXT_LENGTH=200000` 与 `HERMES_FALLBACK_MODEL=kimi-k2.6`；OpenClaw bootstrap 的 KSYUN 默认目录从 `kimi-k2.5` 升级到 `kimi-k2.6`，并继续使用 `glm-5.1` primary、`kimi-k2.6` fallback / image model。
- 随 OpenClaw `v2026.4.24` 默认镜像，托管 OpenClaw 可使用上游新增的 DeepSeek V4 Flash / V4 Pro 模型目录；DeepSeek V4 Pro / Flash 上游模型卡标注支持 `1M` context，适合长上下文代码库分析和复杂 agentic 任务。
- 中文使用文档新增 `/v1/responses` 使用章节，补齐非流式、流式、思考、工具执行、人工审核和 ksadk 扩展字段说明。

### 修复

- 修复 LangGraph custom-state 图在传入 `{"input": ...}` 时只能走 messages-first 约定、无法显式映射业务 state 的问题。
- 修复 responses 流式中 interrupt 被误包装为 completed 的兼容风险，generic interrupt 继续通过 `response.ksadk.approval_request` 暴露。
- 修复 LangChain / ADK / session continuity 在 `instructions` 注入和会话历史转换中的若干兼容边界，避免指令污染用户 transcript。
- 修复 OpenClaw bootstrap 默认环境变量、secretRef、heartbeat、模型目录生成和 upstream `v2026.4.24` 配置兼容问题。
- 修复 hosted UI / 本地 Web UI 对新 responses 生命周期事件的增量渲染、工具调用和 approval 展示兼容性。

## [0.5.1] - 2026-04-17

### 变更

- 新增 `agentengine hermes` 一等公民资源组，支持 `deploy`、`list`、`status`、`open`、`connect`、`exec`、`pairing`、`delete`，并让 `agentengine invoke <hermes-agent>` 默认进入 Hermes 原生远程 TUI。
- Hermes 以共享 runtime 镜像方式接入，不要求用户本地 `build/push`；新增 runtime 资产、公共镜像工作流，以及 `/`、`/chat`、`/v1/*`、`/_ksadk/terminal/ws` 的统一运行时 contract。
- 新增 OpenClaw 用户自定义镜像模板与示例，支持在平台运行时约束下自定义插件、skills 和默认配置。
- `agentengine openclaw deploy` 新增 `--env KEY=VALUE` 透传能力，允许业务自定义环境变量直接进入容器运行时。
- OpenClaw 部署新增 `OPENCLAW_CHANNEL_BOOTSTRAP_JSON`、Agentspace bootstrap 配置与 `OPENCLAW_BROWSER_SSRF_POLICY_JSON` 透传，便于渠道预配置和内网访问策略收口。
- 新增 `agentengine openclaw repair`，并支持 `agentengine openclaw gateway doctor --fix` 通过控制面直接触发 `doctor-fix` 修复动作。
- code mode 构建新增 Linux Runtime 兼容性 / ABI 校验，关键原生扩展不兼容时会在打包阶段提前失败。
- 默认 Hermes 共享 runtime 镜像更新为 `hub.kce.ksyun.com/agentengine-public/hermes-agent:2026.4.23`，并把构建默认 `HERMES_AGENT_REF` 同步到上游 `v2026.4.23`。
- 默认 OpenClaw 基础镜像 pin 到官方 `ghcr.io/openclaw/openclaw:2026.4.24@sha256:7c4370ff8777555d4c9fe5ab821aaaad7c87188d389a6cf761270725d96ec3e9`，同步刷新自定义镜像模板和一键部署文档。

### 修复

- 进一步完善 OpenClaw managed runtime 在当前 upstream bundle 下的 trusted-proxy loopback、backend self-pairing 与默认 browser 行为兼容性，降低诊断和修复成本。
- 改进 hosted Hermes 运行时默认行为，网关进程改为容器内托管与重启，减少对宿主机 daemon 能力的依赖。
- hosted Hermes 运行时默认补齐 `TERM=xterm-256color` 与统一状态目录布局，提升远端 setup / pairing 交互稳定性。
- Hermes hosted 默认模型进一步收口：对 `glm-5.1` 在未显式配置时自动补齐 `context_length=200000`，并把 fallback model 默认设为 `kimi-k2.6`。
- OpenClaw heartbeat 默认改为 `every=30m`、`target=none`、`isolatedSession=true`，并继续保留 `lightContext=true`，避免心跳占用当前聊天窗口和会话历史。
- OpenClaw 默认模型目录和自动补齐的 primary model 项把 `maxTokens` 基线从 `8192` 提升到 `20000`。

## [0.4.0] - 2026-04-07

### 变更

- 文档体系重构为“使用指南 + 技术设计”双主文档，`README.md` 收口为轻量入口页。
- 增加 hosted-first UI metadata、移动端聊天 UI 和 quick access 刷新重试，收口本地与 hosted OpenClaw 体验。
- 统一附件处理链路，覆盖 hosted/local transcript、runner 输入、replay 和 Web UI 上传，并引入结构化 `attachment_results` 与 OCR fallback。
- 默认 OpenClaw 基础镜像切换到官方 `ghcr.io/openclaw/openclaw`，当前 `Dockerfile` 默认 pin 到 `2026.4.14`。
- 默认内置能力从 `skillhub` 切换为 `clawhub`，同时写入中国镜像源默认配置并更新 strict-mode allowlist。
- 优化 code mode 构建链路，包括 KS3 上传 fallback、依赖缓存复用和目标运行时优先安装 Linux wheel。

### 修复

- 修复 code mode 构建忽略显式 `PIP_INDEX_URL` 和 `UV_INDEX_URL` 的问题。
- 收敛非目标构建机上的源码编译 fallback，减少在 macOS 等环境下误触发本地源码安装。

## [0.3.6] - 2026-03-24

### 变更

- 新增 canonical `agent` 资源组，并统一资源命令与工作流命令的 `--output pretty|json` 输出结构。
- 新增 `agentengine config show` 与 `agentengine config set KEY=VALUE...`，补齐非交互式配置管理入口。
- 新增 `agentengine mcp build`，支持 MCP `Code` / `Container` 双制品构建。
- 新增 `agentengine openclaw channel` 与 `agentengine openclaw gateway` 命令组，补齐 OpenClaw 接入、排障和诊断入口。
- `agentengine dashboard open` 现可在 OpenClaw 工作目录中直接解析 `.agentengine.state`。
- 统一 build、deploy、launch 的输出层、dry-run 摘要、下一步提示和 `--no-cache` 语义。
- 优化非 TTY 与 JSON 场景输出，破坏性命令统一收口到 `--yes/-y`。
- 默认模型、示例和模板切换到 `glm-5.1`。
- 简化 `init -f openclaw` 模板，并改进 `zsh`、`bash`、Git Bash、WSL 下的补全安装体验。
- 更新默认 OpenClaw 镜像、预置插件、预置技能和搜索默认策略，适配当前 x86 Serverless 运行环境。
- MCP deploy / update 请求体改为更完整透传服务端嵌套 schema 以及显式 `Code` / `Container` 字段。

### 修复

- 修复部分 code mode 部署链路中 `ks3_path` 元数据不稳定的问题。
- 修复本地 `.agentengine.state` 过早清理的问题，现仅在远端删除成功后清理。
- 修复 `GetAgent` 的兼容回退判断，避免将正常 `404` 误判为协议兼容问题。
- 修复 `web.login.wait` 与当前 OpenClaw gateway 协议的参数映射问题。
- 修复 fresh deploy 后 builtin browser / gateway loopback 调用错误携带 device identity，导致误触发 pairing 的问题。
- 修复微信登录结果未正确映射 `sessionKey`，导致扫码成功后等待链路不兼容的问题。
- 修复默认插件同步过程中的 bundled 源目录漂移、目录权限、无效 checksum 和冷启动开销问题。
- 收敛 OpenClaw 兼容补丁面，移除 `openclaw-weixin@1.0.3` 的旧兼容逻辑，仅保留官方 `2.1.7+` 所需的最小 shim。
- 镜像补装 `jq` 并加入 strict-mode allowlist，同时更新推荐的可选 `multi-search-engine` 路径。

## [0.3.5] - 2026-03-12

### 变更

- 统一 Dashboard 异常输出与 `404` 处理逻辑，降低排障成本。
- Agent 列表查询新增分页与筛选参数，改善大规模实例场景下的可用性。
- OpenClaw 镜像构建改为参数化配置，支持自定义基础镜像、镜像标签和依赖源。
- 补充 OpenClaw 相关文档与预设能力，降低接入门槛。

## [0.3.0] - 2026-03-06

### 破坏性变更

- 控制面创建接口从 `CreateAgent` 迁移到 `CreateAgentProduct(AutoPay)`，CLI 与服务端需要同步升级。

### 变更

- 新增 DeepAgents 框架识别以及构建、部署支持。
- 新增 ADK 长短期记忆集成，并支持通过环境变量完成运行时注入。
- 新增 ADK 与 LangChain 可用的知识库工具链。
- 新增 `agentengine version` 版本管理命令组。
- `agentengine mcp deploy` 新增 `--artifact-type`，支持 `Code` / `Container` 双模式发布。
- 新增统一的 `agentengine dashboard` 与 dashboard share/revoke 流程，用于 hosted Web UI 访问。
- 打通 hosted 原生 Web UI 与 WebSocket 网关访问链路。
- 新增 OpenClaw 一键部署，自动补齐默认镜像与关键运行时环境变量。
- 优化跨平台构建部署兼容性、缓存控制和 container 构建编排。
- 简化 TUI 交互并统一 CLI 输出、帮助文案和示例。
- 统一 Agent 引用解析与默认状态解析逻辑。
- 公共客户端层统一 `snake_case` 字段转换，并将鉴权路由从 `kmr` 切换到 `aicp`。
- 新增 `kb` 可选依赖组，并将知识库能力合并进 `all` extras。

### 修复

- 修复代码包路径和部署轮询问题，提升回滚与 endpoint 回填稳定性。
- 修复 MCP deploy API 参数、bucket 配置、serverless 驼峰字段响应和空响应处理问题。
- 修复 KOP `2024-06-12` 版本兼容性问题。
- 补充 `openclaw deploy` 结束后的后续操作提示。

## [0.2.0] - 2026-01-22

### 破坏性变更

- `v0.2.0` 起 CLI/SDK 需要搭配 `AgentEngine Server v0.2.0+` 使用。
- 环境变量 `MODEL_NAME` 重命名为 `OPENAI_MODEL_NAME`，`OPENAI_API_BASE` 重命名为 `OPENAI_BASE_URL`。

### 变更

- 底层架构切换为 AgentEngine Server 承载，并引入统一的 `AgentEngineClient`。
- 新增本地部署状态文件 `.agentengine.state`。
- 新增 `agentengine model`，支持从 OpenAI 兼容接口交互式选择模型。
- runner 输出新增 thinking / reasoning 流式渲染支持。
- `agentengine invoke` 新增 Markdown 实时渲染。
- 新增预览版 MCP Server 管理命令与构建能力。
- 新增预览版 Memory SDK，支持可插拔存储后端。
- 本地 Web UI 品牌统一更新。
- 客户端与服务端 API 从 query-style action 迁移为 REST path 风格。
- 新增全局配置文件 `~/.agentengine/settings.json`。
- 统一核心环境变量命名，并统一租户标识为 `account_id`。
- 强化 serverless 部署诊断能力，包括 KS3 bucket 推导与副本状态展示。
- 优化 Langfuse 可观测性输出与 CLI 交互体验。
- 新增 Python `3.13` 与 `3.14` 支持。

### 修复

- 修复 Windows 离线安装时核心依赖缺失的问题。
- 修复 Windows BOM 文件兼容性，统一按 `utf-8-sig` 读取配置。
- 修复 Web UI 构建阶段 Google Fonts 资源导致的失败问题。
- 修复多环境 serverless 客户端的路由选择问题。
- 为 `fastapi` 与 `pydantic` 增加兼容性版本上限约束。

## [0.1.0] - 2026-01-15

### 变更

- 发布 `agentengine` CLI 初始版本。
- 提供 `create`、`build`、`deploy`、`run`、`status`、`destroy`、`invoke`、`config`、`web`、`launch` 等生命周期命令。
- 支持本地 Docker 与云端 Serverless 两种部署模式。
- 通过 `BaseRunner` 与 `UnifiedRunner` 原生支持 LangGraph、LangChain 和 Google ADK。
- 提供 `code` 与 `container` 两种构建模式，并支持自动依赖分析与打包。
- 提供本地 Web UI 用于 Agent 调试和管理。
- 集成 KS3 制品上传与分发、Langfuse 和 OpenTelemetry tracing。
- 支持 `agentengine.yaml` / `ksadk.yaml` 项目配置文件与 `.env` 加载。
