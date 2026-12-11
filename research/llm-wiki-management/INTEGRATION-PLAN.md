# vxbot × reasoning-wiki：LLM Wiki 功能整合方案（已审核）

> 日期：2026-12-11 · 状态：**已审核通过，待实施** · 依据：本地 `E:\quantdata\projects\reasoning-wiki` 代码与文档、Karpathy `llm-wiki.md` gist 及社区实践、vxbot 现有代码
>
> 本方案只做设计，不改动任何现有代码。审核通过后按第 6 节分阶段实施。

---

## 1. 目标与范围

在 vxbot 中增加一套 LLM Wiki 知识库管理能力：让 Agent 把跨会话有价值的事实、决策、教训、实体、用户画像、技能，以结构化 Markdown 文件的形式持续沉淀、检索和维护，解决现有 `memory.md` 只按任务 hash 隔离、跨任务知识无法积累的问题。

**做**：OKF 式一概念一文件的目录结构 + frontmatter 规范 + `index.md`/`log.md` 导航 + ingest/query/lint/wiki_graph 四个 agent 工具 + `graph.json` 关系图 + 对应 CLI。

**不做**：WebArena 轨迹摄取管线、vis.js HTML 图谱、reasoning-wiki 特有的 Strategy/success_rate 类型体系、embedding 混合检索（留待后续迭代）、多用户/远程 MCP/权限体系。

**核心原则**：**移植而非依赖**。reasoning-wiki 的 `prototype/`、`reference/` 是远端只读快照（在 `api.vxquant.com`，改动需确认，见其 `AGENTS.md:53-76`），不能作为 vxbot 的依赖；只搬纯逻辑函数与规范文档。

---

## 2. 现状与依据

### 2.1 vxbot 的扩展点

| 位置 | 现状 |
|---|---|
| `vxbot/agent/pai.py:195-209` | `build_agent()` 构造 Agent，`capabilities=[CompactionThreshold, VxHarness]` |
| `vxbot/agent/pai.py:211-249` | 唯一工具 `@agent.tool async def bash(ctx, command, description)` |
| `vxbot/agent/pai.py:176-193` | `build_instructions()` 内含 `memory_clause`（`:177-183`），记忆机制全靠提示词约定 |
| `vxbot/agent/pai.py:151-155` | `compact_history()` 把 `memory.md` 通过 `make_compaction_result(extra=mem)` 注入 |
| `vxbot/agent/session.py:50-52,68-88` | `task_key` 取任务文本 hash 前 12 位；`memory_path = <state>/memory/<hash>.md`；`read_memory` / `memory_message` |
| `vxbot/agent/core.py:109-112` | `run_agent()` 串起 memory_path → AgentDeps → build_agent → SQLiteConversationStore |
| `vxbot/bot_cli.py:18-29,110-136` | CLI 的 USAGE 与 `main()` 命令分支 |
| `vxbot/config.py:16-45` | frozen `Config`，两个装载入口 `load_config():65-103` / `config_from_config_json():123-204` |
| `pytest.ini:6` | `--cov=vxbot --cov-fail-under=100 --timeout=60` |

结论：新增 `@agent.tool` 是最小侵入路径，`core.py` 和 `session.py` 可以完全不动。

### 2.2 reasoning-wiki 可复用资产

| 来源文件 | 可复用内容 | 移植方式 |
|---|---|---|
| `prototype/reasoning-bank-skill/tools/okf.py`（341 行） | 11 个纯函数：frontmatter 解析/生成、wikipath 解析、页面扫描、链接提取、信任分级、日志追加、单页校验、敏感信息正则 | 搬到 `vxbot/agent/wiki.py`，删掉 trading-wiki 的 daily/news/trade 类型 |
| `prototype/reasoning-bank-skill/tools/lint.py`（165 行） | `run_lint()` 体检框架：单页校验 → index 对账 → 断链 → 过期/矛盾/稀疏/空页 | 移植为 `wiki_lint()`，加结构化返回与锁 |
| `prototype/reasoning-bank-skill/tools/health.py` | `check_index_sync` / `check_log_coverage` / `check_stale_strategies` | 合并进 lint |
| `prototype/reasoning-bank-skill/tools/build_graph.py:65-174` | `build_graph()` 节点/边构建 + `graph.json` 输出（约 110 行） | 裁剪后移植，跳过 `_infer_edges` 的 success/failure 逻辑与 HTML 生成 |
| `docs/04-数据模型与OKF规范.md` | frontmatter schema、信任分级、生命周期、目录规范 | 作为 vxbot schema 文档的设计依据 |
| `docs/06-设计评审与演进路线.md` | 33 个问题清单，8 个 P0，明确哪些已修哪些仍缺 | 作为避坑清单（见第 7 节） |
| `AGENTS.md:99-142` | 写入规范、自动沉淀触发条件 | 改成 vxbot 的 `wiki/SCHEMA.md` |

### 2.3 关键取舍：保留什么、改写什么、丢弃什么

| 保留 | 改写 | 丢弃 |
|---|---|---|
| 一概念一文件、YAML 安全生成、原子写入 | 类型体系：Strategy/Scenario/Concept → 事实/决策/教训/实体/用户画像/技能 | `strategy_type` / `success_rate` / `model_used` |
| 来源追溯 `sources[]`、信任三级、`stale_after` | 目录：`strategies/` → `facts/` `decisions/` `lessons/` `entities/`（含用户画像）`skills/` | success vs failure 矛盾判定（中文误报率高） |
| `index.md` / `log.md` / frontmatter 校验 / 敏感信息正则 | 并发：文件锁 → 进程内锁（vxbot 单进程） | vis.js `graph.html`、TYPE_COLORS |
| graph 的确定性边 + `orphans` 统计 | graph 放最后迭代，先不接 agent 工具 | WebArena 轨迹、远程 MCP、多租户（仅设计稿） |

---

## 3. 数据模型（vxbot OKF）

### 3.1 目录结构

```
<state_dir>/wiki/                 # 默认 .vxbot/wiki/
├── SCHEMA.md                     # 写入规范（agent 的 schema 文件）
├── index.md                      # 全局目录，五张表（用户画像并入实体表）
├── log.md                        # append-only 操作日志
├── facts/                        # 事实：稳定的客观信息
├── decisions/                    # 决策：做过什么选择、为什么
├── lessons/                      # 教训：踩过的坑、可复用做法
├── entities/                     # 实体：人/项目/系统/概念/用户画像（user_profile 归入此目录）
├── skills/                       # 技能：可复用的操作流程、工具用法、方法论
├── raw/                          # 不可变原始资料（可选）
└── graph.json                    # 关系图（第一阶段生成）
```

命名：`{type}_{slug}.md`，如 `facts_fred-vintage.md`。slug 用 `okf.slugify()`（`okf.py:129`）。

### 3.2 frontmatter schema

```yaml
---
type: fact                        # fact | decision | lesson | entity | user_profile | skill
title: "FRED 数据要用 vintage 接口"
description: "实时接口会回补数据，历史回测必须用 vintage。"
tags: [data-source, fred, backtest]
sources:
  - id: task_047
    resource: "raw/trajectory-047/"
    title: "原任务轨迹"
generated:
  by: "agent/vxbot"
  at: "2026-12-11T10:30:00Z"
verified:
  - { by: "human:vex1023", at: "2026-12-11T11:00:00Z" }
status: stable                    # stable | deprecated
stale_after: "2027-03-11"         # 默认 today + 90 天
superseded_by: ""                 # 新条目替代旧条目时填旧 id
---

## Trigger Conditions
（何时适用）

## Actions
（具体做法）

## Relationships
- **Complementary**: [[facts_fred-vintage]]

## Source
（溯源说明）
```

正文固定四个英文小节标题，与 `docs/04:81` 一致。信任分级沿用 `okf.trust_tier_of()`（`okf.py:199`）：`human:` 前缀 = human-reviewed，有 `verified` = machine-confirmed，否则 unverified。

### 3.3 与现有 memory.md 的关系

**保留 `memory.md` 不动，wiki 另起目录。** 理由：

- `memory.md` 是**任务级短期记忆**（按 task hash 隔离，裁剪时注入），wiki 是**跨任务长期知识**，职责不同
- 不动 `session.py:64-88` 和 `pai.py:151-155`，改动面控制在新文件里，风险最低
- 两者可共存：wiki 的 `SCHEMA.md` 可以在 `memory_clause` 里追加一句指引，让模型知道何时写 wiki

---

## 4. 模块与接口设计

### 4.1 `vxbot/agent/wiki.py`（新增，纯函数层）

移植 `okf.py` 的 11 个函数，改用 vxbot 的类型常量：

```python
WIKI_TYPES = ("fact", "decision", "lesson", "entity", "user_profile", "skill")
TYPE_DIRS = {"fact": "facts", "decision": "decisions",
             "lesson": "lessons", "entity": "entities",
             "user_profile": "entities", "skill": "skills"}  # 用户画像归入 entities/

def parse_frontmatter(text) -> dict | None         # okf.py:80
def split_frontmatter(text) -> tuple[dict|None,str] # okf.py:95
def render_frontmatter(fields) -> str              # okf.py:103
def normalize_type(raw) -> str                     # okf.py:112
def slugify(title) -> str                          # okf.py:129
def page_id(path, bundle) -> str                   # okf.py:134
def is_followable(v) -> bool                       # okf.py:141
def resolve(value, base_dir, bundle) -> Path|None  # okf.py:148
def iter_pages(bundle)                             # okf.py:179
def extract_links(text) -> list[tuple[str,str]]    # okf.py:192
def trust_tier_of(fm) -> str                       # okf.py:199
def append_log(bundle, action, text) -> None       # okf.py:213
def check_page(path, fm, text, bundle) -> (list,list) # okf.py:238
```

新增 vxbot 专属函数：

```python
def wiki_root(cfg) -> Path                         # cfg.state_dir / "wiki"
def atomic_write(path, text) -> None               # 写 .md.tmp → os.replace 原子替换
def write_page(bundle, type, title, ...) -> Path   # 含查重 + 更新 index/log
def rebuild_index(bundle) -> None                  # 五张表（user_profile 并入实体表）
def run_lint(bundle) -> dict                       # 移植 lint.py:22，返回结构化报告
def build_graph(bundle) -> dict                    # 第一阶段，移植 build_graph.py:65
```

**写入纪律（审核决策 #5）**：所有文件写入——页面、`index.md`、`log.md`、`graph.json`——统一走 `atomic_write()`：先写同目录 `.tmp` 文件，再用 `os.replace()` 原子替换目标。禁止原地覆写或 `open(path, "w")` 直接截写；`log.md` 的 append 也实现为"读旧内容 + 追加 + 原子替换"，避免并发读到半行。

**并发控制**：vxbot 的多 chat 并行是同一进程内的 asyncio 任务（`runner.py:32-55`），用进程内 `threading.Lock` 串行化整个"改页面 → 改 index → 改 log → 改 graph"事务；CLI 与运行时同时写的场景先约定"不同时进行"，后续再上跨进程文件锁。

### 4.2 四个 agent 工具（注册在 `pai.py:build_agent` 内）

| 工具 | 签名 | 返回 |
|---|---|---|
| `wiki_ingest` | `(ctx, title: str, content: str, source: str, tags: list[str], type: str = "lesson")` | 写入路径 + 查重结果 + 更新的页面列表 + index/log 同步状态 |
| `wiki_query` | `(ctx, question: str, top_k: int = 5)` | 带引用的回答 + 命中页面 id；高价值答案回填提示 |
| `wiki_lint` | `(ctx,)` | 结构化报告：ERROR/WARN 列表、孤儿页、断链、过期页、矛盾候选 |
| `wiki_graph` | `(ctx, refresh: bool = True)` | 重建 `graph.json`，返回节点数/边数/推断边数/orphans 统计 |

要点：

- `wiki_ingest` 必须幂等：同 tags+title 命中则更新而非新建（参考 `auto_capture.py:348-378`），避免重复沉淀
- `wiki_query` 的一路结果要**回填**——但回填由模型用 `wiki_ingest` 显式完成，工具本身不自动写，避免不可控副作用
- `wiki_lint` 的确定性问题（断链/孤儿页/schema 错误）为 ERROR，启发式问题（矛盾/稀疏/过期）为 WARN，沿用 `lint.py:6` 的分级
- `wiki_graph` 由 agent 显式调用（审核决策 #3），不再由 lint 隐式触发；`wiki_lint` 只读 `graph.json` 的 orphans 字段
- 四个工具都走 `async def`，内部文件操作用 `asyncio.to_thread`（与 bash 工具 `:235` 一致）

### 4.3 CLI（`bot_cli.py`）

新增四个命令，仿现有 `cmd_session_*`（`:57-107`）：

```
bot-cli wiki-init [--workspace DIR]               # 创建 wiki/ 目录 + SCHEMA.md + 空 index/log
bot-cli wiki-ingest <file> [--type lesson]         # 从文件沉淀一条知识
bot-cli wiki-lint [--workspace DIR]                # 输出体检报告
bot-cli wiki-graph [--workspace DIR]               # 重建 graph.json 并打印统计
```

### 4.4 配置（`config.py`）

新增 4 个字段，两处装载入口都要补：

```python
wiki_enabled: bool = False
wiki_dir: str = ""                    # 空则用 state_dir/wiki
wiki_stale_days: int = 90
wiki_min_trust: str = "unverified"
```

同步更新 `.env.example` 和 `README.md` 的配置说明。

### 4.5 graph 层（第一阶段实施，审核决策 #4）

移植 `build_graph.py:65-174` 的 `build_graph()`，裁剪如下：

- 保留：`concept`/`asset`/`missing` 三类节点；`link`/`sources`/`superseded_by` 确定性边；`orphans` 统计
- 保留：`inferred` 边的 COMPLEMENT 判定（共享 tag），但 confidence 下调
- 丢弃：`_infer_edges` 的 success/failure → CONTRADICT（`:49-61`）、`generate_graph_html`（`:208-280`）、`TYPE_COLORS`（`:188-205`）
- 触发：`wiki_graph` 工具显式重建；`wiki_lint` 读取已有 `graph.json` 的 orphans 字段做孤儿页统计（graph 不存在时跳过，不隐式生成）
- 写入：`build_graph()` 产出的 dict 也走 `atomic_write()` 生成 `graph.json`

---

## 5. 改动量估算

| 阶段 | 新增文件 | 修改文件 | 主代码行数 | 测试行数 |
|---|---|---|---|---|
| 纯函数层 + 测试（含 graph） | `vxbot/agent/wiki.py`、`tests/test_wiki.py` | — | 350–420 | 240–310 |
| 四工具注册 + CLI + 配置 | — | `pai.py`、`bot_cli.py`、`config.py`、`.env.example`、`README.md` | 140–170 | 90–130 |
| **合计** | **2 新增** | **5 修改 + 2 文档** | **490–590** | **330–440** |

不含：embedding 检索层（如需再加 400–550 行主代码 + 25–30 个依赖，且 sqlite-vec 扩展在 CPython Docker 中未必可用，见 `research/fastembed-vs-sqlite-vec/REPORT.md`）。

---

## 6. 分阶段落地

| 阶段 | 内容 | 验收标准 |
|---|---|---|
| 0 · 骨架 | 移植 `wiki.py` 纯函数层 + graph 生成 + 100% 覆盖测试 | `pytest` 全绿，`--cov-fail-under=100` 通过；`build_graph()` 能产出合法 `graph.json` |
| 1 · 可用 | 注册四个工具（含 `wiki_graph`）+ CLI 四命令 + config | 用 `TestModel` 跑通四个工具调用回路；CLI 四命令可用 |
| 2 · 验证 | 真实任务跑 ingest/query/lint/graph 各 3 次 | 检查 index/log 一致性、查重是否生效、lint 与 graph 的孤儿页统计一致 |
| 3 · 检索增强（可选） | fastembed + NumPy 余弦 / FTS5 RRF | 单独评估，不阻塞前三阶段（审核决策 #7：本期不含 embedding） |

---

## 7. 必须规避的坑（来自 `docs/06`）

| 坑 | 原文位置 | vxbot 的应对 |
|---|---|---|
| YAML f-string 拼接 | P0#1 | 用 `render_frontmatter()` + PyYAML |
| 一个 task 多策略打包 | P0#4 | 一概念一文件，`write_page()` 强制单条 |
| 并发写 index/log/graph 无锁 | P0#5（仍缺） | `threading.Lock` 串行化整个写入事务；所有写入统一 `atomic_write()` 原子替换（审核决策 #5） |
| 向量精排占位 | P0#7（仍缺） | 本期不做向量；query 先靠 index.md + FTS5（审核决策 #7） |
| 矛盾检测 O(n²) | P1#14 | lint 的矛盾候选限制在共享 tag 的页面对，不全局两两比较 |
| `stale_after` 固定 90 天 | P1#13 | 做成 `wiki_stale_days` 配置 |
| 无测试 | `docs/06:59` | vxbot 强制 100% 覆盖，先写测试再写逻辑 |
| SQLite 原型有 bug | `docs/04:174-184` | 不复用 `reasoning_wiki_db.py` |

---

## 8. 审核结论（2026-12-11 已确认）

| # | 决策点 | 结论 |
|---|---|---|
| 1 | 类型体系 | `fact / decision / lesson / entity / user_profile / skill` 六类；**user_profile 归入 `entities/` 目录**，不单列 profiles/（标注意见） |
| 2 | memory.md 共存 | 保留现有 `memory.md` 不动，wiki 另起目录；**后续再移除** memory.md |
| 3 | 工具数量 | 在 ingest/query/lint 之外**增加 `wiki_graph`**，共四个 agent 工具 |
| 4 | graph 时机 | **第一阶段就实施**，与纯函数层同步交付 |
| 5 | 并发策略 | 同进程 `threading.Lock`；CLI 与运行时不同时写；**所有写入统一 `os.replace()` 原子替换** |
| 6 | 信任分级 | 沿用三级：unverified / machine-confirmed / human-reviewed |
| 7 | embedding | **本期完全不含 embedding**，query 先靠 index.md + FTS5 |
| 8 | 目录归属 | `<state_dir>/wiki/`（即 `.vxbot/wiki/`） |

状态：**已审核通过**，可按第 6 节分阶段实施。

---

## 附：证据索引

- vxbot：`vxbot/agent/pai.py:176-249`、`vxbot/agent/session.py:50-88`、`vxbot/agent/core.py:101-124`、`vxbot/bot_cli.py:18-136`、`vxbot/config.py:16-45`、`pytest.ini:6`
- reasoning-wiki：`AGENTS.md:9-12,53-76,82-110,191-212`、`docs/04-数据模型与OKF规范.md:5-107,128-184`、`docs/06-设计评审与演进路线.md:19-61`
- 可复用代码：`prototype/reasoning-bank-skill/tools/okf.py:66-341`、`lint.py:22-165`、`health.py:17-212`、`build_graph.py:22-280`
- 社区参照：`research/llm-wiki-management/REPORT.md`、`research/fastembed-vs-sqlite-vec/REPORT.md`
