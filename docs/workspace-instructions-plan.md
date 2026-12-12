# vxbot 方案：自动加载 workspace 的 AGENTS.md 到上下文

> 状态：**已实施**（v0.6.1，2026-12-13）。

## 1. 目标

让 vxbot 在每次任务开始时，自动把 workspace 下的指令文件（`AGENTS.md`）纳入模型上下文，使「工作区约定」像 OpenCode 那样成为 Agent 的持续指引，而不是靠模型碰巧用 `read_file` 去读。

## 2. 现状

- vxbot 的 system prompt 完全由 `pai.py:build_instructions()` 硬编码生成，唯一自动注入的外部内容是 `memory/index.md` 前 300 行（`ProcessHistory`）。
- 代码中没有任何读取 `AGENTS.md` / `agents.md` 的逻辑（只有 `research/` 调研文档提到过业界做法）。
- 实际 workspace（`<state_dir>` 同级、`cfg.workdir`）下存在 `AGENTS.md`（约 3 KB），但 vxbot 运行时不读它。
- 用户口头说的是小写 `agents.md`，磁盘上实际是大写 `AGENTS.md`——Linux 大小写敏感，需要显式定义查找规则。

## 3. 设计

### 3.1 文件名与查找顺序

只读取 `cfg.workdir`（即 `--workspace DIR` 或 `BASH_WORKDIR`，默认进程 cwd）根目录下**严格大写**的 `AGENTS.md`。不读小写 `agents.md`、不读 `CLAUDE.md`，不向上递归、不扫描子目录。

### 3.2 注入位置：拼进 system prompt

与 `memory/index.md`（走 `ProcessHistory`、user 角色、每轮可变）不同，AGENTS.md 是**指令**，走 system prompt：

- 在 `build_instructions()` 里读取文件内容，作为一段附加在 memory_clause 之后、结束信号之前：

```text
## 工作区指令（来自 AGENTS.md）
<文件内容>
以上为工作区提供的指令；与用户当前任务冲突时，以用户当前任务为准。
```

理由：
- 指令放 system 角色语义更正确；
- 位置固定，不随每轮变化，保护 prompt cache；
- 不需要每轮读磁盘。

`build_agent()` 每次 `run_agent()` 都会重新构造，所以每启动一个新任务就重新读一次文件——长任务执行过程中修改 AGENTS.md 不会即时生效，可接受。

### 3.3 上限与安全

- **不设上限**：整个文件完整读取并注入。
- **不存在/不可读/空文件**：静默跳过，不影响启动。
- **内容定性**：属于 workspace 提供的指令，但**不是用户当前任务**；明确标注冲突时以用户任务为准。
- **安全**：AGENTS.md 内容虽然进入 system 角色，但 Agent 本来就有 root shell，不构成权限提升；仍需避免在文件里写密钥（README 说明）。

### 3.4 配置

不加任何配置项：文件名写死为 `AGENTS.md`，无条件自动读取。

## 4. 改动清单

| 文件 | 改动 |
|---|---|
| `vxbot/agent/pai.py` | `build_instructions()` 增加 `workdir` 参数与 `load_workspace_instructions()`；读取并拼接指令段；`build_agent()` 传入 `cfg.workdir` |
| `tests/test_vxbot.py` | 新增：命中 `AGENTS.md` / 小写 `agents.md` / `CLAUDE.md`、不存在时跳过、超长截断、自定义路径、system prompt 内容断言 |
| `README.md` | 说明 workspace 指令自动加载、查找顺序、长度上限、配置项 |
| `.env.example` | 增加 `AGENT_INSTRUCTIONS_FILE` 注释行 |

## 5. 边界与兼容

- 文件名严格匹配大写 `AGENTS.md`，小写 `agents.md` 不识别。
- 符号链接：按普通文件读取，不额外跟踪。
- 编码：UTF-8，解码失败时跳过并记 warning。
- 旧行为兼容：原来靠模型主动 `read_file` 读 AGENTS.md 的流程不受影响（文件没变，只是现在自动进上下文）。
- 与 memory/index.md 注入的区别：一个是 system 指令（稳定、每任务读一次），一个是 user 记忆数据（每轮检查、可变），两者独立。

## 6. 验收

- 在 workspace 放 `AGENTS.md`，`--once` 任务的 system prompt 里出现其内容，且带「工作区指令」标记。
- 改为只放 `agents.md` 或 `CLAUDE.md` 仍能加载；三者都存在时只取优先级最高的一个。
- 删除文件后启动不报错；超长文件被截断且提示完整路径。
- 既有 188 个用例（新增用例后）全过，覆盖率 100%，ruff 通过。

## 7. 审批结果（2026-12-13 已确认）

1. 只读严格的 `AGENTS.md`，不支持任何 fallback。
2. 整个文件完整读取，不设上限。
3. 不加任何配置项，自动读取。
4. 并入当前未 push 的 v0.6.1 提交（amend）。
