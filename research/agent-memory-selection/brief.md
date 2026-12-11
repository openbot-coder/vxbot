# Research brief — AI Agent 记忆方案最新格局与 vxbot 选型

- Date: 2026-12-11
- Depth mode: standard (round 1: 4 sub-agents; max 1 follow-up round; target 15+ sources)
- Requester context: 开发者，要求两件事 —— (1) 最新 AI Agent memory 系统方案调研；(2) 结合 E:\src\vxbot 项目给出可落地的选型建议。报告语言：中文。

## Refined question

截至 2026-12-11，主流 AI Agent 记忆（memory）系统有哪些方案、各自技术路线与实测表现如何；对于 E:\src\vxbot 这个具体项目，哪一种方案最合适、如何落地？

## Scope

In:
- 主流记忆系统/框架的产品全景与近 12 个月进展（mem0、Zep、Letta/MemGPT、Cognee、LangMem、Supermemory、Hindsight 等）
- 记忆类型与架构模式（working / episodic / semantic / procedural；向量检索、知识图谱、摘要压缩、分层记忆）
- 公开 benchmark 与实测数据（LoCoMo、LongMemEval 等）及 practitioner 反馈
- 工程落地维度：开源协议、自托管/SaaS、存储依赖、语言 SDK、成本与延迟、集成难度
- 与 vxbot 项目技术栈的匹配度（项目事实由并行 explore agent 提供）

Out:
- 硬件内存 / 操作系统内存管理
- 纯文档 RAG 检索（仅作为记忆方案的对比参照）
- 模型训练层面的记忆（权重、微调）
- 超大规模分布式系统

## Assumptions

- 用户需要的是可执行的选型结论，不是科普综述；报告必须给出推荐与理由。
- vxbot 项目的技术栈、现有实现由独立探查提供；研究阶段不预设结论。
- 今天日期为 2026-12-11，训练数据可能滞后，所有"最新"判断必须来自可访问的联网来源，并标注发布日期。

## Angles

1. 主流记忆系统产品全景与 2025-2026 最新进展（定位、架构、版本、维护/融资状态）
2. 记忆系统的技术路线与架构模式（分层、图谱 vs 向量、压缩摘要、记忆类型；含学术进展）
3. 公开 benchmark 与实测对比 + 开发者社区反馈（准确率、延迟、成本、踩坑）
4. 工程落地维度与选型矩阵（协议、自托管、存储依赖、SDK、定价、集成复杂度）

## Workspace

E:\src\vxbot\research\agent-memory-selection\
