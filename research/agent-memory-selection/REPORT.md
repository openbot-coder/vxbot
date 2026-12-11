# AI Agent 记忆方案最新格局与 vxbot 选型

> Generated 2026-12-11 · depth: standard · 35 sources · workspace: research/agent-memory-selection/

## Executive summary

- 记忆系统主线已从"给 Agent 外挂向量库"转为"可治理的上下文层"：Mem0 在 2026-04 升级为单次 ADD-only 抽取、实体链接与多信号融合检索，自报 LoCoMo 92.5 / LongMemEval 94.4 [1]；Zep 把产品线重塑为企业 Context Lake + Context Graph + Agent Skills [2]；Hindsight（原 Vectorize，2026-12-01 更名、法律实体不变）用语义 / BM25 / 图谱 / 时序四路并行召回加 RRF 与 cross-encoder 重排 [3][4]。
- 学术共识正在换坐标系：2025-12 的综述认为"长期/短期"不足以描述当代 Agent 记忆，改用 factual / experiential / working 的功能分类，以及 1D-记录、2D-图/树、3D-层级的拓扑分类 [5][6]；冲突消解从覆盖/删除转向时序失效（temporal invalidation）、双阶段最终一致与 RL 学习的更新策略 [6]。
- "检索优于压缩"有了更强证据：SUMER 用 RL agent 直接搜索未压缩记忆，在 LoCoMo 上比此前最佳高 43% 并超过全上下文基线 [7]。这支持 vxbot 继续以"原始会话 + 检索"为主，而不是把记忆重度摘要化。
- 所有详细准确率 / 延迟 / 成本数字都是厂商自报且口径不一：Mem0 用 LoCoMo + LLM-as-Judge，Zep 用 LongMemEval / DMR，两者互相批评对方（Mem0 称 Zep 图谱超 600k tokens [8]；Zep 承认 DMR 每对话仅 60 条、全上下文即可轻松通过 [9]）。本轮六次检索未找到同一配置下的中立复现。
- 生产反馈指向"记忆卫生"而非峰值延迟：一位用户审计 10,134 条 mem0 条目发现 97.8% 是垃圾；语义冲突相关 issue 被关闭为 not planned；还有被维护者接受的 P1 问题——20 个并发 AsyncMemory 写入可复现地损坏本地 Qdrant HNSW 索引 [11] [single source for the audit figure]。
- 对 vxbot 而言，比"选哪个框架"更紧急的是隔离缺陷：会话 scope 只是任务文本的 SHA256 前 12 位，chat/user 完全没有作为持久化记忆键（`vxbot/agent/session.py:50-52`、`vxbot/agent/runner.py:32-55`），不同用户发相同任务文本会共享同一会话与 `memory.md`。
- pydantic-ai 官方对"单次会话内记忆"的答案是消息历史本身，不需要额外记忆系统 [12]；跨会话 Memory 属于独立 `pydantic-ai-harness` 包 [13][16]，0.x 版本与 pydantic-ai 次版本精确配对 [14]，而 PyPI 上 `pydantic-ai-harness` 最新版正是 0.80.0 [15]——所以 `docs/v0.5.0-upgrade-plan.md:38` 写的"备选增强"并不是零依赖路线。
- **建议**：P0 零新增依赖先修隔离 + 把 FTS5 召回自动化 + 给 `memory.md` 立写入规范；P1 不够再引入 `pydantic-ai-harness==0.80.0` 的 Memory / Conversation Search；mem0 OSS 不推荐（embedding + 外部 LLM 违反约束且有并发 P1）；Zep Cloud 仅在愿意数据出域并购买时考虑；Graphiti / Cognee / Hindsight 对当前项目过重。

## Background & scope

问题是：截至 2026-12-11，主流 AI Agent 记忆系统有哪些方案、各自技术路线与实测表现如何，以及 vxbot（Python ≥3.13、pydantic-ai 2.80.0、仅 sqlite3 + FTS5、Docker 内运行、无向量库与 embedding 依赖）应选哪条路线。范围只覆盖软件层面的 Agent 长期记忆与上下文管理，不含硬件内存、模型权重记忆与纯文档 RAG。结论以官方一手来源为主；厂商 benchmark 一律标注为自报，并与第三方证据分开陈述。

## 格局：四条路线与维护状态

**记忆层即服务**是当前最成熟的一档。Mem0 提供库 / 自托管 / 云三档，Apache-2.0，最新 release 为 ts-v3.3.1、PyPI `mem0ai` 2.2.1（均为 2026-09-25），仓库 2026-12-09 仍有 push [1][27]。Zep 已不再把自己定位成"聊天记忆"，而是企业上下文层：Context Lake 把业务数据治理成 Context Graph，Agent Skills 从运行历史里提炼可复用技能，官网在 2026-12-08 至 12-10 连续发布进展；SDK `zep-cloud` 4.2.0 于 2026-11-24 发版，开源仓库只保留示例与集成 [2][21][28]。

**时序图谱 / 混合检索**一档包括 Graphiti（Zep 开源侧）与 Hindsight。Graphiti 是带时序知识图谱的框架，强调语义 + BM25 + 图遍历的混合召回 [20]；Hindsight 以 world facts / experiences / observations / mental models 组织记忆，提供 retain / recall / reflect 三操作，最新 v1.3.2 于 2026-12-10 发布 [4]。2026-12-01 Vectorize 正式更名为 Hindsight AI，网站、文档、GitHub 与镜像同步迁移，但法律实体仍是 Vectorize AI, Inc.，MIT 许可与既有 API key / 集成不变——这是本轮观察到的唯一明确品牌调整，并非收购 [3]。

**有状态 Agent harness** 以 Letta（原 MemGPT）为代表：memory blocks、skills、dreaming、MemFS 自我改写上下文，活跃源码已迁至 `letta-ai/letta-code`，release v0.34.98（2026-12-08），但主线工具链是 npm / TypeScript，不是 Python pydantic-ai 的即插即用 SDK [22]。

**轻量工具层**里，Cognee 以知识图谱为核心，提供 remember / recall / forget / improve 四操作，v1.6.12 于 2026-12-04 发布 [23]；LangMem 的 PyPI 正式版仍停在 0.0.30（2025-10-27），虽有提交但发布节奏明显偏慢 [24]；Supermemory 自报每月处理 1T+ tokens、覆盖 100k+ 组织、搜索中位数 187ms [25]。融资方面只有 Mem0 与 Cognee 官网列出投资方名称，未披露轮次金额，本轮不作为选型依据 [29][30]。

## 技术路线：从"存什么"到"何时失效"

2025-12 的 Agent Memory 综述明确指出传统长 / 短期分类已经不够用，改为按功能分 factual、experiential、working，按形态分 token-level、parametric、latent；其中 token-level 又按拓扑分为 flat/1D 记录、planar/2D 图或树、hierarchical/3D 多层结构 [5][6]。Working memory 被定义为"单个 episode 内对上下文的主动管理"，多轮场景下负责折叠与巩固任务状态 [6]。更早但仍有影响的路线包括 MIRIX 的六类结构化记忆（Core、Episodic、Semantic、Procedural、Resource、Knowledge Vault）[34]，以及 Generative Agents 的自然语言经历记录 + 高层 reflection + 动态检索，消融实验证明观察、规划、反思各自关键 [35]。

冲突处理是本轮最值得注意的演进：综述记录实践已从破坏性的 replace / delete 转向时序标注——Zep 不删除冲突事实，而是给旧事实打上失效时间戳，兼顾语义一致与时序完整；另有双阶段最终一致与用 RL 学习"何时更新"的方案 [6]。遗忘策略则按创建时间、检索频率、语义重要性三类划分，具体如 MemGPT 淘汰最旧消息、XMem 用 LFU、MemOS 用 LRU [6]。

压缩 versus 检索的争论有了新证据：2025-11 的 SUMER 用 RL agent 在**未压缩**原始记忆上做目标导向搜索，报告在 LoCoMo 上比此前最佳高 43% 并超过全上下文基线，作者直言"对原始数据做简单搜索，优于有目标偏见的有损压缩" [7]。这与 vxbot 现有 append-only 历史 + FTS5 的方向一致，也提示不要把 `memory.md` 变成信息损失严重的摘要替代品。评测侧可选基准包括 LoCoMo、LongMemEval [10]、ACL 2025 Findings 的 MemBench（区分 factual 与 reflective 记忆、participation 与 observation 场景）[33]，以及 MemoryAgentBench、Evo-Memory、BEAM。

## 证据质量：自报 benchmark 与生产反馈的落差

厂商自报表格的数字看起来很漂亮，但不能直接横比。Mem0 论文的 LoCoMo 表中，Mem0 为 66.88 J / 1,764 记忆 tokens / 1.44s p95，Mem0g 为 68.44 J / 3,616 / 2.59s，Zep 为 65.99 J / 3,911 / 2.926s，全上下文为 72.90 J / 26,031 / 17.117s；注意**全上下文的准确率反而最高**，记忆层的收益在 token 与延迟而非绝对分数 [8]。同一论文称 Zep 图谱消耗超过 600k tokens，且即时检索常要等几小时才生效 [8]。Zep 论文的 LongMemEvalS 表则报告 71.2% / 2.58s / 1.6k tokens（GPT-4o）对全上下文 60.2% / 28.9s / 115k，并自承 DMR 每对话仅 60 条、全上下文轻易通过，且无法给出与 MemGPT 的直接 LongMemEval 对比 [9]。LongMemEval 官方设定为 500 道题七种题型，作者报告长上下文模型在 115k tokens 的 S 档上有 30%–60% 性能下降，这是不依赖厂商的中立锚点 [10]。Mem0 在 2026-04 又自报 LoCoMo 92.5 / LongMemEval 94.4 [1]，与 2025 论文口径不同，不能当成同一曲线上的提升。

社区反馈更值得工程警惕。一条 2026-03 的 mem0 issue 称对 10,134 条 Qdrant 条目做 32 天审计，97.8% 是垃圾、仅 38 条干净，但保留下来的记忆确实有价值 [11]。2026-06 的 issue 指出语义冲突相关的 #4896 / #4904 被关闭为 not planned，只能靠每周手工清理（90 条事实测试中清出 8 条重复、合并 6 条）[11]。2026-04 一条被维护者接受的 P1 报告称 20 个并发 AsyncMemory 写入可复现地损坏本地 Qdrant HNSW 索引，重启 / 重建前读写都异常 [11]。此外 2026-09 有同行维护者公开要求先给出"公认公平"的自托管配置再谈对比，反对营销驱动的"优于 Mem0"结论 [11]。这些说明选型时抽取质量与记忆卫生比 p50 延迟更关键；而 Mem0 公布的 p50 0.88–1.09s 来自带专有优化的托管平台，OSS SDK 不应期待同样数字 [1]。

## 工程落地矩阵

Mem0 的 OSS 默认使用 OpenAI `gpt-5-mini` 与 `text-embedding-3-small`，并要求外部 LLM [1]；免费层前 30 天每月 10,000 次 add / 1,000 次 retrieval 由平台承担模型调用，自带 LLM key 则为每月 50,000 / 10,000，生产走定制合同价 [26]。这两点直接违反 vxbot "无 embedding、无新外部依赖"的约束。Graphiti 虽是 Apache-2.0，但要求 Python 3.11+ 加 Neo4j 5.26 / FalkorDB 1.1.2 / Neptune / 嵌入式 Relate，且 LLM 与 embedder 由调用方自备，ingestion、多租户、访问控制与运维也要自建 [20]。Zep 的官方路径是 Zep Cloud，Python SDK 为 `zep-cloud`，集成列表中已有 Pydantic AI [21]。Letta 安装走 npm，README 指向 TypeScript Agent SDK [22]。对不引入新依赖的项目，SQLite FTS5 + 文件 / 摘要是最小可行路线，但能力边界是关键词召回与上下文注入，不覆盖语义、实体图谱与时间有效性检索 [speculative，基于能力对照]。

## vxbot 选型建议

**先修的基线问题（与框架选型无关）**：`task_key()` 只取任务文本的 SHA256 前 12 位，`memory.md` 路径由它派生（`vxbot/agent/session.py:50-52,68-69`），而 chat/user 只被写进任务文本、没有作为持久化记忆键（`vxbot/agent/bridge.py:450-454`），`chat_runs` 也只在进程内（`vxbot/agent/runner.py:32-55`）。企业微信里两个用户发送同样任务文本，会命中同一会话和同一份记忆笔记本——这是数据串扰风险，优先级高于引入任何记忆框架。

**P0 · 零新增依赖（推荐立即做）**：把 scope 改为 `hash(chat_id + user_id + task)` 或至少让记忆文件路径按 chat/user 隔离；把现有 `bot-cli session-search` 的 FTS5 检索能力变成每轮入站自动召回 top-k 并注入（现仅人工 CLI 可用，`vxbot/bot_cli.py:69-72`）；给 `memory.md` 增加写入规范——事实带时间戳与来源、去重、冲突时"新事实覆盖并保留旧事实时间"。依据：pydantic-ai 官方认为会话内记忆就是消息历史 [12]，SUMER 支持对原始记忆做检索而非重度压缩 [7]，Zep 的时序失效思想可做轻量版 [6]。保留 append-only + 裁剪后注入的现状（`vxbot/agent/session.py:79-88`）。

**P1 · 按需升级**：`pydantic-ai-harness==0.80.0` 已发布且与 2.80.0 精确配对 [14][15]，其 Memory 提供 `write_memory` / `read_memory` / `delete_memory` / `search_memory` 四工具、默认开启的有界快照注入（`max_tokens=2000`、`max_lines=200`）、应用侧 namespace 解析与 CAS 写入，但搜索是字面量匹配、无语义排序，namespace 也不是授权边界，注入内容属不可信模型写入数据 [13]。同包的 Conversation Search 可对历史做 BM25 检索（包括裁剪丢弃的 turn），ClearToolResults / TieredCompaction 提供模型无关的上下文控制 [18][19]。代价是 0.x API 可能在次版本间变动 [14]，且需要联动升级 pydantic-ai。

**P2 · 不建议 / 条件成立再考虑**：mem0 OSS 不推荐——默认 embedding + 外部 LLM 违反约束，且有记忆卫生与并发损坏的社区报告 [1][11]；Zep Cloud 仅在接受数据出域、付费且确实需要治理 / 时序图谱时考虑，其 Pydantic AI 集成是现成的 [21]，但定价本轮未取得；Graphiti / Cognee / Hindsight 对单进程 IM bot 明显过重 [20][23][4]。若 pydantic-ai 生态外必须接第三方，官方给出的适配路径是 core MCP capability，且当前官方集成索引中未见 mem0 [19]。

## Comparison table

| 方案 | 新增依赖 | 记忆能力 | 与 vxbot 适配 | 主要风险 | 来源 |
|---|---|---|---|---|---|
| P0 现状增强（隔离 + FTS5 自动召回 + memory 规范） | 无 | 关键词召回、事实笔记、裁剪注入 | 最高，复用 sqlite3 + FTS5 | 无语义 / 图谱 / 时序；需自写规范 | 项目文件 [7][10] |
| P1 pydantic-ai-harness 0.80.0 Memory + Conversation Search | `pydantic-ai-harness==0.80.0` | 四工具、快照注入、namespace、CAS、BM25 历史检索 | 高，同生态且版本精确配对 | 0.x API 变动；namespace 非授权边界；注入内容不可信 | [13][14][15][18][19] |
| mem0 OSS | LLM + embedding + 向量库 | 事实抽取、实体链接、多信号检索 | 低，违反无 embedding / 新依赖约束 | 卫生问题、P1 并发损坏、默认 OpenAI | [1][11] |
| Zep Cloud | SaaS + `zep-cloud` SDK | Context Graph、时序、治理 | 中，有官方 Pydantic AI 集成 | 数据出域、付费、定价未取得 | [2][21] |
| Graphiti / Cognee / Hindsight | 图库或 embedding + 自建服务 | 时序图谱、混合检索、认知型记忆 | 低，对当前项目过重 | 运维与依赖成本高 | [20][23][4] |

## Open questions

- 没有中立第三方在同一配置下复现 LoCoMo / LongMemEval 的准确率 + p50/p95 + token 成本矩阵；厂商表格口径不同，不能据此排名 [8][9]。
- Zep Cloud 与 Letta Cloud 的当前定价、用量上限与自托管 / BYOC 许可条款未从官方定价页取得。
- `pydantic-ai-harness==0.80.0` 与已锁定的 `pydantic-ai==2.80.0` 在 vxbot 环境中能否无冲突共存，仅由版本政策与 PyPI 版本号支持，尚未实机安装验证 [14][15]。
- 企业微信场景下 chat/user 记忆隔离的合规要求（跨会话、跨群、离职员工）未明确，影响 namespace 设计。
- `memory.md` 作为模型写入内容回注上下文，缺少 prompt injection / 凭据外泄防护；Harness 提供 ArtifactScanner [13]，P0 路线没有对应机制。

## Sources

[1] Mem0 — https://github.com/mem0ai/mem0 (accessed 2026-12-11)
[2] Zep — https://www.getzep.com/ (accessed 2026-12-11)
[3] Vectorize is now Hindsight AI — https://hindsight.ai/blog/vectorize-is-now-hindsight-ai (published 2026-12-01, accessed 2026-12-11)
[4] Hindsight — https://github.com/hindsightai/hindsight (accessed 2026-12-11)
[5] Agent Memory Survey (arXiv:2512.13564) — https://arxiv.org/abs/2512.13564 (published 2025-12-15, accessed 2026-12-11)
[6] Agent Memory Survey, full text v2 — https://arxiv.org/html/2512.13564v2 (published 2026-01-13, accessed 2026-12-11)
[7] SUMER: Search over Uncompressed Memory (arXiv:2511.21726) — https://arxiv.org/abs/2511.21726 (published 2025-11-20, accessed 2026-12-11)
[8] Mem0 paper, full text v1 — https://arxiv.org/html/2504.19413v1 (published 2025-04-28, accessed 2026-12-11)
[9] Zep paper, full text v1 — https://arxiv.org/html/2501.13956v1 (published 2025-01-20, accessed 2026-12-11)
[10] LongMemEval — https://xiaowu0162.github.io/long-mem-eval/ (published 2024, accessed 2026-12-11)
[11] mem0 GitHub issues search (community reports, Mar–Sep 2026) — https://api.github.com/search/issues?q=repo%3Amem0ai%2Fmem0+is%3Aissue+%22slow%22&sort=comments&order=desc&per_page=10 (accessed 2026-12-11)
[12] Pydantic AI — Persistence core concepts — https://pydantic.dev/docs/ai/core-concepts/persistence/ (accessed 2026-12-11)
[13] Pydantic AI Harness — Memory — https://pydantic.dev/docs/ai/harness/memory/ (accessed 2026-12-11)
[14] Pydantic AI Harness — version policy — https://pydantic.dev/docs/ai/harness/ (accessed 2026-12-11)
[15] PyPI — pydantic-ai-harness — https://pypi.org/pypi/pydantic-ai-harness/json (accessed 2026-12-11)
[16] Pydantic AI — Capabilities overview — https://pydantic.dev/docs/ai/capabilities/overview/ (accessed 2026-12-11)
[17] Pydantic AI — Compaction capability — https://pydantic.dev/docs/ai/capabilities/compaction/ (accessed 2026-12-11)
[18] Pydantic AI Harness — Compaction — https://pydantic.dev/docs/ai/harness/compaction/ (accessed 2026-12-11)
[19] Pydantic AI Harness — Integrations — https://pydantic.dev/docs/ai/harness/integrations/ (accessed 2026-12-11)
[20] Graphiti — https://github.com/getzep/graphiti (accessed 2026-12-11)
[21] Zep SDK and integrations — https://github.com/getzep/zep (accessed 2026-12-11)
[22] Letta — https://github.com/letta-ai/letta (accessed 2026-12-11)
[23] Cognee — https://github.com/topoteretes/cognee (accessed 2026-12-11)
[24] LangMem — https://github.com/langchain-ai/langmem (accessed 2026-12-11)
[25] Supermemory — https://supermemory.ai/ (accessed 2026-12-11)
[26] Mem0 pricing — https://mem0.ai/pricing (accessed 2026-12-11)
[27] Mem0 latest release API — https://api.github.com/repos/mem0ai/mem0/releases/latest (accessed 2026-12-11)
[28] Zep latest release API — https://api.github.com/repos/getzep/zep/releases/latest (accessed 2026-12-11)
[29] Mem0 investors — https://mem0.ai/investors (accessed 2026-12-11)
[30] Cognee — https://www.cognee.ai/ (accessed 2026-12-11)
[31] Mem0 paper abstract — https://arxiv.org/abs/2504.19413 (published 2025-04-28, accessed 2026-12-11)
[32] Zep paper abstract — https://arxiv.org/abs/2501.13956 (published 2025-01-20, accessed 2026-12-11)
[33] MemBench, ACL 2025 Findings — https://aclanthology.org/2025.findings-acl.989/ (published 2025-07, accessed 2026-12-11)
[34] MIRIX — https://arxiv.org/abs/2507.07957 (published 2025-07-10, accessed 2026-12-11)
[35] Generative Agents — https://arxiv.org/abs/2304.03442 (published 2023-04-07, accessed 2026-12-11)
