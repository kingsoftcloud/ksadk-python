# KsADK 公开候选审批记录

Candidate only: source synchronization for 0.9.0; this does not authorize PyPI publication. No role approval is carried forward from 0.8.10.

## Required Approval Decisions

| Decision | Approved value |
| --- | --- |
| License | Apache-2.0 |
| Python repository | kingsoftcloud/ksadk-python |
| Web UI repository | kingsoftcloud/ksadk-web |
| Python package version | 0.9.0 |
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

- `ksadk-python`: [SDK 0.9.0 candidate PR #140](https://github.com/kingsoftcloud/ksadk-python/pull/140) includes the runtime source [`cf1eaba67190`](https://github.com/kingsoftcloud/ksadk-python/commit/cf1eaba671900965162f299884fac1cd8ab94ae3). Final review and release sign-offs must identify the actual PR head.
- `ksadk-web`: published `@kingsoftcloud/ksadk-web@0.3.26`, source `46c1ad6cc01455fa51a38aa433c6671d7494abfa`. [Web PR #72](https://github.com/kingsoftcloud/ksadk-web/pull/72) is a separate candidate. A local archive does not establish registry provenance. The older UI can display duplicate replies during streaming. To include the fix, verify the published 0.3.27 package, update the pin and both source references, and repeat review and validation before signing.

## Verification and Review Scope

Branch protection and publish environment must be verified against `.github/BRANCH_PROTECTION.md` before merge or publication.

- Check both package names on Python 3.12+, the upgrade guide, CLI boundaries, optional local ACP, and the exact embedded Web assets.
- Review identity checks, attachment handling, approval and checkpoint recovery, OAuth dispatch and unknown outcomes. Review PostgreSQL cancellation, lock timeouts, pool reuse and full model history under load.
- Use `make public-preflight` on the reviewed source. Independently validate registry and deployment evidence for the selected Web version. Repeat the checks if the pin or source changes.

## Known Limitations and Required Decisions

- `inflight-downgrade-0.9.0` — Drain active runs, pending forms, approvals and OAuth callbacks before a downgrade. Previous releases cannot safely take over all in-flight state. Retain consistent backups.
- `postgres-replay-capacity-0.9.0` — Initial model history reads leave capacity in multi-connection pools. A single-connection pool has no spare capacity. Other operations and slow transfers can still queue or time out. Verify pool sizing and recovery for the target workload.

Only a qualified non-author may sign for the required roles. The trusted workflow checks real comments against the final head, verifies the reviewed tree and records the decision separately. Approvals for previous versions do not apply.

## GitHub Sign-Off Policy

```json
{
  "schema_version": 1,
  "repository": "kingsoftcloud/ksadk-python",
  "version": "0.9.0",
  "pull_request": 140,
  "runtime_source": "cf1eaba671900965162f299884fac1cd8ab94ae3",
  "required_limitations": [
    "inflight-downgrade-0.9.0",
    "postgres-replay-capacity-0.9.0"
  ],
  "required_checks": [
    "CLI smoke (windows-latest, a2a -h 注册回归)",
    "CodeQL",
    "MCP compat (mcp 1.26.0)",
    "MCP compat (mcp 2.3.0)",
    "PostgreSQL 10 persistence gates",
    "PostgreSQL 11 persistence gates",
    "PostgreSQL 12 persistence gates",
    "PostgreSQL 13 persistence gates",
    "PostgreSQL 14 persistence gates",
    "PostgreSQL 15 persistence gates",
    "PostgreSQL 9.6.21 persistence gates",
    "PostgreSQL persistence gates",
    "Tunnel TLS on Python 3.13",
    "Tunnel TLS on Python 3.14",
    "analyze",
    "artifacts",
    "full pytest (google-adk 1.34.3)",
    "full pytest (google-adk 2.14.0)",
    "full pytest (google-adk 2.5.0)",
    "local-process heavy tests (google-adk 1.34.3)",
    "local-process heavy tests (google-adk 2.14.0)",
    "local-process heavy tests (google-adk 2.5.0)",
    "scan",
    "test",
    "test-acp-stdio"
  ]
}
```

## Approval Sign-Off

| Role | Name | Decision | Date |
| --- | --- | --- | --- |
| Maintainer | Pending | Pending | Pending |
| Security reviewer | Pending | Pending | Pending |
| Release owner | Pending | Pending | Pending |

## Historical 0.8.10 Record

See the [0.8.10 release](https://github.com/kingsoftcloud/ksadk-python/releases/tag/v0.8.10) and [PR #132](https://github.com/kingsoftcloud/ksadk-python/pull/132) for the previous candidate and its review. The legacy Studio dependency disposition does not cover this candidate.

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
