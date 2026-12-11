# Research brief — Karpathy LLM Wiki 知识库管理方式

- Date: 2026-12-11
- Depth mode: quick (round 1: 3 sub-agents; 0 follow-up rounds; target 8+ sources)
- Requester context: 开发者，上一轮已调研 Agent memory 选型；本轮想理解 Karpathy 那个 gist 里讲的 LLM Wiki 构想与具体管理方式。报告语言：中文。

## Refined question

Karpathy 在 2026-04 的 `llm-wiki.md` gist 中提出的 LLM Wiki 是什么、它如何管理知识库（架构、操作、索引、维护），以及社区实战中哪些做法有效、哪些边界需要注意？

## Scope

In:
- 原始 gist（一手）的三层架构、三大操作、index/log、可选工具、适用与不适用边界
- gist 评论区（1185 条）中被反复验证的实战经验、批评、规模上限
- 社区实现与工具链（qmd、Obsidian 生态、Farzapedia 等案例）
- 与 RAG / agent memory 的本质区别；企业场景落地的缺口

Out:
- 泛泛的 RAG 教程、向量数据库选型
- 上一轮已覆盖的 mem0/Zep/Harness 等记忆方案细节（仅做必要对照）

## Core primary source

https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f (llm-wiki.md, created 2026-04-04, updated 2026-12-11, 1185 comments)
raw: https://gist.githubusercontent.com/karpathy/442a6bf555914893e9891c11519de94f/raw/6b0cef32d73931fcab7498a7e82208e3ea41ee6f/llm-wiki.md

## Angles

1. gist 评论区的实战经验、批评与规模边界（一手社区证据）
2. 工具与实现生态：qmd、Obsidian 插件、社区落地案例
3. LLM Wiki 与 RAG / agent memory / 企业知识库的对比及适用边界

## Workspace

E:\src\vxbot\research\llm-wiki-management\
