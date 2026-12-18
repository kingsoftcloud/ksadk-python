<h1 align="center">Kingsoft Cloud Agent Development Kit</h1>

<p align="center"><strong>Agent development kit for Kingsoft Cloud</strong></p>

<p align="center">
  A cloud-native framework to build, deploy, debug, and observe enterprise AI agents.
  It works with Google ADK, LangGraph, LangChain, and DeepAgents, with one-command OpenClaw and Hermes runtime launch paths.
</p>

<p align="center"><a href="README.md">简体中文</a> · <a href="README.en.md">English</a></p>

<p align="center">
  <a href="https://kingsoftcloud.github.io/ksadk-python/"><img alt="Docs" src="https://img.shields.io/badge/Docs-ksadk--python-2f6fdf?style=flat" /></a>
  <a href="https://pypi.org/project/ksadk/"><img alt="PyPI" src="https://img.shields.io/pypi/v/ksadk?style=flat&color=2f6fdf" /></a>
  <a href="LICENSE"><img alt="License" src="https://img.shields.io/badge/License-Apache--2.0-blue?style=flat" /></a>
  <a href="https://deepwiki.com/kingsoftcloud/ksadk-python"><img alt="Ask DeepWiki" src="https://deepwiki.com/badge.svg" /></a>
</p>

<p align="center"><a href="docs-site/public/assets/agentkit-studio-overview.png"><img alt="Real KsADK AgentKit Studio Agent workspace" src="docs-site/public/assets/agentkit-studio-overview.png" width="860" /></a></p>

## 30 Seconds Quick Start

```bash
python -m venv .venv
source .venv/bin/activate
pip install -U "ksadk[all]"

agentengine init demo-agent -f langgraph
cd demo-agent
agentengine config set OPENAI_API_KEY=your-api-key OPENAI_MODEL_NAME=gpt-4o-mini
agentengine run -i
```

Start the local debugging Web UI:

```bash
agentengine web . --no-open
```

**Source checkout**  This development branch requires Python 3.12+ and Pillow 13.x. If your project pins an earlier Pillow, use a separate environment to test the upgrade. Existing deployed agents can keep their SDK and runtime. Code builds apply the Pillow requirement when attachment OCR is enabled.

## 0.8.10: Capabilities and Integration

0.8.10 requires Python 3.12+ and upgrades Web companion to `0.3.26`. Check GitHub Releases and PyPI for publication status.

This version adds a mem0 gateway memory backend and Harness memory provider selection, completes ordinary Runtime recall/turn persistence and stream cleanup, restores the RuntimeAdapter interactive TUI, and aligns Sandbox defaults with their documentation. Web 0.3.26 negotiates sparse `timeline-v1` history and deferred reasoning with supporting backends, with fallback to the existing history path. Long sessions restore across refreshes and session switches. Approval recovery preserves tool and remote-agent card order, and internal LangGraph state stays out of the chat. Existing chat, paginated history, Tunnel, AG-UI/A2UI, A2A, OAuth MCP, and API Key MCP interfaces remain available.

| Capability | Integration |
| --- | --- |
| mem0 / KSmem | Configure the backend, resource, and user identity in [Memory and Knowledge](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/memory-knowledge/). Retain the original backend and storage path to read existing memories. |
| Interactive TUI | Run `agentengine run . --interactive` for RuntimeAdapter projects; `--show-thinking`, `--no-stream`, and native cancellation are supported. |
| AG-UI / A2UI | Install the `agui` extra and integrate structured input, business schemas, and a persistent checkpoint. |
| Code MCP | [Deploy and manage code services](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/build-and-package/) with `ksadk mcp deploy`, `list`, `status` and `delete`. Use `--source engine` for older Engine resources. |
| OAuth MCP / API Key MCP | Use `McpOAuthTools` with local Web or the hosted Broker; existing API Key clients remain supported. |
| A2A | Bind a Space, register the callee, and invoke it through discovery tools. Registration and Gateway are platform services. |
| Sessions and recovery | Configure Session storage and the framework checkpoint separately; explicitly request Kernel admission in managed deployments. |

See the [0.8.10 upgrade guide](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/upgrade-0-8-10/),
[integration guide](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/integration-0-8-7/),
[AG-UI/A2UI examples](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/agui-a2ui/),
[OAuth MCP](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/mcp-oauth/), and
[A2A](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/a2a-runtime/).
Generated A2UI must pass registered-catalog validation; complex styles can fail, and generation failure is not business success.

## Private tools

Google ADK and LangGraph agents can use one enterprise Connector to call private MCP tools and HTTP APIs. See the [tool tunnel guide and Connector example](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/tool-tunnel/).

## Runtime Architecture

KsADK converges framework adaptation into stable runtime layers while preserving each framework's native execution semantics:

- **Trusted kernel**: owns concurrency, cancellation, recovery, state consistency, and runtime safety boundaries.
- **Harness execution layer**: owns composition, Activation, lifecycle, and shared-capability injection; each Activation selects exactly one Provider.
- **Pluggable Providers**: Codex, KsADK Harness, DSH/Cordis, and Subagent run behind one Harness contract while retaining native thread, checkpoint, and event semantics.
- **Unified events**: `RuntimeEvent(schema_version=2)` is the event source of truth for storage, replay, APIs, Studio, and hosted surfaces; v1 is read-only compatibility projection only.
- **Controlled plugins**: DSH Bundle/Profile uses a pinned toolchain, immutable source digests, and rollback on failed upgrades; official Codex plugins remain owned by Codex App Server.
- **Platform resource plugins**: Studio can bind knowledge bases, long-term memory, and Skill Center. The Agent Revision stores the selection, the Build freezes connection references and plugin digests, and Runtime resolves platform authorization during Activation.
- **Messaging channel connectivity**: Studio ships the official Channel UI; local and high-code Agents connect to an independently deployed Channel service through `ksadk.connector` outbound WSS, without a local listening port or an `agentengine-channel` install.
- **Desktop development** · Run `ksadk studio` for the [AgentKit Studio download page](https://kingsoftcloud.github.io/agentkit-studio/). Install and launch the app manually. Use `ksadk web .` for the embedded chat page.

Start with the [runtime architecture](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/runtime-architecture/), [AgentKit Local Studio](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/agentkit-local-studio/), [Channel Connector](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/channel-connector/), and [plugins and automations](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/plugins-and-automations/). See [GitHub Releases](https://github.com/kingsoftcloud/ksadk-python/releases) for version notes and artifact verification details.

### RuntimeEvent Schema v2 Contract

The event path is canonical `RuntimeEvent(schema_version=2)`. Its capability descriptor is `RuntimeEventVersions=[1,2]`, `RuntimeEventDefault=2`, `RuntimeEventV1ProjectionModes=["snapshot_only","identity_replace"]`, and `RuntimeEventV1ProjectionDefault="snapshot_only"`. Version 1 is a read-only compatibility projection.

<p align="center"><img alt="Real KsADK Studio knowledge, memory, and Skill Center bindings" src="docs-site/public/assets/agentkit-studio-platform-resources.png" width="860" /></p>

<p align="center"><img alt="Real KsADK Studio Agent, resource binding, and plugin demo" src="docs-site/public/assets/agentkit-studio-demo.gif" width="860" /></p>

## Why KsADK

Most agent frameworks solve how to build agents. KsADK solves how to run, debug, deploy, and observe them.

- Local development: `agentengine init`, `agentengine run`, `agentengine web`.
- Unified debugging: browser Web UI, streaming, attachments, workspace files, tool calls, and sessions.
- Unified protocol: local `/v1/responses` and `/v1/chat/completions`.
- Tool boundaries: Skill Runtime, Workspace, Sandbox, Memory, Knowledge.
- Engineering workflow: packaging, deployment, OpenClaw / Hermes runtimes, OpenTelemetry observability.

## Architecture

<p align="center"><img alt="KsADK technical architecture" src="docs-site/public/assets/ksadk-runtime-architecture.en.png" width="860" /></p>

Agent Kernel centralizes trusted control, Harness owns composition and lifecycle, and pluggable Providers preserve native execution semantics. RuntimeEvent v2 supplies one event fact chain for APIs, Studio, and hosted surfaces.

## Docs And Examples

[Documentation home](https://kingsoftcloud.github.io/ksadk-python/) — browse the full guides and references.

- **Getting started**: [Quick start](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/getting-started/quickstart/) · [Why KsADK](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/getting-started/why-ksadk/) · [Architecture](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/getting-started/architecture/) · [Ecosystem positioning](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/getting-started/comparison/)
- **Core capabilities**: [Tool tunnel](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/tool-tunnel/) · [OAuth / API key MCP](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/mcp-oauth/) · [AG-UI / A2UI](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/agui-a2ui/) · [A2A](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/a2a-runtime/) · [Channel Connector](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/channel-connector/)
- **Deployment and operations**: [Cloud deployment](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/cloud-deployment/) · [Observability](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/observability-tracing/) · [Hosted UI and event replay](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/hosted-ui-events/) · [Environment variables](https://kingsoftcloud.github.io/ksadk-python/en/docs/references/environment-variables/) · [0.8.8 upgrade guide](https://kingsoftcloud.github.io/ksadk-python/en/docs/framework/guides/upgrade-0-8-8/)
- **API reference**: [Agent Web API](https://kingsoftcloud.github.io/ksadk-python/en/docs/references/agent-web-api/)
- **Examples**: [Sample repository](https://github.com/kingsoftcloud/ksadk-samples)

## Related Projects

- KsADK repository: <https://github.com/kingsoftcloud/ksadk-python>
- Web UI repository: <https://github.com/kingsoftcloud/ksadk-web>
- PyPI: <https://pypi.org/project/ksadk/>

## Contributing

Issues, pull requests, samples, and documentation improvements are welcome. Before submitting, run:

```bash
make public-preflight
```

License: Apache-2.0.
