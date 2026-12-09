# vxbot

在 Docker 容器内以**全权限（root）**运行的模块化 Agent 服务：**IM 接入 + 消息总线 + Agent 内核**三层架构，OpenAI 兼容接口 + 原生 function calling + 多 shell 命令工具 + 企业微信智能机器人长连接。

Agent 通过 `bash` 工具执行大模型给出的命令，命令输出以结构化 `tool` 消息回传；模型不再调用工具时即视为完成。容器内的一次错误操作或逃逸可能直接影响宿主机，部署前请阅读末尾的「安全须知」。

## 架构（v0.3.0）

```
vxbot/
├── bus.py               # 消息总线（pyee 风格 on/once/off/emit，async handler）
├── cli.py               # 入口：常驻服务 / --once / init 向导
├── config.py            # config.json 与环境变量 → 统一 Config
├── util.py              # 日志、截断、脱敏
├── agent/
│   ├── core.py          # function calling 主循环、模型调用与分层重试、提示词
│   ├── runner.py        # TaskRunner：消费 im.message，串行/限流/超时执行
│   ├── tools.py         # 命令执行：bash / cmd / powershell
│   └── transcript.py    # 会话持久化、上下文裁剪、tool 配对归一化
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

- `im.message`（`InboundMessage`）：用户消息进 Agent，`msgid` 是关联键；
- `agent.progress` / `agent.result`：进度与最终结果回 IM，由 IM 渲染成流式回复。

换飞书 / 钉钉 / Telegram 时只需实现 `IMAdapter`，Agent 侧零改动。

## 技术栈

- Python 3.13（见 `.python-version`）+ [uv](https://docs.astral.sh/uv/)
- `openai` SDK：兼容 OpenAI 官方及任何 OpenAI-style 接口（如 vLLM、One API 等）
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

# 交互式初始化：绑定大模型与企业微信，写 config.json
uv run vxbot init
```

运行时过程信息（工具调用 / 工具结果）输出到 stderr，最终答案输出到 stdout。停止服务按一次 `Ctrl+C`：取消任务、断开长连接并立即退出。

## CLI

| 命令 | 说明 |
| --- | --- |
| `vxbot init [WORKSPACE]` | 交互式初始化：绑定提供商与模型、扫码创建企微机器人、验证管理员、写 `config.json` |
| `vxbot [--workspace DIR] [--config PATH]` | 常驻服务；`config.json` 优先，缺失时回落环境变量 |
| `vxbot [--workspace DIR] --once "任务"` | 一次性执行任务 |
| `vxbot serve` | 常驻服务的兼容别名（0.3.0 起可省略，等价于不带子命令的 `vxbot`） |
| `vxbot --help` | 帮助 |

`init` 向导流程：读取/创建 `config.json` → 输入 `provider_name` / `base_url` / `api_key`（不回显）并从接口拉取模型列表选择（认证失败会提示重新输入 api_key）→ 企微扫码绑定（终端二维码，5 分钟有效，自动写入 `bot_id` / `secret`）→ 通过长连接识别管理员并在企微回复验证码比对 → 输入机器人名称与 `allow_from` 授权 → 欢迎消息 + 配置落盘。全程可 `Ctrl+C` 取消；瞬时网络故障由 SDK 自动重连，发送失败只记日志不中断。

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
    "state_dir": "/app/.vxbot"
  }
}
```

`provider` 与 `wecom`（`bot_id` / `secret`）为必填，缺失时服务拒绝启动并提示先 `vxbot init`；`agent` 段可选，缺省回落到对应环境变量 / 默认值。`wecom` 段还支持 `ws_url`、`heartbeat`、`reconnect_delay`、`max_concurrency`、`task_timeout`（单任务最长秒数，0 = 不限）。

`allow_from` 控制谁可以命令机器人：`*` 表示所有人（缺省），否则为逗号分隔的 userid 白名单，白名单外的用户收到「没有使用权限」回复。`admin_userid` 仅记录 init 验证通过的管理员。

### 环境变量

本地写进 `.env`（`uv run --env-file .env` 加载），Docker 下由 `docker/docker-compose.yml` 的 `env_file` 注入，变量留空时按默认值处理：

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `OPENAI_API_KEY` | 必填，API Key | 无 |
| `OPENAI_BASE_URL` | 兼容接口的 base URL，例如 `http://127.0.0.1:8000/v1` | 官方 API |
| `OPENAI_MODEL` | 模型名 | `gpt-4o-mini` |
| `OPENAI_TEMPERATURE` | 采样温度 | `0` |
| `AGENT_MAX_STEPS` | Agent 最大轮数（每轮可含多个工具调用） | `1000` |
| `AGENT_SHELL` | 命令执行 shell：`bash` / `cmd` / `powershell` / `auto` | `auto` |
| `BASH_TIMEOUT` | 单条命令超时（秒） | `60` |
| `AGENT_OUTPUT_LIMIT` | 单次工具结果截断字符数 | `8000` |
| `BASH_WORKDIR` | 命令执行工作目录 | 进程当前目录 |
| `AGENT_STATE_DIR` | transcript / 完整输出目录 | `<工作目录>/.vxbot` |
| `WECOM_AIBOT_ID` | 企业微信智能机器人 Bot ID；配置后启用长连接 | 无 |
| `WECOM_AIBOT_SECRET` | 长连接专用 Secret | 无 |
| `WECOM_WS_URL` | 长连接地址 | `wss://openws.work.weixin.qq.com` |
| `WECOM_HEARTBEAT_INTERVAL` | 心跳间隔（秒） | `30` |
| `WECOM_RECONNECT_DELAY` | 断线重连初始延迟（秒，指数退避至 60s） | `5` |
| `WECOM_MAX_CONCURRENCY` | 并行会话上限（`config.json` 的 `wecom.max_concurrency` 优先） | `2` |
| `WECOM_BOT_NAME` | 机器人名称（欢迎语等处使用） | `vxbot` |
| `WECOM_ALLOW_FROM` | 允许使用机器人的 userid，逗号分隔；`*` 表示所有人 | `*` |
| `WECOM_TASK_TIMEOUT` | 单任务最长执行秒数；`0` 不限制 | `0` |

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

## Agent 上下文管理（参考 FreeHand）

- 工具调用走原生 function calling：`bash` 工具要求 `command` 与 `description` 两个字段，执行结果以 `role: tool` + `tool_call_id` 结构化回传。
- 每个任务按文本哈希对应一份 `.vxbot/transcripts/<hash>.json`，每轮原子写回，并同步 `.last_good.json` 作为损坏兜底。
- 模型可直接编辑 transcript 删除、缩短或重组历史；编辑在本轮写回**之前**被采纳，框架只接受结构合法且首条为 `system` 的编辑。
- 裁剪（上下文超限 / LLM 失败压缩）会经 `enforce_tool_pairs` 归一化：丢弃孤儿 `tool` 结果、剥掉无结果的 `tool_calls`，切口绝不拆散配对，避免 API 400。
- 每轮追加 `[harness] turn N | context X chars | Y min elapsed` 状态行；超限时保头尾、中间摘要。
- 空回复会追加提示重试（连续 3 次才以诊断结束）；输出被截断（`finish_reason=length`）会提示从中断处继续，**提示消息用后即弃、不进 transcript**。
- 最终答复末尾附统计尾巴：`已完成，共 N 步，X.X 分钟，tokens: 输入 X.XX 万，缓存 Y.YY 万，输出 Z.ZZ 万`（不写入 transcript）。
- LLM 调用按错误类型分层重试：认证/配额/上下文长度等不可重试错误直接放弃，其余最多 3 次退避重试。

## 测试与检查

```bash
uv run pytest                 # tests/ 全量用例；覆盖率门槛 100%（pytest.ini）
uv run ruff check .           # lint，规则集见 pyproject.toml [tool.ruff.lint]
uv run ruff format --check .  # 格式检查（ruff format . 自动修正）
```

测试不需要网络也不需要 Docker：模型客户端按脚本回放，企微 WS / 扫码 HTTP 全部用假对象，覆盖 Agent 主循环（transcript 编辑采纳、空回复重试、截断续跑、tool 配对归一化）、消息总线、TaskRunner（超时、异常包装）、多 shell 命令执行、配置解析、企微桥接（进度节流、换流、断线重发）与 init 交互。

**覆盖率 100% 约定**：TTY 交互向导、真实 HTTP、长连接生命周期、进程退出等不可单测路径用 `# pragma: no cover` 标注并经 code review 代替测试；其余行必须被用例打到。CI（`.gitea/workflows/ci.yml`）在 push / PR 上跑同样的检查，`main` 分支保护要求 `CI / ci*` 检查通过才能合并。

## 发布（PyPI 包名 `vxbot`）

发布由 Gitea Actions 自动完成，不需要本地 token：

```bash
# 1. 确认 pyproject.toml 的 version 与要发布的版本一致
git tag -a v0.3.0 -m "v0.3.0"
git push origin v0.3.0
```

随后在 Gitea 上基于该 tag **发布 Release**（`release: published`）即触发 `.gitea/workflows/release-publish-pypi.yml`：校验 `tag` 与 `version` 一致（`v0.3.0` 或 `0.3.0` 均可），`python -m build` 后 `twine upload`（需仓库 secret `PYPI_API_TOKEN`）。也可以在 Actions 页面手动 `workflow_dispatch` 触发。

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

镜像基于 `ghcr.io/astral-sh/uv:python3.13-bookworm-slim`，入口 `docker/start.sh`（`python -m vxbot`）、root 运行，预装 `curl`、`git`、`procps` 等 Agent 常用工具。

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

## 当前状态

v0.3.0：IM 接入 / 消息总线 / Agent 三层架构，function calling + bash/cmd/powershell 命令工具 + FreeHand 式持久 transcript（编辑采纳、tool 配对归一化、截断续跑）+ 企微长连接（流式进度、stream 到期换流、发送硬超时与假死重建）+ init 向导 + Docker 部署 + PyPI 发布流水线。暂无人工确认机制。
