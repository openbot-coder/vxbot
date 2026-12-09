# bot0

在 Docker 容器内以**全权限（root）**运行的单文件 Agent：OpenAI 兼容接口 + 原生 function calling + `bash` 工具 + 企业微信智能机器人长连接。

Agent 通过 OpenAI 工具的 `bash` 调用大模型给出的 shell 命令，命令输出以结构化 `tool` 消息回传；模型不再调用工具时即视为完成。容器内的一次错误操作或逃逸可能直接影响宿主机，部署前请阅读末尾的「安全须知」。

## 技术栈

- Python 3.13（见 `.python-version`）
- [uv](https://docs.astral.sh/uv/) 管理依赖与虚拟环境
- `openai` SDK：兼容 OpenAI 官方及任何 OpenAI-style 接口（如 vLLM、One API 等）
- Function calling Agent + `bash` 工具，全部实现在 `bot0.py` 一个文件中
- hatchling 构建的单模块包（PyPI 发布名 `vxbot`，模块与命令仍是 `bot0`），`uv build` 产物可发布到 PyPI
- [wecom-aibot-python-sdk](https://pypi.org/project/wecom-aibot-python-sdk/)（官方 WecomTeam SDK，import 名 `aibot`）：企业微信智能机器人长连接底座（认证、心跳、重连、流式回复）
- [rich](https://github.com/Textualize/rich) + [questionary](https://github.com/tmbo/questionary)（prompt_toolkit）：CLI 交互渲染（面板、表格、状态、选择器、密码输入）
- `[tool.uv] python-preference = "system"`：优先使用镜像自带的 Python，避免容器里再下载一份解释器

## 快速开始

```bash
uv sync
cp .env.example .env   # 然后编辑 .env，填入真实 Key 和接口地址

# 常驻模式：企业微信长连接（默认）
uv run --env-file .env python bot0.py

# 一次性任务：跑完就退出
uv run --env-file .env python bot0.py --once "列出当前目录的文件"
```

运行时过程信息（工具调用 / 工具结果）输出到 stderr，最终答案输出到 stdout。

依赖管理：

```bash
uv add <package>          # 添加运行依赖
uv add --dev <package>    # 添加开发依赖
uv lock --upgrade         # 更新锁文件
uv build                  # 构建 wheel / sdist 到 dist/
uv publish                # 发布到 PyPI（需 API token）
```

项目以单模块包（只有 `bot0.py` + hatchling）构建，wheel 内含 `bot0` 命令入口（`bot0 --help` / `bot0 --once "任务"`）。PyPI 发布名是 `vxbot`（`bot0` 与已有包 `boto` 过于相似，PyPI 拒绝注册），安装方式为 `pip install vxbot`。

### 发布 v0.2.0（PyPI 包名 `vxbot`）

发布由 Gitea Actions 自动完成，不需要本地 token：

```bash
git tag -a v0.2.0 -m "v0.2.0"
git push origin v0.2.0
```

随后在 Gitea 上基于该 tag **发布 Release**（`release: published`）即触发 `.gitea/workflows/release-publish-pypi.yml`：先校验 `tag` 与 `pyproject.toml` 的 `version` 一致（`v0.2.0` 或 `0.2.0` 均可），再 `python -m build` 并 `twine upload`（需仓库 secret `PYPI_API_TOKEN`）。也可以在 Actions 页面手动 `workflow_dispatch` 触发。

`push` / `pull_request` 会触发 `.gitea/workflows/ci.yml`：`ruff check` + `ruff format --check` + `pytest`。

### 测试与检查

```bash
uv run pytest                 # tests/ 下 41 个用例；覆盖率门槛 60%（pytest.ini）
uv run ruff check .           # lint，规则集见 pyproject.toml [tool.ruff.lint]
uv run ruff format --check .  # 格式检查（ruff format . 自动修正）
```

测试不需要网络也不需要 Docker：模型客户端按脚本回放、企业微信 WS 与扫码 HTTP 全部用假对象替换，覆盖 Agent 主循环（含 transcript 编辑采纳、空回复重试、上下文裁剪）、配置解析、企微桥接（进度节流、断线重发）、init 交互（扫码轮询、管理员验证码、发送失败不中断）与 Ctrl+C 退出。

## CLI：init / serve

除上述环境变量模式外，`bot0` 提供两个子命令，用 `config.json` 完成初始化与常驻服务（不传子命令时走环境变量模式，Docker 入口不受影响）：

### `bot0 init [workspace]`

交互式初始化 workspace（默认当前目录），需在交互式终端运行：

1. 读取/创建 `<workspace>/config.json`。
2. **大模型提供商**：未绑定时提示输入 `provider_name`、`base_url`、`api_key`（api_key 不回显），随后拉取该接口的可用模型列表供选择；已绑定但缺 `model` 时补选模型。认证失败（401/403）会提示重新输入 api_key 而不会退出或改走旁路；输入为空会重问，各提示均可按 `Ctrl+C` 取消。
3. **企业微信绑定**：未绑定时在终端渲染二维码（5 分钟内有效），用企业微信扫码创建并绑定智能机器人，自动写入 `bot_id` / `secret`。
4. **确定管理员**：通过长连接收到的第一条消息 / 入会话事件确定管理员 `admin_userid`；随后机器人在企业微信里发消息提示输入验证码，同时验证码显示在终端，用户在企微回复比对通过即完成绑定。
5. **配置机器人名称与授权**：交互输入 `bot_name`（欢迎语与会话中使用）与 `allow_from`（允许使用机器人的 userid，逗号分隔；回车默认仅管理员本人，填 `*` 表示所有人）。
6. 完成后通过企业微信发送欢迎消息，配置写入 `config.json`。

长连接握手遇到瞬时网络故障由 SDK 自动指数退避重连，不会中断 init；多次仍连不上才报错退出并提示检查网络/代理。任何一次消息发送失败只记日志、不退出。

### `bot0 serve [--workspace DIR] [--config FILE]`

按配置文件与 workspace 运行企业微信长连接服务，配置默认取 `<workspace>/config.json`：

```bash
bot0 serve --workspace /app --config /app/config.json
```

停止服务：按一次 `Ctrl+C` 即会取消任务、断开企业微信长连接并立即退出。

### config.json 结构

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
    "bot_name": "bot0",
    "admin_userid": "userid",
    "allow_from": "userid"
  },
  "agent": {
    "max_steps": 1000,
    "bash_timeout": 60,
    "output_limit": 8000,
    "temperature": 0,
    "state_dir": "/app/.bot0"
  }
}
```

`provider` 与 `wecom`（`bot_id` / `secret`）为必填，缺失时 `serve` 拒绝启动并提示先 `bot0 init`；`agent` 段可选，缺省回落到对应环境变量 / 默认值。`wecom` 段还支持 `ws_url`、`heartbeat`、`reconnect_delay`、`max_concurrency`、`task_timeout`（单任务最长秒数，0 = 不限）覆盖默认参数。

`allow_from` 控制谁可以命令机器人：`*` 表示所有人（缺省默认 `*`），否则为逗号分隔的 userid 白名单；白名单外的用户会收到「没有使用权限」回复，不执行任务。`admin_userid` 仅记录 init 验证通过的管理员。

## 项目结构

```
bot0/
├── bot0.py               # Agent 全部逻辑：provider 配置、function calling + bash、企微 SDK 桥接与 token 缓存、CLI
├── pyproject.toml        # 项目元数据与依赖（hatchling 构建，可发布 PyPI）
├── .python-version       # 固定 Python 3.13
├── uv.lock               # 依赖锁文件
├── pytest.ini            # 测试配置（pythonpath / 覆盖率门槛）
├── tests/                # pytest 用例：Agent 主循环、配置、企微桥接、init 交互
├── .gitea/workflows/     # CI（ruff + pytest）与 PyPI 发布流水线
├── docker/
│   ├── Dockerfile        # 镜像定义（venv 在 /opt/venv，避免被 /app 挂载覆盖）
│   ├── docker-compose.yml # 目录映射 + env_file 的启动配置
│   └── start.sh          # Docker 入口，exec python "$SCRIPT_DIR/../bot0.py" "$@"
├── .env.example          # 环境变量模板（提交到 git）
├── .env                  # 实际取值，已 gitignore
├── .bot0/                # 运行时状态：transcript、last_good 兜底、完整命令输出（已 gitignore）
├── .gitignore
└── README.md
```

## 配置

全部通过环境变量传入；本地可写进 `.env`（用 `uv run --env-file .env` 加载），Docker 下由 `docker/docker-compose.yml` 通过 `env_file` 读取仓库根目录的 `.env` 注入容器，变量留空时按代码默认值处理：

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `OPENAI_API_KEY` | 必填，API Key | 无 |
| `OPENAI_BASE_URL` | 兼容接口的 base URL，例如 `http://127.0.0.1:8000/v1` | 官方 API |
| `OPENAI_MODEL` | 模型名 | `gpt-4o-mini` |
| `OPENAI_TEMPERATURE` | 采样温度 | `0` |
| `AGENT_MAX_STEPS` | Agent 最大轮数（每轮可含多个工具调用） | `20` |
| `BASH_TIMEOUT` | 单条命令超时（秒） | `60` |
| `AGENT_OUTPUT_LIMIT` | 单次工具结果截断字符数 | `8000` |
| `BASH_WORKDIR` | 命令执行工作目录 | 进程当前目录 |
| `AGENT_STATE_DIR` | transcript / 完整输出目录 | `<工作目录>/.bot0` |
| `WECOM_AIBOT_ID` | 企业微信智能机器人 Bot ID；配置后自动启用长连接 | 无 |
| `WECOM_AIBOT_SECRET` | 长连接专用 Secret | 无 |
| `WECOM_WS_URL` | 长连接地址 | `wss://openws.work.weixin.qq.com` |
| `WECOM_HEARTBEAT_INTERVAL` | 心跳间隔（秒） | `30` |
| `WECOM_RECONNECT_DELAY` | 断线重连初始延迟（秒，指数退避至 60s） | `5` |
| `WECOM_MAX_CONCURRENCY` | 企业微信并发任务上限 | `2` |
| `WECOM_BOT_NAME` | 机器人名称（欢迎语等处使用；`init` 写入 config.json 的 `wecom.bot_name`） | `bot0` |
| `WECOM_ALLOW_FROM` | 允许使用机器人的 userid，逗号分隔；`*` 表示所有人（config.json 的 `wecom.allow_from` 优先） | `*` |
| `WECOM_TASK_TIMEOUT` | 单任务最长执行秒数；`0` 表示不限制（config.json 的 `wecom.task_timeout` 优先） | `0` |

以上变量由 `docker/docker-compose.yml` 的 `env_file` 注入容器；在 `.env` 改完必须 `docker compose -f docker/docker-compose.yml up -d --force-recreate` 重建容器才会生效，`docker compose restart` 只会重启旧容器、沿用旧配置。

API Key 等敏感信息不要写进代码或提交到仓库；本地可用 shell 环境或 `--env-file` 传入。

## 企业微信智能机器人长连接接入

在企业微信管理后台创建智能机器人，开启 **API 模式 → 长连接**，复制 Bot ID 与 Secret 写入 `.env`：

```env
WECOM_AIBOT_ID=wwxxxxxxxxxxxxxxxx
WECOM_AIBOT_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

默认启动（`uv run --env-file .env python bot0.py`）即运行企业微信长连接。启动流程：

1. 官方 `wecom-aibot-python-sdk` 的 `WSClient(WSClientOptions(bot_id=..., secret=...))` 负责建立长连接、发送订阅认证、ping/pong 心跳与断线指数退避重连；`WECOM_HEARTBEAT_INTERVAL` / `WECOM_RECONNECT_DELAY` 以秒配置，内部换算为 SDK 的毫秒参数。
2. bot0 只注册 `message.text` / `message.mixed` / `message.voice` / `event.enter_chat` 等事件，把文本交给 function calling Agent；消息先按 `wecom.allow_from` 校验（`*` 放行所有人，否则逗号分隔白名单），未授权用户收到「没有使用权限」回复、不执行任务；按会话串行、全局并发不超过 `WECOM_MAX_CONCURRENCY`，并按 `msgid` 排重。
3. 通过 `reply_stream` 推送「已收到任务，正在执行…」，执行期间每 8 秒刷新一次进度：内容包含当前轮次、动作（等待模型 / 执行命令 / 命令完成）、工具说明、命令摘要（脱敏并截断）、已耗时和最近输出摘要；等待模型那一条会写明“刚回报了哪条命令、回报内容是什么”，而不是只说“等待响应”；上一条回执未完成时只保留最新文案，回执一到立刻补发，不丢更新。
4. **stream id 到期前自动换新流**：单个 stream 有效期约 10 分钟，框架在 8.5 分钟时用一条 `finish=True` 的短消息收口旧 id，随后 `generate_req_id("stream")` 生成新 id 继续推送，最终结果落在当时活跃的 id 上，因此任务时长不再受单个 stream 限制。
5. 任务默认不设总时长上限（`WECOM_TASK_TIMEOUT=0` 或 `wecom.task_timeout` 可显式限制）；发送失败记日志并重试，不会误报为完成。
6. 收到 `enter_chat` 用 `reply_welcome` 回欢迎语；收到 `disconnected_event`（被新连接顶替）只记日志并停止重连，避免两个实例互踢。

> 每个机器人同一时间只能保持一条有效长连接；新版在被顶替后不会自动重连，请只运行一个实例，确认另一个实例退出后再重启本服务。

## Agent 上下文管理（参考 FreeHand）

- 工具调用走原生 function calling：`bash` 工具要求 `command` 与 `description` 两个字段，执行结果以 `role: tool` + `tool_call_id` 结构化回传，不再解析文本格式的 Action/Observation。
- 每个任务按文本哈希对应一份 `.bot0/transcripts/<hash>.json`，每轮原子写回，并同步 `.last_good.json` 作为损坏兜底。
- 模型可直接编辑 transcript 来删除、缩短或重组历史；编辑在本轮写回**之前**被采纳（否则本轮写回会覆盖它），框架只接受结构合法且首条为 `system` 的编辑，自动补齐孤儿 `tool_call` 的 `NO_RESULT`，并保留本轮新增消息。
- 每轮追加 `[harness] turn N | context X chars | Y min elapsed` 状态行，让模型自行控制上下文；超限时保头尾、中间摘要，且不会把 `tool` 结果切成孤儿。
- 命令输出中间截断并保留头尾，完整输出写到 `.bot0/outputs/`，工具结果中标注路径。
- LLM 调用按错误类型分层重试：认证/配额/上下文长度等不可重试错误直接放弃，其余最多 3 次退避重试。
- 模型返回空内容且无工具调用时，先追加一条提示消息（不重复发同样的请求）并记录 `finish_reason` 与 reasoning 长度；仍连续 3 次为空才以带 `finish_reason` 的诊断结束任务。

## Docker 运行

项目目录会**绑定挂载**到容器 `/app`，修改宿主机文件会立即在容器内生效；依赖装在 `/opt/venv`，不会被挂载覆盖。

先在仓库根目录编辑 `.env`（模板见 `.env.example`），Compose 会通过 `env_file` 读取它：

```bash
docker compose -f docker/docker-compose.yml up -d --build
docker compose -f docker/docker-compose.yml logs -f
docker compose -f docker/docker-compose.yml down
```

等价的原生命令（用 `--env-file` 传入）：

```bash
docker build -f docker/Dockerfile -t bot0:dev .
docker run -d --name bot0 --restart unless-stopped \
  -v "$PWD":/app \
  --env-file .env \
  bot0:dev
```

镜像基于 `ghcr.io/astral-sh/uv:python3.13-bookworm-slim`，以 `docker/start.sh` 为入口、root 运行，并预装 `curl`、`git`、`procps` 等 Agent 常用命令行工具。

只有 Agent 确实需要突破容器边界（例如管理宿主机 Docker 或挂载设备）时，才考虑 `--privileged` 或挂载 `/var/run/docker.sock`。两者都等价于把宿主机 root 交给 Agent，仅限隔离的研发环境。

## 安全须知

容器内「全权限」+ 可执行任意 bash 命令不是默认推荐配置，请遵守：

1. 只在隔离的开发机或 VM 中运行，不要放在承载生产数据的宿主机上。
2. 除非 Agent 确实需要管理容器，不要挂载 Docker socket；它与宿主机 root 等价。
3. 绑定挂载让 Agent 可写宿主机项目目录，只挂载它真正需要改动的目录。
4. 限制资源：`--memory`、`--cpus`、`--pids-limit`，防止失控任务拖垮宿主机。
5. 无网络需求时使用 `--network none`，否则用防火墙或代理限制出站访问。
6. 不要把宿主机 SSH 私钥、云凭证直接挂进容器，改用短期令牌。
7. **容器内 `.env`、环境变量和绑定挂载的目录对 Agent 完全可读**：模型可自行 `cat .env` 或 `env`，输出会进入日志、LLM 上下文，并可能经企业微信回复外发。请只把可泄露的凭据放进容器，并限制出站网络。
8. 代码内已限制单条命令超时、Agent 最大轮数和输出长度，但这些不是权限边界；危险操作仍需人工确认或审计日志。

## 当前状态

已实现：单文件 function calling Agent + bash 工具 + FreeHand 式持久 transcript / harness 状态行 / 输出落盘 / 分层重试 + 官方 `wecom-aibot-python-sdk` 长连接底座（消息转任务、流式进度刷新、并发隔离）+ 目录映射的 Docker 部署 + 可发布到 PyPI 的单模块包（hatchling，入口命令 `bot0`）。暂无人工确认机制。
