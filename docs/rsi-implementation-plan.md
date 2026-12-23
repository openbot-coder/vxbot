# RSI 引入 vxbot 实施方案（feature/rsi-framework）

> 分支基于 v0.7.9（76553ff）。本文件是本分支的总纲；
> 研究依据见 `memory/wiki/research/rsi-vxbot/`（9 篇论文综述 + 现状全景 + 通用版方案）。

## 1. 目标与四条元纪律

RSI（Recursive Self-Improvement）= 自我改进闭环。在 vxbot 中落地为
**内核 + 插件** 两层，四条元纪律全场景生效（任何领域插件无权关闭）：

| # | 元纪律 | 执行机制（代码位置） | 状态 |
|---|---|---|---|
| 1 | 产出必过门 | `vxbot/rsi/checklist.py` L0 硬判 + `capabilities/self_critique` 运行时门 | ✅ 骨架 |
| 2 | 失败必反思 | `vxbot/rsi/reflexion.py` 事件→归因→质检→lessons.jsonl | ✅ 骨架 |
| 3 | 改动必人审 | preview-gate（已有 `--write` 规范）+ 插件 `reviewers.md` 审批链 | 沿用现状 |
| 4 | 红线不可碰 | `vxbot/rsi/policy.py` PolicyRegistry 只增不减 + `assert_modifiable` | ✅ 骨架 |

## 2. 分层：A 线内核（领域中立）× B 线领域插件

```
vxbot/rsi/                     ← A 线：内核（不含任何业务词汇）
├── checklist.py               L0 程序化质检（超时/必填段/来源）
├── policy.py                  PolicyRegistry：红线只增不减、自动机制只读
├── reflexion.py               反思链：prompt 构造 / 结构化质检 / lessons 写入
└── domains/                   ← B 线：领域插件（五参数模型）
    └── trade/                 样板插件（从现有事实标准反向补录）
        ├── tasks.md           ① 任务类型
        ├── checklist.yaml     ② L0 质检清单
        ├── policy.yaml        ③ 硬策略红线
        ├── metrics.yaml       ④ 评估器（fitness 定义）
        ├── reviewers.md       ⑤ 审批人
        └── judge-prompt.md    附加：L1 独立裁判 prompt

vxbot/capabilities/self_critique/   自评门 capability（默认不挂载，零侵入）
tests/test_rsi_framework.py         20 项骨架测试
```

**分层铁律**：领域词汇只进 `domains/<name>/`；内核代码改动必须走 A 线人审。

## 3. 推进节奏

### P0（本次落地，骨架可测）
- [x] L0 门控 + L1/L2 注入接口（`SelfCritique`，ModelRetry 首次打回、二次降级标注）
- [x] 失败反思链（`process_event`：LLM 归因经 `generate` 回调注入、与被反思会话隔离；
      质检不过重试 ≤1，仍不过丢弃——成本纪律：每次失败 ≤1 次 LLM 调用）
- [x] PolicyRegistry（`unregister` 永久拒绝；`assert_modifiable` 拦截红线）
- [x] trade 插件五件套样板
- [x] 骨架测试 20 项全绿

### P1（接线 ✅ 完成 2026-12-23）
- [x] `pai.py` 挂载 `SelfCritique(domain=...)`（在 ReplyGuard 之后、UsageAccounting 之前；domain 走环境变量 `RSI_CRITIQUE_DOMAIN`，默认 `""` 通用观察模式）
- [x] L1 裁判注入：`vxbot/rsi/judge.py` `make_judge_fn()`——物理隔离 HTTP 调 vxquant fast + 域 `judge-prompt.md`，score<80 打回；调用异常/解析失败按打回处理（绝不静默通过）；无 `VXQUANT_API_KEY` 返回 None → 只跑 L0 不阻塞；已注入 `SelfCritique(judge_fn=...)`
- [x] 反思事件自动采集：`vxbot/rsi/reflect_job.py`（`--events` JSONL / `--scan-log` 日志粗采集 / `--stdin`）→ `reflexion.process_event`（generate=vxquant fast，质检不过即丢弃）→ `workspace/memory/rsi-lessons.jsonl`
- [x] `lessons.jsonl` → index 注入管线：`make_index_injector(bundle, lessons_path=DEFAULT_LESSONS)` 每轮把最近 10 条 RSI 教训简报随 memory 索引一并注入（content 比对保 prompt cache；路径两端共用 `reflexion.DEFAULT_LESSONS`，可用 `RSI_LESSONS_PATH` 覆盖）

> 注：`SelfCritique.for_run` 曾因签名与 pydantic-ai `for_run(ctx)`（async）不匹配导致挂载后 LLM 调用全挂，已修复（`async def for_run(self, ctx)`，stats 共享、_streak 按 run 隔离）。全量测试 463 passed。

### P2（扩展，待做）
- [ ] 进化：变异 → 评估器打分 → 程序化审批门 → 人审；红线只读
- [ ] 元搜索：检索式经验召回（trigger 字段做关键词路由）
- [ ] B 线新领域插件：research / ops / content / assistant（复用 trade 五件套格式）

## 4. 不做的事（黑规则）

1. **不给权重/神经网络**：权重训练类 RSI（Memory-of-Thought 式）只攒数据不落地
2. **不动红线**：`policy.yaml` 登记的产物，自动机制只读
3. **不静默放行**：L0/L1 失败绝不无标注通过；二次失败降级标注，数据不改
4. **不在本分支改 pai.py 挂载**：P0 保持零侵入，P1 单独提挂载变更

## 5. 挂载方式（P1 参考）

```python
# vxbot/agent/pai.py（capabilities 列表，ReplyGuard 之后）
from ..capabilities import SelfCritique
capabilities = [
    ...,
    SelfCritique(domain="trade"),   # L0 按 trade 插件清单判
    UsageAccounting(),              # 计费最后
]
```

## 6. 测试与验证

```bash
cd ~/vxbot
.venv/bin/python -m pytest tests/test_rsi_framework.py -q -o addopts=""
# 20 passed（全量覆盖率门槛见 pytest.ini，接线后跑全量）
```
