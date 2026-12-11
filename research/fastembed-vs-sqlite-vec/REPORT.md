# fastembed vs sqlite-vec：向量检索选型对比

> Generated 2026-12-11 · depth: quick · 14 sources · workspace: research/fastembed-vs-sqlite-vec/

## Executive summary

- **二者不是竞品，是流水线的上下两段**：fastembed 把文本变成 NumPy `float32` 向量，sqlite-vec 用 SQL `vec0` 表存储和排序这些向量 [1][5]。典型用法是 fastembed → sqlite-vec → FTS5 三路融合，而不是二选一。
- **fastembed 现状**：v0.9.1（2026-10-24），Apache-2.0，Python 3.13 明确支持，依赖 ONNX Runtime 而非 GB 级 PyTorch；默认模型 `BAAI/bge-small-en-v1.5`，384 维、量化 ONNX 约 67 MB [6][7][8]。
- **依赖代价**：Python 3.13 上直接依赖 10 个包（numpy、onnxruntime、tokenizers、huggingface-hub、requests、tqdm、loguru、pillow、mmh3、py-rust-stemmers），加传递依赖约 25–30 个；onnxruntime 需 `>1.21.0` 且排除 1.24.0/1.24.1 [6][10]。
- **sqlite-vec 现状**：最新稳定版 v0.1.9（2026-03-31），文档已跟到 v0.1.10-alpha.4（2026-05-18），仍是 pre-v1、minor 版本允许破坏性变更；纯 C、无服务、MIT/Apache-2.0 双许可 [2][3]。
- **sqlite-vec 能力**：`vec0` 虚拟表支持 float32/int8/bit 三种元素、L2/L1/cosine/Hamming 四种距离；硬上限 8192 维、k=4096、chunk_size=4096，每表 16 个向量列 [9][11][13]。v0.1.9 只有 flat 分块精确扫描；alpha 版新增 `rescore`/`diskann`，`ivf` 仍编译关闭 [14]。
- **混合检索是官方一等公民**：sqlite-vec 官方 notebook 给了 FTS5 `rank` + vec `distance` 两路 CTE 做 RRF 的完整例子（`rrf_k=60`，双路权重 1.0）[15]；注意 FTS5 的 `bm25()` 是越小越好，进 RRF 的必须是名次而非原始分数 [17]。
- **落地坑**：fastembed 默认缓存到系统临时目录，容器里要用 `cache_dir`/`FASTEMBED_CACHE_PATH` 固化并配合 `local_files_only=True` [12]；sqlite-vec 要在每个连接上 `enable_load_extension(True)` 后 `sqlite_vec.load(db)`，而 CPython 的 sqlite3 未必编译了可加载扩展支持，Docker 镜像必须实测 [4][7]。
- **规模判断**：4000 概念、384 维下暴力余弦只有约 150 万次乘加、约 5.9 MiB 向量，精确扫描足够，不必上 HNSW；sqlite-vec 的分区键规则是每键至少数百向量 [12]。
- **更轻的替代**：4000–10000 概念可以完全跳过 sqlite-vec，用 fastembed + NumPy 暴力余弦，向量存 float32 BLOB；sentence-transformers/PyTorch 路线则带来 GB 级依赖，应避开 [1][18]。
- **结论**：如果 vxbot 要走混合检索，最小组合是 `fastembed` + 已有的 sqlite3/FTS5 + NumPy 暴力余弦；只有在需要 SQL 侧 KNN、int8/bit 压缩或多路融合时才加 sqlite-vec。

## Background & scope

用户为 vxbot（Python ≥3.13、pydantic-ai 2.80.0、仅 sqlite3 + FTS5 trigram、Docker 内运行、无向量依赖）评估"FTS5 + 轻量本地 embedding 混合检索"这条路，并问 fastembed 与 sqlite-vec 如何对比。本报告澄清二者层次差异、各自工程约束、依赖与体积代价，以及在目标环境下的组合方式。不覆盖大型向量数据库选型。

## 定位差异：生成器 vs 检索器

fastembed 是 Qdrant 出的 Python embedding 生成库，核心卖点是"轻"——不用 GPU、不下载 GB 级 PyTorch，改用 ONNX Runtime，因此适合 serverless 这类受限运行时 [1]。它输出的是 NumPy `float32` 数组（默认 384 维），本身不负责存储或检索 [18]。

sqlite-vec 是纯 C 写的 SQLite 扩展，在进程内运行、无独立服务，"只需要 CREATE、INSERT、SELECT"，以 `vec0` 虚拟表提供向量存储与 KNN [5][13]。它不生成向量，向量由调用方喂进来，且要求 float32 类型匹配 [18]。

所以正确的问法不是"选哪个"，而是"要不要在生成器和现有 FTS5 之间插入一个 SQL 向量层"。

## fastembed：版本、依赖与体积

截至 2026-12-11，最新稳定版是 v0.9.1（2026-10-24），main 分支在 2026-12-10 仍有提交，仓库约 3.3k stars，维护活跃 [6][16]。项目 Apache-2.0，Python classifier 明确包含 3.13 和 3.14 [6][9]。

Python 3.13 的依赖门槛被单独锁定：`numpy>=2.1.0`、`onnxruntime>1.21.0`（排除 1.24.0/1.24.1）、`pillow>=11.0.0`；核心运行时依赖共 10 个包——numpy、onnxruntime、tqdm、requests、tokenizers、huggingface-hub、loguru、pillow、mmh3、py-rust-stemmers [9][10]。加上传递依赖，完整安装约 25–30 个包，磁盘增量主要来自 onnxruntime（数十 MB）与模型文件。官方没有给出 wheel 的精确 MB 数 [dead end in F1]。

默认模型 `BAAI/bge-small-en-v1.5` 是 384 维、MIT、量化 ONNX 约 0.067 GB，首次使用时下载 [8][11]。可选模型覆盖 25 个稠密文本、4 个稀疏文本、3 个 late-interaction、4 个图像、6 个 reranker，体积从 0.010 GB 到 2.24 GB [12]。官方 notebook 在 Apple M2 Max 上对 12 条文档做 100 次调用，BGE-small 平均约 0.044s，属几十毫秒量级 [15] [single source, 2024-03-30 记录，非目标环境]。

**一个需要澄清的点**：内建模型列表（`fastembed/text/onnx_embedding.py`）里没有 `all-MiniLM-L6-v2`，默认和一等支持的是 BGE 系列；README 的 Qdrant 示例虽写了 MiniLM，但那是 Qdrant client 侧的推理示例。要用 MiniLM 需走 `add_custom_model` 注册，依赖不变。

## sqlite-vec：能力、上限与成熟度

最新稳定版 v0.1.9 发布于 2026-03-31（修 DELETE bug），官方文档已转向 v0.1.10-alpha.4（2026-05-18）；项目仍在 pre-v1，minor 版本允许破坏性变更 [2]。Python 侧 `pip install sqlite-vec`，wheel 覆盖 macOS x86_64/arm64、manylinux x86_64/aarch64、Windows x86_64，另提供 Android/iOS 等 12 个可加载扩展包 [2][7]。

`vec0` 支持 float32（4 字节）、int8（1 字节）、bit（每 8 维 1 字节）三种元素，标量距离函数有 L2、L1、cosine（仅 float32/int8）、Hamming（bit），KNN 默认 L2、可用 `distance_metric=cosine` 切换 [5][11]。硬上限为每列 8192 维、k=4096、chunk_size=4096、每表 16 个向量列 [13]。`vec0` 另有 metadata（≤16 列，支持比较运算，长字符串效率低）、partition key（≤4 列，建议每分片数百向量）、auxiliary（≤16 列，只能 SELECT）三类非向量列 [14]。

**索引类型的现状要特别注意**：v0.1.9 的 KNN 只有 flat 分块精确扫描，没有 SQL 选择器；当前 alpha/main 源码新增了 `flat`、`rescore`、`diskann`，但 `ivf` 仍以编译开关 0 默认关闭，且 DiskANN 不支持 bit 向量、不能与 metadata/partition/auxiliary 列共存 [14] [single source for alpha details]。因此"用 sqlite-vec 就等于有 HNSW 近似索引"是错误预期 [dead end: 官方文档未提供并发/线程安全的明确说明]。

## 组合落地：从向量到融合检索

最小可行代码路径是五步：每个 sqlite3 连接上 `enable_load_extension(True)` → `sqlite_vec.load(db)` → 关闭扩展加载；建 `vec0` 表声明 `float[384]`（必须与实际模型维度完全一致）；把 fastembed 产出的数组 `.astype(np.float32)` 后插入；用 `WHERE embedding MATCH :query AND k = 10` 取候选；把 FTS5 与 vec 两路候选做 RRF 融合 [4][18][19]。

融合细节：[RRF 公式](https://qdrant.tech/documentation/concepts/hybrid-queries/)按名次求和 `1/(k + r_d)`，Qdrant 默认 `k=2`、经典 `k=60` 可配 [19]；FTS5 的 `bm25()` 是"越小越好"且 k1/b 硬编码为 1.2/0.75，所以进 RRF 的必须是 rank 而不是原始 BM25 分数 [20]。sqlite-vec 官方 NBC headlines notebook 给了完整 SQL 版实现：两路 CTE 分别取 FTS `rank` 和向量 `distance` 名次，全外连接后按 `1/(rrf_k+rank_number)` 加权求和，`rrf_k=60`、双路权重 1.0 [15][21]。这套做法不需要额外服务。

并发上，Python `sqlite3` 默认 `check_same_thread=True`、`timeout=5.0`，官方明确提醒跨线程共享连接需自行串行化以免损坏数据；工程上应保持单写者 + 批量事务 + 独立读连接 [4]。

## 容器化与运维坑

fastembed 的缓存默认落在系统临时目录的 `fastembed_cache`，临时目录被清理就会重新下载模型；生产镜像应固化 `cache_dir` 或 `FASTEMBED_CACHE_PATH`、挂可写卷，并用 `local_files_only=True` 让离线冷启动在缺文件时直接报错 [12][18]。

sqlite-vec 的加载依赖 CPython 编译时带可加载扩展支持——Python 文档明确说 `sqlite3` 默认不带，`enable_load_extension` 需要 `--enable-loadable-sqlite-extensions` 编译选项；精简/只读 Docker 镜像必须在构建阶段实测 [4][7]。另外官方建议 SQLite ≥3.41 以正确处理部分查询特性 [2]。

## 规模与轻量替代

对 4000 概念、384 维，暴力余弦约 150 万次乘加、约 5.9 MiB 向量，精确扫描比 HNSW 更合适；sqlite-vec 的分区键应只在每键有数百向量时使用，否则过度分片 [12]。更轻的路线是完全跳过 sqlite-vec：fastembed 生成向量后存成 float32 BLOB/matrix，用 NumPy 做余弦相似度，代码更少、依赖更少 [18]。句子Transformer/PyTorch 路线会带来 GB 级依赖，与 fastembed 的轻量目标相悖 [1]。

## Comparison table

| 维度 | fastembed | sqlite-vec |
|---|---|---|
| 层次 | 向量生成器（文本 → float32 数组） | 向量存储/检索扩展（SQL `vec0`） |
| 最新版本 | v0.9.1（2026-10-24），Apache-2.0 | v0.1.9 稳定（2026-03-31）/ 0.1.10-alpha.4，MIT+Apache-2.0 |
| Python 3.13 | 明确支持，依赖单独锁定 | wheel 覆盖主流平台，需 CPython 编译带扩展加载 |
| 直接依赖 | 10 个（onnxruntime/numpy/tokenizers 等），总计约 25–30 包 | 纯 C 扩展，pip 包本身几乎无 Python 依赖 |
| 模型/存储体积 | 默认模型约 67 MB + onnxruntime 数十 MB | 向量按元素类型存储，float32 4 字节/维 |
| 核心能力 | 25 稠密 + 稀疏 + late-interaction + reranker 模型 | float32/int8/bit，L2/L1/cosine/Hamming，KNN + RRF |
| 上限 | 模型维度由所选模型决定 | 8192 维 / k=4096 / chunk 4096 / 16 向量列 |
| 索引 | 不涉及 | v0.1.9 flat 精确扫描；alpha 才有 rescore/diskann |
| 适用场景 | 所有需要本地 embedding 的场景 | 需要在 SQL 侧做 KNN、压缩存储或多路融合时 |

## Open questions

- 未在目标 Python 3.13 + Docker 镜像里实测 onnxruntime wheel 体积与 sqlite-vec 扩展加载是否可用。
- 未实测 fastembed BGE-small 与 NumPy 暴力余弦、sqlite-vec `vec0` 在 4k/40k/400k 概念下的延迟与内存曲线。
- 官方没有量化 sqlite-vec 的并发写上限或线程安全边界，需要定向压测。
- 未验证模型缓存预烤进镜像后 `local_files_only=True` 的完全离线冷启动。
- `all-MiniLM-L6-v2` 若必须在大模型列表外使用，需实测 `add_custom_model` 在 0.9.1 上的兼容性。

## Sources

[1] FastEmbed — https://github.com/qdrant/fastembed (accessed 2026-12-11)
[2] sqlite-vec releases — https://api.github.com/repos/asg017/sqlite-vec/releases/latest (accessed 2026-12-11)
[3] sqlite-vec — https://alexgarcia.xyz/sqlite-vec/ (accessed 2026-12-11)
[4] Python sqlite3 docs — https://docs.python.org/3/library/sqlite3.html (accessed 2026-12-11)
[5] sqlite-vec API reference — https://alexgarcia.xyz/sqlite-vec/api-reference.html (accessed 2026-12-11)
[6] fastembed releases — https://api.github.com/repos/qdrant/fastembed/releases/latest (accessed 2026-12-11)
[7] sqlite-vec Python — https://alexgarcia.xyz/sqlite-vec/python.html (accessed 2026-12-11)
[8] FastEmbed docs — https://github.com/qdrant/fastembed/blob/main/docs/index.md (accessed 2026-12-11)
[9] fastembed pyproject.toml — https://github.com/qdrant/fastembed/blob/main/pyproject.toml (accessed 2026-12-11)
[10] fastembed PyPI — https://pypi.org/pypi/fastembed/json (accessed 2026-12-11)
[11] Qdrant FastEmbed tutorial — https://qdrant.tech/documentation/tutorials-basics/generate-embeddings-fastembed/ (accessed 2026-12-11)
[12] sqlite-vec vec0 — https://alexgarcia.xyz/sqlite-vec/features/vec0.html (accessed 2026-12-11)
[13] sqlite-vec.c v0.1.9 — https://api.github.com/repos/asg017/sqlite-vec/contents/sqlite-vec.c?ref=v0.1.9 (accessed 2026-12-11)
[14] sqlite-vec.c main — https://api.github.com/repos/asg017/sqlite-vec/contents/sqlite-vec.c (accessed 2026-12-11)
[15] sqlite-vec KNN — https://alexgarcia.xyz/sqlite-vec/features/knn.html (accessed 2026-12-11)
[16] fastembed commits — https://api.github.com/repos/qdrant/fastembed/commits?per_page=5 (accessed 2026-12-11)
[17] SQLite FTS5 — https://sqlite.org/fts5.html (accessed 2026-12-11)
[18] sqlite-vec Python guide — https://alexgarcia.xyz/sqlite-vec/python.html (accessed 2026-12-11)
[19] Qdrant hybrid queries — https://qdrant.tech/documentation/concepts/hybrid-queries/ (accessed 2026-12-11)
[20] FTS5 bm25 — https://sqlite.org/fts5.html (accessed 2026-12-11)
[21] sqlite-vec NBC headlines notebook — https://github.com/asg017/sqlite-vec/blob/main/examples/nbc-headlines/3_search.ipynb (accessed 2026-12-11)
