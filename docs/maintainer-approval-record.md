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

- `ksadk-python`: candidate runtime source `c33cd6886c8bfaead4ee291b793bf6c5ac41bd30`, version 0.8.9; verification is recorded below, and publication approval is determined by the sign-off table.
- `ksadk-web`: published `@kingsoftcloud/ksadk-web@0.3.21`, source `0ab3cb0af83e24fce5ebebc37a2a0e1a11dd543b`; consumed by ksadk-python runtime source `c33cd6886c8bfaead4ee291b793bf6c5ac41bd30` without a new npm publication.

## Verification and Review Scope

Branch protection and publish environment must be verified against `.github/BRANCH_PROTECTION.md` before merge or publication.

Review the final source snapshot, legacy history preservation, progress filtering, framework streaming and compaction, multi-knowledge-base bindings, existing chat/Tunnel/AG-UI/A2UI/A2A/MCP boundaries, documentation, artifact provenance and fresh test evidence. Actual preproduction acceptance must use the final candidate wheel. Local tests are not represented as cloud deployment acceptance.

## 0.8.9 验证记录与发布处置

2026-12-02，候选运行时代码 `c33cd6886c8bfaead4ee291b793bf6c5ac41bd30` 通过完整 source-sync 公开预检及 29 项 GitHub 检查。公开回归为 707 passed / 0 skipped；取消与存储专项为 176 passed / 0 skipped，使用真实本地 PostgreSQL 和 SQLite。候选 wheel SHA256 为 `3ca96b5d327d94aee2a51a8cba33c2f513e35ba1ea125ceceb096167366e065f`。

复用三个预发 Agent，验证了聊天、真实 API key MCP、旧 session/checkpoint 保留、快照分页与会话隔离、AG-UI 流式/回放/去重/取消、模型生成 A2UI 表单及校验恢复、有审批的 A2A 委托、带 TLS/鉴权/断线重连的 Tunnel MCP/HTTP 工具、RunAgent 传输回退和无 Kernel 普通 Agent。OAuth MCP 与 A2A 分阶段验证；最终 wheel 实际执行授权复用及 SearchApis/GetApiDefinition，首次浏览器授权在同轮前一候选完成，两者的 24 个 OAuth runtime Python 文件逐字节一致。未操作生产资源。

后续签核归档及发布文档变更只有在运行时、依赖、协议契约、构建/发布 workflow 均未改变时，才可沿用上述运行时代码的实测证据。任何此类代码变化都需要重新验证和真实审核；最终 PR 提交仍须独立 Approve。

### 合并前必须明确的决定

- Maintainer 需确认 Hosted UI 0.3.21 的取消提示缺陷是接受还是要求先修复：中止本地流时显示通用 AG-UI 失败提示，但权威 `run.canceled` 事件、刷新历史及后续聊天证明后台取消正确。本 Python 候选未声称修复该前端提示。
- Security reviewer 需对现有 Studio npm 告警给出处置结论：11 high、5 moderate、5 low。测试通过不代表接受安全风险。
- Release owner 需确认 0.8.9、上述已验收运行时代码、两个 Python 发行名及复用 Web 0.3.21。正式 tag 必须指向已审核并合入 GitHub main 的提交。

真实角色账号、决定、ISO 日期及确认链接必须在最终独立 Approve/合并之前归档到同一个 PR。GitHub Approve 不会自动填写此文件。同一获授权的人可以担任多个角色，但不能替代由非作者完成的独立 PR 审核。

收到真实签核后，更新仓库变量 `KSADK_APPROVED_SOURCE_COMMIT=c33cd6886c8bfaead4ee291b793bf6c5ac41bd30`，并在合并前通过 `make public-publish-gate`。当前仓库变量仍需更新；本候选记录没有把它代为批准。正式发布和既有 PyPI environment 审批另行执行。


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
