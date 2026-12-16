# KsADK 公开候选审批记录

Candidate only: source synchronization for 0.8.10; this does not authorize PyPI publication. No role approval is carried forward from 0.8.9.

## Required Approval Decisions

| Decision | Approved value |
| --- | --- |
| License | Apache-2.0 |
| Python repository | kingsoftcloud/ksadk-python |
| Web UI repository | kingsoftcloud/ksadk-web |
| Python package version | 0.8.10 |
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

- `ksadk-python`: public candidate runtime source `70ba637200217c8ed6a60aa74a33e1edee2a1683`, version 0.8.10; final approval binds the exact final head of PR #132. Later documentation/evidence commits do not replace final-head verification or sign-off.
- `ksadk-web`: published `@kingsoftcloud/ksadk-web@0.3.26`, frozen source `46c1ad6cc01455fa51a38aa433c6671d7494abfa`; independently released from reviewed Web main through Trusted Publishing. SDK candidates pin its npm integrity and both distribution digests.

## Verification and Review Scope

Branch protection and publish environment must be verified against `.github/BRANCH_PROTECTION.md` before merge or publication.

本轮公开候选仅在 [PR #132](https://github.com/kingsoftcloud/ksadk-python/pull/132) 准备。源码以当前内部候选为准，保留 GitHub main 的 RuntimeAdapter TUI 和 Sandbox 修复，纳入 mem0 后端、Harness provider 配置、普通 Runtime 召回/轮次保存及有界流收尾。新增 `timeline-v1` 稀疏历史、思考独立读取和旧视图回退；Web 0.3.26 按能力协商启用时间线和思考按需读取，保留旧模式回退。旧 Session/checkpoint、Memory namespace、云端用户 ID 编码及既有聊天/Tunnel/AG-UI/A2UI/A2A/OAuth/API key MCP 能力均在回归范围内；不复制旧版本测试数字作为当前验收。

补充评审范围包括 [#131](https://github.com/kingsoftcloud/ksadk-python/pull/131) 的发行包来源识别、代码 MCP 控制台部署和管理、传统 Engine 路由、制品复用及失败恢复。历史查询缩小初始读取范围时，需核对完整文本、固定快照、工具调用与结果及卡片顺序。

当前签核状态全部为 Pending。最终 `make public-preflight` 完整预检、文档构建、两份发行包构建与冷安装、源码/制品一致性、真实数据库和预发结果记录在同一个 PR 及其 CI/artifact；源码中的本节是审核范围，不能代替真实执行记录。真实预发验收必须使用最终 wheel，OAuth 与 A2A 分阶段，复用实例并保留旧 Session/checkpoint，不操作生产。尚缺真实服务条件的场景必须单独列明，不能用本地 fixture 充当云端验收。

## Known Limitations and Required Decisions

- Web 0.3.23 的分组历史排序、AG-UI 思考快照消费及同轮重复助手图标已由 [ksadk-web #63](https://github.com/kingsoftcloud/ksadk-web/pull/63) 修复；审批恢复后较早本地输入移动到末尾的边界由 [ksadk-web #64](https://github.com/kingsoftcloud/ksadk-web/pull/64)、[#65](https://github.com/kingsoftcloud/ksadk-web/pull/65) 修复。[0.3.25](https://github.com/kingsoftcloud/ksadk-web/pull/67) 增加长会话恢复、内部快照过滤、审批续答、A2A 卡片顺序及下载链接修复。[0.3.26](https://github.com/kingsoftcloud/ksadk-web/releases/tag/v0.3.26) 纳入连续审批、流式回复、分页历史与移动端会话恢复修复。最终 SDK wheel 必须核验 npm 来源、Hosted UI/Studio 资源和预发页面；验收以本 PR 最终 head、CI 和制品记录为准。
- SDK 已修复 AG-UI 思考收尾快照重复追加，按内容片段去重、续写或仅替换所属消息；协议切换及旧历史读取仍在回归范围内。
- 预发实测保留 94 页、1,381 项旧历史；聊天、AG-UI/RunAgent 切换、A2UI 校验/刷新/续答、隔离的 A2A 和 OAuth/API key MCP、Tunnel 双通道及无 Kernel 场景分别验证。历史并发验收曾触发一次 A2A 原生工具确认超时，原失败记录保留。回归已定位并修复通知锁跨数据库读取、无关事件放大确认查询和小查询走完整回放的问题；原生确认保留 15 秒无发布进展及单次读取上限，持续发布的积压不按记录丢失处理；原生审批及身份校验不变。新的并发预发结果与最终 wheel/CI 绑定记录在本 PR，不能用隔离通过替代并发验收或承诺所有环境的性能。
- Codex A2A 取消回归定位到原生流已确认中断并清理句柄、中断 RPC 随后返回未运行的竞态。修复仅接受已有流中断确认，保留未知/未确认语义，并由 Kernel 清理待审批/待输入和持久化取消终态；确定顺序的回归纳入公开门禁。
- RuntimeAdapter TUI 当前支持聊天、工具事件、思考/正文替换和取消。遇到待审批或恢复交互会明确提示并请求取消，不自动批准；这类交互继续使用本地 Web。原有 Web 的 OAuth、审批及恢复接口保留。
- mem0 网关后端提供写入与检索，不声明版本化更新、TTL 或硬删除能力。自动保存属于 best-effort，聊天完成不是记忆抽取/可检索的证明；切换 backend 不自动迁移旧数据。
- 2026-12-14 对最终 Studio npm 锁重新执行 audit：12 high、4 moderate、5 low、0 critical。本轮仅更新 Web 固定版本和 integrity，其他依赖锁不变；具体 advisory 作为 PR 审阅材料。测试通过不等于风险接受，0.8.9 的单次处置不自动批准 0.8.10。
- 本轮未配置可用的云端长期记忆实例，延续用户明确限定的 ID 上限、旧分区、本地持久化与协议验证范围；不声明真实云端记忆 CRUD 或 mem0 召回已通过。
- 不将 SDK 与 Server/Harness OAuth 实现文件镜像作为互通前置；SDK 侧协议、安全和恢复检查仍必须通过，真实托管授权以预发结果为准。

Maintainer、Security reviewer、Release owner 可以由同一位具备仓库 Write/Maintain/Admin 权限的非 PR 作者明确承担。对最终 head 留一条真实签核评论，再按现有保护完成独立 Approve 和合并。不能代填 Approved，不能用签核放行失败的机器检查；签核后新增提交须重新绑定最终 SHA。

发布继续使用仓库既有可信 GitHub workflow 和 `pypi` environment 审批。工作流从真实评论生成外置审批记录、在上传前重新核验并归档，不要求合并后补源码 PR；本次 SDK 候选准备不创建 Python tag/Release、不上传 Python 包；Web 0.3.26 已由独立可信 workflow 发布。

## GitHub Sign-Off Policy

`studio-npm-audit-20261211`：本轮固定 npm 锁的告警处置决定（12 high、4 moderate、5 low、0 critical）。签核人必须实际审核并作出接受/修复决定；历史批准不沿用。

```json
{
  "schema_version": 1,
  "repository": "kingsoftcloud/ksadk-python",
  "version": "0.8.10",
  "pull_request": 132,
  "runtime_source": "70ba637200217c8ed6a60aa74a33e1edee2a1683",
  "required_limitations": [
    "studio-npm-audit-20261211"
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

## Historical 0.8.9 Record

0.8.9 已发布，实际审批、发布和数据库专项记录归档于 [v0.8.9 Release](https://github.com/kingsoftcloud/ksadk-python/releases/tag/v0.8.9)。该版本批准不适用于 0.8.10。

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
