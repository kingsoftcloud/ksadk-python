# KsADK 公开候选审批记录

Candidate only: source synchronization for 0.8.9; this does not authorize PyPI publication. No role approval is carried forward from 0.8.8.

## Required Approval Decisions

| Decision | Approved value |
| --- | --- |
| License | Apache-2.0 |
| Python repository | kingsoftcloud/ksadk-python |
| Web UI repository | kingsoftcloud/ksadk-web |
| Python package version | 0.8.9 |
| Public docs URL | https://kingsoftcloud.github.io/ksadk-python/ |
| Package metadata repository URL | https://github.com/kingsoftcloud/ksadk-python |
| Package metadata documentation URL | https://kingsoftcloud.github.io/ksadk-python/ |
| Security contact | security@kingsoft.com |

## Publication Strategy

| Strategy | Approved |
| --- | --- |
| Reviewed GitHub pull request | Yes |
| Clean export from reviewed candidate | No |
| Rewritten Git history after secret scan | No |

- `ksadk-python`: candidate runtime source `d67e146e90c39f5397fe0ac8f16c61463db04f17`, version 0.8.9; verification is recorded below, and publication approval is resolved from the real PR sign-offs under the policy below.
- `ksadk-web`: published `@kingsoftcloud/ksadk-web@0.3.22`, source `ba6e90fd28bb1625a8c8036b4e6cc8e8e9e90d5f`; consumed by ksadk-python runtime source `d67e146e90c39f5397fe0ac8f16c61463db04f17` without a new npm publication.

## Verification and Review Scope

Branch protection and publish environment must be verified against `.github/BRANCH_PROTECTION.md` before merge or publication.

Review the final source snapshot, legacy history preservation, progress filtering, framework streaming and compaction, multi-knowledge-base bindings, existing chat/Tunnel/AG-UI/A2UI/A2A/MCP boundaries, documentation, artifact provenance and fresh test evidence. Actual preproduction acceptance must use the final candidate wheel. Local tests are not represented as cloud deployment acceptance.

## 0.8.9 验证记录与发布处置

2026-12-02，候选运行时代码 `c33cd6886c8bfaead4ee291b793bf6c5ac41bd30` 通过完整 source-sync 公开预检及 29 项 GitHub 检查。公开回归为 707 passed / 0 skipped；取消与存储专项为 176 passed / 0 skipped，使用真实本地 PostgreSQL 和 SQLite。候选 wheel SHA256 为 `3ca96b5d327d94aee2a51a8cba33c2f513e35ba1ea125ceceb096167366e065f`。

复用三个预发 Agent，验证了聊天、真实 API key MCP、旧 session/checkpoint 保留、快照分页与会话隔离、AG-UI 流式/回放/去重/取消、模型生成 A2UI 表单及校验恢复、有审批的 A2A 委托、带 TLS/鉴权/断线重连的 Tunnel MCP/HTTP 工具、RunAgent 传输回退和无 Kernel 普通 Agent。OAuth MCP 与 A2A 分阶段验证；最终 wheel 实际执行授权复用及 SearchApis/GetApiDefinition，首次浏览器授权在同轮前一候选完成，两者的 24 个 OAuth runtime Python 文件逐字节一致。未操作生产资源。

上述记录属于 2026-12-02 的运行时基线及其 wheel，不代表后续 OAuth 增量已在三个预发 Agent 重跑。2026-12-04 纳入 OAuth 修复来源 `d67e146e90c39f5397fe0ac8f16c61463db04f17`：端点采用受校验的服务方元数据，本地授权和刷新更新元数据并复用注册客户端，回调绑定各事务的元数据快照。最低 Python、SDK 版本、依赖、Web 版本及其余能力入口保持不变。

新增元数据安全、客户端复用及托管 runtime IO 回归进入公开导出与公开测试门禁，中英文手册同步说明发现、刷新及配套平台要求。当前增量的真实测试与完整预检结果在同一 PR 独立记录，不把旧 wheel 的字节一致性证明或真实预发结果移作新 wheel 验收。Server Broker 也须支持相同的元数据端点语义，SDK 升级不代替平台发布；配套差异须在发布审核中明确。最终 head 必须重新签核，旧 SHA 的评论无效。

2026-12-04 本轮 Web 来源升级到已发布 0.3.22。验收 wheel 来自公开候选 `96509d6f87f68434a48fe03cddea362c0c50fb57`，SHA256 为 `360be9b50193ae965cfc2720b5f9db57a63181d812ce4b2d4d953684462e92dc`；其 1,385 个运行时 Python 文件与前一 OAuth 候选逐字节一致。三个既有预发 Runtime 均实际替换 SDK，逐文件核验 1,917 个运行时资源；没有新增 Runtime，保留 Session/checkpoint 数据库配置和旧消息。

本轮已实测普通聊天、AG-UI、原生审批、模型生成 A2UI 的校验/提交/刷新恢复、真实 API key MCP、OAuth 首次授权及缓存复用、两种 MCP 混用、RunAgent 传输配置、无 Kernel 场景、Tunnel 的 TLS/鉴权/MCP/HTTP/断开重连，以及两个候选 Runtime 间经审批的真实 A2A 调用。OAuth 与 A2A 分阶段执行，A2A 阶段明确关闭 OAuth/API key 工具。正式 npm 包随 wheel 提供的 UI 还通过仅监听回环地址的隔离入口连接预发 API 验收；托管外壳是独立构建，不用入口文件哈希推断其 npm 依赖版本，也不把更新 SDK 当作已更新共用外壳。

长会话样本有 30 条消息、4,039 个事件。五次首屏接口中位数约 446 ms、P95 约 793 ms；正式 wheel 页面点击到首屏显示约 1.27 秒，支持继续加载历史。完整读取 41 页约 7 MB 数据中位数约 35 秒，包含主动加入的 20 秒限流间隔，不能将该数字当作页面首屏耗时。一次快速读取触发预发 HTTP 429，降速复测无重复事件。MCP 混用首次尝试出现 `MCP_TOOL_OUTCOME_UNKNOWN`，没有自动重放原操作；独立只读查询及另一轮真实新授权/RunAgent 续跑通过，先前 API key 搜索保持仅执行一次。失败证据仍保留，不用后续成功覆盖。

本轮本地验证为 121 项版本/构建门禁测试、78 项 Node 测试、611 项前端组件测试；干净 Python 3.12 安装后 OAuth 元数据/runtime IO 47 项通过，依赖一致性检查通过。主包和兼容包构建、twine check、制品审计及文档站构建通过。一次 source-sync 预检记录为 824 passed / 1 failed / 0 skipped，失败断言要求 SDK 本地 OAuth 与配套 Server 的两个实现文件逐字节相同；该结果不是预发授权或工具调用失败。

随后按 SDK 范围复核：托管 SDK 通过版本化 Broker 协议接入平台，本地 Broker 的客户端、回调和最小授权范围策略独立维护，文件镜像不是互通约定。将上述文件比较替换为 SDK 行为回归：显式客户端回调不被重写、回环回调保留、仅对既有受信 IAM 配置使用共享注册回调、接受请求范围及身份范围、拒绝未请求的额外高权限范围。元数据端点安全、本地授权恢复、托管 runtime IO、签名绑定和网络防护检查继续保留。不修改 SDK 运行时代码或 Server/Harness 策略，不以放宽权限、跳过失败或人工签核代替验证。最终 head 的完整预检与 CI 结果在同一 PR 汇总；前述历史数字不作为新 head 的通过结论。

### 合并前必须明确的决定

- Maintainer 需核对 SDK OAuth 行为回归、托管协议检查和最终实测，不要求本地与平台 Broker 的策略实现文件相同。Web 0.3.22 的本轮取消测试显示正常“已请求取消本次运行”提示，权威事件为 `run.canceled`；旧 0.3.21 通用失败提示不再作为本候选的必填风险接受项。
- Security reviewer 需对 2026-12-04 固定依赖锁的 npm audit 告警给出处置结论：12 high、4 moderate、5 low、0 critical。测试通过不代表接受安全风险。
- Release owner 需确认 0.8.9、上述已验收运行时代码、两个 Python 发行名及复用 Web 0.3.22。正式 tag 必须指向已审核并合入 GitHub main 的提交。

合并前，获授权且有本仓库 Write/Maintain/Admin 权限的非 PR 作者，在本 PR 的 Conversation 按模板发布真实签核评论。可由同一人明确承担三个角色。评论绑定最终 PR head 的完整 SHA、版本、角色及下列安全告警的处置结论；不同意时不得照抄 Approved，应要求先修复。仍按现有分支保护完成独立审核和合并。人工签核不能放行失败的机器门禁。

发布 workflow 会读取实际评论及权限，核对已合并 PR、main 归属、合并树与已签核 head 一致、全部要求的 CI 成功，再于首次上传前重新核验。它在 runner 临时目录生成已签核记录，通过原有 `check_approval_record.py` 门禁，并归档 GitHub 审批凭据；不把签核写回源码、不增加合并后收尾提交，也不需要手动更新旧 `KSADK_APPROVED_SOURCE_COMMIT` 仓库变量。源码中的 Pending 表示尚未把人工批准静态写入文件，不代表可绕过审批。没有真实签核、旧 head、权限不足、缺少告警处置、撤回或拒绝均阻止发布。

正式发布仍须明确执行，保留既有 PyPI environment 审批。实际签核、main/tag、制品和工作流执行记录保存在 GitHub Release 及审批证据中，不为记录发布日期另开源码 PR。

## GitHub Sign-Off Policy

`hosted-ui-cancel-notice` 是 0.3.21 历史基线的限制标识。本轮 0.3.22 实测取消提示正常，已从当前必填接受项移除；历史签核不自动批准新候选。

`studio-npm-audit-20261204`：接受本次审阅的 Studio 固定依赖锁告警处置（12 high、4 moderate、5 low，0 critical；具体 advisory 见 PR 审阅材料）。这是人工安全决定，不由测试结果自动推定，不能复用 2026-12-02 的告警接受记录。

```json
{
  "schema_version": 1,
  "repository": "kingsoftcloud/ksadk-python",
  "version": "0.8.9",
  "pull_request": 127,
  "runtime_source": "d67e146e90c39f5397fe0ac8f16c61463db04f17",
  "required_limitations": [
    "studio-npm-audit-20261204"
  ],
  "required_checks": [
    "CodeQL",
    "PostgreSQL 11 persistence gates",
    "PostgreSQL 15 persistence gates",
    "PostgreSQL 12 persistence gates",
    "PostgreSQL 13 persistence gates",
    "local-process heavy tests (google-adk 1.34.3)",
    "PostgreSQL 10 persistence gates",
    "full pytest (google-adk 2.5.0)",
    "PostgreSQL persistence gates",
    "Codex native ManagedRuntime (macos-latest)",
    "full pytest (google-adk 1.34.3)",
    "local-process heavy tests (google-adk 2.5.0)",
    "CLI smoke (windows-latest, a2a -h 注册回归)",
    "full pytest (google-adk 2.14.0)",
    "Tunnel TLS on Python 3.14",
    "PostgreSQL 14 persistence gates",
    "Codex native ManagedRuntime (windows-latest)",
    "React Studio responsive browser gate",
    "test",
    "scan",
    "artifacts",
    "PostgreSQL 9.6.21 persistence gates",
    "Codex native ManagedRuntime (ubuntu-latest)",
    "MCP compat (mcp 1.26.0)",
    "local-process heavy tests (google-adk 2.14.0)",
    "DSH/Codex plugin E2E (real toolchain + upstream plugin)",
    "MCP compat (mcp 2.3.0)",
    "Tunnel TLS on Python 3.13",
    "analyze"
  ]
}
```

## Approval Sign-Off

| Role | Name | Decision | Date |
| --- | --- | --- | --- |
| Maintainer | Pending | Pending | Pending |
| Security reviewer | Pending | Pending | Pending |
| Release owner | Pending | Pending | Pending |

## Historical 0.8.8 Record

The following record belongs only to the previously published 0.8.8 source. It does not approve 0.8.9.

#### Historical approval

The 0.8.8 role sign-offs are recorded for the current runtime, including the component-routing update from internal master. The account holder explicitly authorized the current-source confirmation linked below; earlier candidate decisions remain historical evidence. Web remains 0.3.18. Final independent PR approval, merge, release verification and the existing PyPI environment approval are still required; recording these decisions does not trigger publication.

### Required Approval Decisions

| Decision | Approved value |
| --- | --- |
| License | Apache-2.0 |
| Python repository | kingsoftcloud/ksadk-python |
| Web UI repository | kingsoftcloud/ksadk-web |
| Python package version | 0.8.8 |
| Public docs URL | https://kingsoftcloud.github.io/ksadk-python/ |
| Package metadata repository URL | https://github.com/kingsoftcloud/ksadk-python |
| Package metadata documentation URL | https://kingsoftcloud.github.io/ksadk-python/ |
| Security contact | security@kingsoft.com |

### Publication Strategy

| Strategy | Approved |
| --- | --- |
| Reviewed GitHub pull request | Yes |
| Clean export from reviewed candidate | No |
| Rewritten Git history after secret scan | No |

- `ksadk-python`: runtime source `c6f9071bcfe1e2d75ac6986f99ab0373317e2f62`, incorporating internal master `3f55fcbdd84bd2e5645914ed8ec848c56fc9ada4`; the candidate adds environment registration, public regression coverage and documentation without changing the upstream component-routing implementation. Final export metadata and verification remain subject to PR #124 review.
- `ksadk-web`: published `@kingsoftcloud/ksadk-web@0.3.18`, source `3a1dde1f0b86ebd547d34a4787cc5fa57ea36319`, bundled with Python runtime source `c6f9071bcfe1e2d75ac6986f99ab0373317e2f62`; no npm publication is requested.

### Verification and Review Scope

Branch protection and publish environment must be verified against `.github/BRANCH_PROTECTION.md` before merge or publication.

All public changes remain in [PR #124](https://github.com/kingsoftcloud/ksadk-python/pull/124). Review the final head, clean-export parity, complete `make public-preflight`, package provenance, cold installs, documentation build and current CI. Reuse the same three preproduction Agents for chat, AG-UI/session history, A2UI, separate A2A and OAuth MCP phases, API key MCP, Tunnel, the RunAgent preference and an ordinary Agent without Kernel. Do not carry forward results from an older wheel as a new deployment test.

The added component route is opt-in through `KSADK_COMPONENT_ENV=pre`; Knowledge/KSmem inject `X-KSC-CUSTOM-SOURCE: pre` before signing, and resource Workers receive a parent snapshot. This does not select the environment of other services. Business IDs, existing local Memory namespaces, database schemas and the outbound Memory user-ID repair are retained.

### Known Limitations and Disposition

- Generated mem0 configuration now contains `extraHeaders`. The checked legacy `openclaw-mem0` 1.0.6 schema rejects it even without the pre route. The requester explicitly excluded legacy-plugin compatibility from this task and asked to validate ordinary Agents; compatible plugin consumption is a requirement, not a passed legacy OpenClaw test.
- The mem0-specific source resolver does not yet apply the core SDK's printable-ASCII validation. Invalid configured header values are outside this validation; do not claim that parity is fixed.
- No dedicated preproduction Memory collection is available. Live cloud Memory CRUD was explicitly waived; retain protocol-boundary and legacy persistence checks without describing them as cloud CRUD.
- OAuth MCP still requires Kernel. Ordinary no-Kernel Agents must retain chat, API key tools and persistent sessions without enabling Kernel to hide this requirement.
- Existing Web 0.3.18 findings (9 high, 3 moderate, 5 low) and unsupported A2UI `Card.theme` remain known limitations. Studio browser acceptance belongs to its separate repository.

### Current Candidate Sign-Off

On 2026-11-20, @lijiafu618-alt explicitly authorized submitting the [current-source confirmation](https://github.com/kingsoftcloud/ksadk-python/pull/124#issuecomment-7037274696) through the account and confirmed all three roles below. It covers public candidate `dccb4c63c0aec405dbab5671138646c127b21172`, runtime source `c6f9071bcfe1e2d75ac6986f99ab0373317e2f62`, its recorded verification and the known limitations above. The confirmation explicitly identifies the delegated submission; it is not represented as an independent code review.

Subsequent sign-off archival and clean-export metadata updates do not expand this runtime scope. The same PR must receive an independent final-head approval from a non-author with Write access after its checks pass. A runtime change requires renewed verification and an actual decision for that changed source.

### Previous Candidate Sign-Off

The [actual earlier comment](https://github.com/kingsoftcloud/ksadk-python/pull/124#issuecomment-7030218229) recorded @lijiafu618-alt's three role decisions for `c67e1fce8f82c2695f750d97a9172c7c0a9c3e6b` on 2026-11-20. Those historical decisions are preserved as evidence and are not asserted to approve the new routing source or its added limitations.

For a later authorized publication, `approved_source_commit` must match the runtime source above; the repository variable has been prepared with that value. Use the final independently reviewed GitHub main commit for the v0.8.8 tag/Release and Trusted Publishing, and keep the PyPI environment approval. This sign-off archival task does not authorize automatic publication, production operations, master deletion or a new PR.

### Approval Sign-Off

| Role | Name | Decision | Date |
| --- | --- | --- | --- |
| Maintainer | @lijiafu618-alt | Approved | 2026-11-20 |
| Security reviewer | @lijiafu618-alt | Approved | 2026-11-20 |
| Release owner | @lijiafu618-alt | Approved | 2026-11-20 |
