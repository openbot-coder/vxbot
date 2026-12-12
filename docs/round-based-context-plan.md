# v0.6.x 方案：按轮次截断上下文（最大导入轮次 / 最少保留轮次）

> 状态：**已实施**（v0.6.1，2026-12-13；含 append-only 实测确认与 recall 合并 FTS）。

## 1. 结论

可行，且与现有 token 压缩**互补**：

- 轮次截断是确定性保底——不受 token 估算口径影响，到点就截
- token 压缩是精细控制——按真实上下文占比决定何时压缩

建议两者都保留：轮次截断先做（保底），token 压缩后做（需要把 `context_window` 默认值从 1 亿改成真实值才有效）。

## 2. 参数定义

| 参数 | 默认值 | 说明 |
|---|---|---|
| `max_import_rounds` | 100 | 历史轮数达到此值时触发截断 |
| `min_keep_rounds` | 50 | 截断后保留最近 N 轮 |

约束：`1 <= min_keep_rounds < max_import_rounds`，违反时启动报错。

行为：历史超过 100 轮 → 在**下一轮请求前**截取最近 50 轮 → 之后继续累积到 100 轮再截一次，形成锯齿。

## 3.「轮」的定义

一个「轮」= 一个 user turn 块：从一条含 `UserPromptPart` 的 `ModelRequest` 开始，到下一个 user turn 之前的所有消息（含该轮的 assistant 工具调用与工具结果）。

直接复用 `compaction.py:split_blocks()` 的分块逻辑（它已经保证切口不拆散 `tool_call` / `tool_result` 配对，且切口落在 user turn 边界）。注意：

- 首块（system + 原始任务）恒保留，不计入可截断轮数
- 当前正在回答的轮次恒保留

## 4. 实现位置：两种取舍

### 方案 A：`ProcessHistory` processor（简单）

在每轮模型请求前，数 messages 里的 user turn 数，超过阈值时保留最近 N 个块，前面插入一条提示消息：

```
[上下文已按轮次截断：省略 N 轮历史；完整历史仍在会话库中，可用 bot-cli session-search 查询。]
```

- 优点：一处实现，复用现有 `split_blocks`，对所有场景生效
- **append-only 已实测确认**：pydantic-ai 的 `save()` 用 `stored_boundary(conversation)` / `new_message_index`，只追加该边界之后的新消息；capability 对历史的裁剪/改写不写回存储。4 轮截断实测 store 消息数 3→6→9→12 只增不减（`tests/test_pai_agent.py::test_store_append_only_after_round_trim` 锁定该行为）

### 方案 B：恢复时截断 + append-only 保存（保留完整历史）

在 `core.py:run_agent` 里，`load_latest` 拿到完整 conversation 后，先把发给模型的 history 截断到最近 N 轮；保存时只把**本次新产生的消息**追加到原始完整 conversation，而不是用截断后的版本覆盖。

- 优点：SQLite 始终保留全量历史，截断只作用于模型视图，符合"原始日志 append-only"
- 代价：需要自己处理 `new_messages()` / 增量追加与 `usage` 的保存，改动更大

**默认建议：方案 A**（简单、符合「导入轮次」语义），前提是接受早期历史不再从会话库恢复；若需要保留全量历史，选方案 B。

## 5. 与现有压缩机制的关系

```
每轮请求
  ├─ ProcessHistory: memory 索引注入（末尾）
  ├─ ProcessHistory: 轮次截断（本方案，保底）
  └─ CompactionThreshold: token 压缩（需改 context_window 为真实值才生效）
```

轮次截断后仍可能出现「50 轮但工具输出巨大」的超限——此时靠 token 压缩兜底。两者不冲突，但要注意执行顺序：先截断（确定性、便宜），再判断 token 阈值（昂贵、需 LLM 摘要）。

## 6. 风险

1. **轮数 ≠ token**：50 轮超长工具输出仍可能超模型上限，必须保留 token 压缩作为第二道防线
2. **早期上下文丢失**：模型不再看到被截掉的轮次；靠 memory 索引（每轮注入）与截断提示缓解，重要信息应写进 memory
3. **tool 配对**：必须从 user turn 边界切，不能拆散 assistant.tool_calls 与 tool 结果——复用 `split_blocks` 已保证
4. **fork/branch**：方案 A 会物理删除早期条目，可能影响分支会话的历史链（之前审查发现的 `delete_record` 问题同类）；方案 B 无此问题
5. **锯齿式抖动**：100→50→100 的反复截断会让模型周期性失去中间上下文，任务连续性下降；若发现明显退化，可改为「保留头部任务 + 截断中间 + 保留尾部」而非纯尾部截断

## 7. 审批结果（2026-12-13 已确认）

1. 选**方案 A**（ProcessHistory 截断）；实测确认 SQLite 保持 append-only，历史不缩短。
2. 默认值 **100 / 50**（`max_import_rounds=100`、`min_keep_rounds=50`）。
3. 同时把 `context_window` 默认值改为 **128000**，让 token 压缩真正生效。
4. 截断时**保留头部原始任务**（保留头 + 截中间 + 留尾）。
