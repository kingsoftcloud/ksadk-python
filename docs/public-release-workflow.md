# KsADK 公开分支与发布流程

本文档定义内部 `master` 与 GitHub 公开 `main` 的长期维护方式。它是发布和公开同步的执行依据。

## 当前模型

`master` 是内部源主干，GitHub `main` 是公开发布主干。两者不应该长期维护两套功能代码或两套发布门禁。公开版本由内部 `master` 的已审核状态通过 clean export 生成，导出脚本只移除不适合公开的材料。

公开 `main` 应包含：

- 公开 SDK 源码：`ksadk/`、`ksadk_runtime_common/`，包括 `ksadk/studio/react-ui` 的源码与固定依赖锁。
- `ksadk/server/static` 和 `ksadk/studio/static` 由构建流程生成，只进入 wheel/sdist，不提交 Git，也不从内部工作树复制到公开候选。
- 公开构建与发布门禁：`Makefile`、`scripts/open_source_audit.py`、`scripts/check_*`、`.github/workflows/*`。
- 公开文档站：`docs-site/`。
- 公开 README、CHANGELOG、LICENSE、CONTRIBUTING、AGENTS、CLAUDE。
- 公开发布所需的最小测试集。

内部 `master` 可以额外包含：

- 内部 docs、archive、runbook、设计草稿和预览材料。
- 内部 agent skills / operator playbooks。
- 内部验证脚本、E2E、长任务和平台集成测试。
- 内部部署资产、临时缓存、zread/site/build 产物等。

因此不能简单理解为“只差 docs 和 skills 两个目录”。准确说法是：**公开导出的源码和发布门禁必须与 `master` 的公开子集一致；非公开材料由导出脚本排除**。

## 硬性规则

1. 不直接 `merge master -> main`，也不把内部 `master` 直接 push 到 GitHub。
2. 公开同步必须走 clean export candidate 或等价的公开候选分支。
3. 公开候选必须先通过 `make public-preflight`。
4. npm、PyPI、GitHub Pages 都必须由可信 GitHub workflow 发布；不使用本地 `npm publish`、本地 `twine upload` 或手工上传 Pages。
5. GitHub Release 与 PyPI 包必须能追溯到同一个已审核 GitHub `main` 提交；Pages 文档独立部署。
6. `.pypirc`、私有 registry 凭证、kubeconfig、真实 API key、临时 token 不得进入仓库。

## 0.8.10 发布候选

本轮主发行包 `ksadk` 与兼容发行包 `agentengine-sdk-python` 均准备为 `0.8.10`；最低 Python 保持 `3.12`，Web 固定使用已发布的 `0.3.26`（配套修复经 Web 仓库独立 PR、main 和可信 workflow 发布），Python workflow 不重复发布 npm 包。内部候选补回 GitHub main 的 RuntimeAdapter TUI 与 Sandbox 默认值修复，再通过 clean export 纳入内部 mem0/Harness/普通 Runtime 记忆增强；不以整文件覆盖丢掉任一侧功能。

本轮同时覆盖代码 MCP 的控制台管理和 [Code 构建来源修复](https://github.com/kingsoftcloud/ksadk-python/pull/131)。核对两个发行包的模块归属、控制台代码服务生命周期、旧 Engine 资源选择和历史分页。签核前核实最新 main 是候选的祖先，合入预览与待审提交的文件树一致。

本轮升级到 [Web 0.3.26](https://github.com/kingsoftcloud/ksadk-web/releases/tag/v0.3.26) 后，需重新核对 registry 完整性和静态文件摘要，在最终提交执行 `make public-preflight`，用生成的 wheel 复验原有会话和交互。

本轮验收与人工签核只以当前 `docs/maintainer-approval-record.md`、同一 GitHub PR 的最终 head、实际 CI/预发记录为准，不复用 0.8.9 的批准或测试数字。发布材料、文档、环境变量、制品、测试和门禁均在候选合并前完成。现有三个角色通过真实 PR 评论签核，随后独立审核、合入 main，最后通过既有可信 PyPI workflow 与环境审批发布；不为保存签核或发布日期补发源码 PR，不绕过审批门禁。

正式发布须另获明确执行授权。当前 SDK 代码同步、构建 wheel/sdist 与创建草稿 PR/MR 均不创建 Python tag、GitHub Release 或上传 Python 包；配套 Web 独立发布，SDK 只固定其已验证 npm 制品。真实云端验证只使用预发，保留既有 Agent、Session/checkpoint 与记忆数据；缺少测试条件时写明缺口，不以本地协议 fixture 冒充云端验收。

## 0.8.9 发布准备记录（历史）

0.8.9 已发布，发布和数据库专项证据见 [v0.8.9 Release](https://github.com/kingsoftcloud/ksadk-python/releases/tag/v0.8.9)。以下过程属于该版本的历史准备记录，不批准 0.8.10。


本次 SDK 版本为 `0.8.9`，最低 Python 为 `3.12`，复用已发布的 `@kingsoftcloud/ksadk-web@0.3.22`，不创建新的 npm 版本。主发行包 `ksadk` 与兼容发行包 `agentengine-sdk-python` 同版本发布；两者提供同一 SDK 导入命名空间，用户选择其中一个安装。

本次 OAuth 增量的运行时来源为 `d67e146e90c39f5397fe0ac8f16c61463db04f17`，保留此前会话、Tunnel、AG-UI/A2UI、A2A 及 MCP 修复。2026-12-02 基线 wheel 的数据库/框架矩阵、2026-12-04 的 Web 0.3.22 三实例复测及其验证边界见 `docs/maintainer-approval-record.md`；新旧来源的结果分别记录。测试通过不等于正式发布批准；当前配套 OAuth 协议一致性失败须先解决，依赖告警须有实际负责人的处置结论。

本候选采用真实 GitHub 评论签核；所有代码、文档、版本和发布门禁准备均在同一个 PR 完成。最后只需同事签核、按保护规则审核并合并，无需再回写审批文件：

1. 源码、版本元数据、README、CHANGELOG、接入/API/环境变量文档、发布说明草稿及已知限制齐备；内部候选与公开导出的功能代码一致，最终 CI 全部成功。
2. 获授权且有本仓库 Write/Maintain/Admin 权限的非 PR 作者，在 PR Conversation 留一条完整签核评论。PR 描述给出已填入最终 head SHA 的模板；同一人可承担三个角色。必须真实确认当前安全告警的处理结论，不能复制历史版本批准。0.3.22 本轮取消提示已实测正常，不再要求接受旧 0.3.21 的提示缺陷。
3. 按现有保护完成独立 Approve、解决讨论并合入 main。签核后若有新提交，须更新签核到新 head 并重新审核；不能用旧 head 的评论放行。
4. 可信发布 workflow 用只读 GitHub API 验证评论作者的实际权限、版本/角色/限制决定、精确 head、已合并 PR 的 main 归属及树内容、最终 PR CI；上传前重读评论，撤回或拒绝会阻止发布。有效审批记录在 runner 外置文件生成并通过原有门禁，证据作为工作流 artifact 保存，在正式 Release 归档。不提交 Approved 行，不需要更新旧来源仓库变量，不增加收尾 PR。

评论必须以 `<!-- ksadk-release-signoff:v1 -->` 开始，包含一个 JSON 代码块。以下为格式说明；实际操作直接使用 PR 描述中已填最终 SHA 的模板。评论账号就是实际签核人，日期取 GitHub 记录，不代填其他人的账号：

````text
<!-- ksadk-release-signoff:v1 -->
```json
{
  "version": "0.8.9",
  "head_sha": "<最终 PR head 的完整 40 位 SHA>",
  "roles": ["Maintainer", "Security reviewer", "Release owner"],
  "decision": "Approved",
  "accepted_limitations": ["studio-npm-audit-20261204"]
}
```
````

上述安全告警处置的含义在 `docs/maintainer-approval-record.md`，具体依赖告警附在 PR。不同意时改为 `Rejected` 或要求先修复；撤回用同一格式的 `Withdrawn` 新评论或编辑原评论。门禁不会把测试通过视为风险接受，也不会把 PR 作者或只读账号的评论作为独立签核；签核不能替代失败门禁的修复。
合并后只执行既有发布动作：确认 main/合并提交的 CI 与 Pages，基于该 main 提交创建 `v0.8.9` tag 和 GitHub Release，使用 Trusted Publishing 发布两个 Python 发行包，并完成环境审批与发布后制品核验。发布负责人在 GitHub Release 记录 main SHA、tag、Web 版本、两份 Python 制品、测试结论和工作流链接；实际发布日期以 GitHub/PyPI 为准，不为补日期而另提源码 PR。发布流程不得跳过门禁。

当前 `pypi` environment 的实际审批人应在发版前读取确认。2026-12-02 核对到的审批人为 `@AgentArcLab`；PR Approve 不代替 environment 的 Approve and deploy。受保护规则如果变化，按最新规则执行，不自行修改保护。

## 0.8.8 源码同步记录（历史）

当前候选由内部主干的新分支生成，再导出到基于 GitHub main 的公开分支，均通过 PR 审核。
Tunnel 以内部已融合社区 PR #115 的统一实现为准。`protocol.py` 是唯一协议入口，不同时保留旧 `protocol/` 包；旧文档 URL 只引导到 `tool-tunnel`。清理仅针对候选中的已退休重复实现，内部 master 和已有分支保持保留。

版本为 0.8.8，主包及兼容发行包同步，Web 保持 0.3.18。实际签核以 `docs/maintainer-approval-record.md` 及其链接的真实审核记录为准；发布状态与日期以 GitHub Release 和 PyPI 记录为准，候选准备与签核不会自动触发发布。
SDK 发布证据 schema v3 仅包含实际执行的 SDK 门禁；已移出的 Studio 浏览器检查不再出现在 SDK 的 E2E 状态中，不能将空门禁列表称为浏览器测试通过。独立 Studio 与真实云端环境仍按各自范围验收。

## 0.8.7 候选对齐与保留规则

0.8.7 已经由 PR #116 审核并合入公开 `main`。发布负责人已授权从 `main` 发布主包和兼容发行包；正式发布仍须通过完整预检、来源与审批门禁及 PyPI environment 审批。Web 继续使用已发布的 0.3.18，本次不创建新的 npm 版本。
内部 `master` 持续保留；对齐代码在派生分支完成，通过审核后再决定主干合入。

当公开 `main` 包含内部尚未吸收的修复时，先逐项审计并在内部对齐分支补回有效修复。
同一功能以内外两边的实际代码和回归结果判断；保留内部更新的协议、鉴权及安全校验，
同时保留公开的安装、取消、UI 和发布门禁修复，不按提交日期整文件覆盖。

候选复制只新增或更新经过公开审计的内容，不自动删除公开 `main` 已有文件。
公开历史保留的拆分 helper 可作为兼容路径继续存在，运行时主入口采用对齐后的实现。
同步前后比较全部 SDK 源码与资源、公开路径清单以及 diff；任何缺失或没有审计依据的
覆盖都阻止候选交付。分支、现有工作目录和原工作区的未提交内容不在清理范围内。

`docs/maintainer-approval-record.md` 必须记录当前版本；候选初始化时各正式 sign-off 保持
Pending，不能复制上一版本的 Approved 行。使用 GitHub Sign-Off Policy 时，可信 workflow 从真实评论生成外置审批记录，经原门禁校验并归档；静态 Pending 文件或旧来源变量本身仍不能放行。未采用此策略的历史版本继续使用原来的文件签核门禁。
签核不代替或跳过源码、构建、安装、完整预检及最终 PR 审核，也不授权自动发布。

## PostgreSQL 兼容检查

公开候选的数据库 CI 矩阵覆盖 PostgreSQL 9.6.21、10、11、12、13、14、15、16。
每个版本都连接独立的真实数据库，执行 session/history、Kernel/interaction、checkpoint、
OAuth 恢复、A2A outbox/进程恢复、Memory 和 Teams 检查；执行授权另有独立报告。
两份 JUnit 报告均须非空且零跳过，测试失败或意外跳过都会阻断检查。

Memory 的 PostgreSQL 后端保留既有表、旧列与历史记录，只新增 `record_json` 列承载
当前记录协议；跨连接版本更新使用事务锁与 revision 校验，不以静默覆盖代替 CAS。
测试包括旧表迁移、scope/tenant/workspace 隔离、TTL、软硬删除与并发更新。

配套服务的跨仓检查可通过 `A2A_TEST_SERVER_REPO`、`A2A_TEST_GATEWAY_REPO` 指定已固定
提交的本地 checkout。SDK 本地 OAuth 与平台 Broker 分别维护回调、客户端和授权范围策略，
不以两个实现文件逐字节相同作为互通条件。SDK 门禁验证元数据发现、端点信任、显式
客户端回调、最小授权范围、本地恢复及托管 Broker 请求/响应和签名绑定；托管 SDK 的
实际 OAuth 授权、回调、工具调用及缓存复用仍须在配套预发平台验证。
本地控制面/网关测试使用隔离的身份和模型 fixture，不等同于真实云端环境验收。

## 0.8.4 CI 与本地门禁分工

PR 的 Release Check 负责源码清洁检查、前端构建、可追溯的 wheel/sdist、全新环境安装和制品内容审计。它使用 `--skip-tests` 避免在组合门禁里重复执行实时运行时 E2E；报告中的 source E2E 保持 `not_run`，不得把该报告当作完整发布证据。

原因：#67 的组合门禁在兼容测试全部通过后出现长时间无输出，本地相同代码的完整门禁和 Python 3.11 对照均通过，尚未确定远端卡住的具体调用。独立 CI 的全量测试、原生运行时、浏览器页面及真实插件任务保留；本地 `make public-preflight` 仍必须通过。手动运行 Release Check 仍执行完整组合门禁，并启用详细测试输出及 90 秒线程栈诊断，整体任务限时 25 分钟。定位并修复卡点后再恢复 PR 中的组合 source E2E，不以修改断言或虚报通过代替验证。

## 准备 ksadk-web

`ksadk-web` 是共享 UI 源头。需要新 UI 时，先在 `agentengine/ksadk-web` 发 npm 版本，再让 `ksadk-python` 和 `agentengine-hosted-ui` 消费 registry 里的固定版本。

本地只做验证：

```bash
cd agentengine/ksadk-web
npm test
node --test tests/*.test.mjs
npm run build:all
npm pack --dry-run --access public
```

正式 npm 发布只走 GitHub workflow：

- 推送 `ksadk-web` 代码到 GitHub `main`。
- 创建 GitHub Release 或手动触发 `publish-npm.yml`。
- workflow 使用 `npm publish --provenance` 发布。
- 发布后用 `npm view @kingsoftcloud/ksadk-web@<version>` 确认 registry 可见。

## 准备内部 master

在 `agentengine/ksadk-python` 内部主干完成代码、文档、版本和审批记录：

```bash
git checkout master
git status --short --branch
uv run pytest <相关测试>
git diff --check
```

如果本次需要绑定新的 UI 版本，确认 `KSADK_WEB_VERSION` 默认值、README、docs-site、approval record 都引用同一个 npm 版本。

以下 Phase 2 是历史跨仓联合交付流程，适用于同时交付 SDK、Web、Hosted UI 和 Studio 的发布单元，本次 SDK 0.8.10 复用已发布的 Web 0.3.26，单独执行 SDK 发布门禁。当前 SDK 本地证据为 schema v3，Studio 浏览器验收已迁入独立仓库；本次必须完成完整 `make public-preflight`、实际签核、最终 PR 审核及可信 PyPI 工作流门禁，不能以历史工具或空浏览器测试声明代替。

若另行进行这种跨仓联合交付，Phase 2 要求在最终内部 `master` 提交上重新生成本地制品证据，并在 npm 包发布、Hosted UI 以 digest 部署、发布候选环境浏览器矩阵完成后运行：

```bash
make release-candidate-gate \
  RELEASE_FINAL_COMMIT=<final-internal-master-commit> \
  RELEASE_LOCAL_EVIDENCE=<local-phase2-evidence.json> \
  RELEASE_WEB_REGISTRY_EVIDENCE=<npm-registry-evidence.json> \
  RELEASE_DEPLOYMENT_EVIDENCE=<hosted-ui-deployment-evidence.json> \
  RELEASE_PREPROD_EVIDENCE=<release-environment-browser-e2e.json>
```

该门禁要求 npm integrity、Hosted UI 镜像 digest、Helm revision、wheel/sdist digest 和最终源码提交互相一致；Studio 新建 Agent 与历史 0.8.2 Agent 都必须通过 Studio/Hosted UI 两个入口的多轮流式验证。测试新建的 Agent 必须删除，历史 Agent 必须保留。缺少 registry 正式版本、使用可变镜像 tag、单轮响应或仅本地 mock 时，报告不会变绿。

RuntimeEvent schema v2 发布的额外约束：当 Python 发布把运行事件主路径切到 canonical `schema_version=2`（能力描述 `RuntimeEventVersions=[1,2]`、`RuntimeEventDefault=2`、`RuntimeEventV1ProjectionModes=["snapshot_only","identity_replace"]`、`RuntimeEventV1ProjectionDefault="snapshot_only"`）时，配套的 `ksadk-web`、Studio react-ui 与 `agentengine-hosted-ui` 必须是与本次发布一致的 identity-aware 版本，才能按 run/scope/item/part identity 正确归并流式与回放输出。候选报告必须记录 Python 与三个 UI 仓库各自的 commit 和包版本，作为同一发布单元评审。

更新审批记录：

```bash
uv run python scripts/check_approval_record.py \
  --expected-current-commit <reviewed-internal-master-commit>
uv run pytest tests/test_check_approval_record.py tests/test_public_release_positioning.py -q
```

审批记录必须写清：

- reviewed internal `ksadk-python` commit。
- `ksadk-web` npm version 和 source commit。
- 已执行的 public preflight / docs build / package audit 证据。
- Maintainer、Security reviewer、Release owner sign-off。

## 生成公开候选

公开候选从内部 master clean export 生成：

```bash
cd agentengine/ksadk-python
candidate_parent="$(mktemp -d /tmp/ksadk-python-candidate.XXXXXX)"
python scripts/prepare_ksadk_python_export.py \
  --output-dir "$candidate_parent/export" \
  --summary
python3 scripts/open_source_audit.py \
  --target public-repo \
  --root "$candidate_parent/export"
```

同步到长期 public worktree：

```bash
git fetch github main
git worktree add .worktrees/public-main github/main  # 首次需要
rsync -a --checksum --exclude .git \
  "$candidate_parent/export/" \
  .worktrees/public-main/
```

`.worktrees/public-main` 是公开候选工作区，不做日常内部开发。

## 公开候选门禁

在 public worktree 运行完整门禁：

```bash
cd .worktrees/public-main
make public-preflight
```

仅同步源码、不创建 tag / Release、不发布 PyPI 或 Pages 时，显式运行：

```bash
make public-preflight PUBLIC_PREFLIGHT_MODE=source-sync
```

默认 Web 来源为 npm 已发布的 `@kingsoftcloud/ksadk-web@0.3.26`。版本、源码提交、npm integrity 和两个构建目录的摘要统一记录在 `ksadk/studio/react-ui/vendor/ksadk-web-source.json`；该目录内的 JSON 是来源清单，默认构建不再使用本地 tarball。Studio 通过 `npm ci` 安装同一正式版本；SDK 页面从经摘要校验的官方 npm 归档生成。下载缓存不能替代来源校验，校验失败不会回退到旧包。

默认发布包在冷缓存时需要访问 npm registry。受限网络环境可在联网机器提前下载并验证，
将项目 `.cache/ksadk-web/` 中对应 SHA256 的归档缓存带入构建机；该路径命中后仍执行摘要校验。
本地联调也可使用下述显式归档入口。离线 CI 还需预备自身的 npm/uv 依赖缓存，
Web 归档缓存不等于全部依赖已可离线安装；不需要把临时 tarball 重新提交到 vendor。

联合验证尚未发布的 Web 修复时，可显式传入本地 `npm pack` 生成的 tarball：

```bash
make public-preflight PUBLIC_PREFLIGHT_MODE=source-sync \
  KSADK_WEB_TARBALL=/tmp/ksadk-web-local.tgz
```

仅更新本地 `ksadk web` 页面时，执行 `make sync-ksadk-web-static KSADK_WEB_TARBALL=/tmp/ksadk-web-local.tgz` 即可；无需编译 Studio。
显式本地路径不与默认来源清单比对版本或摘要，也不要求 `SOURCE_CANDIDATE.json`，仍保留包名、完整构建目录和安全解包检查。
产物记录实际 tarball 和目录摘要，标记为本地来源；后续同步、验证及打包必须继续传入同一路径。
不传本地路径时，默认来源的版本、源码及摘要校验保持不变。

验证记录必须同时保留构建时的实际 Web 源码提交和 tarball SHA-256，区分 npm registry 的正式包与本地源码候选。包内来源声明不能代替实际构建记录。源码候选通过门禁不表示待审 Web 修复已经发布，也不授予发布权限。

完整公开预检运行兼容、原生 Codex、官方 DSH 工具链及冷安装检查。主机需要 Node、pnpm 和工具链下载网络；测试使用独立 profile。Studio 浏览器测试已迁出本仓，SDK 证据不再记录该项；独立 Studio 的浏览器验收不能由本仓门禁替代。

该模式允许保留当前已发布版本，仍拒绝降版；其余公开测试、文档、浏览器、构建和制品审计不变。默认 `release` 模式仍要求版本高于已发布版本。源码同步结果不是发布授权或发布证据。

该门禁至少覆盖：

- PyPI 版本未重复发布。
- secret 和公开路径 audit。
- 从 npm registry 同步 `@kingsoftcloud/ksadk-web` 静态资源。
- 公开测试集。
- `docs-site` Fumadocs 静态构建。
- wheel/sdist 构建。
- wheel 与 sdist 重建 wheel 的默认安装均验证 ADK 原生 SQLite 跨进程写入/读取，不依赖 `[all]` 或 A2A extra 补齐数据库依赖。
- `twine check dist/*`。
- wheel/sdist 文件列表 audit。

失败即停止，不创建 Release，不触发 PyPI，不部署 Pages。

## 同步 GitHub main

公开候选通过门禁后，通过 GitHub PR 或受保护 main 策略合入 GitHub `main`。推荐路径：

1. 在 `.worktrees/public-main` 提交候选。
2. 推送到 GitHub release candidate 分支。
3. 开 PR 到 GitHub `main`。
4. 等 CI / release-check / docs-site build 通过并完成 review。
5. 合并 PR，使 GitHub `main` 成为唯一公开发布源。

如果维护者明确选择 fast-forward 或直接更新 `main`，也必须满足同样门禁和 review 条件。不要从内部 `master` 创建公开 release 资产。

## Tag 与 GitHub Release

tag 必须指向 GitHub `main` 上已审核、已合入的公开提交：

```bash
git fetch github main
cd .worktrees/public-main
git pull --ff-only github main
make public-release-tag V=<version>
git push github v<version>
```

创建 GitHub Release 时使用该 tag。发布说明应引用：

- GitHub `main` commit。
- tag。
- `ksadk-web` npm version。
- `make public-preflight` 结果。
- PyPI workflow run；文档另记 Pages workflow run。

## PyPI 与 GitHub Pages

正式发布只走 `.github/workflows/publish-pypi.yml`：

- 触发条件：GitHub Release `published` 或手动 `workflow_dispatch`。
- 输入：`ksadk_web_version`、`approved_source_commit` 和 `publish_target`。0.8.10 的评论签核策略自动从已签核合并 PR 解析实际发布来源，`approved_source_commit` 和旧仓库来源变量不作为该策略的放行依据；该输入仅保留给历史文件签核策略。
- 正常发版使用 `publish_target=full`：公开候选须先通过完整本地 `make public-preflight`；workflow 再运行 `make public-preflight-publish` 和审批门禁，在首次上传前完成主包、`agentengine-sdk-python` 别名包的构建审计，然后发布两个发行包；文档独立部署。
- 补发别名包使用 `publish_target=alias-only`：workflow 只跑公开审计、公开测试、别名包构建审计和 approval gate，只发布 `agentengine-sdk-python`，不重发 `ksadk`，也不部署 GitHub Pages。
- workflow 先同步 npm registry 中的 UI 静态资源。
- workflow 再按 `publish_target` 运行对应发布前检查。
- workflow 先解析真实 PR 签核，首次上传前再次解析并运行 `make public-publish-gate`，校验生成的审批记录；归档实际作者、权限、评论链接/摘要、源码与 CI 证据。发布执行时把审批证据保存在正式 Release Assets，避免只依赖有保留期限的 workflow artifact。
- PyPI 上传使用 OIDC Trusted Publishing。
- GitHub Pages 独立使用 `.github/workflows/pages.yml`，保留原来的 `docs-site` 构建步骤、目录和线上地址，不调用包发布任务。
- 文档变更推送到 `main` 或已有部署权限的 `gh-pages` 分支时部署；候选文档通过专用 `gh-pages` 文档源分支更新，不修改 `main`，不改变现有 environment 规则。
- `gh-pages` 只放跟踪的 `docs-site/`、`pages.yml` 和许可证，不复制 SDK、包发布工作流或本地构建依赖。

发布后核对：

```bash
python scripts/check_publication_state.py --phase post-publish --version <version>
npm view @kingsoftcloud/ksadk-web@<web-version> version
python - <<'PY'
import json, urllib.request
for name in ["ksadk", "agentengine-sdk-python"]:
    with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/json", timeout=20) as r:
        data = json.load(r)
    print(name, data["info"]["version"], data["info"].get("project_urls"))
PY
```

## 最短可执行清单

一次正常公开发布的最短路径是：

1. 确认所需 Web 已由 GitHub workflow 发布到 npm；复用既有版本时不重复发布。
2. 内部 `ksadk-python/master` 记录版本、文档、approval evidence。
3. 从内部 master 生成 clean export。
4. 在 public candidate 运行 `make public-preflight`。
5. public candidate 通过 GitHub PR 合入公开 `main`。
6. 在公开 `main` commit 上打 `v<version>` tag。
7. 创建 GitHub Release 或手动触发 `publish-pypi.yml`。
8. workflow 发布 PyPI；需要更新文档时，单独运行 `pages.yml`。
9. 运行 post-publish publication check。

这不是“提交 PR 到 main 后手工打 tag 和 release 文件”就结束。PR 到 `main` 只是公开源码同步；真正的 npm、PyPI、Pages 发布必须由 GitHub workflow 完成并通过发布后核对。
