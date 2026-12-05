KsADK **0.8.9** 完善长会话历史、框架流式输出、OAuth 授权恢复及多知识库绑定，内置 Web 更新为已发布的 **0.3.22**。

## 新增与修复

- 新增 `items-v1` 会话快照分页及大内容分块，保留旧消息和数据库记录；修复 Responses 重连与稀疏事件回放。
- 修复 LangGraph 最终答案流、压缩后的上下文及恢复顺序，保留原生工具名称、调用 ID 和结果；支持 DeepAgents v3 流式结果，完善 ADK/LangGraph 用量累计。
- 修复托管 AG-UI 按前端运行 ID 取消时的定位与归属校验；历史 progress 事件保留回放，仅从模型输入与摘要中排除。
- 修复 OAuth 拒绝后重新授权的回执/快照竞态；端点使用经过 issuer、HTTPS、同源校验的元数据，本地授权与刷新复用客户端并保留事务快照、PKCE 和回调归属校验。
- 多知识库支持附加 dataset 和独立检索指令；内置 Web 固定为 `@kingsoftcloud/ksadk-web@0.3.22`，本轮没有发布 npm 包。

## 安装与升级

最低 **Python 3.12**。推荐使用新虚拟环境；已有 Agent 不会因 SDK 发版自动更新。

```bash
python -m pip install --upgrade "ksadk==0.8.9"
```

兼容发行包 `agentengine-sdk-python` 同步为 0.8.9，与主包二选一安装。DeepAgents extra 最低版本提升至 0.6.8；Tunnel Connector 与 Agent 应使用同版 SDK。

## 验证与已知边界

- 审核候选 CI 29 项、main CI 30 项通过，包括 PostgreSQL 9.6.21–16 真实数据库矩阵。
- 最终 main 完整公开预检：845 passed / 0 failed / 0 skipped；兼容、原生与工具链 E2E、文档、主包和兼容包构建、全新安装、twine 及制品审计通过。
- 复用三个预发 Agent 验证聊天、Tunnel、AG-UI、A2UI、A2A、OAuth MCP、API key MCP、两种 MCP 混用、会话与无 Kernel 场景；OAuth 与 A2A 分阶段执行。无 Kernel 普通 Agent 的 OAuth 仍受既有 Kernel 前置条件约束。
- 业务工具结果不确定时不自动重放；未提供云长期记忆测试库，本轮不将 Session/checkpoint 验证视作真实 Memory CRUD 验收。
- **Web 依赖告警仍保留**：本轮固定锁的扫描为 12 high、4 moderate、5 low、0 critical，包含传递依赖影响。按发布负责人明确要求，本轮将额外 Web 告警签核评论要求作为 SDK 0.8.9 的非阻塞事项，不声称漏洞已修复或已取得独立 Security reviewer 批准。真实 PR Approve、CI、来源校验及现有 PyPI 环境审批均保留。

## 来源与发布记录

- [PR #127](https://github.com/kingsoftcloud/ksadk-python/pull/127) 经独立 Approve 后合并；审核候选为 `efa153794c7e9ca7328fb47edc32a264852d2430`。
- SDK 与版本 tag 的来源均为已审核 main [`36eab1449e509cf3012e874f4107243bd976e66a`](https://github.com/kingsoftcloud/ksadk-python/commit/36eab1449e509cf3012e874f4107243bd976e66a)。main 未追加提交，未新增收尾 PR。
- 本轮发布控制工作流位于单独的 `codex/release-0.8.9-publisher` 分支，提交 `<WORKFLOW_COMMIT>`；它固定检出上述 main 构建 SDK，工作流来源与 SDK 来源分别留痕。
- [Trusted Publishing 与实际授权记录](<WORKFLOW_URL>)；PyPI 官方文件均与 GitHub Assets 逐文件核对 SHA256，wheel 内记录的源码提交为上述 main。详细记录和校验和见 Assets。
- [文档](https://kingsoftcloud.github.io/ksadk-python/) · [Tunnel](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/tool-tunnel/) · [OAuth MCP](https://kingsoftcloud.github.io/ksadk-python/cn/docs/framework/guides/mcp-oauth/) · [完整变更](https://github.com/kingsoftcloud/ksadk-python/compare/v0.8.8...v0.8.9)
