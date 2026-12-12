# vxbot

在 Docker 容器内以**非 root（uid 1000）**运行的模块化 Agent 服务：**IM 接入 + 消息总线 + Agent 内核**三层架构，OpenAI 兼容接口 + 原生 function calling + 文件/联网/子代理工具集 + 企业微信智能机器人长连接。

Agent 通过 `bash` 工具执行大模型给出的命令，命令输出以结构化 `tool` 消息回传；模型不再调用工具时即视为完成。容器内的一次错误操作或逃逸可能直接影响宿主机，部署前请阅读末尾的「安全须知」。

## 架构

```
vxbot/
├── bus.py               # 消息总线（pyee 风格 on/once/off/emit，async handler）
├── cli.py               # 入口：常驻服务 / --once / init 向导
├── bot_cli.py           # 管理命令行：session-search / session-list
├── config.py            # config.json 与环境变量 → 统一 Config
├── util.py              # 日志、截断、脱敏
├── agent/
│   ├── core.py          # 任务编排：run_agent（会话恢复/落盘、steer、页脚）
│   ├── pai.py           # pydantic-ai 适配：Agent 构造、VxHarness 能力（steer/nudge/进度/计费/裁剪钩子）
│   ├── compaction.py    # 上下文裁剪：compact_messages（切口不拆 tool 配对）+ memory 注入
│   ├── session.py       # SQLite 会话存储（sessions.db + FTS5）+ memory.md 机制
│   ├── runner.py        # TaskRunner：消费 im.message，同会话 steer 并入、不同会话并行
│   └── tools.py         # 命令执行：bash / cmd / powershell
└── im/
    ├── base.py          # IMAdapter 抽象 + InboundMessage
    └── wecom/           # bridge（长连接/流式/换流）· token（OpenAPI 凭据缓存）
```

三个模块只通过**消息总线**交流，互不感知对方实现：

```mermaid
flowchart LR
    IM[IM 接入层<br/>im/wecom] -->|"im.message"| BUS((消息总线<br/>bus.py))
    BUS -->|im.message| RUN[Agent 调度器<br/>agent/runner]
    RUN -->|agent.progress| BUS
    RUN -->|agent.result| BUS
    BUS -->|progress / result| IM
```

v0.5.0 的模块依赖（Agent 层内部）：

```mermaid
flowchart LR
    subgraph IM["im/"]
        bridge["wecom/bridge · token"]
    end
    subgraph AGENT["agent/"]
        runner["runner.py<br/>调度 · steer 并入"]
        core["core.py<br/>run_agent 编排"]
        pai["pai.py<br/>Agent · VxHarness"]
        session["session.py<br/>SQLite + FTS + memory"]
        compaction["compaction.py<br/>裁剪算法"]
    end
    framework["pydantic-ai<br/>模型循环 · provider 分发"]
    bridge <-->|消息事件| BUS((bus.py))
    BUS <--> runner
    runner --> core
    core --> pai
    core --> session
    pai --> compaction
    pai --> session
    pai --> framework
    botcli["bot_cli.py<br/>session-search · session-list"]
    botcli --> session
```

- `im.message`（`InboundMessage`）：用户消息进 Agent，`msgid` 是关联键；
- `agent.progress` / `agent.result`：进度与最终结果回 IM，由 IM 渲染成流式回复。

换飞书 / 钉钉 / Telegram 时只需实现 `IMAdapter`，Agent 侧零改动。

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
| `vxbot init [--workspace DIR] [--config PATH] [--force]` | 交互式初始化：绑定提供商与模型、扫码创建企微机器人、验证管理员、写配置文件；`--force` 重新绑定并覆盖已有配置（更新模式），`--config` 指定配置文件（默认 `<workspace>/config.json`） |
| `vxbot [--workspace DIR] [--config PATH] [--log-level LEVEL]` | 常驻服务；`config.json` 优先，缺失时回落环境变量；日志级别 `DEBUG`/`INFO`/`WARNING`/`ERROR`（默认 `INFO`） |
| `vxbot [--workspace DIR] --once "任务"` | 一次性执行任务 |
| `vxbot serve` | 常驻服务的兼容别名（0.3.0 起可省略，等价于不带子命令的 `vxbot`） |
| `vxbot --help` | 帮助 |
| `bot-cli session-search <query> [--session ID] [--limit N]` | 全文检索会话内容；`--session` 同时接受 conversation_id 或 task scope |
| `bot-cli session-list [--limit N]` | 列出最近会话 |
| `bot-cli wiki-init` | 初始化 LLM Wiki 知识库目录（`<state_dir>/wiki/`） |
| `bot-cli wiki-ingest <file> [--type TYPE]` | 从文件沉淀一条知识（类型：`fact`/`decision`/`lesson`/`entity`/`user_profile`/`skill`） |
| `bot-cli wiki-lint` | 体检 wiki：孤儿页、断链、过期条目、矛盾候选 |
| `bot-cli wiki-graph` | 重建关系图 `graph.json` 并打印统计 |
| `bot-cli --help` | 帮助 |

`init` 向导流程：读取/创建配置文件 → 输入 `provider_name` / `base_url` / `api_key`（不回显）并从接口拉取模型列表选择（认证失败会提示重新输入 api_key）→ 企微扫码绑定（终端二维码，5 分钟有效，自动写入 `bot_id` / `secret`）→ 通过长连接识别管理员并在企微回复验证码比对 → 输入机器人名称与 `allow_from` 授权 → 欢迎消息 + 配置落盘。全程可 `Ctrl+C` 取消；瞬时网络故障由 SDK 自动重连，发送失败只记日志不中断。已绑定的提供商/企微默认跳过复用；`--force` 重新绑定并覆盖（更新配置）。

## 配置

### config.json

```json
{
  "provider": {
    "provider_name": "openai",
    "base_url": "https://api.openai.com/v1",
    "api_key": "sk-...",
    "model": "gpt-4o-mini"
  },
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
    "wiki_enabled": true,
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

`provider` 与 `wecom`（`bot_id` / `secret`）为必填，缺失时服务拒绝启动并提示先 `vxbot init`；`agent` 段可选，缺省回落到对应环境变量 / 默认值。`wecom` 段还支持 `ws_url`、`heartbeat`、`reconnect_delay`、`max_concurrency`、`task_timeout`（单任务最长秒数，0 = 不限）。

`provider.provider_name` 选择模型提供商：`anthropic` / `google`（`gemini`）走对应原生 SDK（`model` 填各自模型名，如 `claude-sonnet-4-5` / `gemini-2.5-pro`）；`openai` 及任何其他名字（`deepseek`、`moonshot`、`vllm`…）按 OpenAI 兼容端点处理（`base_url` 指向兼容接口）。缺省为 `openai`。`agent.compaction_fraction`（或 `AGENT_COMPACTION_FRACTION`）控制上下文裁剪触发阈值（占模型上下文窗比例，缺省 `0.85`）；`agent.context_window`（或 `AGENT_CONTEXT_WINDOW`）是裁剪阈值参照的上下文窗大小（tokens，缺省 `100000000`）——自定义模型名（如 `fast`）没有内置 profile 时必靠它，否则不会触发裁剪。

`allow_from` 控制谁可以命令机器人：留空（缺省）表示**拒绝所有人**，必须显式配置；`*` 表示所有人，其余为逗号分隔的 userid 白名单，白名单外的用户收到「没有使用权限」回复。`admin_userid` 仅记录 init 验证通过的管理员。

### 环境变量

本地写进 `.env`（`uv run --env-file .env` 加载），Docker 下由 `docker/docker-compose.yml` 的 `env_file` 注入，变量留空时按默认值处理：

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `OPENAI_API_KEY` | 必填，API Key | 无 |
| `OPENAI_BASE_URL` | 兼容接口的 base URL，例如 `http://127.0.0.1:8000/v1` | 官方 API |
| `OPENAI_MODEL` | 模型名 | `gpt-4o-mini` |
| `OPENAI_TEMPERATURE` | 采样温度 | `0` |
| `AGENT_PROVIDER` | 模型提供商：`anthropic` / `google`（原生 SDK），其余按 OpenAI 兼容端点 | `openai` |
| `AGENT_COMPACTION_FRACTION` | 上下文裁剪触发阈值（占上下文窗比例，`config.json` 的 `agent.compaction_fraction` 优先） | `0.85` |
| `AGENT_CONTEXT_WINDOW` | 裁剪阈值参照的上下文窗 tokens（`config.json` 的 `agent.context_window` 优先） | `100000000` |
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
| `AGENT_WIKI_ENABLED` | 启用 LLM Wiki 知识库（`1`/`true`/`yes`/`on`） | `false` |
| `AGENT_WIKI_DIR` | wiki 目录，留空用 `<state_dir>/wiki` | 空 |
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
| `subagent(prompt, max_steps)` | 派发独立子任务给子代理，返回其最终答复；子代理不再注册 `subagent`，防止递归 |

文件路径相对工作目录解析（与 `bash` 一致），绝对路径照常可用；所有工具结果均按 `agent.output_limit` 截断。联网工具支持代理与超时等配置（见下表）。

## 企业微信智能机器人长连接接入

在企业微信管理后台创建智能机器人，开启 **API 模式 → 长连接**，把 Bot ID 与 Secret 写入 `config.json`（`init` 可扫码自动完成）或 `.env`：

```env
WECOM_AIBOT_ID=wwxxxxxxxxxxxxxxxx
WECOM_AIBOT_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

启动流程：

1. 官方 SDK 的 `WSClient` 负责长连接、订阅认证、ping/pong 心跳与断线指数退避重连；`WECOM_HEARTBEAT_INTERVAL` / `WECOM_RECONNECT_DELAY` 以秒配置。
2. `im/wecom/bridge` 只做消息路由：按 `allow_from` 鉴权、`msgid` 排重，把任务组装后以 `im.message` 发上总线；执行与渲染分离（见架构）。**同一会话**后续消息会被 steer 并入正在执行的任务（不排队，结果随当前回复送达）；**不同 chatid** 并行执行（受 `WECOM_MAX_CONCURRENCY` 上限）。任务收尾 race 窗口里未被消费的补充消息会自动转成新任务继续执行，不会丢失。
3. 通过 `reply_stream` 推送「已收到任务，正在执行…」，执行期间推送进度：当前轮次、动作（等待模型 / 执行命令 / 命令完成 / 截断续跑）、工具说明、命令摘要（脱敏并截断）、已耗时、tokens（输入 / 缓存 / 输出，万）和最近输出摘要；上一条回执未完成时合并最新文案，回执一到立刻补发。
4. **stream id 到期前自动换新流**：单个 stream 有效期约 10 分钟，到期前用一条 `finish=True` 的短消息收口旧 id，随即生成新 id 继续推送，最终结果落在当时活跃的 id 上，任务时长不再受单个 stream 限制。
5. 任务超时由 `TaskRunner` 控制（`WECOM_TASK_TIMEOUT=0` 不限时）；发送失败记日志并重试，不会误报为完成。
6. 收到 `enter_chat` 回欢迎语；收到 `disconnected_event`（被新连接顶替）只记日志并停止重连，避免两个实例互踢。

> 每个机器人同一时间只能保持一条有效长连接，请只运行一个实例。

### 多媒体消息（入站已支持，出站开发中）

用户发送的图片/文件会被下载（含 aeskey 解密）并落盘到 `.vxbot/media/`：**图片以视觉内容（base64 `image_url`）直接传给模型**，文件以路径 + 元信息进上下文，图文混排（mixed）会拆开处理；单个媒体超过 20MB、下载失败或文件名含路径穿越时安全降级（跳过该条 / 只保留文件名）。Agent 主动发送图片/文件的工具在开发中（见 [GitHub #1](https://github.com/openbot-coder/vxbot/issues/1)）。

## Agent 会话与上下文管理（v0.5.0）

Agent 循环由 [pydantic-ai](https://ai.pydantic.dev/) 驱动：`bash` 工具用类型化函数签名定义（签名即 schema），`VxHarness` 能力把 v0.4 的 harness 语义挂进框架钩子。

- **会话（append-only）**：每个任务按文本哈希对应 `scope`，消息日志存 `.vxbot/sessions.db`（SQLite：`conversations` + `entries` + FTS5 全文索引），落盘走 `ConversationStore` 语义——存储只增不改，上下文裁剪只影响发给模型的视图。同任务复跑自动续上下文；任何失败路径（含步数上限）都把已捕获回合保底落盘，复跑可续。
- **日志**：标准 `logging` 直调，落盘 `<state_dir>/logs/vxbot.log`（10MB×5 轮转）并镜像 stderr；级别 `agent.log_level` / `AGENT_LOG_LEVEL` / `--log-level`（默认 `INFO`）。企微 SDK 日志接入同一管道，默认压掉回执/队列等 DEBUG 噪音。
- **memory（模型可写笔记）**：`memory.md` 由模型用 bash 自由读写，记录长程任务的关键事实；上下文裁剪触发时框架把它的当前内容注入回上下文（compaction 在前、memory 在后），笔记独立于会话、跨裁剪存活。
- **裁剪**：`CompactionThreshold`（默认占上下文窗 85%）触发，`compact_messages` 保头部 + 尾部（含工具交换），中间以 `CompactionPart` 摘要（`[已省略 N 条历史消息…]`）替代；切口只落安全边界，绝不拆散工具调用与其结果；模型超窗时框架自动压缩并重试一次。
- **steer**：同会话后续消息在工具间隙注入当前对话（`enqueue`），已并入的随主任务收口，收尾 race 窗口里未消费的转成新任务，不丢消息。
- **nudge**：空回复（连续 3 次以诊断结束）与输出截断以 retry feedback 提示模型重试；每轮追加 `[harness] turn N | context X chars | Y min elapsed` 状态行。
- **多 provider**：`provider.provider_name` 选 `anthropic` / `google` 走原生 SDK，其余按 OpenAI 兼容端点。
- 最终答复末尾附统计尾巴：`已完成，共 N 步，X.X 分钟，tokens: 输入 X.XX 万，缓存 Y.YY 万，输出 Z.ZZ 万`（不写入会话）。

## LLM Wiki 知识库（v0.5.2）

跨任务长期知识沉淀：知识以 Markdown 文件形式存储在 `<state_dir>/wiki/`（六类目录，用户画像并入 `entities/`），frontmatter 记录来源与信任分级，`index.md` / `log.md` 自动同步。设计见 [research/llm-wiki-management/INTEGRATION-PLAN.md](research/llm-wiki-management/INTEGRATION-PLAN.md)。

- **六类条目**：`fact`（事实）、`decision`（决策）、`lesson`（教训）、`entity`（实体，含用户画像）、`user_profile`（用户画像，目录与 `entity` 合并）、`skill`（技能）。一概念一文件，同实体的不同属性并入同一页。
- **来源可追溯**：`sources[].resource` 指向 `raw/` 下的原始资料，`verified` 记录验证者（`human:` 前缀表示人工确认）。
- **三个 agent 工具**（`agent.wiki_enabled` 启用后自动注册）：`remember`（写入知识并重建关系图，整合原 `wiki_ingest`/`wiki_graph`）、`recall`（回忆/召回，原 `wiki_query`）、`reflex`（反思/体检，原 `wiki_lint`）——旧名已移除。
- **原子写入**：所有写入（页面/index/log/graph）统一走 `os.replace()` 原子替换，进程内锁串行化写事务。
- **信任分级**：`unverified` / `machine-confirmed` / `human-reviewed` 三级，配合 `wiki_min_trust` 过滤。
- **不含 embedding**：查询靠 `index.md` + 现有 FTS5，无向量依赖；后续可按需扩展。

## 测试与检查

```bash
uv run pytest                 # tests/ 全量用例；覆盖率门槛 100%（pytest.ini）
uv run ruff check .           # lint，规则集见 pyproject.toml [tool.ruff.lint]
uv run ruff format --check .  # 格式检查（ruff format . 自动修正）
```

测试不需要网络也不需要 Docker：模型按脚本回放（pydantic-ai `FunctionModel` / `TestModel`），企微 WS / 扫码 HTTP 全部用假对象，覆盖 Agent 主循环（steer 注入、空回复/截断 nudge、会话恢复与失败保底、上下文裁剪与 memory 注入）、消息总线、TaskRunner（超时、异常包装）、多 shell 命令执行、配置解析、企微桥接（进度节流、换流、断线重发）与 init 交互。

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
9. 配置文件、会话库、日志与工具输出已设为仅属主可读写（0600/0700），容器以非 root（uid 1000）运行；但 Agent 进程自身仍可读进程内的一切，不要把更高权限的凭据放进来。

## 当前状态

v0.6.0：内置工具集扩充——新增 `ls` / `read_file` / `glob` / `grep` / `write_file` / `str_replace` 六个文件工具，基于 primp 的 `web_search`（Bing/DDG 双引擎、可配代理）与 `web_fetch`（SSRF 防护、字节/字符上限、Markdown 转换），以及防递归的 `subagent`；wiki 工具整合改名为 `remember` / `recall` / `reflex`（旧名移除）；新增 `agent.web_*` / `subagent_max_steps` 配置与对应环境变量；补 `primp` 依赖。

v0.5.2：LLM Wiki 知识库——跨任务长期记忆沉淀为结构化 Markdown（六类条目、来源可追溯、三级信任分级、原子写入、index/log 自动同步），注册 `wiki_ingest` / `wiki_query` / `wiki_lint` / `wiki_graph` 四个 agent 工具与 `bot-cli wiki-init` / `wiki-ingest` / `wiki-lint` / `wiki-graph` 四个命令；新增 `agent.wiki_enabled` / `wiki_dir` / `wiki_stale_days` / `wiki_min_trust` 配置与对应环境变量；同实体属性自动合并为一页，slug 规范化（中文标点折叠为 `-`）；补声明 `pyyaml` 依赖。v0.5.1 的 SQLite 会话库、日志与思考链进度语义保留。设计记录见 [research/llm-wiki-management/INTEGRATION-PLAN.md](research/llm-wiki-management/INTEGRATION-PLAN.md)。

v0.5.1：会话存储改为 SQLite（`.vxbot/sessions.db` + FTS5，JSONL 会话下线），新增 `bot-cli session-search` / `session-list`；进度播报展示模型思考链（`ThinkingPart`）；日志落盘 `.vxbot/logs/`（级别可配，默认 INFO）并压掉企微 SDK 噪音；裁剪阈值默认 `context_window` 100M；bash 子进程 stdin 接 DEVNULL 并移出事件循环（修「卡住要按回车」）。v0.5.0 的 pydantic-ai 会话/memory、多 provider 语义保留。设计记录见 [docs/v0.5.0-upgrade-plan.md](docs/v0.5.0-upgrade-plan.md)。

v0.5.0：Agent 迁移 pydantic-ai（类型化 bash 工具 + 框架驱动循环），会话语义改造——append-only session（`ConversationStore`/JSONL）+ 模型可写 `memory.md`（裁剪时注入，长程任务不丢事实），废除 transcript 模型自编辑（长程幻觉温床）；上下文裁剪自写 `compact_messages`（切口不拆 tool 配对，`CompactionPart` 摘要）；失败保底落盘可续跑；多模型提供商（`anthropic` / `google` 原生 SDK，其余 OpenAI 兼容）。v0.4.0 的入站多媒体与 steer 会话语义保留。暂无人工确认机制；出站多媒体工具开发中（GitHub #1）。
