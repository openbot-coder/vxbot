# vxbot

在 Docker 容器内以**非 root（uid 1000）**运行的模块化 Agent 服务：**IM 接入 + 消息总线 + Agent 内核**三层架构，唯一运行形态为 gateway + CodeMode（Monty 沙箱），OpenAI 兼容接口 + 企业微信智能机器人长连接。

Agent 通过 CodeMode（Monty Python 沙箱，`import vxbot as vx`）调用工具；模型不再调用工具时即视为完成。容器内的一次错误操作或逃逸可能直接影响宿主机，部署前请阅读末尾的「安全须知」。

## 架构

```
vxbot/
├── bus/                    # 消息总线 + 事件存储
│   ├── core.py             #   EventBus / EventEnvelope / EventEmitter / BusPlugin 基类
│   ├── events.py           #   EventStore：events.db（事件 + schedules 表）
│   └── backends/           #   InProcessBackend（默认）· NATSBackend（可选）
├── cli.py                  # 入口：常驻服务 / --once / init 向导
├── bot_cli.py              # 管理命令行：session-search / session-list / wiki-*
├── config.py               # config.json 与环境变量 → 统一 Config
├── util.py                 # 日志、截断、脱敏
├── init_wizard.py          # init 向导
├── gateway/                # 网关内核：唯一运行形态（固定 session_ops / agent_runner / script_*）
│   ├── kernel.py           #   GatewayKernel：插件订阅/出站白名单/鉴权与审计
│   ├── bootstrap.py        #   build_gateway_runtime：内核装配与 token 登记
│   ├── channel_wecom.py    #   WeComChannel：企微入站映射 + 出站发送（复用 bridge）
│   ├── session_ops.py      #   SessionOps：按 scope 串行、跨 scope 并行、steer 合并
│   ├── agent_runner.py     #   AgentRunner：im.message → run_agent → 进度/结果回总线
│   ├── script_schedule.py  #   脚本定时任务：gateway.tick → 跑脚本 → notify / AgentRunner
│   ├── jobrunner.py        #   登记制 JobRunner：ScheduleTaskBase 任务执行
│   └── heartbeat.py        #   内核心跳（gateway.tick）
├── im/                     # 接入层：企微长连接与消息模型
│   ├── base.py             #   IMAdapter 抽象 + InboundMessage + QuestionBoard
│   └── wecom/              #   企微子包：bridge（长连接/流式）· outbound（主动发送）· token
├── plugins/                # 总线插件（非渠道）
│   └── dispatcher.py       #   OutboundDispatcher：按 target 路由出站
├── capabilities/           # harness 风格能力（AbstractCapability 子类，挂进 pydantic-ai 钩子）
│   ├── steer/              #   before_model_request：steer 补充并入
│   ├── progress/           #   before_model_request：阶段进度上报（含 answer_delta 流式）
│   ├── reply_guard/        #   after_model_request：空回复/截断 retry
│   └── usage/              #   after_model_request：token 计费累计
└── agent/                  # agent 运行时（loop 本体在 pydantic-ai，此处为接线与编排）
    ├── core.py             #   run_agent 编排：会话恢复/落盘、steer、流式答案、页脚
    ├── pai.py              #   pydantic-ai 适配：Agent 构造、capabilities 挂载、工具注册
    ├── model_prefs.py      #   工作模型覆盖：全局/会话 scope 的原子读写
    ├── tools/              #   Agent 能力工具
    │   ├── basic.py        #     ls/read_file/glob/grep/write_file/str_replace
    │   ├── shell.py        #     bash/cmd/powershell
    │   ├── web.py          #     web_search/web_fetch
    │   └── interact.py     #     ask_user_question/send_user_file
    └── memory/             #   agent 记忆（bot_cli 也读写）
        ├── session.py      #     SQLite 会话存储（sessions.db + FTS5）
        ├── wiki.py         #     长期知识库 memory/
        └── worklog.py      #     完整工具结果留档
```

三个模块只通过**消息总线**交流，互不感知对方实现：

```mermaid
flowchart LR
    IM[企微长连接<br/>im/wecom/bridge] -->|im.message| BUS((消息总线<br/>bus/))
    BUS -->|im.message| RUN[AgentRunner<br/>gateway/agent_runner]
    RUN -->|agent.progress| BUS
    RUN -->|agent.result| BUS
    BUS -->|outbound| DISP[OutboundDispatcher<br/>plugins/dispatcher]
    DISP -->|按 target 路由| IM
    BUS -.->|gateway.tick| SCH[script_scheduler + script_jobrunner<br/>gateway/script_schedule]
```

模块依赖（单向，无环）：

```mermaid
flowchart LR
    subgraph ENTRY["入口"]
        cli["cli.py"]
        botcli["bot_cli.py"]
        init["init_wizard.py"]
    end
    subgraph AGENT["agent/ 运行时"]
        runner["runner · core · pai · compaction"]
        tools["agent/tools/"]
        memory["agent/memory/"]
    end
    subgraph PLUGINS["plugins/ + gateway/"]
        tr["gateway · dispatcher · scheduler"]
    end
    subgraph IM["im/ 接入层"]
        wecom["wecom/"]
    end
    BUSX["bus/ 总线+事件存储"]:::bus
    subgraph BASE["基础设施"]
        cfg["config.py"]
        util["util.py"]
    end
    ENTRY --> AGENT
    ENTRY --> PLUGINS
    AGENT --> PLUGINS
    AGENT --> BUSX
    AGENT --> tools
    AGENT --> memory
    PLUGINS --> BUSX
    IM --> BUSX
    BUSX --> BASE
    AGENT --> BASE
    classDef bus fill:#dbeafe,stroke:#2563eb
```

- `im.message`（`InboundMessage`）：用户消息进 Agent，`msgid` 是关联键；
- `agent.progress` / `agent.result`：进度与最终结果回 IM，由 IM 渲染成流式回复；
- `outbound`：定时任务/出站消息按 `target` 路由到渠道插件。

换渠道只需新增一个 gateway eventsource 插件（实现 `GatewayPlugin`），Agent 侧零改动。

## 技术栈

- Python 3.13（见 `.python-version`）+ [uv](https://docs.astral.sh/uv/)
- [pydantic-ai](https://ai.pydantic.dev/)：Agent 框架（类型化工具、多模型提供商、上下文裁剪原语）
- `openai` SDK：OpenAI 兼容端点底层（含 vLLM、One API 等）；Anthropic / Gemini 走 pydantic-ai 原生 provider
- [pyee](https://github.com/jfhbrook/pyee)（`AsyncIOEventEmitter`）：消息总线内核
- [wecom-aibot-python-sdk](https://pypi.org/project/wecom-aibot-python-sdk/)（官方 WecomTeam SDK，import 名 `aibot`）：企业微信长连接底座
- [rich](https://github.com/Textualize/rich) + [questionary](https://github.com/tmbo/questionary)：init 向导交互渲染
- hatchling 构建（发布名、模块与命令统一为 `vxbot`），`uv build` 产物可发布到 PyPI
- ruff + pytest + pytest-cov：检查与测试，覆盖率门槛 **100%**

## 快速开始

```bash
uv sync
cp .env.example .env   # 编辑 .env，填入真实 Key 和接口地址

# 常驻服务：企业微信长连接（config.json 优先，否则读环境变量）
uv run --env-file .env vxbot

# 一次性任务：跑完就退出
uv run --env-file .env vxbot --once "列出当前目录的文件"

# 交互式初始化/更新配置：绑定大模型与企业微信，写配置文件（--force 重新绑定覆盖）
uv run vxbot init
```

运行时过程信息（工具调用 / 工具结果）输出到 stderr，最终答案输出到 stdout。停止服务按一次 `Ctrl+C`：取消任务、断开长连接并立即退出。

## CLI

| 命令 | 说明 |
| --- | --- |
| `vxbot init [--workspace DIR] [--config PATH] [--force]` | 交互式初始化：进入**主菜单**分项配置——① Provider（多提供商/多模型：增删 provider、为其登记模型、设置工作 provider 与工作模型、旧单 provider 迁移）② Channel（企业微信扫码+管理员验证 / 事件后端 inprocess·nats）③ Workspace（Agent 通用设置：max_steps·context_window·压缩阈值·wiki·web 等）④ 查看当前配置（脱敏）⑤ 完成退出。每项配置后立即写入 config.json，可反复进入调整；`--force` 让子项默认走重新绑定，`--config` 指定配置文件（默认 `<workspace>/config.json`）。企微可跳过，改由其它渠道驱动服务 |
| `vxbot [--workspace DIR] [--config PATH] [--log-level LEVEL]` | 常驻服务；`config.json` 优先，缺失时回落环境变量；日志级别 `DEBUG`/`INFO`/`WARNING`/`ERROR`（默认 `INFO`） |
| `vxbot [--workspace DIR] --once "任务"` | 一次性执行任务 |
| `vxbot serve` | 常驻服务的兼容别名（0.3.0 起可省略，等价于不带子命令的 `vxbot`） |
| `vxbot --help` | 帮助 |
| `bot-cli session-search <query> [--session ID] [--limit N]` | 全文检索会话内容；`--session` 同时接受 conversation_id 或会话 scope（channel:chat / task 哈希） |
| `bot-cli session-list [--limit N]` | 列出最近会话 |
| `bot-cli wiki-init` | 初始化 LLM Memory 记忆库目录（`<state_dir>/memory/`；命令名暂保留 wiki-*） |
| `bot-cli wiki-ingest <file> [--type TYPE]` | 从文件沉淀一条知识（类型：`fact`/`decision`/`lesson`/`entity`/`user_profile`/`skill`） |
| `bot-cli wiki-lint` | 体检记忆库：孤儿页、断链、过期条目、索引超长、矛盾候选 |
| `bot-cli wiki-graph` | 重建关系图 `graph.json` 并打印统计 |
| `bot-cli --help` | 帮助 |

`init` 向导流程：读取/创建配置文件 → 输入 `provider_name` / `base_url` / `api_key`（不回显）并从接口拉取模型列表选择（认证失败会提示重新输入 api_key）→ 企微扫码绑定（终端二维码，5 分钟有效，自动写入 `bot_id` / `secret`）→ 通过长连接识别管理员并在企微回复验证码比对 → 输入机器人名称与 `allow_from` 授权 → 欢迎消息 + 配置落盘。全程可 `Ctrl+C` 取消；瞬时网络故障由 SDK 自动重连，发送失败只记日志不中断。已绑定的提供商/企微默认跳过复用；`--force` 重新绑定并覆盖（更新配置）。

## 工作区指令（AGENTS.md）

在 `--workspace DIR`（或 `BASH_WORKDIR`）根目录放置严格大写的 `AGENTS.md`，vxbot 会在每次任务开始时把**整个文件**注入 system prompt（置于 system prompt 末尾（结束信号之后）），作为该工作区的持续指引。文件不存在、不可读或为空时静默跳过；文件名严格区分大小写，小写 `agents.md` 不会加载。不设长度上限，内容较长会占用较多上下文，请自行精简；内容与用户当前任务冲突时，以用户当前任务为准。

## 配置

### config.json

```json
{
  "providers": [
    {
      "name": "main",
      "provider_name": "openai",
      "base_url": "https://api.openai.com/v1",
      "api_key": "sk-...",
      "models": ["gpt-4o", "gpt-4o-mini"]
    },
    {
      "name": "deepseek",
      "provider_name": "deepseek",
      "base_url": "https://api.deepseek.com",
      "api_key": "sk-...",
      "models": ["deepseek-chat", "deepseek-reasoner"]
    }
  ],
  "active_provider": "main",
  "active_model": "gpt-4o-mini",
  "wecom": {
    "bot_id": "wwxxxxxxxxxxxxxxxx",
    "secret": "xxxxxxxxxxxxxxxx",
    "bot_name": "vxbot",
    "admin_userid": "userid",
    "allow_from": "userid"
  },
  "agent": {
    "max_steps": 1000,
    "bash_timeout": 60,
    "output_limit": 8000,
    "temperature": 0,
    "shell": "auto",
    "state_dir": "/app/.vxbot",
    "wiki_stale_days": 90,
    "wiki_min_trust": "unverified",
    "web_proxy": "",
    "web_timeout": 30,
    "web_search_engine": "bing",
    "web_max_bytes": 5242880,
    "web_max_chars": 20000,
    "web_allow_local": false,
    "subagent_max_steps": 20
  }
}
```

**多 provider / 多 model**：`providers` 是提供商注册表，每项含唯一 `name` 别名、`provider_name`（SDK 类型）、`base_url`、`api_key` 与该端点下的 `models` 列表；`active_provider` / `active_model` 指向当前工作模型（填别名与模型名）。旧的单 `provider` 段仍兼容——构造时会自动转成一条 `name=provider_name` 的注册表条目，新格式优先。运行期工作模型切换见下方「工作模型切换」。

`providers`（或旧 `provider`）与 `wecom`（`bot_id` / `secret`）为必填，缺失时服务拒绝启动并提示先 `vxbot init`；`agent` 段可选，缺省回落到对应环境变量 / 默认值。`wecom` 段还支持 `ws_url`、`heartbeat`、`reconnect_delay`、`max_concurrency`、`task_timeout`（单任务最长秒数，0 = 不限）。

`provider_name` 选择模型提供商：`anthropic` / `google`（`gemini`）走对应原生 SDK（`models` 填各自模型名，如 `claude-sonnet-4-5` / `gemini-2.5-pro`）；`openai` 及任何其他名字（`deepseek`、`moonshot`、`vllm`…）按 OpenAI 兼容端点处理（`base_url` 指向兼容接口）。缺省为 `openai`。`agent.compaction_fraction`（或 `AGENT_COMPACTION_FRACTION`）控制上下文裁剪触发阈值（占模型上下文窗比例，缺省 `0.85`）；`agent.context_window`（或 `AGENT_CONTEXT_WINDOW`）是裁剪阈值参照的上下文窗大小（tokens，缺省 `128000`）——自定义模型名（如 `fast`）没有内置 profile 时必靠它，否则不会触发裁剪。

**工具体系（固定 CodeMode，无可选项）**：模型可见工具固定为 `run_code` + `subagent` + `compact` + `use_skill` 四个；其余 20 个工具由模型在 `run_code` 里写 Python 编排调用（基于 `pydantic-ai-harness` 的 `CodeMode` + Monty 沙箱，一次往返可并发/循环调用多个工具、中间结果不进上下文）。`subagent` / `compact` / `use_skill` 保持原生（避免沙箱内再开沙箱、压缩与沙箱会话冲突；`use_skill` 加载技能全文是给模型读的指令，直接调用而非在沙箱内处理）。旧 `agent.tool_mode` 字段已下线，配置里仍带着会被直接忽略。运行形态同理固定为 `gateway + codemode`，不存在 `mode` / `gateway.enabled` / `plugins` 等开关。

**工作模型切换**：Agent 内置 `switch_model` 工具（`action=set/list/current/reset`）。默认按会话 scope 切换（写入 `<state_dir>/model_prefs.json` 的 `scopes`，仅本会话生效），`global_scope=True` 写入 `global` 层对所有会话生效；两者都不改 `config.json`，优先级为 `scopes[scope] > global > config.json active_*`。切换在**下次对话**生效（当前 Agent 模型不变）。`vxbot init` 的 Provider 菜单支持增删 provider / 模型与设置工作 provider、工作模型（配置管理，不改写运行期覆盖）。环境变量模式可用 `AGENT_PROVIDERS`（JSON 数组）+ `AGENT_ACTIVE_PROVIDER` / `AGENT_ACTIVE_MODEL` 达到同样效果。

`allow_from` 控制谁可以命令机器人：留空（缺省）表示**拒绝所有人**，必须显式配置；`*` 表示所有人，其余为逗号分隔的 userid 白名单，白名单外的用户收到「没有使用权限」回复。`admin_userid` 记录 init 验证通过的管理员，会加载为 `Config.wecom_admin_userid`（也可用环境变量 `WECOM_ADMIN_USERID` 兜底）：定时任务空 target 时按「显式 chatid > `admin_userid` > `allow_from` 唯一项」回退投递，仍无目标则显式报错（dispatcher 记 warning），不再静默丢弃。

### 环境变量

本地写进 `.env`（`uv run --env-file .env` 加载），Docker 下由 `docker/docker-compose.yml` 的 `env_file` 注入，变量留空时按默认值处理：

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `OPENAI_API_KEY` | 必填，API Key | 无 |
| `OPENAI_BASE_URL` | 兼容接口的 base URL，例如 `http://127.0.0.1:8000/v1` | 官方 API |
| `OPENAI_MODEL` | 模型名 | `gpt-4o-mini` |
| `OPENAI_TEMPERATURE` | 采样温度 | `0` |
| `AGENT_PROVIDER` | 模型提供商：`anthropic` / `google`（原生 SDK），其余按 OpenAI 兼容端点 | `openai` |
| `AGENT_PROVIDERS` | 多 provider 注册表（JSON 数组，每项 name/provider_name/base_url/api_key/models）；设置后 `OPENAI_API_KEY` 不再强制 | 无 |
| `AGENT_ACTIVE_PROVIDER` | 活动 provider 别名（指向 `AGENT_PROVIDERS[].name`） | 首个 |
| `AGENT_ACTIVE_MODEL` | 活动模型名（属于活动 provider 的 `models`） | 首个 |
| `AGENT_COMPACTION_FRACTION` | 上下文裁剪触发阈值（占上下文窗比例，`config.json` 的 `agent.compaction_fraction` 优先） | `0.85` |
| `AGENT_CONTEXT_WINDOW` | 裁剪阈值参照的上下文窗 tokens（`config.json` 的 `agent.context_window` 优先） | `128000` |
| `MAX_IMPORT_ROUNDS` | 历史轮数超过此值时触发轮次截断 | `100` |
| `MIN_KEEP_ROUNDS` | 截断后保留最近 N 轮（必须小于 `MAX_IMPORT_ROUNDS`） | `50` |
| `AGENT_LOG_LEVEL` | 日志级别 `DEBUG`/`INFO`/`WARNING`/`ERROR`（`config.json` 的 `agent.log_level` / `--log-level` 优先） | `INFO` |
| `AGENT_MAX_STEPS` | Agent 最大轮数（每轮可含多个工具调用） | `1000` |
| `AGENT_SHELL` | 命令执行 shell：`bash` / `cmd` / `powershell` / `auto` | `auto` |
| `BASH_TIMEOUT` | 单条命令超时（秒） | `60` |
| `AGENT_OUTPUT_LIMIT` | 单次工具结果截断字符数 | `8000` |
| `BASH_WORKDIR` | 命令执行工作目录 | 进程当前目录 |
| `AGENT_STATE_DIR` | 会话 / memory / 日志 / 完整输出目录 | `<工作目录>/.vxbot` |
| `WECOM_AIBOT_ID` | 企业微信智能机器人 Bot ID；配置后启用长连接 | 无 |
| `WECOM_AIBOT_SECRET` | 长连接专用 Secret | 无 |
| `WECOM_WS_URL` | 长连接地址 | `wss://openws.work.weixin.qq.com` |
| `WECOM_HEARTBEAT_INTERVAL` | 心跳间隔（秒） | `30` |
| `WECOM_RECONNECT_DELAY` | 断线重连初始延迟（秒，指数退避至 60s） | `5` |
| `WECOM_MAX_CONCURRENCY` | 并行会话上限（`config.json` 的 `wecom.max_concurrency` 优先） | `2` |
| `WECOM_BOT_NAME` | 机器人名称（欢迎语等处使用） | `vxbot` |
| `WECOM_ALLOW_FROM` | 允许使用机器人的 userid，逗号分隔；`*` 表示所有人，留空拒绝所有人 | 空（拒绝） |
| `WECOM_TASK_TIMEOUT` | 单任务最长执行秒数；`0` 不限制 | `0` |
| `AGENT_WIKI_DIR` | 记忆库目录，留空用 `<state_dir>/memory`（旧 `wiki/` 自动迁移） | 空 |
| `AGENT_WIKI_STALE_DAYS` | 知识条目过期天数 | `90` |
| `AGENT_WIKI_MIN_TRUST` | 最低信任级别 `unverified`/`machine-confirmed`/`human-reviewed` | `unverified` |
| `AGENT_WEB_PROXY` | 联网工具代理地址（primp `proxy`，如 `http://127.0.0.1:7890`） | 空 |
| `AGENT_WEB_TIMEOUT` | 联网请求超时（秒） | `30` |
| `AGENT_WEB_SEARCH_ENGINE` | 搜索主引擎：`bing` / `duckduckgo`；失败自动回落另一引擎 | `bing` |
| `AGENT_WEB_MAX_BYTES` | `web_fetch` 下载字节上限 | `5242880` |
| `AGENT_WEB_MAX_CHARS` | `web_fetch` 返回内容字符上限 | `20000` |
| `AGENT_WEB_ALLOW_LOCAL` | 是否允许抓本地/私网地址（仅调试用，生产勿开） | `false` |
| `AGENT_SUBAGENT_MAX_STEPS` | 子代理最大轮数上限（防失控） | `20` |

`config.json` 中的同名字段优先于环境变量。在 `.env` 改完必须 `docker compose -f docker/docker-compose.yml up -d --force-recreate` 重建容器才会生效。API Key 等敏感信息不要写进代码或提交到仓库。

## 命令执行：bash / cmd / powershell

`bash` 工具在**当前工作目录**执行命令并回收合并的 stdout/stderr 与退出码。shell 选择（`agent.shell` / `AGENT_SHELL`）：

| 取值 | 行为 |
| --- | --- |
| `auto`（默认） | Windows 用 PowerShell，类 Unix 用 bash |
| `bash` | `bash -c "命令"`（管道、`&&`、`head`/`grep`/`tail` 等） |
| `cmd` | `cmd /d /c "命令"`（多条用 `&` 串联；`dir` / `findstr` 等） |
| `powershell` | `powershell -NoProfile -NonInteractive -Command "命令"`（管道与 cmdlet） |

system prompt 与工具描述会随所选 shell 切换命令语法说明。Windows 控制台默认 GBK：cmd 前置 `chcp 65001`、PowerShell 前置 UTF-8 输出编码，输出统一按 UTF-8 解码（错误替换）。单条命令超时、输出中间截断（完整输出落盘 `.vxbot/outputs/`）行为不变。

> PowerShell 不执行裸引号路径开头的命令，调用带空格的可执行文件请写 `& "C:\path\app.exe" args`；cmd / bash 则直接 `"C:\path\app.exe" args`。

## 内置工具集

除 `bash` 外，Agent 默认注册以下工具（无需配置）：

| 工具 | 说明 |
| --- | --- |
| `ls(path)` | 列目录，目录在前、文件在后 |
| `read_file(path, offset, limit)` | 按行读文件（行号从 1 开始），大文件分段查看 |
| `glob(pattern, path)` | glob 模式匹配路径，支持 `**` |
| `grep(pattern, path, glob_pattern, max_results)` | 正则搜索文件内容，返回 `文件:行号: 内容` |
| `write_file(path, content)` | 原子写文件，自动创建父目录 |
| `str_replace(path, old, new, replace_all)` | 精确字符串替换；多处命中须显式 `replace_all=True` |
| `web_search(query, engine, max_results)` | 联网搜索，基于 primp；默认 `bing`（cn.bing.com），失败回落 DuckDuckGo；`engine="duckduckgo"` 可只用后者 |
| `web_fetch(url)` | primp 抓 URL 并转 Markdown；SSRF 防护（拒环回/私网/元数据）、下载字节与内容长度上限 |
| `subagent(prompt, max_steps, provider, model, tools)` | 派发独立子任务给子代理，返回其最终答复。`provider`/`model` 可指定子代理用的模型（别名与模型名须在 `providers` 注册表中，不传则继承主代理当前模型）；`tools` 是工具白名单（如 `["read_file","grep"]`，不传则继承全部工具）。`max_steps` 受 `subagent_max_steps` 封顶；子代理不可再派发 `subagent`，防止递归 |
| `ask_user_question(question, options, timeout)` | 向用户提问并**阻塞等待回答**：问题作为独立消息发出（可带编号选项），返回用户回复文本；超时返回超时说明（默认 300 秒，钳制 5~3600）。仅企微常驻服务可用，`--once` 返回错误文本 |
| `send_user_file(path, kind, filename)` | 把工作目录里的文件作为 file/image 消息**主动发给当前用户**（临时素材三步分片上传，上限 20MB）；图片后缀自动按 image，可用 `kind` 强制指定。仅企微常驻服务可用 |
| `recall(question, top_k, scope, all_sessions)` | 回忆：召回 memory 知识与会话历史（FTS5）。默认只搜当前 scope；`all_sessions=True` 或显式 `scope` 可跨会话，结果标注「本会话/其它会话」 |
| `compact(focus)` | 主动请求压缩上下文（/compact），focus 指明重点保留内容；原始历史仍在会话库 |
| `search_work_log(query, top_k)` / `read_work_log(id, offset, limit)` | 检索/分页回读本会话的完整工具结果（WorkLog，已脱敏），避免重跑昂贵命令；大输出截断时结果会附 WorkLog id |
| `schedule_job(type, name, py_script_path, kwargs, mode, on_error, remark, start_time, end_time, target)` | 创建定时任务：到点运行 Python 脚本，stdout 按 mode 分派。id 系统生成；name 唯一；type=once/interval/cron，kwargs 见下节。返回 id 供取消 |
| `cancel_schedule(id, name)` / `list_schedules()` | 取消定时任务（id 或 name 二选一）/ 列出全部定时任务 |
| `switch_model(provider, model, scope, global_scope, action)` | 切换工作模型（下次对话生效）：`action=set/list/current/reset`。默认按会话 scope 写入 model_prefs.json 的 `scopes`；`global_scope=True` 写 `global` 层对所有会话生效；均不改 config.json |

**CodeMode 工具体系（固定形态）**：上表工具不直接暴露给模型，全部走 `pydantic-ai-harness` 的 `CodeMode`（Monty 沙箱），模型可见工具固定为四个：

- `run_code(code)`：主工具，模型写一段 Python 在沙箱内编排调用下列 20 个工具函数，一次往返可 `asyncio.gather` 并发 / `for` 循环分页，中间结果不进上下文，只回传 `run_code` 返回值。`bash / ls / read_file / glob / grep / write_file / str_replace / web_search / web_fetch / remember / recall / reflex / ask_user_question / send_user_file / switch_model / search_work_log / read_work_log / schedule_job / cancel_schedule / list_schedules` 均折入沙箱（函数本体零改动，进度/WorkLog/计费钩子照常触发）。
- `subagent`、`compact`、`use_skill`：保持原生——前两者避免"沙箱内再开沙箱"与运行期压缩冲突；`use_skill` 加载技能全文注入上下文，是给模型读的指令，直接调用而非在沙箱内处理。

编写规则（写入 system prompt）：最后一行写**表达式**返回结果（写 `result = ...` 赋值会返回空 `{}`）；长输出自行切片/摘要后再返回；沙箱只跑 Python 标准库子集、不能 import 第三方库，网络/文件必须走上述函数。资源限制：单次 `run_code` 最多 100 次嵌套调用、最长 30 秒、256MiB 内存；`max_retries=3`。

**定时任务 kwargs**：`once={"at": Unix时间戳}`；`interval={"seconds": 秒数}`；`cron={"expr": "秒 分 时 日 月 周"}`（6 字段，支持 `*` / 单值 / 逗号列表 / `*/N`，如 `0 0 9 * * *` = 每天 09:00:00，`*/5 * * * * *` = 每 5 秒）。`mode="notify"` 时脚本 stdout 直接发给用户（零 LLM 成本）；`mode="prompt"` 时 stdout 作为提示词交给模型（独立 `scheduler:<job.id>` 会话）；`mode="steer"` 时把 stdout 作为提示词注入 `target` 指定的**既有会话**（就是创建任务时的聊天 scope），agent 带着该会话上下文处理、历史写回同一会话，适合"到点在当前对话里提醒/跟进"这类需要上下文的后台任务。`on_error="notify"` 可在脚本失败时收到报警。`start_time`/`end_time` 为 Unix 时间戳有效期，留空不限。

文件路径相对工作目录解析（与 `bash` 一致），绝对路径照常可用；所有工具结果均按 `agent.output_limit` 截断，并在 tool result、`outputs` 落盘与企微最终回复三处统一脱敏。联网工具支持代理与超时等配置（见下表）。长任务进度显示 `context: N%` 占用率，压缩开始/完成有可见提示（绕过 5 秒节流）；模型答案文本走独立的 `answer_delta` 流式通道，按 0.4s 微批刷气泡（见企微长连接接入一节）。

**长回复规则**：500 字以内直接用纯文本回复；超过 500 字时 Agent 会先用 `write_file` 写成 UTF-8 的 `.html` 文件，再用 `send_user_file` 把文件发给用户，最终消息只带一句简短说明——**不会把 HTML 源码贴在聊天里**。无 IM 通道（`--once`）时在回复中给出文件路径。

## 消息总线与插件（v0.6.8 ~ v0.6.9）

`vxbot.bus.EventBus` 是架构中枢：IM 渠道、Agent 任务、定时任务、出站路由都通过它交流，新增渠道只需实现插件，核心不动。

- **EventEnvelope**：每条事件带 `source`、`topic`、`target`、`reply_to`（可选）、`correlation_id`（贯穿一次任务）与 `scope`。
- **事件分层**：事实层（`im.message`/`agent.result`）同步写 `events.db` 并进 FTS5 检索；状态层（`task.*`/`context.compacted`）异步批量写；流式层（`agent.progress`）只走内存、不落库。
- **events.db**：`<state_dir>/events.db`，统一存事件，写入前脱敏；对话历史与审计共用同一库，不再有单独 worklog 文件。
- **插件**：`BusPlugin` 自描述 `topics`，显式 `bus.register(plugin)`。gateway 内核插件（`gateway/`）由 `bootstrap.PLUGIN_SPECS` 固定装配（`gateway.session_ops` / `gateway.agent_runner` / `gateway.script_scheduler` / `gateway.script_jobrunner`），有企微凭据时再注册 `gateway.wecom`；不从配置读取——配置里的 `plugins` 段已下线并被忽略。
- **内置插件**：`OutboundDispatcher`（按 `target` 前缀路由遗留 `outbound`）；消息执行侧固定在 `gateway/` 内核：`gateway.wecom`（企微入站/出站）、`gateway.session_ops`（会话串并行）、`gateway.agent_runner`（im.message → run_agent）、`gateway.script_scheduler` / `gateway.script_jobrunner`（`schedule_job` 脚本任务）。
- **定时任务**：`schedule_job` 写入 `events.db` 的 `schedules` 表；`gateway.script_scheduler` 听 `gateway.tick` 到期后发 `schedule.fired`，`gateway.script_jobrunner` 运行 Python 脚本，stdout 按 `mode` 分派（`notify` → `outbound.notify` 直发用户 / `prompt` 独立会话交模型 / `steer` 注入既有会话带上下文处理）。重启从 `schedules` 表恢复；每次执行写 `scheduled_job.executed` 审计事件。脚本可用环境变量 `VXBOT_JOB_ID` / `VXBOT_JOB_NAME` / `VXBOT_JOB_TARGET` 感知上下文。并发上限默认 2、脚本超时 120s。
- **EventBackend**：Protocol 抽象 `publish/subscribe/drain`，默认 `InProcessBackend`；`NATSBackend`（可选依赖 `nats-py`，延迟导入）可切换，可靠性语义由 backend 自己负责。

配置示例（`config.json` 的 `agent` 段）：

```json
{
  "event_backend": "inprocess",
  "nats_url": "nats://127.0.0.1:4222"
}
```

> 注：`agent.progress` 是流式展示信号，不是事实记录，不落入 events.db。审计关注的事实/状态/终态都在库里。

## 企业微信智能机器人长连接接入

在企业微信管理后台创建智能机器人，开启 **API 模式 → 长连接**，把 Bot ID 与 Secret 写入 `config.json`（`init` 可扫码自动完成）或 `.env`：

```env
WECOM_AIBOT_ID=wwxxxxxxxxxxxxxxxx
WECOM_AIBOT_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

启动流程：

1. 官方 SDK 的 `WSClient` 负责长连接、订阅认证、ping/pong 心跳与断线指数退避重连；`WECOM_HEARTBEAT_INTERVAL` / `WECOM_RECONNECT_DELAY` 以秒配置。
2. `im/wecom/bridge` 只做消息路由：按 `allow_from` 鉴权、`msgid` 排重，把任务组装后以 `im.message` 发上总线；执行与渲染分离（见架构）。**同一会话**后续消息会被 steer 并入正在执行的任务（不排队，结果随当前回复送达）；**不同 chatid** 并行执行（受 `WECOM_MAX_CONCURRENCY` 上限）。任务收尾 race 窗口里未被消费的补充消息会自动转成新任务继续执行，不会丢失。
3. 通过 `reply_stream` 首条推送「收到消息，思考中…」占位，执行期间推送阶段进度：当前轮次、动作（等待模型 / 执行命令 / 命令完成 / 截断续跑）、工具说明、命令摘要（脱敏并截断）、已耗时、tokens（输入 / 缓存 / 输出，万）和最近输出摘要；上一条回执未完成时合并最新文案，回执一到立刻补发。
   - **答案流式**：agent 用 `run()` + `event_stream_handler` 抓取模型的文本增量（`TextPartDelta` / `PartStartEvent`），以 `answer_delta` 事件 emit——保留 `run()` 的 retry / capability / usage / 会话保存语义（不用不支持 `ModelRetry` 的 `run_stream()`）。首个答案 chunk 到达时气泡从「思考中」占位切到累积答案，逐块全量替换。
   - **0.4s 微批防闪屏**：企微 `reply_stream` 每次发的是完整 content（全量替换），逐 token 直发会导致客户端高频重绘闪屏。因此答案 token 只累积进 buffer，按 `ANSWER_FLUSH_INTERVAL`（默认 0.4s）刷一次气泡；finish 前取消定时任务并由完整文本兜底，不丢尾部。中途的阶段进度在答案开始后不再覆盖气泡。
4. **stream id 到期前自动换新流**：单个 stream 有效期约 10 分钟，到期前用一条 `finish=True` 的短消息收口旧 id，随即生成新 id 继续推送，最终结果落在当时活跃的 id 上，任务时长不再受单个 stream 限制。
5. 任务由 `gateway.agent_runner` 执行（同一会话串行、跨会话并行）；发送失败记日志并重试，不会误报为完成。
6. 收到 `enter_chat` 回欢迎语；收到 `disconnected_event`（被新连接顶替）只记日志并停止重连，避免两个实例互踢。

> 每个机器人同一时间只能保持一条有效长连接，请只运行一个实例。

### 多媒体消息（入站已支持，出站开发中）

用户发送的图片/文件会被下载（含 aeskey 解密）并落盘到 `.vxbot/media/`：**图片以视觉内容（base64 `image_url`）直接传给模型**，文件以路径 + 元信息进上下文，图文混排（mixed）会拆开处理；单个媒体超过 20MB、下载失败或文件名含路径穿越时安全降级（跳过该条 / 只保留文件名）。Agent 侧通过 `send_user_file` 主动向用户发送文件/图片（临时素材分片上传后以 `aibot_send_msg` 主动推送），通过 `ask_user_question` 向用户提问并等待回答（提问在桥层 `QuestionBoard` 按会话/用户配对，回答直接投喂工具、不进任务调度）。两个工具仅在企微常驻服务下可用。

## Agent 会话与上下文管理

Agent 循环由 [pydantic-ai](https://ai.pydantic.dev/) 驱动：工具用类型化函数签名定义（签名即 schema），`vxbot.capabilities` 下的四个 harness 风格能力（steer / progress / reply_guard / usage，均为 `AbstractCapability` 子类）把编排语义挂进框架钩子——旧的 `VxHarness` 已拆分废弃。压缩层改用官方 `pydantic-ai-harness`（`TieredCompaction` / `FallbackCompaction` / `SlidingWindowCompaction` 等）。

### 上下文是怎么构造的

模型每次请求收到的内容由两部分组成：

```
① SYSTEM（instructions，独立发送，不进 messages）
   定位 + 工具概览 + 输出纪律 + 长期记忆库用法 + 输出偏好/结束信号
   + 工作区指令（AGENTS.md 整文件，若存在，置于末尾以护缓存）

② USER（messages）
   恢复的历史 → [轮次截断] → [memory 索引注入] → [steer 补充] → 工具调用/结果
```

构造步骤（代码路径）：

1. **system prompt**：`pai.py:build_instructions()` 拼装；`load_workspace_instructions()` 读 `<workdir>/AGENTS.md`（严格大写、整文件、无上限）嵌在末尾。静态，只在改代码/换 workspace 时变。
2. **加载会话**：`core.py:run_agent` → `session.py:load_latest()`，按 `scope` 取 `.vxbot/sessions.db` 里最近一次会话的完整 conversation：**IM 会话按 `channel + chat` 续接**（`wecom_bot_id:chat`——单聊=同用户、群聊=同群、换机器人=换会话，追问自动带上一轮上下文，即短期记忆），`--once` 一次性任务按任务文本哈希 `task_key(task)`。历史 append-only，只增不减。
3. **每轮请求前的三层加工**（capabilities）：
   - `CompactionThreshold`（占上下文窗 85%，窗口默认 128000）触发 `compact_messages`：保头尾、固定栏目摘要（目标/已完成/待办/关键决策/文件路径），切口只落 user turn 边界，绝不拆散工具调用与结果；超窗时框架自动压缩重试
   - `ProcessHistory`（`make_context_processor`）：**先轮次截断**（历史 > `MAX_IMPORT_ROUNDS`=100 轮 → 保留头部原始任务 + 最近 `MIN_KEEP_ROUNDS`=50 轮 + 中间省略提示），**再注入 `memory/index.md` 前 500 行**（追加到末尾，内容未变则不动以护缓存）
   - `SteerCapability` / `ProgressReporter`：`before_model_request` 里 steer 补充 `enqueue`，上报 waiting_model 进度
4. **工具结果**：框架生成 `ToolCallPart` / `ToolReturnPart`。

实测两轮顺序：

```
第 1 轮：[任务 | memory-index | steer 补充]
第 2 轮：[历史(任务+steer) | ToolCallPart | ToolReturnPart + memory-index]
```

缓存排布：稳定前缀（system + append-only 历史）在前，高频变更（memory 索引、steer）沉到末尾。**轮次截断只改发给模型的视图、不写回 SQLite**（`save()` 用 `new_message_index` 只追加新消息），被截掉的历史仍完整留在库里，可由 `recall` 的 FTS5 检索回来。

设计记录：[docs/round-based-context-plan.md](docs/round-based-context-plan.md)、[docs/v0.6.1-optimization-plan.md](docs/v0.6.1-optimization-plan.md)、[docs/workspace-instructions-plan.md](docs/workspace-instructions-plan.md)。

### 其它语义

- **会话（append-only）**：IM 会话按 `channel + chat` 对应 `scope`（`wecom_bot_id:chat`——单聊=同用户、群聊=同群，同一会话的追问续接上一轮历史即短期记忆；不同 channel / 不同会话互不污染；`--once` 一次性任务按任务文本哈希），消息日志存 `.vxbot/sessions.db`（`conversations` + `entries` + FTS5），存储只增不改；失败路径（含步数上限）保底落盘可续。
- **日志**：标准 `logging` 直调，落盘 `<state_dir>/logs/vxbot.log`（10MB×5 轮转）并镜像 stderr；级别 `agent.log_level` / `AGENT_LOG_LEVEL` / `--log-level`（默认 `INFO`）。企微 SDK 日志接入同一管道，压掉回执/队列等 DEBUG 噪音。
- **steer**：同会话后续消息在工具间隙并入当前对话（`enqueue`），已并入的随主任务收口，收尾 race 窗口里未消费的转成新任务，不丢消息。
- **nudge**：空回复（连续 3 次以诊断结束）与输出截断以 retry feedback 提示模型重试。
- **多 provider**：`provider.provider_name` 选 `anthropic` / `google` 走原生 SDK，其余按 OpenAI 兼容端点。
- 最终答复末尾附统计尾巴：`已完成，共 N 步，X.X 分钟，tokens: 输入 X.XX 万，缓存 Y.YY 万，输出 Z.ZZ 万`（不写入会话）。

## LLM Memory 长期记忆库（v0.5.2）

跨任务长期知识沉淀：知识以 Markdown 文件形式存储在 `<state_dir>/memory/`（六类目录，用户画像并入 `entities/`），frontmatter 记录来源与信任分级，`index.md` / `log.md` 自动同步。`index.md` 前 500 行每轮默认注入上下文，超出部分可用 `read_file` 读取全文或用 `recall` 查询。设计见 [research/llm-wiki-management/INTEGRATION-PLAN.md](research/llm-wiki-management/INTEGRATION-PLAN.md)。

- **六类条目**：`fact`（事实）、`decision`（决策）、`lesson`（教训）、`entity`（实体，含用户画像）、`user_profile`（用户画像，目录与 `entity` 合并）、`skill`（技能）。一概念一文件，同实体的不同属性并入同一页。
- **来源可追溯**：`sources[].resource` 指向 `raw/` 下的原始资料，`verified` 记录验证者（`human:` 前缀表示人工确认）。
- **四个 agent 工具**（始终注册）：`remember`（写入知识并重建关系图，整合原 `wiki_ingest`/`wiki_graph`）、`recall`（回忆/召回，合并 memory 知识与 SQLite FTS5 会话历史命中，原 `wiki_query`）、`reflex`（反思/体检，原 `wiki_lint`）、`use_skill(id)`（按 ID 加载 `memory/skills/<name>.md` 全文与资源路径，带 ID 校验/信任过滤/密钥扫描；每次调用追加到 `<state_dir>/skills-usage.jsonl` 供统计）。skill 按扁平 wiki 形态入库：单文档 + `scripts/`/`references/`/`assets/` 三资源目录共用。旧名已移除。
- **原子写入**：所有写入（页面/index/log/graph）统一走 `os.replace()` 原子替换，进程内锁串行化写事务。
- **信任分级**：`unverified` / `machine-confirmed` / `human-reviewed` 三级，配合 `wiki_min_trust` 过滤。
- **不含 embedding**：查询靠 `index.md` + 现有 FTS5，无向量依赖；后续可按需扩展。

## 测试与检查

```bash
uv run pytest                 # tests/ 全量用例；覆盖率门槛 100%（pytest.ini）
uv run ruff check .           # lint，规则集见 pyproject.toml [tool.ruff.lint]
uv run ruff format --check .  # 格式检查（ruff format . 自动修正）
```

测试不需要网络也不需要 Docker：模型按脚本回放（pydantic-ai `FunctionModel` / `TestModel`），企微 WS / 扫码 HTTP 全部用假对象，覆盖 Agent 主循环（steer 注入、空回复/截断 nudge、会话恢复与失败保底、上下文裁剪与 memory 注入）、消息总线、gateway 内核（会话串并行、入站出站、定时任务）、多 shell 命令执行、配置解析、企微桥接（进度节流、换流、媒体落盘、断线重发）与 init 交互。

**覆盖率 100% 约定**：TTY 交互向导、真实 HTTP、长连接生命周期、进程退出等不可单测路径用 `# pragma: no cover` 标注并经 code review 代替测试；其余行必须被用例打到。CI（`.gitea/workflows/ci.yml`）在 push / PR 上跑同样的检查，`main` 分支保护要求 `CI / ci*` 检查通过才能合并。

## 发布（PyPI 包名 `vxbot`）

发布由 Gitea Actions 自动完成，不需要本地 token：

```bash
# 1. 确认 pyproject.toml 的 version 与要发布的版本一致
git tag -a v0.5.2 -m "v0.5.2"
git push origin v0.5.2
```

随后在 Gitea 上基于该 tag **发布 Release**（`release: published`）即触发 `.gitea/workflows/release-publish-pypi.yml`：校验 `tag` 与 `version` 一致（`v0.5.0` 或 `0.5.0` 均可），`python -m build` 后 `twine upload`（需仓库 secret `PYPI_API_TOKEN`）。也可以在 Actions 页面手动 `workflow_dispatch` 触发。

## Docker 运行

项目目录会**绑定挂载**到容器 `/app`，修改宿主机文件立即生效；依赖装在 `/opt/venv` 不会被挂载覆盖。先在仓库根目录编辑 `.env`（模板见 `.env.example`）：

```bash
docker compose -f docker/docker-compose.yml up -d --build
docker compose -f docker/docker-compose.yml logs -f
docker compose -f docker/docker-compose.yml down
```

等价的原生命令：

```bash
docker build -f docker/Dockerfile -t vxbot:dev .
docker run -d --name vxbot --restart unless-stopped \
  -v "$PWD":/app \
  --env-file .env \
  vxbot:dev
```

镜像基于 `ghcr.io/astral-sh/uv:python3.13-bookworm-slim`，入口 `docker/start.sh`（`python -m vxbot`）、以非 root（uid 1000）运行，预装 `curl`、`git`、`procps` 等 Agent 常用工具。

只有 Agent 确实需要突破容器边界（例如管理宿主机 Docker）时，才考虑 `--privileged` 或挂载 `/var/run/docker.sock`——两者都等价于把宿主机 root 交给 Agent，仅限隔离的研发环境。

## 安全须知

容器内「全权限」+ 可执行任意命令不是默认推荐配置，请遵守：

1. 只在隔离的开发机或 VM 中运行，不要放在承载生产数据的宿主机上。
2. 除非 Agent 确实需要管理容器，不要挂载 Docker socket；它与宿主机 root 等价。
3. 绑定挂载让 Agent 可写宿主机项目目录，只挂载它真正需要改动的目录。
4. 限制资源：`--memory`、`--cpus`、`--pids-limit`，防止失控任务拖垮宿主机。
5. 无网络需求时使用 `--network none`，否则用防火墙或代理限制出站访问。
6. 不要把宿主机 SSH 私钥、云凭证直接挂进容器，改用短期令牌。
7. **容器内 `.env`、环境变量和绑定挂载的目录对 Agent 完全可读**：模型可自行 `cat .env`，输出会进入日志、LLM 上下文，并可能经企业微信回复外发。只放可泄露的凭据，并限制出站网络。
8. 代码内已限制单条命令超时、Agent 最大轮数和输出长度，但这些不是权限边界；危险操作仍需人工确认或审计日志。
9. 配置文件、会话库、日志、工具输出与 memory 知识库已设为仅属主可读写（0600/0700），容器以非 root（uid 1000）运行；但 Agent 进程自身仍可读进程内的一切，不要把更高权限的凭据放进来。人工编辑 memory/ 需以 qbot/机器人同 uid 操作（或进入容器用 sudo）。
10. **定时任务脚本以工作目录权限后台无人值守运行**：只创建来源可信的脚本；脚本路径被限制在工作目录内、超时 120s、输出上限并按 `output_limit` 截断。脚本 stdout 在进入 LLM 上下文或发送给用户前会脱敏，但脱敏不是唯一防线——不要在脚本里打印凭据。`mode="prompt"` / `mode="steer"` 会调用模型产生费用。

## 当前状态

**2026-12-30（v0.9.0）：网关 v1.1 + 唯一运行形态（gateway + codemode）正式发布。** 相对 v0.8.0 的主要变化：
- **Gateway v1.1（issue #53 P0–P3，PR #54–#66）**：插件化内核（GatewayEnvelope / 出口白名单 / fail-closed token 校验）、企微桥接、ScheduleTaskBase 显式登记制、GatewayScheduler/JobRunner、P1 AgentRunner + SessionOps、P2 McpGateway + tool.* 分层落库；#66 明确入站 token 鉴权只作用于 GatewayEnvelope，不放宽 fail-closed 边界。
- **运行形态收敛到唯一一套（issue #67，PR #68）**：全平台只保留 gateway + codemode；删除 legacy 路径（TaskRunnerPlugin/WeComPlugin/_gateway_im_ready）与 native 工具路径；存量 config.json 旧字段直接忽略、不迁移不报错。
- **CodeMode prompt v2（issue #69，PR #70）**；**最小闭环项目流水线（#58）**；**issue #24–#36 安全与测试修复（PR #38–#51）**。
- **UAT 回归修复（issue #72，PR #73）**：WeComChannel 入站补回运行时 `VXBOT_GATEWAY_TOKEN`，修复 rc5 引入的「缺少 token（fail-closed）」拦截；UAT 经 `v0.8.0-rc6` 验证通过。
- PyPI 包不包含私有 Git URL 依赖（`acp` extra 已移除）；需要 ACP 委托时单独从 vxquant/acpclient 仓库安装，未安装时 fail-closed 并落审计
- 版本号 `0.8.0 → 0.9.0`（破坏性架构变更，按 minor 递增）；正式 tag 在 `develop` HEAD 打出，prod 两机按既有 cron 自动部署。

**v0.8.0（RSI upgrade，正式发布）**：① **RSI 自改进框架 P0 骨架**（`vxbot/rsi/` 元纪律内核）——L0 清单质检 `SelfCritique`、硬策略红线 Registry（只增不减）、五参数领域插件（`trade` 五件套 + `judge-prompt.md`）、`reflexion` 事件→质检→教训落盘（`rsi-lessons.jsonl`，质检不过即丢弃、绝不写「无教训」废话）；② **P1 接线**——`pai.py` 挂载 `SelfCritique`（ReplyGuard 后、UsageAccounting 前；`RSI_CRITIQUE_DOMAIN` 默认通用观察模式零误伤），L1 独立裁判 `vxbot/rsi/judge.py`（物理隔离 HTTP 调 vxquant fast + 域 judge-prompt，score<80 打回、调用/解析失败绝不静默通过、无 key 降级只跑 L0），`reflect_job.py` 反思事件采集（`--events`/`--scan-log`/`--stdin`），lessons→index 管线（最近 10 条教训随 memory 索引每轮注入，content 比对保 prompt cache）；③ 修复 `SelfCritique.for_run` 对齐 pydantic-ai `async for_run(ctx)` 签名；④ 版本 0.7.9 → 0.8.0。526 测试全绿、100% 语句覆盖。

v0.8.0：RSI upgrade 正式纳入 develop。元纪律内核（L0 质检清单 / 硬策略红线 / 五参数领域插件 trade / L1 独立裁判 / reflexion 事件归因与教训落盘 / lessons→index 注入）；SelfCritique 挂载 pai.py（默认通用观察模式零误伤）+ reflect_job 采集 + 物理隔离 L1 裁判；对齐 pydantic-ai async for_run(ctx)。526 测试全绿、100% 语句覆盖。
v0.7.9：CodeMode 与定时任务治理正式发布。① CodeMode 工具体系落地——`tool_mode` 开关（默认 `native` 安全回滚）、`code` 模式收敛为 `run_code`/`subagent`/`compact`/`use_skill` 四工具、其余 20 个工具折入 Monty 沙箱，编排式 instructions + allowlist 交互验证；② CodeMode instructions 依据 UAT 会话轨迹优化（沙箱避坑清单、工具数口径、并发约束）；③ `use_skill` 改原生工具；④ 定时任务新增 `mode="steer"`——把脚本 stdout 作为提示词注入 `target` 指定的既有会话（创建任务时的聊天 scope），agent 带上下文处理、历史回写该会话；⑤ 修复 outbound 静默丢弃——dispatcher 先于 WeComPlugin 注册 + start 兜底 + 丢弃告警，解决「定时提醒未送达」；⑥ 压缩摘要失败降级纯本地兜底，不再中断任务。435 测试全绿。

v0.7.8：发布前清理——压缩测试限值改 token 口径、恢复 pai 再导出（`truncate_by_rounds` / `make_index_injector`）、ruff import 排序、uv.lock 归位。此前同批：压缩层迁至官方 `pydantic-ai-harness`（`TieredCompaction` / `FallbackCompaction` / `SlidingWindowCompaction`），旧 `VxHarness` 拆成 `vxbot.capabilities` 下四个独立 capability；多 provider / 多 model 与 `switch_model`（全局 + 会话覆盖，不写 config.json）；subagent 支持指定 provider/model 与工具白名单；定时任务静默失效三连修、WeComPlugin.start 不再驱动长连接。注：所有 tag 的 pyproject 版本此前一直是 0.7.7，本次统一为 0.7.8。

v0.7.5 ~ v0.7.7：issue #13 压缩治理——预处理器挂接（去重读文件 / 清旧工具结果 / 钳制超长）、统一 token 预算（context_window×0.35）、压缩自检与连续失败转确定性裁剪、摘要默认关闭可配、head/tail 预算上限、`compaction_stats` 计数落盘；修分块遇新用户轮次强制切块（孤儿工具调用导致压缩 no-op）；测试跨平台修正。

v0.7.4：修复 issue #12 生产实测触发的压缩断言失败——根因为轮次截断跨轮丢弃工具 return 保留 call，导致 `open_ids` 永不闭合、旧 CompactionPart 块吞到历史末尾成为最后块被无条件收进 tail，旧 part 落在新 part 之后触发框架身份比对失败；修复为 tail 含旧 part 时新 part 插到最后一个旧 part 之后（正常路径零改动），并以真实触发机制补回归测试。363 测试、100% 覆盖率。

v0.7.3：修复三个审查 issue——#10 `remember` 的 `build_graph` 落盘失败降级（不再中断 LLM 主调用）；#12 补「连续两次压缩」回归测试（框架 `_check_compaction_result` 校验）并区分「本地压缩断言」与「LLM 调用失败」错误文案；#11 决策保持 memory 落盘 0600 权限并在安全须知补充说明。362 测试、100% 覆盖率。

v0.7.2：代码模块重组（纯物理移动，不改行为）——按架构层拆分为 `bus/`（总线核心 + events.db + backends）、`im/`（所有渠道统一：wecom 子包 + telegram/email/webhook）、`plugins/`（task_runner/dispatcher/scheduler）、`agent/`（core/pai/runner/compaction + `tools/` + `memory/`）；旧 `agent/events.py`、`nats_backend.py`、`channels.py`、`plugins.py`、`scheduler.py` 及 tools/memory 模块全部迁入新位置，import 全量修正。355 测试、100% 覆盖率。

v0.7.1：定时任务（ScheduleJob）完整落地——`schedule_job`/`cancel_schedule`/`list_schedules` 三个工具；type+kwargs（once/interval/cron，cron 6 字段精确到秒）、系统生成 id、name 唯一+remark 审计、start_time/end_time 窗口；mode=prompt/notify 显式决定调不调 LLM，on_error=silent/notify；运行 Python 脚本、stdout 驱动；任务持久化在 events.db 的 schedules 表、重启恢复、执行写审计事件；WeComPlugin 补出站 sender 打通 outbound→企微；System Prompt 增加完整使用说明。355 测试、100% 覆盖率。

v0.7.0：`vxbot init` 适配消息总线架构——企业微信改为可选绑定（跳过时由其它渠道插件驱动服务）；新增事件后端选择（inprocess/nats）与渠道插件配置（Telegram/Email/Webhook 的参数引导）；`--force` 扩展为重新绑定所有段。`cli.build_plugins` 仅在有企微凭据时注册 WeComPlugin，serve 在无企微时由其它插件驱动。326 测试、100% 覆盖率。

v0.6.9：消息总线阶段 2+3——① 配置化插件：`config.json` 的 `agent.plugins`（`spec='module:Class'` / `enabled` / `options`）由 `cli.build_plugins` 动态加载，core 插件强制、可选插件失败只告警；`agent.event_backend` / `nats_url` 配置后端。② 多渠道插件：`TelegramPlugin`（primp Bot API 长轮询 + 发消息）、`EmailPlugin`（IMAP 收 + SMTP 发）、`WebhookPlugin`（HTTP POST 收），入站转 `im.message`、出站经 `OutboundDispatcher` 按 target 路由。③ 热插拔：`EventBus.reload_plugin(spec, plugin_name)` 停旧→卸载→加载→启动。④ `NATSBackend`（可选依赖 `nats-py`，延迟导入，JSON 信封序列化/订阅/drain），`EventBackend` 可切 NATS/MQTT。320 测试、100% 覆盖率。

v0.6.8：消息总线架构升级（阶段 1）——自研精简 EventEmitter 替换 pyee（API 兼容、去依赖）；`EventEnvelope` 统一事件元数据（source/topic/target/reply_to/correlation_id/scope）；`events.db` 统一事件存储（事实层同步写+FTS5、状态层异步批量、流式层 `agent.progress` 不落库、写入脱敏）；`BusPlugin` 基类 + 显式注册 + 配置驱动 importlib 动态加载，`TaskRunnerPlugin`(core)/`WeComPlugin`/`OutboundDispatcher`/`SchedulerPlugin`（once/interval/cron）；`EventBackend` Protocol 预留 NATS/MQTT。302 测试、100% 覆盖率。

v0.6.7：上下文治理五项（圆桌评审后实施）——① P0 密钥脱敏补强，`sk-`/Bearer/`key=value`/JSON 密钥形态在 tool result、`outputs` 落盘、企微最终回复三处统一脱敏；② 分级压缩：修 `break` 让更早小块不被浪费、主模型抽真实事实摘要（失败回退固定栏目）、提供去重/清旧工具结果/钳制三个预处理器；③ `recall` 增强 scope 限定与跨会话召回（`all_sessions`/`scope`，结果标注本会话/其它会话）；④ 上下文仪表（进度显示 `context: N%`）、压缩开始/完成事件绕过节流、`compact(focus)` 主动压缩工具；⑤ WorkLog 全量工具结果留档（`search_work_log`/`read_work_log` 分页回读、scope 隔离、脱敏）。顺带修复 Windows 平台三处既有测试问题（CRLF、AGENTS.md 大小写、并发写文件锁）。

v0.6.6：会话 scope 显式带 channel——`wecom_bot_id:chat`（单聊=同用户、群聊=同群、换机器人=换会话），多 channel 共享 sessions.db 也不串；v0.6.5 的 chat 续接语义不变。

v0.6.5：修复追问丢上下文——会话 scope 由「任务文本哈希」改为「IM 会话 chat」（`run_agent` 新增 `scope` 参数，TaskRunner 传 `msg.chat`），同一企微会话的追问自动续接上一轮历史（短期记忆）；`--once` 一次性任务仍按任务文本哈希。不同 chat 互不污染。

v0.6.4：新增 `ask_user_question`（向用户提问并阻塞等待回答，桥层 `QuestionBoard` 按会话/用户配对，回答直接投喂工具、不进任务调度）与 `send_user_file`（文件/图片经临时素材三步分片上传后主动推送，上限 20MB）两个出站工具，关闭「Agent 主动发送多媒体」缺口（GitHub #1）；SDK 1.0.2 无 `upload_media`，按长连接协议自实现 `aibot_upload_media_init/chunk/finish` 上传（`vxbot/im/wecom/outbound.py`）；工具经 `AgentDeps.im`（企微桥 `channel_for(msg)` 按会话绑定）获得出站通道，`--once` 无 IM 时返回错误文本。

v0.6.3：修复 issue #9——`atomic_write` 临时文件名改用 uuid 唯一化、`finally` 只清理自己创建的 tmp，消除同进程并发写 log.md 时 tmp 竞态导致的 `FileNotFoundError`；`remember` 落盘失败降级为提示，不再终止 LLM 主调用。

v0.6.2：新增 `use_skill(id)` 工具与 skill 调用日志（`<state_dir>/skills-usage.jsonl`，append-only JSONL 供统计分析）；skill 按扁平 wiki 形态入库（单文档 + scripts/references/assets 共用目录），广告并入 `memory/index.md` 的 `## 技能` 分组；`index.md` 注入上限由 300 行提高到 500 行，system prompt 补充 `use_skill` 用法说明。

v0.6.1：上下文按变更频率重排以护缓存——system prompt 末尾注入 workspace 的 `AGENTS.md`（整文件、严格大写），`memory/index.md` 前 300 行每轮注入并沉到 messages 末尾；新增按轮次截断（`MAX_IMPORT_ROUNDS`=100 / `MIN_KEEP_ROUNDS`=50，保头+截中+留尾，只改模型视图、SQLite 保持 append-only）；`context_window` 默认改为 128000 让 token 压缩真正生效；memory 始终开启（移除 `wiki_enabled` 开关），废弃 `memory.md` 短期记忆机制，wiki 目录改名 `memory/` 并自动迁移旧数据；摘要改固定栏目，状态行移出历史；`recall` 合并 memory 知识与 SQLite FTS5 会话历史命中。bot-cli 命令名暂保留 `wiki-*`，配置名暂保留 `wiki_*`。设计记录见 docs/ 下三份方案。

v0.6.0：内置工具集扩充——新增 `ls` / `read_file` / `glob` / `grep` / `write_file` / `str_replace` 六个文件工具，基于 primp 的 `web_search`（Bing/DDG 双引擎、可配代理）与 `web_fetch`（SSRF 防护、字节/字符上限、Markdown 转换），以及防递归的 `subagent`；wiki 工具整合改名为 `remember` / `recall` / `reflex`（旧名移除）；新增 `agent.web_*` / `subagent_max_steps` 配置与对应环境变量；补 `primp` 依赖。

v0.5.2：LLM Wiki 知识库——跨任务长期记忆沉淀为结构化 Markdown（六类条目、来源可追溯、三级信任分级、原子写入、index/log 自动同步），注册 `wiki_ingest` / `wiki_query` / `wiki_lint` / `wiki_graph` 四个 agent 工具与 `bot-cli wiki-init` / `wiki-ingest` / `wiki-lint` / `wiki-graph` 四个命令；新增 `agent.wiki_enabled` / `wiki_dir` / `wiki_stale_days` / `wiki_min_trust` 配置与对应环境变量；同实体属性自动合并为一页，slug 规范化（中文标点折叠为 `-`）；补声明 `pyyaml` 依赖。v0.5.1 的 SQLite 会话库、日志与思考链进度语义保留。设计记录见 [research/llm-wiki-management/INTEGRATION-PLAN.md](research/llm-wiki-management/INTEGRATION-PLAN.md)。

v0.5.1：会话存储改为 SQLite（`.vxbot/sessions.db` + FTS5，JSONL 会话下线），新增 `bot-cli session-search` / `session-list`；进度播报展示模型思考链（`ThinkingPart`）；日志落盘 `.vxbot/logs/`（级别可配，默认 INFO）并压掉企微 SDK 噪音；裁剪阈值默认 `context_window` 100M；bash 子进程 stdin 接 DEVNULL 并移出事件循环（修「卡住要按回车」）。v0.5.0 的 pydantic-ai 会话/memory、多 provider 语义保留。设计记录见 [docs/v0.5.0-upgrade-plan.md](docs/v0.5.0-upgrade-plan.md)。

v0.5.0：Agent 迁移 pydantic-ai（类型化 bash 工具 + 框架驱动循环），会话语义改造——append-only session（`ConversationStore`/JSONL）+ 模型可写 `memory.md`（裁剪时注入，长程任务不丢事实），废除 transcript 模型自编辑（长程幻觉温床）；上下文裁剪自写 `compact_messages`（切口不拆 tool 配对，`CompactionPart` 摘要）；失败保底落盘可续跑；多模型提供商（`anthropic` / `google` 原生 SDK，其余 OpenAI 兼容）。v0.4.0 的入站多媒体与 steer 会话语义保留。暂无人工确认机制；出站多媒体工具开发中（GitHub #1）。
