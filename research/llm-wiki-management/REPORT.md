# Karpathy 的 LLM Wiki：知识库到底怎么"管理"

> Generated 2026-12-11 · depth: quick · 17 sources · workspace: research/llm-wiki-management/

## Executive summary

- 这份 gist 本身是 **idea file**，不是代码仓库：设计目的是复制给自己的 LLM agent（Codex、Claude Code 等），由 agent 和你协作把目录结构、约定、工具具体化 [1]。所以"LLM Wiki"指的是一种模式，不是一套软件。
- 与 RAG 的根本区别是**知识被编译成持久化、可复利的工件**：RAG 每次提问都从原始文档重新发现知识，Wiki 则在新增资料时就抽取、整合、更新相关页面、标注矛盾，之后每次查询都站在上一次整理好的结果上 [1]。
- 管理结构只有三层：**不可变 Raw sources**（唯一事实源，LLM 只读）/ **LLM 完全拥有的 Wiki 层**（摘要、实体页、概念页、对比、综述）/ **Schema 层**（CLAUDE.md 或 AGENTS.md，规定结构、命名与工作流）[1]。人负责找资料、提问和判断，LLM 负责全部簿记工作 [1]。
- 日常操作是三个循环：**Ingest**（读新资料 → 与用户讨论要点 → 写摘要页 → 更新索引 → 更新相关实体/概念页 → 追加日志，单个来源可能触及 10–15 页）、**Query**（先查索引再读相关页，带引用回答，好答案回填为 wiki 新页）、**Lint**（查矛盾、过时结论、孤儿页、缺失概念、缺交叉引用、可用搜索补的数据缺口）[1]。
- 导航只靠两个特殊文件：**index.md**（按类别列出每页链接 + 一句话摘要，每次 ingest 更新，回答时先读它）和 **log.md**（append-only 时间线，统一前缀如 `## [2026-04-02] ingest | Article Title`，可用 `grep "^## \[" log.md | tail -5` 检索）[1]。
- 规模边界写得很直白：约 100 个来源、数百页时 index.md 出奇好用，可省掉 embedding RAG；再大就需要真正的搜索 [1]。社区把单一 index 的实用上限收敛在约 **100–200 页**，超过后索引本身会溢出上下文 [3]。
- 一个 6 个月、约 4000+ 互联概念的生产系统最终改用 SQLite FTS5 + 本地 embedding 的 RRF 混合检索（关键词约 1ms、混合约 350ms），CLI 与 MCP 双通道暴露 [4]，并把定时 lint 视为必需—— ingest 时交叉引用更新不足会让页面静默过期 [4]。
- 一个对照实验给了冷静的数字：1,914 页文档用 `gemini-3.1-flash-lite` 编译成 403 页 wiki 约花 $1；77 道有标准答案的问题上，wiki-only 得分 0.64、加回其最常引用的 5 个源页为 0.79、最佳文档 RAG 管线为 0.89 [5]。**编译后的 wiki 更像索引/综合层，不是精确事实源** [single source for the benchmark]。
- 社区验证出的操作纪律：先按来源类型分类再抽取；四级 token 预算 L0≈200 / L1≈1–2K / L2≈2–5K / L3≈5–20K；每类实体一个模板（约 7 类是甜点）；每个任务产出"答案 + 对 wiki 的更新"两份结果；schema 强制源引用并预留人工抽查 [2]。
- 最大的失败模式是 truth maintenance 静默退化——糟糕综合、旧结论扛住新证据、页面膨胀、虚假一致 [6]；50+ 来源时单次全量 lint 会被上下文卡死且产生"偏向早期来源"的摄入顺序偏差，需要每批 5 个、跨会话 scratchpad、随机化来源顺序 [7]。
- 工具链很轻：karpathy 推荐 qmd 本地 markdown 搜索引擎（BM25 + 向量 + LLM 重排，CLI + MCP）[1]；截至 2026-12-11 的 qmd 为 2.9.0、MIT、Node ≥22 [9][10]；Obsidian 侧是 Web Clipper、图片本地化、graph view、Dataview、Marp、git [1]。
- 企业缺口是原方案没解决的：它给的版本/协作机制只有 git 文件级历史，团队场景唯一提到的治理是可选人工审核，没有页级 ACL、查询时授权、审计时间线或并发写入设计 [1][16]。

## Background & scope

用户关心的是 Karpathy 2026-04-04 发布的 `llm-wiki.md` gist（截至 2026-12-11 仍在更新、1185 条评论）里讲的 LLM Wiki 构想与知识库管理方式。本报告以该 gist 原文为一手依据，用评论区的一线生产报告和对照实验补充"哪些做法真有效、哪里会坏掉"，并对照 RAG 与持久记忆方案给出边界。范围不含泛泛的 RAG 教程，也不重复上一轮已覆盖的 mem0/Zep/Harness 选型细节。

## 核心思想：从"每次重算"到"持久编译"

Karpathy 的出发点是：大多数人用 LLM 处理文档的方式是 RAG——上传一堆文件，查询时检索片段再生成答案。这能用，但每个问题都要从零重新发现知识，没有积累；一个需要综合五篇文档的微妙问题，每次都要重新找、重新拼 [1]。他的替代方案是让 LLM **增量构建并维护一个持久 wiki**：新资料进来时不只是建索引，而是读它、抽关键信息、整合进已有 wiki——更新实体页、修订主题摘要、标注新旧数据矛盾、强化或挑战正在演化的综合结论 [1]。关键差别是"wiki 是一个持久、可复利的工件"：交叉引用已在，矛盾已标记，综合已涵盖读过的一切 [1]。

分工因此彻底倒过来：你几乎不（或很少）亲手写 wiki，LLM 写并维护全部；你负责 sourcing、探索、提正确的问题 [1]。他把自己的实际工作流描述为"一边开着 LLM agent，一边开着 Obsidian"，LLM 根据对话改文件，他实时跟着链接、看 graph view、读更新后的页面，并给出类比：**Obsidian 是 IDE，LLM 是程序员，wiki 是代码库** [1]。这与"知识库维护的苦活不是阅读或思考，而是簿记"的判断一致——更新交叉引用、保持摘要最新、标记矛盾、维持几十页一致性，人类因为维护负担增长快于价值而放弃，LLM 不会厌烦、不会忘、一次能改 15 个文件 [1]。

## 管理方式：三层结构 + 三类操作 + 两个导航文件

| 层 / 操作 | 谁负责 | 具体职责 |
|---|---|---|
| Raw sources | 人策划，LLM 只读 | 文章、论文、图片、数据文件；不可变，是唯一事实源 [1] |
| Wiki | LLM 完全拥有 | 摘要页、实体页、概念页、对比、overview、synthesis；建页、随新资料更新、维护交叉引用、保持一致 [1] |
| Schema（CLAUDE.md / AGENTS.md） | 人与 LLM 共同演化 | 规定 wiki 结构、命名约定、ingest/query/lint 工作流；让 LLM 成为有纪律的维护员而不是通用聊天机器人 [1] |
| Ingest | LLM 主导，人可在环 | 读资料 → 讨论要点 → 写摘要页 → 更新索引 → 更新相关实体/概念页 → 追加日志；一个来源可能触及 10–15 页 [1] |
| Query | LLM 回答，人提问 | 读索引找页 → 读页 → 带引用综合；答案可回填为新页面，让探索也复利 [1] |
| Lint | LLM 定期执行 | 找页间矛盾、被新资料取代的过时结论、无入链孤儿页、被提及却无独立页的概念、缺失交叉引用、可用网络搜索补的数据缺口 [1] |
| index.md | LLM 每次 ingest 更新 | 内容目录：每页链接 + 一句话摘要 + 可选元数据，按类别组织；回答查询时先读它 [1] |
| log.md | LLM append-only | 时间线：ingest / query / lint 记录；统一前缀使其可被 grep 解析 [1] |

这个设计的关键在于，索引和日志本身也是 wiki 的一部分，由 LLM 自己维护，所以索引质量随 wiki 成长自动提升，不需要额外的向量数据库 [1]。/wiki 就是一个 markdown 文件的 git 仓库，版本历史、分支、协作免费获得 [1]。

## 规模边界与真实代价

作者自己设定了边界：index.md 在约 100 个来源、数百页的中等规模下"出奇好用"，足以避开 embedding RAG 基础设施；但规模增长后"你需要真正的搜索"，他推荐 qmd 这类本地 markdown 搜索引擎 [1]。社区把单一索引的实用上限收敛在约 100–200 页——超过后 index.md 自身会溢出上下文窗口，必须加 BM25/向量二级检索 [3]。

代价在写入侧：编译一份资料会触及 10–15 个页面 [1]，是一个前置整合成本，而不是查询时才付出。准确率也有代价：Mem0 论文在 LOCOMO 上报告最佳分块 RAG 约 61%、Mem0 67%、Mem0g 超过 68%，而全上下文约 73%，所以记忆/wiki 类方案本质上是用几个准确率点换延迟与 token——该论文量化为 p95 延迟降 91%、token 成本省 90% 以上 [14][15]。同时 Zep/Graphiti 指出传统 RAG 偏静态语料，wiki 之所以要持续重写正是为了跟上不断变化的会话与业务数据 [16]。

另一个方向的证据提醒不要把"压缩进 wiki"当成万能：2025-11 的 SUMER 论文显示，在配有搜索工具时，对**未压缩**原始记忆做目标导向搜索优于有损压缩式记忆，LoCoMo 上比此前最佳高 43% [17]。结合前面那个 0.64 / 0.79 / 0.89 的对照实验 [5]，合理定位是：wiki 是导航与综合层，原始来源仍要保留并可回溯。

## 社区验证的做法与失败模式

评论区里一份被广泛引用的生产实践给出了可直接抄的规则 [2]：先按来源类型分类再抽取（50 页报告和 2 页信件不该同一处理）；四级上下文预算 L0 约 200 tokens 项目上下文每次会话加载、L1 约 1–2K 索引会话开始时加载、L2 约 2–5K 搜索结果、L3 5–20K 全文，纪律是"不读完索引不读全文"；每种实体类型专属模板，7 种是甜点；每个任务产出答案 + wiki 更新两份结果（否则知识蒸发在聊天记录里）；schema 内置源引用，并像主编一样定期抽查 wiki 本身 [2]。

失败模式同样具体。高信号批评指出 truth maintenance 是最难也最容易静默失败的环节：糟糕综合、弱泛化、旧声明扛住新证据、页面膨胀、虚假一致都会无声积累；高风险场景应采用"源锚定、引用优先、人工审核把关"的 wiki，重要声明带段落级来源、ingest 幂等、LLM 提交 diff 而非静默覆盖 [6]。一个 6 个月 / 4000+ 概念的系统报告最大失败模式是 drift——ingest 时交叉引用更新不足导致页面静默过期，因此 lint 必须定时跑 [4]。50+ 来源时单次全量 lint 会被上下文限制卡死，且按摄入顺序检查会产生偏向早期来源的偏差，解决方案是每批 5 个来源、跨会话持久 scratchpad、随机化来源顺序 [7]。模型能力依赖也有土办法：主模型编译中途超时就 fallback 到备用模型 [8]。

## 工具与案例

原文推荐的工具分两类 [1]：采集侧用 Obsidian Web Clipper 把网页剪藏成 markdown、把文章图片下载到本地（固定附件目录 + 快捷键），让 LLM 能直接读图而非依赖可能失效的外链；浏览与输出侧用 graph view 看连接形状、Dataview 查询 frontmatter、Marp 从 wiki 直接生成幻灯片；wiki 本身放进 git。规模变大后用 qmd——纯本地的 markdown/笔记/文档搜索引擎，组合 BM25 全文检索、向量语义检索和 LLM 重排，通过 node-llama-cpp + GGUF 模型在设备上运行 [9]；安装为 `npm install -g @tobilu/qmd` 或 `bun install -g @tobilu/qmd`，也支持 npx/bunx [9]；截至 2026-12-11 版本 2.9.0、许可 MIT、要求 Node ≥22 [10]；对 agent 暴露 `--json`/`--files` 结构化输出以及 MCP server（query、get、multi_get、status、metadata 五个工具）[9]。

落地案例方面，Farzapedia 把约 2500 条日记、Apple Notes 与部分 iMessage 喂给 LLM，生成约 400 篇带反向链接的个人 wikipedia，且主要是给 AI agent 用的 [11] [single source, medium confidence—原帖未能抓取]。社区还出现了把 gist 重组为中英文指南的 karpathy-wiki.lol [12]，以及 markdown-first、Cognee-backed 的真人资料 wiki andrej-karpathy.com [13]。这些案例说明"idea file"这种传播方式确实能让不同人实例化出不同实现——karpathy 没有开源一个代码仓库，而是给了一份想法文档让 agent 按需构建 [1]。

## 与企业知识库 / agent memory 的关系

Karpathy 明确列出 business/team 场景（Slack 讨论、会议转录、项目文档、客户呼叫喂给 LLM 维护内部 wiki），但唯一提到的治理措施只是"可选择的人工审核" [1]。对照生产级持久记忆方案：Zep/Graphiti 把双时态时间线与来源到事实的可回溯性做成一等公民 [16]，而 markdown wiki 只有 git 文件级历史，没有页级 ACL、查询时授权、审计时间线或多写者合并 [1] [speculative: 这些缺口是从原方案未涉及该能力推得，而非原文声明]。

因此选型的分界大致是：长期个人研究、读书笔记、专题资料库这类"资料增长、综合结果要复利、单人负责"的场景，三层 wiki + index/log 很合适 [1]；一旦需要权限隔离、审计、并发写入和精确事实回溯，就必须在外层补结构化存储与治理能力（如 qmd 的检索层、带 ACL 的记忆服务），并把 wiki 当作综合/导航层而非事实源 [5][16]。

## Comparison table

| 规模阶段 | 导航 / 检索方式 | 依据 |
|---|---|---|
| 起步 ~100 来源 / 数百页 | index.md + log.md，无向量基础设施 | [1] |
| 100–200 页以上 | index.md 溢出上下文，需二级 BM25/向量检索（qmd 等） | [3][9] |
| 数千概念 / 长期生产 | SQLite FTS5 + 本地 embedding 的 RRF 混合检索，CLI + MCP；定时 lint 必需 | [4] |
| 需要精确事实 / 审计 | wiki 只做综合层，原文回链 + 带审计时间线的存储 | [5][16] |

## Open questions

- 尚未找到公开可复用的 CLAUDE.md / AGENTS.md schema 实例，无法比较不同团队如何把 gist 落成具体目录结构和页面模板 [follow-up from F2]。
- 人工抽查 wiki 的成本（每摄入一个来源 / 每 100 页需多少人力）没有量化数据 [follow-up from F1]。
- 那个 0.64 / 0.79 / 0.89 的对照实验来自单条 gist 评论，需独立复现才能作为强结论 [5]。
- 原文没有给出并发多 agent 写入 markdown wiki 时的冲突处理机制，也未实测 index.md 退化的精确拐点。
- Farzapedia 的 2500→400 数字依赖二手报道，原帖未能抓取 [11]。

## Sources

[1] LLM Wiki (original gist, raw) — https://gist.githubusercontent.com/karpathy/442a6bf555914893e9891c11519de94f/raw (published 2026-04, accessed 2026-12-11)
[2] gist comment 6079549 — production practices — https://api.github.com/gists/442a6bf555914893e9891c11519de94f/comments/6079549 (published 2026-04-05, accessed 2026-12-11)
[3] gist comment 6110770 — index page-ceiling — https://api.github.com/gists/442a6bf555914893e9891c11519de94f/comments/6110770 (published 2026-04-20, accessed 2026-12-11)
[4] gist comment 6223068 — 4000-concept production system — https://api.github.com/gists/442a6bf555914893e9891c11519de94f/comments/6223068 (published 2026-06-30, accessed 2026-12-11)
[5] gist comment 6474577 — controlled benchmark — https://api.github.com/gists/442a6bf555914893e9891c11519de94f/comments/6474577 (published 2026-11-15, accessed 2026-12-11)
[6] gist comment 6079377 — truth-maintenance critique — https://api.github.com/gists/442a6bf555914893e9891c11519de94f/comments/6079377 (published 2026-04-04, accessed 2026-12-11)
[7] gist comment 6172613 — batched lint — https://api.github.com/gists/442a6bf555914893e9891c11519de94f/comments/6172613 (published 2026-05-28, accessed 2026-12-11)
[8] gist comment 6079012 — model fallback — https://api.github.com/gists/442a6bf555914893e9891c11519de94f/comments/6079012 (published 2026-04-04, accessed 2026-12-11)
[9] qmd — https://github.com/tobi/qmd (accessed 2026-12-11)
[10] qmd package.json — https://github.com/tobi/qmd/blob/main/package.json (accessed 2026-12-11)
[11] 8 万人收藏：Karpathy 的 LLM Wiki 到底是什么 — https://juejin.cn/post/7625301482213130291 (published 2026-04-07, accessed 2026-12-11)
[12] karpathy-wiki.lol — LLM Wiki Tooling — https://karpathy-wiki.lol/en/wiki/llm-wiki-tooling (accessed 2026-12-11)
[13] andrej-karpathy.com — https://andrej-karpathy.com/ (accessed 2026-12-11)
[14] Mem0 paper, full text v1 — https://arxiv.org/html/2504.19413v1 (published 2025-04-28, accessed 2026-12-11)
[15] Mem0 paper abstract — https://arxiv.org/abs/2504.19413 (published 2025-04-28, accessed 2026-12-11)
[16] Zep/Graphiti paper, full text v1 — https://arxiv.org/html/2501.13956v1 (published 2025-01-20, accessed 2026-12-11)
[17] SUMER — https://arxiv.org/abs/2511.21726 (published 2025-11-20, accessed 2026-12-11)
