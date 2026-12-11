# Research brief — fastembed vs sqlite-vec（vxbot 约束下的向量检索选型）

- Date: 2026-12-11
- Depth mode: quick (3 sub-agents; 0 follow-up rounds; target 8+ sources)
- Requester context: 开发者，正在为 vxbot（Python ≥3.13、pydantic-ai 2.80.0、仅 sqlite3 + FTS5 trigram、Docker 内运行、无 embedding/向量库依赖）评估"FTS5 + 轻量本地 embedding 混合检索"这条路。用户问 fastembed 与 sqlite-vec 的对比。报告语言：中文。

## Refined question

fastembed 与 sqlite-vec 各自是什么、能否在 Python 3.13 + Docker + sqlite3 环境下使用、能力/性能/许可/维护状态如何，以及二者是互斥还是互补、如何组合落地。

## Scope

In:
- 两者的定位差异（生成器 vs 存储/检索扩展）、最新版本、Python 版本与平台兼容、安装方式、依赖体积
- fastembed 支持的模型、默认模型、ONNX Runtime 依赖、量化/多线程、CPU 延迟量级
- sqlite-vec 的安装（.load / Python 包）、向量类型与距离函数、KNN 查询能力、与 FTS5 混合检索方式、已知限制
- 在 vxbot 约束下的组合方案与坑

Out:
- 大型向量数据库（Qdrant/Milvus/pgvector）选型
- 上一轮已覆盖的 mem0/Zep/Harness 细节

## Workspace

E:\src\vxbot\research\fastembed-vs-sqlite-vec\
