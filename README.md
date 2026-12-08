# bot0

在 Docker 容器内以**全权限（root）**运行的单文件 Agent：OpenAI 兼容接口 + ReAct 循环 + `bash` 工具 + `GOAL.md` 目标守护。

Agent 通过 `Thought / Action / Action Input / Observation` 循环调用大模型，由模型决定执行哪条 shell 命令，直到给出 `Final Answer`。随后自动读取 `GOAL.md` 核验目标，达成后每分钟复查一次，发现新目标就继续执行。容器内的一次错误操作或逃逸可能直接影响宿主机，部署前请阅读末尾的「安全须知」。

## 技术栈

- Python 3.13（见 `.python-version`）
- [uv](https://docs.astral.sh/uv/) 管理依赖与虚拟环境
- `openai` SDK：兼容 OpenAI 官方及任何 OpenAI-style 接口（如 vLLM、One API 等）
- ReAct Agent + `bash` 工具 + 目标守护，全部实现在 `bot0.py` 一个文件中
- `websockets`：企业微信智能机器人长连接（WebSocket）接入
- `[tool.uv] python-preference = "system"`：优先使用镜像自带的 Python，避免容器里再下载一份解释器

## 快速开始

```bash
uv sync
cp .env.example .env   # 然后编辑 .env，填入真实 Key 和接口地址

# 守护模式：从 GOAL.md 读取目标并持续检查（默认）
uv run --env-file .env python bot0.py

# 守护模式，但先执行一个指定任务
uv run --env-file .env python bot0.py "列出当前目录的文件"

# 单次模式：跑完就退出，不进入目标守护
uv run --env-file .env python bot0.py --once "列出当前目录的文件"

# 仅运行企业微信长连接（不启动 GOAL 守护）
uv run --env-file .env python bot0.py --wecom-only

# 仅运行 GOAL 守护（禁用企业微信）
uv run --env-file .env python bot0.py --no-wecom
```

运行时过程信息（Thought / Action / Observation / 核验结果）输出到 stderr，最终答案输出到 stdout。

依赖管理：

```bash
uv add <package>          # 添加运行依赖
uv add --dev <package>    # 添加开发依赖
uv lock --upgrade         # 更新锁文件
```

## GOAL.md 目标守护

1. 每轮 ReAct 任务结束后，读取 `bot0.py` 同目录下的 `GOAL.md`。
2. 调用模型核验目标是否达成（输出 `ACHIEVED: yes|no` 及理由）。
3. 未达成：把核验反馈带进下一轮，继续执行同一目标。
4. 已达成：休眠 `GOAL_CHECK_INTERVAL` 秒（默认 60）后重新读取 `GOAL.md`；内容没变就继续休眠，内容变化即视为**新目标**，开始执行。

因此只需要修改 `GOAL.md`，无需重启容器。`Ctrl+C` 可手动停止守护。

## 项目结构

```
bot0/
├── bot0.py               # Agent 全部逻辑：OpenAI 兼容 provider + ReAct + bash + 目标守护
├── GOAL.md               # 当前目标；修改本文件即下达新目标
├── start.sh              # Docker 入口，exec python bot0.py "$@"
├── pyproject.toml        # 项目元数据与依赖（package = false，单文件脚本）
├── .python-version       # 固定 Python 3.13
├── uv.lock               # 依赖锁文件
├── Dockerfile            # 镜像定义（venv 在 /opt/venv，避免被 /app 挂载覆盖）
├── docker-compose.yml    # 目录映射 + 环境变量的启动配置
├── .env.example          # 环境变量模板（提交到 git）
├── .env                  # 实际取值，已 gitignore
├── .gitignore
└── README.md
```

## 配置

全部通过环境变量传入；本地可写进 `.env`（用 `uv run --env-file .env` 加载），Docker Compose 会自动读取项目目录下的 `.env`：

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `OPENAI_API_KEY` | 必填，API Key | 无 |
| `OPENAI_BASE_URL` | 兼容接口的 base URL，例如 `http://127.0.0.1:8000/v1` | 官方 API |
| `OPENAI_MODEL` | 模型名 | `gpt-4o-mini` |
| `OPENAI_TEMPERATURE` | 采样温度 | `0` |
| `AGENT_MAX_STEPS` | ReAct 最大轮数 | `20` |
| `BASH_TIMEOUT` | 单条命令超时（秒） | `60` |
| `AGENT_OUTPUT_LIMIT` | 单次 Observation 截断字符数 | `8000` |
| `BASH_WORKDIR` | 命令执行工作目录 | 进程当前目录 |
| `GOAL_CHECK_INTERVAL` | 目标达成后的复查间隔（秒） | `60` |
| `WECOM_AIBOT_ID` | 企业微信智能机器人 Bot ID；配置后自动启用长连接 | 无 |
| `WECOM_AIBOT_SECRET` | 长连接专用 Secret | 无 |
| `WECOM_WS_URL` | 长连接地址 | `wss://openws.work.weixin.qq.com` |
| `WECOM_HEARTBEAT_INTERVAL` | 心跳间隔（秒） | `30` |
| `WECOM_RECONNECT_DELAY` | 断线重连初始延迟（秒，指数退避至 60s） | `5` |
| `WECOM_TOKEN_CACHE` | OpenAPI Token 缓存文件 | `.wecom_token.json` |

API Key 等敏感信息不要写进代码或提交到仓库；本地可用 shell 环境或 `--env-file` 传入。

## 企业微信智能机器人长连接接入

在企业微信管理后台创建智能机器人，开启 **API 模式 → 长连接**，复制 Bot ID 与 Secret 写入 `.env`：

```env
WECOM_AIBOT_ID=wwxxxxxxxxxxxxxxxx
WECOM_AIBOT_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

默认启动（`uv run --env-file .env python bot0.py`）会**同时**运行 GOAL 守护和企业微信长连接；
也可用 `--wecom-only` 只跑长连接。启动流程：

1. 连接 `wss://openws.work.weixin.qq.com`，发送 `aibot_subscribe`（`bot_id` + `secret`）完成身份校验。
2. 每 30 秒发送 `ping` 心跳；断线后按 5s → 10s → … → 60s 指数退避自动重连。
3. 收到 `aibot_msg_callback`（text / mixed / voice 中的文本）后，把消息连同会话信息交给 ReAct Agent 执行。
4. 通过同一连接的 `aibot_respond_msg` 以流式消息回复：先推送「已收到任务，正在执行…」（`finish=false`），
   Agent 完成后用相同 `req_id` 与 `stream.id` 推送最终结果（`finish=true`）。
5. 收到 `enter_chat` 事件时通过 `aibot_respond_welcome_msg` 回复欢迎语；按 `msgid` 排重避免重复执行。

### Token 缓存与刷新

OpenAPI 调用凭证通过 `POST https://qyapi.weixin.qq.com/cgi-bin/aibot/get_token` 获取，
签名 `lower_hex(sha256(secret + bot_id + time + nonce))`。`WeComTokenManager` 会：

- 启动时预热 Token，并缓存到 `.wecom_token.json`（权限 0600，已加入 `.gitignore`）；
- 有效期内直接复用，提前 5 分钟刷新，避免频繁调用触发限频；
- 请求失败或 `errcode != 0` 时抛错并在下次调用强制重新获取；
- 日志中不打印 Secret 或完整 Token。

> 每个机器人同一时间只能保持一条有效长连接：新连接订阅成功会踢掉旧连接，请避免重复启动多个实例。

## Docker 运行

项目目录会**绑定挂载**到容器 `/app`，修改宿主机文件会立即在容器内生效；依赖装在 `/opt/venv`，不会被挂载覆盖。

先在项目目录编辑 `.env`（模板见 `.env.example`），然后 Compose 会自动读取它：

```bash
docker compose up -d --build
docker compose logs -f
docker compose down
```

等价的原生命令（用 `--env-file` 传入）：

```bash
docker build -t bot0:dev .
docker run -d --name bot0 --restart unless-stopped \
  -v "$PWD":/app \
  --env-file .env \
  bot0:dev
```

镜像基于 `ghcr.io/astral-sh/uv:python3.13-bookworm-slim`，以 `start.sh` 为入口、root 运行，并预装 `curl`、`git`、`procps` 等 Agent 常用命令行工具。

只有 Agent 确实需要突破容器边界（例如管理宿主机 Docker 或挂载设备）时，才考虑 `--privileged` 或挂载 `/var/run/docker.sock`。两者都等价于把宿主机 root 交给 Agent，仅限隔离的研发环境。

## 安全须知

容器内「全权限」+ 可执行任意 bash 命令不是默认推荐配置，请遵守：

1. 只在隔离的开发机或 VM 中运行，不要放在承载生产数据的宿主机上。
2. 除非 Agent 确实需要管理容器，不要挂载 Docker socket；它与宿主机 root 等价。
3. 绑定挂载让 Agent 可写宿主机项目目录，只挂载它真正需要改动的目录。
4. 限制资源：`--memory`、`--cpus`、`--pids-limit`，防止失控任务拖垮宿主机。
5. 无网络需求时使用 `--network none`，否则用防火墙或代理限制出站访问。
6. 不要把宿主机 SSH 私钥、云凭证直接挂进容器，改用短期令牌。
7. 代码内已限制单条命令超时、ReAct 最大轮数和输出长度，但这些不是权限边界；危险操作仍需人工确认或审计日志。

## 当前状态

已实现：单文件 ReAct Agent + bash 工具 + `GOAL.md` 目标守护 + 企业微信智能机器人长连接（消息转任务、流式回复、心跳重连、Token 缓存刷新）+ 目录映射的 Docker 部署。暂无人工确认机制。
