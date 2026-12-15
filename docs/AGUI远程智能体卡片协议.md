# AG-UI 远程智能体卡片协议

SDK 内置页面通过 AG-UI 调用启用 Kernel 的 Agent 时，远程 A2A 调用卡片和历史回放使用同一套 RuntimeEvent/v2 投影。卡片应在远程任务运行中显示，并保留远程状态、公开工具观察和最终结果。

远程工具的名称、参数和结果受被调用端的公开策略控制。默认空策略不公开工具明细；卡片不会推测或展示私有工具调用。需要展示时，由被调用端声明允许公开的工具和字段，浏览器不能扩大这项权限。

## 协商与请求

请求路径沿用运行时声明的 AG-UI endpoint，默认是 `POST /agentengine/agui`。内置页面仅在运行时声明 Kernel 事件能力、`ksadk.presentation` 输入及 `agent.block` 输出，且页面具备受信任卡片渲染器时，在标准 AG-UI `forwardedProps` 中增加：

```json
{"ksadk.presentation": {"profile": "agent-block-v1"}}
```

这只是展示能力协商，不授予调用、会话或工具权限。请求仍经过已有的 Agent、租户、会话所有者与命令绑定校验。

## 实时事件

匹配该请求的 Kernel 观察器在原 AG-UI 响应中增加 `CUSTOM` 事件，`name` 为 `ksadk.session_event`。`value` 保留已授权 SessionEventEnvelope 的身份、会话游标和运行标识：

- `family` 为 `runtime`，`family_version` 为 `2`；
- `payload` 为对应的 RuntimeEvent/v2，`run_id` 必须属于本次已接纳的运行；
- 仅传递公开的 `item.*` 和 `run.*` 事实；不传递标记为 `internal` 或 `hidden` 的内容，也不导出 checkpoint/continuation 状态；
- `execution.scope/v1` 描述和子作用域事件保持原顺序，使页面能在调用过程中建立 A2A 卡片。

标准 AG-UI 文字、思考、工具与终态事件继续输出。支持此协商的页面在收到有效 Runtime 事实后，使用同一条响应中的规范投影作为正文和卡片的唯一来源，避免同时绘制两套内容；无需额外开启竞争的恢复订阅。

## 恢复与兼容

审批恢复继续绑定原运行，保留已建立的远程作用域。页面刷新后使用既有会话历史与恢复接口重建相同卡片。交互请求和 OAuth MCP 授权继续使用原有独立事件，不改变授权范围或凭据处理。

未请求该能力的 AG-UI 客户端、未提供 Runtime 事实的旧运行时、无 Kernel Agent 继续使用标准 AG-UI 展示；RunAgent 与其展示能力协商保持原样。协议不需要新增环境变量。
