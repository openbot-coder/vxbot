# vxbot Gateway 架构说明

> 对应需求：issue #53（Gateway v1.1）。代码基线：`develop`（**v0.9.0 正式发布**；P0–P3 全部合入，UAT 最终由 `v0.8.0-rc6` 验证）。
> 本文只描述**当前实现现状**，不含未落地规划。
>
> **issue #67 起：gateway 是唯一运行形态**。`build_gateway_runtime()` 恒定装配并返回运行时，
> 内核插件固定为 `gateway.session_ops` + `gateway.agent_runner` + `gateway.script_scheduler`
> + `gateway.script_jobrunner`（有企微凭据时再注册 `gateway.wecom`；外加心跳与 token 登记），
> 不再读取 `config.gateway` 段、不再有 `enabled=false` 关闭分支，也没有遗留
> `WeComPlugin + TaskRunnerPlugin` 让位互锁。下文中凡涉及「config.gateway.plugins 动态装配渠道」
> 「gateway.enabled 开关」「遗留插件互锁」的描述均属历史实现，仅第 4/6/9 节的内核契约、
> 心跳/脚本定时任务与 WeComChannel 出站仍为现状。

## 1. 定位与三条硬约束

Gateway 是 vxbot 之上的一层**插件化消息网关**：把来自企微、邮件、Telegram、Webhook、定时器、跨进程 NATS 的事件统一成 `GatewayEnvelope`，由 `GatewayKernel` 按契约（`role` / `listen` / `allowed_publish` / `priority`）调度给插件；插件把产出交回内核，经**出口白名单 + token 强校验**后才发回总线。

| 约束 | 实现方式 |
|---|---|
| **唯一形态** | gateway 是唯一消息执行路径：`build_gateway_runtime()` 恒定装配 `gateway.session_ops` + `gateway.agent_runner` + `gateway.script_scheduler` + `gateway.script_jobrunner`（有 sender 时再注册 `gateway.wecom`）；配置里的 `gateway` / `plugins` / `tool_mode` 段一律忽略 |
| **fail-closed** | 插件加载、契约校验、出站鉴权、工具重名任何一项不确定即拒绝启动/拒绝出站，并把拒绝原因写成 `gateway.audit` 事件 |
| **凭据不落库** | token 明文只在签发时返回一次；磁盘仅存 SHA-256 摘要（文件 mode 600）；审计与状态视图不含明文/摘要 |

## 2. 分层地图

```mermaid
flowchart TB
  subgraph ACC["接入层"]
    A1["WeComBridge 企微长连接（im/wecom）"]
    A2["WeComChannel gateway.wecom"]
    A4["GatewayHeartbeat 周期发 gateway.tick"]
    A5["NATSBackend + GatewayWorker 独立进程插件"]
    A6["AcpClientDelegate gateway.acp_client"]
  end

  subgraph BUS["总线层 EventBus"]
    B1["EventEnvelope 统一信封"]
    B2["BusPlugin: OutboundDispatcher"]
  end

  subgraph GW["网关内核 GatewayKernel"]
    K1["加载与契约校验 fail-closed"]
    K2["按 listen 订阅 + priority 排序启动"]
    K3["出口白名单 + token 强校验"]
    K4["健康聚合 + gateway.audit 审计"]
  end

  subgraph EX["网关业务插件"]
    P1["GatewayScriptJobScheduler 心跳转 schedule.fired"]
    P2["GatewayScriptJobRunner 脚本任务执行"]
    P3["AgentRunner 三源归一 + LLM 并发委托"]
    P6["GatewayScheduler / JobRunner 登记制任务（默认不装配）"]
    P4["SessionOps steer / queue / compact"]
    P5["McpGateway MCP over stdio 工具网关"]
  end

  subgraph ST["存储"]
    S1[("events.db: 事实层 / 状态层 / 流式层")]
    S2[("gateway_tokens.json: 仅 SHA-256 摘要")]
  end

  A1 --> B1
  A2 --> B1
  A3 --> B1
  A4 --> B1
  A5 --> B1
  A6 --> B1
  B1 --> K2
  K2 --> K1
  K2 --> P1
  K2 --> P2
  K2 --> P3
  K2 --> P4
  K2 --> P5
  P1 --> K3
  P2 --> K3
  P3 --> K3
  P4 --> K3
  P5 --> K3
  K3 --> B1
  K3 --> K4
  K4 --> S1
  B1 --> S1
  S2 --> K3
  B2 --> B1
```

## 3. 契约层（`vxbot/gateway/contract.py`）

| 元素 | 说明 |
|---|---|
| `GatewayEnvelope(EventEnvelope)` | 扩展现有信封：`trace_id` 复用 `correlation_id`（保证 `events.db` 能整链路回放），`event_source` 复用父类 `source` |
| `GatewayPlugin(BusPlugin)` | 契约基类：`role`（必填，内核校验）、`listen`（内核据此订阅）、`priority`（缺省按 role：eventsource=10 / transducer=100）、`allowed_publish`（出口白名单，缺省=无出口） |
| `handle(envelope)` | 入站信封 → 返回 `list[GatewayEnvelope]` 出站信封；返回 `None` 视为空列表 |
| `TokenSpec` | 出站 token 规格：`allowed_targets` + `allowed_ops` + 有效期；`validate(target, op, now)` 返回 `None` 表示通过，否则返回拒绝原因 |
| 关键 topic | `gateway.tick` / `gateway.audit` / `gateway.plugin.started` / `gateway.plugin.failed` / `schedule.fired` / `agent.request` / `agent.delegate` / `session.steer` / `session.queue` / `session.compact` / `session.result` / `tool.search` / `tool.describe` / `tool.call` / `tool.result` / `im.message` / `outbound.notify` / `task.completed` / `task.error` |

内核**不调用** `BusPlugin.attach`：订阅由 `listen` 声明、由内核统一接管。

## 4. 内核（`vxbot/gateway/kernel.py`）

```mermaid
flowchart LR
  CFG["config.gateway.plugins<br/>spec / enabled / options"] --> L["load_from_config"]
  L -->|导入失败 / role 非法 / 重名| ERR["GatewayConfigError<br/>拒绝启动"]
  L --> R["register 插件记录"]
  R --> S["start: 按 priority 升序<br/>订阅 listen + 启动插件"]
  S --> LS["_make_listener<br/>入站 → handle → 出站列表"]
  LS --> D["dispatch: 出口白名单<br/>+ ENFORCED_TOPICS 强制 token 校验"]
  D -->|不在 allowed_publish| AU["gateway.audit 拒绝事件"]
  D -->|token 无效 / 过期 / 目标越权| AU
  D -->|通过| PUB["bus.publish 出站信封"]
  S --> HS["健康状态 + gateway.plugin.started / failed"]
  S --> STP["stop: 逆序停止并解除订阅 幂等"]
```

要点：

- **加载**：`spec = "module.path:ClassName"`，`enabled` 默认 true，`options` 覆盖构造参数；校验失败即抛 `GatewayConfigError`（fail-closed，整批拒绝启动）。
- **单插件故障隔离**：`start()` 时任一插件启动失败不阻断其它插件，健康状态标记失败并发布 `gateway.plugin.failed`。
- **工具名登记**：`register_tool` / `register_tools` / `is_tool_conflict`，同名不同 owner 原子拒绝（MCP 工具与内建工具冲突检测的基础）。
- **强制鉴权 topic（`ENFORCED_TOPICS`）**：`outbound.notify`、`im.message`、`agent.request`、`session.steer`、`session.queue`、`session.compact`、`tool.search`、`tool.describe`、`tool.call`。命中时出站信封的 `auth` 里必须带有效 token，否则拒绝。
- **`stop()` 幂等**；`status()` 只给健康聚合与 token 数量/元数据，绝不含明文或摘要。

## 5. 运行时装配（`vxbot/gateway/bootstrap.py` + `vxbot/cli.py`）

```mermaid
flowchart TB
  CF["config.json 的 gateway 段"] --> CHK{"enabled?"}
  CHK -->|否| NONE["返回 None<br/>存量路径零侵入"]
  CHK -->|是| TR["TokenRegistry<br/>state_dir/gateway_tokens.json"]
  TR --> KER["GatewayKernel<br/>tokens=登记表摘要, enforce_token 默认 true"]
  KER --> LOAD["load_from_config(options.plugins)"]
  LOAD --> BIND["P1 注入: bind_kernel 给所有支持的插件<br/>agent_runner ← cfg + runtime token + session_ops"]
  BIND --> WC{"options.wecom_channel?"}
  WC -->|是| REG["register WeComChannel<br/>sender = WeComPlugin.send_text"]
  WC -->|否| HB
  REG --> HB["GatewayHeartbeat<br/>interval = tick_interval 默认 1.0s"]
  HB --> RT["GatewayRuntime: start / stop / status / plugin_names"]
  RT --> CLI["cli.build_plugins → bus.gateway = runtime<br/>serve: start_plugins 之后 runtime.start"]
```

- `runtime.plugin_names` 暴露内核已加载插件名，供旧加载器跳过重复挂载。
- **无互锁、无双链路**（issue #67）：`im.message` 只有 `gateway.agent_runner` 一条消费者，`TaskRunnerPlugin` 与 `WeComPlugin` 已物理删除；启动日志直接打印「启动形态：gateway + codemode（唯一运行形态）」。
- 脚本定时任务由 `bootstrap.PLUGIN_SPECS` 固定装配：`gateway.script_scheduler` 听 `gateway.tick`，从 `events.db` 的 `schedules` 表恢复任务；`gateway.script_jobrunner` 执行脚本。工具层经 `ScheduleJobRegistry` / `get_schedule_registry()` 做 create/cancel/list。
- 登记制 `GatewayScheduler` / `GatewayJobRunner` 仍保留在 `jobrunner.py`，默认 bootstrap **不**装配。
- 内核插件由 `bootstrap.PLUGIN_SPECS` 固定装配，`config.gateway` / `config.plugins` 段不再被读取（带着也不报错）。

## 6. 心跳、脚本定时任务与登记制 JobRunner

- **`GatewayHeartbeat`**：每 `tick_interval` 发一条 `gateway.tick`（带 `seq`），`stop()` 或取消立即退出。
- **脚本任务（`script_schedule.py`，默认装配）**：`schedule_job` 工具写入 `ScheduleJobRegistry` + `events.db` 的 `schedules` 表。
  - **`GatewayScriptJobScheduler`**（`gateway.script_scheduler`，eventsource，listen `gateway.tick`）：到期后产出 `schedule.fired`（`kind=script_job`）。
  - **`GatewayScriptJobRunner`**（`gateway.script_jobrunner`，transducer，listen `schedule.fired`）：跑 workspace 内 `.py` 脚本；`notify` 产 `outbound.notify`，`prompt`/`steer` 再发 `schedule.fired` 交 `AgentRunner`；每次执行写 `scheduled_job.executed`。
- **任务登记制（`tasks.py` / `jobrunner.py`，默认不装配）**：`ScheduleTaskBase` 子类实现 `execute()`，用 `@register_task` 显式登记。
  - 生命周期：`setup()` → `execute()` → `teardown()`（无论成败都执行 `teardown`）；`execute()` 返回 `None` 表示静默跳过。
  - `ScheduleSpec`：`once(at)` / `interval(seconds)` / `cron(expr)` 三选一，`validate()` 返回拒绝原因；`to_kwargs()` 与脚本任务的 once/interval/cron 形态同构。
  - 失败策略 `on_error = notify | silent`。
  - **拒载**：未登记、未继承基类、静态校验失败一律拒绝（`validate_task_class` / `load_task`）；重名拒绝。
- **`GatewayScheduler`**（eventsource，priority 10，listen `gateway.tick`）：`tick()` 检查到期登记任务 → 产出 `schedule.fired`；出口白名单 = `schedule.fired` + `gateway.audit`。
- **`GatewayJobRunner`**（transducer，priority 100，listen `schedule.fired`）：按登记名加载任务 + 超时执行；成功产 `task.completed`，失败产 `task.error` + `gateway.audit`，连续失败按 `ESCALATE_THRESHOLD = 3` 升级；出口白名单 = `task.completed` / `task.error` / `outbound.notify` / `gateway.audit`。遇到 `kind=script_job` 时跳过，避免和脚本任务抢同一 topic。

## 7. AgentRunner 三源归一 + SessionOps

- **`AgentRunner`**（`gateway.agent_runner`，transducer，priority 100，listen `im.message` / `schedule.fired` / `agent.request`）：
  1. 三源事件 `_normalize()` → 统一 `AgentTask`；
  2. `_authorize()` 校验 token/目标；
  3. `_consume_session_capabilities()` 消费 SessionOps 的 steer / compact / 队列任务；
  4. 执行：默认 `_default_runner` 复用 vxbot 既有会话入口；
  5. 产 `task.completed` / `task.error`，并按需 `outbound.notify` 回执。
  - **LLM 并发委托**：`_default_planner` 让模型输出并行子任务 JSON 数组，`_orchestrate` 并发执行后汇总；解析失败退化为单任务。
- **`SessionOps`**（`gateway.session_ops`，transducer，priority 50，listen `session.steer` / `session.queue` / `session.compact`）：`SessionStore` 按 scope 隔离，提供 `add_steer/pop_steers`、`enqueue/pop_task`、`request_compact/consume_compact`；产出 `session.result` + `gateway.audit`。priority 50 先于 AgentRunner(100)，保证状态先入后消费。

## 8. 工具网关 McpGateway（`mcpgateway.py`）

- `MCPStdioClient`：最小 **MCP over stdio JSON-RPC 2.0** 客户端（asyncio 子进程，`initialize` 握手、`tools/list`、`tools/call`）。
- `McpGateway`（`gateway.mcp_gateway`，transducer，priority 100，listen `tool.search` / `tool.describe` / `tool.call`，出口 `tool.result` + `gateway.audit`）：
  - `bind_kernel()` 登记内建/保留工具名（`BUILTIN_TOOL_NAMES`）并做工具级冲突检测；
  - `start()` 发现 MCP 工具目录并校验冲突，冲突抛 `ToolConflictError` 拒启；未配置后端时零影响；
  - 单次调用默认 `timeout = 30s`；结果按 UTF-8 字节上限 32KB 截断（`truncate_utf8`）；stdio 帧上限 8MB。
- `tool.result` 属事实层 topic，会落入 `events.db`。

## 9. 渠道层（`channel_base.py` / `channel_wecom.py` / `channel_email.py` / `channel_telegram.py` / `channel_webhook.py`）

- **`WeComChannel`**（`gateway.wecom`，eventsource，priority 10，listen `outbound.notify` + `im.message`）：
  - 入站：遗留 `im.message` 信封 → `GatewayEnvelope`（payload 透传、meta 标记网关视角、trace 贯穿、凭证脱敏）；
  - 出站：`outbound.notify` → 复用 `WeComBridge.send_text`（bootstrap 注入的 sender），结果归一（`bool` 直接用；`str` 按「失败/错误」判负）；
  - 审计出口 `gateway.audit` 是渠道巡检唯一额外出口。
- **`BaseChannel`** 数据驱动：子类只声明 `channel` / `target_prefix` / `send()`；`listen` 自动为 `channel.<name>.inbound` + `outbound.notify`；`allowed_targets` 走前缀白名单；`sanitize()` 递归剔除 `token/secret/password/authorization/api_key` 字段与文本值。
  - `BaseChannel` 子类（`email` / `telegram` / `webhook`）保留为渠道适配实现，但 issue #67 后内核只固定装配 `gateway.wecom`，它们不再由配置装配启用。

## 10. 跨进程与 ACP 委托

- **NATS 后端**（`bus/backends/nats.py`）：`encode_envelope` / `decode_envelope` 把 `EventEnvelope`（含 `gateway` 段扩展字段）序列化为 JSON 在 NATS topic 上收发；`attach_nats_bridge()` 把收到的信封注入总线（`>` 通配）。`nats-py` 延迟导入，未装依赖零影响。
- **`GatewayWorker`**（`worker.py`）：单插件独立进程宿主，与主内核共享 NATS subject 和同一份 token 注册表（`config.json` + `gateway_tokens.json`），入口 `run_worker` / `main`。
- **`AcpClientDelegate`**（`gateway.acp_client`，transducer，priority 35，listen `agent.delegate` + `agent.request`）：把委派请求转发给外部 ACP agent（默认命令 `opencode acp`）；**深度上限 `MAX_DELEGATE_DEPTH = 1`**，超限直接 deny 并写审计。

## 11. 总线与持久化

- **`EventBus`**（`bus/core.py`）：保留旧 `MessageBus` API（`on/once/off/emit`），并新增 `publish(envelope)`、`register(plugin)`、`load_plugin(spec)`、`reload_plugin`、`start_plugins/stop_plugins`；后端可插拔（默认 `InProcessBackend`，可选 `NATSBackend`）。
- **`EventStore`**（`bus/events.py`，`events.db` 单库 WAL + 后台批量写）：
  - **事实层**（同步写 + FTS5 trigram 索引）：`im.message`、`agent.result`、`tool.result`；
  - **状态层**（异步批量写）：`task.started`、`task.completed`、`task.error`、`context.compacted`、`scheduled_job.executed`、`gateway.audit`；
  - **流式层**：`agent.progress` 不落库，只走内存总线。
- 信封 `trace_id = correlation_id`，使一次触发在 `events.db` 里可串起完整链路。

## 12. 典型事件流

### 12.1 脚本定时任务（心跳驱动，默认装配）

```mermaid
sequenceDiagram
  participant HB as GatewayHeartbeat
  participant BUS as EventBus
  participant SCH as GatewayScriptJobScheduler
  participant JR as GatewayScriptJobRunner
  participant AR as AgentRunner
  participant ES as EventStore
  participant CH as WeComChannel

  HB->>BUS: gateway.tick 带 seq
  BUS->>SCH: listen 分发
  SCH->>SCH: 检查 schedules 表到期任务
  SCH->>BUS: schedule.fired kind=script_job
  BUS->>JR: listen 分发
  JR->>JR: 运行 workspace 内 .py 脚本
  alt mode=notify
    JR->>BUS: outbound.notify 带 token
  else mode=prompt 或 steer
    JR->>BUS: schedule.fired 带 prompt
    BUS->>AR: listen 分发 → run_agent
    AR->>BUS: outbound.notify
  end
  JR->>BUS: scheduled_job.executed
  BUS->>ES: 状态层异步落库
  BUS->>CH: outbound.notify → 发送 → 回执
```

### 12.2 进站消息 → Agent 会话 → 工具调用

```mermaid
sequenceDiagram
  participant U as 用户 / 渠道
  participant WC as WeComChannel 或 BaseChannel
  participant K as GatewayKernel
  participant SO as SessionOps
  participant AR as AgentRunner
  participant M as McpGateway
  participant ES as EventStore

  U->>WC: 入站消息
  WC->>K: GatewayEnvelope im.message
  K->>K: ENFORCED_TOPICS 强制 token 校验
  K->>SO: listen session.steer / queue / compact 优先入状态
  K->>AR: im.message / schedule.fired / agent.request
  AR->>AR: _normalize 三源归一 → _authorize
  AR->>SO: 消费 steer / compact / 队列任务
  AR->>AR: 执行会话 可 LLM 编排并发子任务
  opt 需要外部工具
    AR->>K: tool.call
    K->>M: tool.search / describe / call
    M->>M: MCP stdio JSON-RPC 调用 超时 30s 结果 32KB 截断
    M->>K: tool.result + gateway.audit
    K->>ES: tool.result 事实层落库
  end
  AR->>K: task.completed / task.error + outbound.notify
  K->>WC: 出站信封 白名单校验后发布
  WC->>U: 发送回执
```

## 13. 安全与失败边界

| 边界 | 行为 |
|---|---|
| 出口白名单 | 插件产出的信封 topic 不在 `allowed_publish` → 拒绝发布 + `gateway.audit` |
| 强制鉴权 | `ENFORCED_TOPICS`（9 个 topic）无有效 token → 拒绝 |
| token 管理 | 仅存 SHA-256 摘要；文件 mode 600；明文只返回一次；支持 `allowed_targets` / `allowed_ops` / 有效期 / `revoke` |
| 插件加载 | 导入失败 / `role` 非法 / 重名 → `GatewayConfigError`，整批拒绝启动 |
| 工具重名 | 与内建或其它 owner 的工具同名 → `ToolConflictError` 拒启 |
| 任务加载 | 未登记 / 未继承基类 / 静态校验失败 → 拒载 |
| 审计脱敏 | `sanitize()` 剥离凭证字段与文本中的密钥；`status()` 视图脱敏 |
| 单插件故障 | 不阻断其它插件；健康状态与 `gateway.plugin.failed` 事件留痕 |
| ACP 委托深度 | 超过 1 层直接 deny + 审计 |
| 总开关 | 未显式 `gateway.enabled` → 整个网关完全旁路 |

## 14. 配置与运维速查

`config.json` 的 `gateway` 段（`vxbot/config.py` 以 dict 透传）：

```json
{
  "gateway": {
    "enabled": true,
    "tick_interval": 1.0,
    "enforce_token": true,
    "allowed_targets": ["chat-allow"],
    "wecom_channel": true,
    "token_file": "gateway_tokens.json",
    "plugins": [
      {"spec": "vxbot.gateway.session_ops:SessionOps", "enabled": true},
      {"spec": "vxbot.gateway.agent_runner:AgentRunner", "enabled": true},
      {"spec": "vxbot.gateway.script_schedule:GatewayScriptJobScheduler", "enabled": true},
      {"spec": "vxbot.gateway.script_schedule:GatewayScriptJobRunner", "enabled": true},
      {"spec": "vxbot.gateway.mcpgateway:McpGateway", "enabled": true, "options": {"command": ["..."]}},
      {"spec": "vxbot.gateway.acp_client:AcpClientDelegate", "enabled": false}
    ]
  }
}
```

| 插件 | 名称 | role | priority | listen |
|---|---|---|---|---|
| `WeComChannel` | `gateway.wecom` | eventsource | 10 | `outbound.notify`, `im.message` |
| `BaseChannel` 子类 | `channel.<name>` | eventsource | 10 | `channel.<name>.inbound`, `outbound.notify` |
| `GatewayScriptJobScheduler` | `gateway.script_scheduler` | eventsource | 10 | `gateway.tick` |
| `GatewayScheduler` | `gateway.scheduler` | eventsource | 10 | `gateway.tick` |
| `AcpClientDelegate` | `gateway.acp_client` | transducer | 35 | `agent.delegate`, `agent.request` |
| `SessionOps` | `gateway.session_ops` | transducer | 50 | `session.steer`, `session.queue`, `session.compact` |
| `GatewayScriptJobRunner` | `gateway.script_jobrunner` | transducer | 100 | `schedule.fired` |
| `GatewayJobRunner` | `gateway.jobrunner` | transducer | 100 | `schedule.fired` |
| `AgentRunner` | `gateway.agent_runner` | transducer | 100 | `im.message`, `schedule.fired`, `agent.request` |
| `McpGateway` | `gateway.mcp_gateway` | transducer | 100 | `tool.search`, `tool.describe`, `tool.call` |

其他：

- **环境变量**：`ENV_GATEWAY_TOKEN`（见 `gateway/bootstrap.py`），作为 `agent_runner` 的 runtime token 回落值。
- **CLI**：`vxbot gateway status`、`vxbot gateway token add NAME [--targets A,B] [--ops A,B] [--ttl S]`、`vxbot gateway token list`、`vxbot gateway token revoke NAME`。
- **部署现状（2026-12-30）**：`develop` 已打正式 tag `v0.9.0`；prod 两机（zd.vxquant.com / proxy.vxquant.com）按每 5 分钟 cron 自动探测正式 tag 并部署；UAT 机（quant-host / home-gateway）只认预发布 tag，已由 `v0.8.0-rc6` 验证唯一 gateway + codemode 形态与 #73 token 修复。
