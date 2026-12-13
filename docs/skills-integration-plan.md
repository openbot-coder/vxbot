# 方案：Skills 整合进 vxbot `memory/skills`（扁平化 wiki 形态）

> 状态：**已实施**（2026-12-14，本地新提交；未发版）。

## 1. 参考：skill-creator 与 OpenCode Skills

本机 `~/.codebuddy/skills-marketplace/skills/skill-creator/`（deer-flow/octop 内置版同款）与 OpenCode 官方文档一致：

- skill = 可复用的操作手册，标准形态是目录 `<name>/SKILL.md`（frontmatter `name` + `description`，description 写清「何时用」），可带 `scripts/`（代码）、`references/`（按需读文档）、`assets/`（素材）
- **渐进披露**：metadata 常驻上下文 → SKILL.md 正文触发时才加载 → 附属资源按需读
- OpenCode 用「广告 ID+description → 模型调 `skill` 工具取正文」实现惰性加载

## 2. 用户决定：扁平化 + 按 memory wiki 规则入库

不采用 `<name>/SKILL.md` 的目录嵌套，改为将所有 skill **按 memory wiki 规则**统一入库，资源目录共用：

```
memory/skills/
├── <name>.md          ← skill 主文档（单文件，wiki 规则：frontmatter + 四小节）
├── scripts/           ← 所有 skill 的可执行脚本共用
├── references/        ← 所有 skill 的参考文档共用
└── assets/            ← 所有 skill 的素材共用
```

要点：
- **一个 skill = 一个 `memory/skills/<name>.md`**，与 fact/decision/lesson/entity/skill 其它五类条目一样走 `write_page`，frontmatter 用 wiki 原生字段（`type: skill` / `title` / `description` / `tags` / `sources` / `generated` + 可选 `verified` / `stale_after`），正文用固定四小节 `## Trigger Conditions / ## Actions / ## Relationships / ## Source`
- **三类资源目录共用**，不按 skill 分目录；skill 主文档在 `## Source` / `## Actions` 里用相对路径引用 `scripts/xxx`、`references/xxx`、`assets/xxx`
- 因此**没有双格式问题**：写入、召回、信任分级、index 同步全部复用现有 wiki 基础设施，skill 只是 `t="skill"` 的一类条目
- 彻底放弃「vxbot 完全兼容 OpenCode `<name>/SKILL.md` 目录形态」的设想——改为 vxbot 自有扁平格式

## 3. 整合方案

目标：在现有 wiki 的 skill 条目之上，增加「描述广告 + 按需加载正文 + 资源路径提示」语义。

### 3.1 写入侧

沿用 `write_page(t="skill")` 生成 `memory/skills/<name>.md`，在 `SCHEMA.md` 补充 skill 专门写法：
- `description` 必填且写成「何时使用」（触发条件），这是模型决定加载的依据
- `## Trigger Conditions`：什么场景用；`## Actions`：编号步骤，每步模型可直接执行（含对 `scripts/` `references/` 的相对路径引用）
- 资源落盘：`write_page` 或配套工具支持把脚本/参考/素材分别写入 `memory/skills/scripts|references|assets/`

### 3.2 广告阶段（并入 memory/index.md，不进 system prompt）

skill 的 ID + description 作为「技能」一类，由 `rebuild_index()` 直接写进 `memory/index.md` 的 `## 技能` 分组。每轮 index.md 前 500 行注入上下文时，skill 广告随之进入——**不在 system prompt 里额外列出**。

- 实现：`rebuild_index()` 已按 `INDEX_GROUPS` 输出 skill 类条目；每个 skill 的 `description` 写清「何时用」即可
- `list_skills()` 仅作 `use_skill` / `recall` 的内部辅助，不进 system prompt
- `build_instructions()` 保持现状，不改

### 3.3 加载阶段（新增 `use_skill` 工具）

`build_agent` 注册工具 `use_skill(id)`：
- 校验 ID（kebab-case，防穿越：只允许 `skills/<id>.md`，拒绝 `..`/绝对路径）
- 读取 `<id>.md`，返回去 frontmatter 的正文（`## Trigger Conditions / ## Actions / ## Relationships / ## Source` 全文）
- 附带资源路径提示：`scripts/` `references/` `assets/` 下与该 skill 相关的文件路径（按文件名含 `<id>` 前缀匹配，各取若干）
- 信任过滤：低于 `wiki_min_trust` 的 skill 拒绝加载
- 密钥扫描：`SECRET_PATTERNS` 命中则拒绝加载并告警

### 3.4 recall 的分工

- `recall` 做「知识问答」：返回所有类型页面的摘要（含 skill 的 title + description 摘要）
- `use_skill` 专做「技能加载」：返回完整正文
- index.md 技能条目与 SKILL 写入规范里说明：要用某技能时调 `use_skill(id)` 取全文，不要靠 recall 摘要猜步骤
- 两者并存，互不替代

### 3.5 缓存

skill 广告随 index.md 每轮注入（前 500 行），复用已有机制、不新增上下文段；skill 正文只在工具调用时返回，不常驻上下文。

## 4. 改动清单

| 文件 | 改动 |
|---|---|
| `vxbot/agent/wiki.py` | 新增 `list_skills(bundle)`、`load_skill(bundle, id, min_trust)`（读 `skills/<id>.md` + 资源路径）；`_default_schema()` 补 skill 四小节写法与资源目录约定 |
| `vxbot/agent/pai.py` | `build_agent()` 注册 `use_skill` 工具（system prompt 不变） |
| `tests/` | 新增：广告列表、按需加载正文、资源路径提示、ID 穿越拒绝、信任过滤、密钥扫描、recall 与 use_skill 并存 |
| `README.md` | 工具表加 `use_skill`；memory 章节说明 skill 扁平结构与资源目录 |

## 5. 边界与兼容

- 不改变 fact/decision/lesson/entity/user_profile 五类条目的写入与召回；skill 沿用同一 `write_page`，只是目录拆为单文档 + 三资源目录
- 完全不采用 OpenCode `<name>/SKILL.md` 目录形态，无双格式兼容层
- skill 正文属模型写入的不可信内容——保留信任过滤与密钥扫描，不提升权限
- ID 大小写敏感、kebab-case

## 6. 验收

- `memory/skills/` 放两个 `<name>.md`，`rebuild_index()` 生成的 index.md `## 技能` 分组含它们的 ID + description，正文不进 index
- 模型（脚本回放）调 `use_skill(<id>)` 拿到 `<id>.md` 去 frontmatter 全文 + 相关资源路径
- `use_skill("../config")` 被拒；低于 min_trust 的被拒；含密钥模式的被拒并告警
- `recall` 能检索到 skill（返回 title+description 摘要），`use_skill` 返回全文，两者并存
- 全量用例 + 100% 覆盖率 + ruff 通过

## 7. 待审批决策点

1. 完整方案（index.md 广告 + `use_skill` 按需加载）还是轻量版（只靠 index.md 广告、模型自己 read_file）？（默认：完整方案）
2. 资源目录是否共用（全 skill 的 scripts/references/assets 混放，靠文件名 `<id>` 前缀关联）？（默认：是，按你描述）
3. skill 广告放哪？（已定：**并入 memory/index.md 的 `## 技能` 分组，不进 system prompt**）
