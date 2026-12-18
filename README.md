<h1 align="center">Kingsoft Cloud Agent Development Kit</h1>

新版本要求 Python 3.12 或以上；已有 Agent 可保留原 SDK 和运行镜像，旧 Runtime 的会话读取与订阅协议继续兼容。

<p align="center"><strong>金山云智能体开发套件</strong></p>

<p align="center">
  构建、部署、调试、观测企业级 AI 智能体的一站式云原生框架。
  兼容 Google ADK、LangGraph、LangChain 与 DeepAgents，并支持一键拉起 OpenClaw 和 Hermes 运行时。
</p>

<p align="center"><a href="README.md">简体中文（默认）</a> · <a href="README.en.md">English</a></p>

<p align="center">
  <a href="https://kingsoftcloud.github.io/ksadk-python/"><img alt="Docs" src="https://img.shields.io/badge/Docs-ksadk--python-2f6fdf?style=flat" /></a>
  <a href="https://pypi.org/project/ksadk/"><img alt="PyPI" src="https://img.shields.io/pypi/v/ksadk?style=flat&color=2f6fdf" /></a>
  <a href="LICENSE"><img alt="License" src="https://img.shields.io/badge/License-Apache--2.0-blue?style=flat" /></a>
  <a href="https://deepwiki.com/kingsoftcloud/ksadk-python"><img alt="Ask DeepWiki" src="https://deepwiki.com/badge.svg" /></a>
</p>

<p align="center"><a href="https://raw.githubusercontent.com/kingsoftcloud/ksadk-python/main/docs-site/public/assets/agentkit-studio-overview.png"><img alt="KsADK AgentKit Studio 真实 Agent 工作区" src="https://raw.githubusercontent.com/kingsoftcloud/ksadk-python/main/docs-site/public/assets/agentkit-studio-overview.png" width="860" /></a></p>

## 30 秒快速体验

```bash
python -m venv .venv
source .venv/bin/activate
pip install -U "ksadk[all]"

agentengine init demo-agent -f langgraph
cd demo-agent
agentengine config set OPENAI_API_KEY=your-api-key OPENAI_MODEL_NAME=gpt-4o-mini
agentengine run -i
```

启动本地调试 Web UI：

```bash
agentengine web . --no-open
```

**源码开发环境**　当前开发分支要求 Python 3.12 及以上和 Pillow 13.x。项目若锁定了旧版 Pillow，请用独立环境验证升级。已部署的 Agent 可保留原 SDK 和镜像。Code 和容器构建仅在启用附件 OCR 时加入这组识别依赖。

附件 OCR 在 Python 3.12 上沿用 `rapidocr-onnxruntime`。Python 3.13 及以上使用 `rapidocr` 和 `onnxruntime`。安装器会按目标 Python 版本选择依赖，已有 Agent 读取识别文本的方式保持不变。

## 0.8.10：能力与接入

0.8.10 要求 Python 3.12+，内置 Web companion 升级至 `0.3.26`。实际发布状态以 GitHub Release 和 PyPI 为准，候选准备不触发发布。

本版本新增 mem0 网关长期记忆后端和 Harness 记忆 provider 配置，补齐普通 Runtime 的记忆召回、轮次保存与流式收尾；恢复 RuntimeAdapter 项目的本地交互式 TUI，并统一 Sandbox 默认值说明。Web 0.3.26 配合 `timeline-v1` 按需读取思考内容，并保留不支持时间线时的旧历史回退。刷新或切换会话后可恢复长历史，审批续答时保留工具和远程 Agent 卡片的顺序，聊天记录隐藏 LangGraph 内部状态。既有聊天、长会话分页、Tunnel、AG-UI/A2UI、A2A、OAuth MCP 和 API Key MCP 接口继续保留。

| 能力 | 如何接入 |
| --- | --- |
| mem0 / KSmem | 按[记忆与知识库](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/memory-knowledge/)配置 backend、资源及用户身份；保留原 backend 与存储路径继续读取旧记忆。 |
| 本地交互式 TUI | 对 RuntimeAdapter 项目执行 `agentengine run . --interactive`；支持 `--show-thinking`、`--no-stream` 和原生运行取消。 |
| AG-UI / A2UI | 安装 `agui` extra，在自有图中接入结构化输入、业务 Schema 与持久化 checkpoint。 |
| 代码 MCP | 用 `ksadk mcp deploy` [创建控制台服务](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/build-and-package/)，通过 `list`、`status`、`delete` 管理。查询旧服务可指定 `--source engine`。 |
| OAuth MCP / API Key MCP | OAuth 使用 `McpOAuthTools` 与本地 Web/托管 Broker；原 API Key 客户端继续使用。 |
| A2A | 绑定 Space、注册 callee，再通过发现工具调用；注册与 Gateway 属于配套平台。 |
| 会话与恢复 | 分别配置 Session 和框架 checkpoint；托管模式显式请求 Kernel 准入。 |

详见[0.8.10 升级指南](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/upgrade-0-8-10/)、
[功能接入与配置](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/integration-0-8-7/)、
[AG-UI/A2UI 示例](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/agui-a2ui/)、
[OAuth MCP](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/mcp-oauth/) 和
[A2A](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/a2a-runtime/)。
模型生成的 A2UI 仍需通过注册目录校验，复杂样式可能失败；不把生成失败包装为业务成功。

## 企业内网工具

Google ADK 和 LangGraph Agent 可通过同一个企业侧 Connector 调用内网 MCP 工具和 HTTP API。见[工具隧道接入指南与 Connector 示例](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/tool-tunnel/)。

## 运行时架构

KsADK 把“框架适配”收敛为稳定的运行时分层，同时保留各框架的原生执行语义：

- **可信内核**：统一并发、取消、恢复、状态一致性和运行时安全边界。
- **Harness 执行层**：负责装配、Activation、生命周期和共用能力注入；一次 Activation 只选择一个 Provider。
- **可插拔 Provider**：Codex、KsADK Harness、DSH/Cordis 与 Subagent 在同一 Harness 契约下运行，Provider 保留原生线程、checkpoint 与事件语义。
- **统一事件**：`RuntimeEvent(schema_version=2)` 是存储、回放、API、Studio 与托管界面的事件事实来源；v1 仅作为只读兼容投影。
- **受控插件化**：DSH Bundle/Profile 使用固定工具链、不可变来源摘要和失败回滚；Codex 官方插件仍由 Codex App Server 管理。
- **平台资源插件**：Studio 可绑定知识库、长期记忆与 Skill Center；Agent Revision 保存资源选择，Build 固化连接引用和插件摘要，Runtime 在 Activation 时按平台授权装配。
- **消息渠道连接**：Studio 内置官方 Channel UI；本地和高代码 Agent 可通过 `ksadk.connector` 出站 WSS 接入独立 Channel 服务，不需要开放本地端口或安装 `agentengine-channel`。
- **本地开发** · `ksadk studio` 显示 [AgentKit Studio 官网下载地址](https://kingsoftcloud.github.io/agentkit-studio/)，请手动安装并启动应用。调试当前项目可用 `ksadk web .`。

从 [运行时架构](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/runtime-architecture/)、[AgentKit Local Studio](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/agentkit-local-studio/)、[Channel Connector](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/channel-connector/) 和[插件与自动化](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/plugins-and-automations/)开始阅读。版本说明与制品校验信息见 [GitHub Releases](https://github.com/kingsoftcloud/ksadk-python/releases)。

### RuntimeEvent schema v2 契约

运行事件主路径固定为 canonical `RuntimeEvent(schema_version=2)`；能力描述为 `RuntimeEventVersions=[1,2]`、`RuntimeEventDefault=2`、`RuntimeEventV1ProjectionModes=["snapshot_only","identity_replace"]`、`RuntimeEventV1ProjectionDefault="snapshot_only"`。v1 仅作只读兼容投影。

<p align="center"><a href="https://raw.githubusercontent.com/kingsoftcloud/ksadk-python/main/docs-site/public/assets/agentkit-studio-platform-resources.png"><img alt="KsADK Studio 知识库、记忆库与 Skill Center 真实绑定界面" src="https://raw.githubusercontent.com/kingsoftcloud/ksadk-python/main/docs-site/public/assets/agentkit-studio-platform-resources.png" width="860" /></a></p>

<p align="center"><a href="https://raw.githubusercontent.com/kingsoftcloud/ksadk-python/main/docs-site/public/assets/agentkit-studio-demo.gif"><img alt="KsADK Studio Agent、资源绑定与插件页真实演示" src="https://raw.githubusercontent.com/kingsoftcloud/ksadk-python/main/docs-site/public/assets/agentkit-studio-demo.gif" width="860" /></a></p>

## 为什么需要 KsADK

大多数 Agent 框架解决“如何开发 Agent”。KsADK 解决“如何运行、调试、部署和观测 Agent”。

- 本地开发：`agentengine init`、`agentengine run`、`agentengine web`。
- 统一调试：浏览器 Web UI、streaming、附件、workspace 文件、工具调用和会话。
- 统一协议：本地 `/v1/responses` 与 `/v1/chat/completions`。
- 工具边界：Skill Runtime、Workspace、Sandbox、Memory、Knowledge。
- 工程链路：打包、部署、OpenClaw / Hermes 运行时、OpenTelemetry 可观测。

## 架构

<p align="center"><a href="https://raw.githubusercontent.com/kingsoftcloud/ksadk-python/main/docs-site/public/assets/ksadk-runtime-architecture.png"><img alt="KsADK 总体技术架构" src="https://raw.githubusercontent.com/kingsoftcloud/ksadk-python/main/docs-site/public/assets/ksadk-runtime-architecture.png" width="860" /></a></p>

Agent Kernel 收口可信控制，Harness 管理装配与生命周期，可插拔 Provider 保留框架原生执行语义；RuntimeEvent v2 为 API、Studio 与托管界面提供统一事件事实链。

## 文档与样例

[文档首页](https://kingsoftcloud.github.io/ksadk-python/)：完整使用手册与参考文档。

- **入门**：[快速开始](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/getting-started/quickstart/) · [为什么需要 KsADK](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/getting-started/why-ksadk/) · [架构](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/getting-started/architecture/) · [生态定位对比](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/getting-started/comparison/)
- **核心能力**：[Tunnel 工具隧道](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/tool-tunnel/) · [OAuth / API Key MCP](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/mcp-oauth/) · [AG-UI / A2UI](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/agui-a2ui/) · [A2A](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/a2a-runtime/) · [Channel Connector](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/channel-connector/)
- **部署与运维**：[云端部署](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/cloud-deployment/) · [可观测](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/observability-tracing/) · [Hosted UI 与事件回放](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/hosted-ui-events/) · [环境变量](https://kingsoftcloud.github.io/ksadk-python/cn/docs/references/environment-variables/) · [0.8.8 升级指南](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/upgrade-0-8-8/)
- **接口参考**：[Agent Web API](https://kingsoftcloud.github.io/ksadk-python/cn/docs/references/agent-web-api/)
- **样例**：[样例仓库](https://github.com/kingsoftcloud/ksadk-samples)

## 相关项目

- KsADK 仓库：<https://github.com/kingsoftcloud/ksadk-python>
- Web UI 仓库：<https://github.com/kingsoftcloud/ksadk-web>
- PyPI：<https://pypi.org/project/ksadk/>

## 参与贡献

欢迎通过 issue、PR、样例和文档改进参与贡献。提交前建议运行：

```bash
make public-preflight
```

开源协议：Apache-2.0。
