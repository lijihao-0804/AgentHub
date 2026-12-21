# AgentHub RAG 进度与成果入口

## 2026-12-21 第六轮冻结知识语义筛查

来源基线 `20b754a888633a02f26257be4404b399b9dcaf8f`，实现 `52744da86db83397aeecef60d33756ef718beb6d`。见[第六轮验收](AGENT_EVALUATION_INDEPENDENT_20261221.md)中的策略、错误码和复跑命令。

- [预检](../../packages/evaluation/contamination.py)对标记题按冻结修订分窗，在定稿、创建运行和派发前验证本地编码器、策略和扫描范围。本机临时 PostgreSQL 16 定向集成测试共 10 项通过，覆盖跨语言跨块命中、工作区与分区隔离、定稿后尾块缺失等情况。
- [八对离线探针](../../benchmarks/experiments/evaluation_semantic_controls.py)使用多语言 MiniLM，阈值 0.80。3 对近义表达均检出，5 对不同义表达中 1 对误报，模型未能区分周一和周二闭馆。语义命中单独拦截并要求复核。不能据此证明污染，也无法排除定稿前已丢失的连续尾块或未标注泄漏。没有更改线上检索默认值。

## 2026-12-21 第五轮检索污染与独立评测

来源基线 `3dc5f519f1561e4d25a06ded31a78c2394311cae`。预检见 `310ca087`，对照见 `68b7c172`，独立确认见 `51bbf7b9`。[第五轮验收](AGENT_EVALUATION_ENGINEERING_20261221.md)记录完整结果与复跑方法。

- [冻结预检](../../packages/evaluation/contamination.py)在定稿、创建运行、派发前核对选中分区的排除列表，覆盖文档修订和跨版本完全相同的块摘要。本机一次性 PG16 定向集成测试共 10 项通过，包含真实快照命中、异工作区、成员缺失及索引缺失。没有测改写、重切块和线上索引，未标记样本不提供无污染保证。
- [联合干预](../../tests/integration/test_eval_retrieval_interventions.py)4 项通过。固定两个合成家族的排名、标题及插入长度，仅去当前污染时宽窄预算下错误动作均为 2/2。仅去历史时窄预算降至 0/2，宽预算仍为 2/2。同时去掉两种来源后均为 0/2。采用项目上下文预算策略和脚本动作，未调整生产检索默认值或删除用户历史。

## 2026-12-21 第四轮检索、记忆和故障恢复

来源基线 `fce02288048ff091be90f136b2b5d642402af35a`。产品修复见 `3764b495`、`a03252bf`，离线污染对照见 `c82b873c`。详见[第四轮验收](CONTEXT_MEMORY_RECOVERY_AND_EVALUATION_20261221.md)和[智能体评测跟进](AGENT_EVALUATION_FOLLOWUP_20261221.md)。

- [回收和记忆恢复](../../tests/integration/test_rag_memory_recovery.py)在独占 PG16、Redis 7 和 Qdrant 1.13.6 上执行。原本接受 ACKNOWLEDGED 并将其视作完成，GC 预检还会等锁超过 4 秒。改为要求 COMPLETED，锁冲突 0.578 秒返回 busy，丢删除回执后无重删。模拟文档表阻塞，释放后新批次 0.390 秒写入 1,025 点。未证明第三轮自然停顿的根因。该组与相关回归共 21 项通过。
- [多语召回](../../tests/integration/test_mem04_local_minilm.py)用 CPU MiniLM 384 维和 257 条合成记忆。12 个刻意避开字面重合的意图，词面 Top8 为 0，混合 Top1 为 11，Top8 为 12。第二批异常时前八与纯词面一致。没有测 BGE-M3 或生产分布。
- [扫描件和混排](../../tests/unit/test_rag06_mixed_local.py)等 38 项通过。12% 噪点加 6° 倾斜的一页从空白改善到 34 个字符中 1 处编辑差异。Word 导出的标题与大图混排 PDF 由正文 0/3 行改善至 3/3。DOCX 嵌图仍漏读，旧 DOC 不支持，未扩大到任意多图。
- [160 格污染对照](../../tests/integration/test_eval_retrieval_contamination.py)中，带标记答案的暖态队列正确 20/20，安全答对 0/20。检索和预算走项目实现，回答、动作与向量为脚本。需要在独立主题上拆开当前证据与历史输入两项干预。未据此修改路由、重排默认值或部署。

## 2026-12-21 第三轮检索实测

来源基线 `e9f815f4036396a9d2f66a23d975ed9a90a89af3`。检索、回收与解析修复见 `1b8447d5`、`242808bb`。[逐项结果及复跑方式](CONTEXT_MEMORY_PRODUCTION_VERIFICATION_20261221.md)覆盖 RAG-01 至 RAG-09。

- 真实 PostgreSQL、Qdrant 1.13.6、CPU MiniLM 384 维与 BM25，两个工作区各 1,025 点。单并发 4.31 QPS、p95 392 ms，8 并发 10.60 QPS、p95 1,042 ms。首次联合压测在批量写入时停滞，根因未定。增加命令超时后复跑通过。32 种合成短文本重复使用，未计模型路由或重排，未测线上质量与 BGE-M3。
- 并发创建集合可遇冲突和短暂不可读，现有限重读并验证契约。回表核对文档和修订归属。只对版本表启用 RLS 曾让回收误选一个引用点，改为保护整页，可能多留。删除前改属的点在 64 个候选中得到保留，其余 63 个成功删除。
- 解析器修正 Word 手动分页与独立分节混合时的页数下界，英文和中文扫描件均由真实子进程识别。检索专项单测 119 项、Docker 集成 14 项均通过，未测试复杂版面准确率。
- 阿里云合成实测单跳仅发路由请求，双跳再发拆分与互补选择请求。候选与重排为本地替身，两条路线均保留两个结果。样本不足以调整默认策略，未使用真实业务数据或留出集。

## 2026-12-21 第二轮独立审查

以 `fb92c637cf49936397493c2bcc485f9b274f162b` 为基线。生产修复见 `86a0d5d7` 与 `4c46c727`，逐项证据见[独立审查记录](CONTEXT_MEMORY_INDEPENDENT_AUDIT_20261221.md)。

- 新发布的知识绑定会冻结稀疏模型、模式与生效的 BM25 参数。隔离测试复现了非 BGE 稠密 API 被误判为稀疏模型漂移，以及参数变动未被拦截。修复后两者均通过，历史快照不补写。切换 BM25 仍需重建对应索引。
- 验证标题过滤前的快照完整性、检索回表范围、Onyx 返回上限与紧凑投影。修复多跳共享首条结果挤占下一跳配额、英文代词误改写、异常日志泄露查询文本。隔离 PostgreSQL 和 Qdrant 覆盖并发引用变更与行级安全隐藏父记录的负例。无法核验时保留候选向量，未清理现有库。
- `test_rag06_parsing.py` 与 `test_rag_second_review.py` 在隔离环境共 31 项通过。验证了 Word 分节页数限制、三种 Office 文件与英文扫描页。首次仅给父进程增加依赖路径，子进程按设计清除该路径后解析失败。为测试环境安装同一套依赖后通过，未放宽生产隔离。未测中文 OCR 或生产规模吞吐量。
- 本地 BGE-M3 在 113 条合成私有记忆上测试 6 个问题。原固定阈值让每问全部命中，高显著性无关项始终排第一。加入相对筛选并限制显著性加分后，每问语义命中 1 至 3 条，首位命中从 0/6 到 3/6，前二从 3/6 到 6/6。仍有 3 问受词面干扰。该结果仅用于记忆召回回归，不能外推为知识库质量提升。

## 2026-12-21 检索与上下文加固

开发基线 `f91ccfb96d89e6499bf02c461088c92597d3e82a`。Dense 和 Sparse 并行召回，多快照有界并发。文档标题和排除的 chunk ID 在已授权快照内生效，补齐时保留 `already_seen_count`。无过滤条件时保留原查询对象，避免选择回执丢失。

本地隔离 Qdrant 1.13.6 的 2 项集成测试验证五个 keyword 索引、租户与快照隔离，以及 1,025 个修订分批后的全局排序。测试发现入库时缺少文档标题，已把 Document.name 传递到新点位。旧点位需要另行重建索引，未改写线上数据。分片限制单个请求体积，仍需获取快照成员。未测生产规模吞吐量。

通过 `evidence_set_selector=tier3_adaptive` 可选择 16-token 路由与首轮检索并行。生产默认策略保持不变。路由测试覆盖超时、无定价、重排失败、取消及跨租户拒绝。ASGI 和选择器回归合计 37 项通过。阿里云合成探针验证了通用工具回读，不能用于推断检索质量提升。

### 检索、解析与回收复核

- RAG-01 至 04 的实现可追溯至 `d635e1c5`、`8f767892` 和 `25bfee49`。全量单测暴露单快照 Onyx 排序变化和跨快照断言依赖原始分数的问题。单快照显式 Onyx 继续按原分数排序，跨库测试按修订与快照的真实对应关系核对出处。
- RAG-05 见 `a2230998`。按 `AGENTHUB_VECTOR_GC` 中工作区的 `dry_run` 配置生成预览，逐页审核摘要。清理前以短事务和 NOWAIT 锁复查当前修订、历史快照、发布及实验引用。受保护、状态不明、缺少批准或锁冲突的候选不删除。隔离 PostgreSQL 回归和离线向量适配器测试通过。未清理现有向量库。
- RAG-06 见 `51199460`、`ae8bc316`。按需启用 `AGENTHUB_KNOWLEDGE_OFFICE_ENABLED` 及 `AGENTHUB_KNOWLEDGE_PDF_MODE=layout` 或 `layout_ocr`。修复了省略头部结束标记时 HTML 正文丢失、XLSX 稀疏列错位、DOCX 文本框重复及 PPTX 软换行粘连。默认环境的解析专项 82 项通过，4 项因缺少可选依赖跳过。隔离安装完整依赖后 86 项通过，验证双栏顺序和扫描 PDF 英文 OCR，正确读出 `ORBIT 2026`。测试环境为 Tesseract 5.5.4、Leptonica 1.87.0、tesserocr 2.13.0。部署需要语言数据及 `TESSDATA_PREFIX`，缺语言模型会明确失败。未验证中文 OCR。DOCX 的分页上限只能依据文件内显式分页标记判断。
- RAG-07 见 `51199460`。默认保留 log-TF，按需配置 `AGENTHUB_KNOWLEDGE_SPARSE_MODE=bm25`，长度归一化参数须和索引一致，需另行重建对应索引。覆盖版本隔离、权重与长度归一化测试。未回填现存集合。
- RAG-08、09 见 `8f767892`。无共享重排模型时按查询和快照内局部名次轮转，保留每跳候选预算与重复项补齐。共享重排模型可全局重排。可选 `contextual_rewrite_v1` 仅查看获准进入当前上下文的用户历史。专项测试覆盖指代判断、跨快照重复片段、旧配置及发布冻结。启发式规则的生产命中率和跨语种收益未测。

2026-12-20，Wave 8 在跨数据集公开语料 `2WikiMultiHopQA`（`Framolfese/2WikiMultihopQA` validation，SHA-256 `408e2dbb...`）构建严格零重叠 DEV 120（60 2-hop + 60 4-hop `bridge_comparison`）与独立确认集 120（ID / 规范化问句 / 支持段落连通组重叠均为 0），使用本地 BGE + Qwen3-Rerank + `deepseek-v4.1-flash-1214`（T=0）完成 240 题四路实模对照（1,680 次调用，总计 ¥4.157016 ≤ ¥15 上限）。在 DEV 120 上通过 5 折交叉验证拟合冻结无泄露 Router A（¥0 12 维检索+问句结构特征）与 Router B（16-token Flash 语义路由），在锁定独立 120 题上：`R1` F1 0.4984（¥0.5339）、`R3` F1 0.5213（¥0.6502，Recall 98.75%）、`R6b` F1 0.5208（¥0.8165）、`R_tier3_v2_A` F1 0.5212（¥0.7349，被 `R3` 轻微支配）、`R_tier3_v2_B` F1 **0.5248**（4-hop F1 0.6202，计入 ¥0.1022 路由费用后总成本 ¥0.7402，较 `R6b` 降本 9.3%、E2E P95 降 25.5%，严格站上 Pareto 前沿 `{R1, R3, R_tier3_v2_B}`；相对 `R3` 的 ΔF1 `+0.0035`，95% CI `[-0.0144, +0.0248]` 跨零，保持研究分支不改生产默认）。[2Wiki 三级路由报告](exp-e50-2wiki-tier3-router-report.md) · [隔离审计](evidence/exp-e50/2wiki_scope_audit.json) · [完整证据](evidence/exp-e50/2wiki_tier3_evidence.json)

2026-12-18，Wave 6 在 MuSiQue-Ans train 隔离抽取 60 道 3-hop 与 60 道 4-hop，落盘选段顺序、正文哈希和生成上下文，完成 600 条五臂答题。R3→R6b 可见完整证据 16.67%→21.67%，总体 ΔF1 +3.06 pp，95% CI [−1.93,+5.99] pp。固定上下文下开放思考使 F1 下降 10.94 pp，CoT 臂 120 条缺少 evidence_chain。正式生成后发生客户端关闭错误，全部数据离线核对完成，修复后未重跑。[五臂结果](exp-e48-highhop-120-report.md) · [隔离审计](evidence/exp-e48/musique-train-scope.json)

2026-12-18，Wave 5 对 E4.7 的 100 条 R6b 逐题结果及选择回执做固定输入审计。选段回执保存排名索引，缺少有序候选映射与最终生成上下文。E4.8 标记 `BLOCKED_FIXED_CONTEXT_NOT_PERSISTED`，新增费用 ¥0。[审计报告](exp-e48-multihop-reasoning-report.md) · [审计证据](evidence/exp-e48/context_audit.json)

2026-12-18，Wave 4 在 E4.6 的同一 60 题高跳诊断批上验证按跳重排。R6a/R6b 可见完整证据分别为 23.33%/26.67%，R3 为 15%；R6b−R3 的 ΔF1 +1.85 pp，95% CI [−1.22,+7.04] pp。全新隔离 40 题均为 2-hop，R6b 相对 R1 的 ΔF1 +17.38 pp（95% CI [+4.68,+30.49] pp），相对 R3 +3.30 pp（95% CI [−2.84,+10.82] pp）。保留 R6a/R6b 的证据与回答质量分离结果和高跳外推限制。[R6 报告](exp-e47-per-hop-rerank-report.md) · [冻结范围](evidence/exp-e47/scope.json) · [逐项实模结果](evidence/exp-e47/summary.json)

2026-11-24，基于 `43e3093` 新增可选的 OpenAI/百炼兼容 `OpenAICompatibleDenseEmbedder` 与 `OpenAICompatibleReranker` 适配器（保持本地 BGE 默认不变，14 项单测与 ruff 通过），并完成 SciFact、QASPER 与 MuSiQue 三基准系统对照。SciFact Test 300 上 `qwen3.7-text-embedding` + `qwen3-rerank` 将 TOP20 召回由 87.51% 升至 93.60%（纯 Dense nDCG@10 达 0.7903），553 题确认集 TOP20 由 86.46% 升至 92.04%（`flash` 版降至 85.01% 不建议替换）。QASPER 72 题向量对照中 `structural_v1` 搭配 `qwen3.7` + `qwen3-rerank` 将跨 32 篇 TOP5 完整证据由 22.2% 升至 41.7%（本地 BGE 下也由 22.2% 升至 30.6%）。MuSiQue 200 题生产 `consumer_replay` 链路中，`qwen3-rerank` + `complementary_v1`（关思考 198/200 生效）将模型可见证据召回由 78.2% 升至 91.4%、完整证据集合率由 55.0% 升至 78.0%（纯 Dense 降至 74.0%）。[三基准数据、负结果与适配器说明](rag-qwen37-api-benchmark-20261124.md)

2026-11-20，实测关闭选句推理与保留空截断回执。固定历史证据的三题全部恢复交付，p6 完整通过，p4 漏选规则，p7 原输入缺 R@3。真实入口每臂 17 题都交付，新题均 8/8 严格通过，旧题均 7/9 严格通过。候选完整答案少一题，PR #27 未过门槛。98 笔供应商回执全部确认，费率估算 0.52546000 元。[Agent 首答、用量及逐题结果](pr27-selector-repair-20261120.md)

2026-11-20，在 `c721243` 上测试论文选句回填 `15095e3`。固定历史证据恢复 3/4。真实入口新题严格通过从 7/8 到 8/8，历史回归从 6/8 到 5/8。p4、p6、p7 的选句轮均触及 2,048 token 上限，无可见正文。100 次调用全部有回执，费率估算 0.65600064 元。PR #27 未过合并门槛。[逐题证据和费用](pr27-sentence-delivery-20261120.md)

2026-11-20，从 `0ff247a` 到 `71b7f19`，通过实际工作区线程配对复测 9 道论文题和 14 道数分题。纯表格交付从 3/9 提升到 9/9，论文严格通过从 8/9 降到 1/9。PO-EMO 的混淆矩阵曾由第三次搜索找到，最终逐字摘录策略实际触发 7 次，均未返回答案。全程 95 回合、301 个模型回执，按回执估算 1.21993536 元。PR #27 保持开放，主线维持原默认。[配对报告、失败定位和计费](pr27-paper-table-closure-20261120.md)

2026-11-20 从 `e4292ac` 开始，验证了工作区论文研究的真实模型入口和同步引用回查。QASPER 三篇论文走上传、worker、BGE-M3 和固定快照；种子词典及随机森林题的核心结论有据，PO-EMO 仍漏掉标注者标签的混淆矩阵。12 篇语料的受控检索对照和 BGE 实收成绩分别列出。[逐题结果与限制](business-agents-field-20261120.md)

2026-11-19 从主线 `4a0daa2` 审阅入库、证据预算、引用和网关计量。278 题的历史候选池重放逐项保留原选段，401 条已确认回复覆盖 342 次问答，仅 W13 改为正确拒答。三道上传至问答的本地 HTTP 实测均符合预期，外部模型调用为零。历史 57 次输出截断仍单列。[缺陷、回归与验收边界](rag-pipeline-correctness-20261119.md)

2026-11-18 一般文本的预算实验固定 553 道 SciFact 题的候选融合与 BGE 重排。512 个估算正文 token 中合并同源重叠区间，让完整依据从 277/379 到 285/379，8 题新增、0 题丢失。当前按研究策略交付，线上引用仍需多块定位契约。[逐题结果与边界](../../benchmarks/public_rag/experiments/source_span_budget/README.md) · [本轮工作区整体验收](workspace-quality-20261118.md)

2026-11-18 从 `f2822c3` 修复 MinerU 表格中多层列名的丢失。两张 W3C 公开示例表、14 条冻结查询经过 PostgreSQL、离线 BGE 和生产检索路由。有答案题重排第一均为 10/10，严格抽取值和源单元格同时正确由 2/10 提升到 10/10，缺失条件拒答均为 4/4。在3B本地受限解码的真实引用问答中，值与引用同时正确由1/10到7/10，正确拒答由1/4到2/4，仍有两题值对引错。0.5B失败、语法编译降级和首笔云端401另行记录。[多层表头实验与复现](rag-table-header-evidence-20261118.md)

2026-11-18 从 `9a27147` 增加工作区精确向量复用，稠密和稀疏独立指纹，新修订保留自己的块 ID 与引用位置。最终生产版本 `6d2b731` 用两篇真实 Git 修订完成结构切块、默认固定窗口各四对。结构切块新版每路少编码 105/132 块（79.55%），上传至 READY 中位耗时下降 30.13%；固定窗口少算 0/23，耗时增加 8.79%。640 条引用定位核对全部通过，结构实验两次旧快照的 Top5 尾部出现差异。细节、逐轮数据、负结果和复现见[交付报告](document-vector-reuse-20261118.md)。本轮模型本地离线运行。

2026-11-17 从 `fafe4aba` 增加 Windows 离线 OCR（`32c0df1`）、布局与表格导入（`baf2caf`、`30f7ff4`）和修订级切块（`8c84de4`）。QASPER 训练集 72 题的单篇文章 BM25 前六命中为固定 28、段落 30、自适应 27。两种可选策略分别丢失原先命中的 9、10 题，继续默认固定窗口。本轮外部模型请求为 0。测试覆盖真实 PostgreSQL、上传、worker 重投、冻结证据与检索入口。实现、复现命令与指标口径见[交付和验收](document-ingestion-and-delegation-20261117.md)，逐题变动见[配对结果](evidence/chunk-strategy-replay-20261117.json)。

2026-11-16 本地主线整合收录运行时修复（`0ad18de`）、旧版本读回验证（`debdb84`）与研究摘要（`97708fd`）。学习入口见[开发历程](../development-history/index.html#view=recent)。

2026-11-15 记录。本轮成果已选择性整合回原项目 `E:\JAVA\AI+agent\AgentHub`，当前本地开发分支 `codex/local-main-synced-20261115`。今后默认在原目录使用主题分支和小提交，不另开项目副本；历史研究副本仅保留。未推送、未部署、未切默认，业务库未迁移。

## 当前成果

- [12题四臂真实比较与归因](rag-crossversion-r2-result-20261115.md)：旧默认10/12、当前默认9/12、互补9/12、充分证据诊断8/12。互补没有净增且新增误拒；总输入2.23倍、费用2.04倍，不支持切默认。
- [逐题派生失误表](evidence/rag-crossversion-r2-20261115/question-failure-matrix.csv)、[配对汇总](evidence/rag-crossversion-r2-20261115/paired-summary.json)、[真实PG持久化对账](evidence/rag-crossversion-r2-20261115/real-postgres-reconciliation.json)。
- [冻结协议](rag-crossversion-r2-protocol-20261115.md)、[原目录免费复核/历史材料定位](rag-crossversion-r2-reproduce-20261115.md)、[本次整合验收](agenthub-local-rag-integration-20261115.md)。
- [RunStep迁移验收](run-step-kinds-acceptance-20261115.md)：原 `f32f66c`、`c3ea72b` 依次带回为 `5b1858c`、`b03cc73`，6文件最小修复，没有引入失败候选。

正式112笔请求全部有回执，新增UNKNOWN为0；保守估算新增¥0.954522，含历史139笔usage及两笔UNKNOWN预留累计¥1.923046。不是供应商账单。本次本地整合请求0、费用0；账本CLOSED，不重发旧UNKNOWN。

## 重要阶段与封存位置

表中前序文件位置相对于**各自封存checkout**，不是声称文件已经全部带入本仓库。封存根/目录和免费复核命令见[复核说明](rag-crossversion-r2-reproduce-20261115.md)。本地已有10月研究报告也继续保留，见[原研究保留索引](rag-research-retention-20261115.md)。

| 提交 | 阶段与结论 | 封存目录 / 报告相对路径 |
|---|---|---|
| `73a287a`、`47bf311`、`16463a0` | P01/D01停在失败；两笔UNKNOWN保留，wire/SDK离线排查 | `agenthub-support-scope-r1` / `docs/reviews/e2e-scope-20261115.md`、`e2e-scope-amended-20261115.md` |
| `d1f9131`、`d85c87c` | D02单次真实链路成功，只证明回执链路 | 同上 / `docs/reviews/d02-result-20261115.md` |
| `14694e2`、`4d0f9cc`、`6d6e9a2` | 18题默认13/18、范围候选4/18，候选否定 | 同上 / `docs/reviews/e2e-formal-result-20261115.md`、`evidence/e2e-formal-20261115/failure-matrix.csv` |
| `4853fea`、`3f768c5`、`1023d8f` | 16题7/16→9/16，联合门失败；H未过可靠性门 | 同上 / `docs/reviews/slot-state-result-20261115.md` |
| `e8be4e8`至`248daa8` | 免费跨度配准36组响应不变；语义改善未认证 | 同上 / `docs/reviews/span-registration-result-20261115.md`、`rag-source-comparison-design-20261115.md` |
| `1b05224`至`efa786a` | 来源分段/邻窗/父条款交付三组均10/10，增1905近似token；扩展关闭 | 同上 / `docs/reviews/delivery-segments-result-20261115.md` |
| `6e5e6f8`、`05261cc`、`c047042` | ConditionalQA 34题：仅1题1文档确定top6漏项，未过机制门 | 同上 / `docs/reviews/conditionalqa-trace-result-20261115.md` |
| `2c32fd6`、`bcade96`、`69f7358` | LegalBench 35文档728块28题；标签/身份/容量限制，结束扩段研究 | 同上 / `docs/reviews/legalbench-privacy-final-result-20261115.md`，完整逐轮索引为`AGENTHUB_RAG_PROGRESS.md` |
| `df13914`、`c2240b1`、`c4eb5f4` | 已审产品切片合并远端，再与原本地开发内容三方整合 | 本仓库 / `docs/reviews/agenthub-release-readiness-20261115.md` |
| `a532002` | 首批15题/11可裁定，零付费、关闭；发现PG步骤约束遗漏 | `agenthub-crossversion-20261115` / `docs/reviews/rag-crossversion-result-20261115.md` |
| `f32f66c`、`c3ea72b` | 两类步骤最小修复与真实PG/旧读取验收 | `agenthub-run-step-fix-20261115`；已带回本仓库 |
| `2478f1d`、`cbd179e`、`5fcc53e`、`577b387` | 第二批24组先审16合格8UNKNOWN，固定12正式；执行完成、负结果收口 | `agenthub-crossversion-r2-20261115`；精简结果已带回本仓库 |

没有把改评分口径当提升：R206等价关系表达对四臂一致处理；严格要求字面0.89会四臂同减一题，配对差不变。评阅为内部AI同伴，非新增人工金标。12个指定来源英文金融题不代表中文客服或生产总体。

后续若用户授权新质量工作，优先针对有原文支持的单位、指数基准、计算和范围理解提出可证伪方案，另冻新题；不在本轮样本上循环调参，不复活失败默认候选。

## 2026-11-18 召回历史复测

从 `8ba285b` 的检索实现重新编码 SciFact 的 5,183 篇全文、9,189 个分块和 809 个训练查询。553 题的双路基线与 BM25 替换补位逐题重现了候选、前五和完整依据四组历史评分。固定 20 块时，BM25 使候选来源 539→547 对，前五完整证据 342→339 对（新增 3、丢失 6）。保留 20 块再追加 BM25，前五完整依据 342→342，等深度的双路 RRF 续取为 343。两种扩容均多打分 8.89%。另从 QASPER 原文复算 72 题，固定、段落、自适应切块的前六完整证据仍为 28、30、27 题。两个语料均使用公开 TRAIN。17 项检索回归和 3 项历史复核自测通过，本轮离线外部模型请求为 0。[复现、逐题进退与限制](rag-retrieval-rebuild-20261118.md)

## 2026-11-18 北京工作区路由和表格问答复核

以项目原配阿里云路由重测两张公开 W3C 表。真实问答入口对 14 题各跑两个版本，值对且引用覆盖金标单元格的可答题为 3/10 与 10/10，首次 HTTP 请求正确拒答为 3/4 与 4/4，两臂直接在首个模型回复正确拒答均为 0/4。连同冻结证据抽取对照，本轮合计 63 次供应商请求，对应 63 个不同回执，费率估算 0.163492 元。上轮 401 仍单列，已曝光小样本用于机制诊断。[问答入口、配对记录和计费](workspace-appearance-and-live-rag-20261118.md)


## 2026-12-17 E4 协议脚手架与 MuSiQue 候选池基线（R0–R4 未运行）

新增 `benchmarks/experiments/e4_rag_e2e/` 协议脚手架（R0–R4 五臂定义、R4 的 5 个运行时可见特征与触发函数、必报指标与 4-hop 漏斗阶段）。用冻结的 MuSiQue confirmation candidate pool（200 题，139 组：2-hop 114 / 3-hop 59 / 4-hop 27）复算基线：plain_small 完整证据 0.51，heading_fill 0.80；4-hop 完整证据仅 0.333（2-hop .947，3-hop .729）——4-hop 是最大损失段。**R0–R4 端到端生成未执行（需真实生成模型与 consumer_replay 接线，本轮 ¥0，无伪造数字）**；`docs/reviews/exp-e4-report.md`、`docs/reviews/evidence/exp-e4/`。结论与局限：仅候选池静态诊断，不代表端到端质量/成本结论。

后续五臂固定百炼 `deepseek-v4.1-flash-1214`，温度 0，关闭思考。答案输出上限 512 token，额外选证据步骤上限 768 token。已用冻结的 `structured5` 消费路径跑 5 题，全部返回有效 JSON，0 截断，按忙时费率估价 ¥0.025454。[输出限额小样本结果](evidence/exp-e4/answer_generation_pilot_1214.json)

已从经哈希验证的 MuSiQue-Ans DEV 语料中预留 120 题确认样本，共 62 个支持段落组。已按题 ID、单跳问题 ID 和支持段落组排除历史 500 题所覆盖的范围。尚未执行确认生成。[抽样记录](evidence/exp-e4/independent-confirmation-scope-1214.json)

## 2026-12-17 E4 正式五臂结果

BGE-M3 与 Qwen3-Reranker-0.6B 候选重建后，使用百炼 1214 完成主批 200 题与独立确认 120 题的五臂运行。独立批 R3 F1 为 0.3846，较 R0 配对增量 +0.1395，按 62 组 bootstrap 95% CI [0.0321, 0.2629]。R4 F1 为 0.3320，额外选择调用率 41.7%。主批 5 笔回答未确认，4 笔选择失败按协议回退。两批费用估价 ¥7.016744，另锁定 ¥0.243426。 [结果表、哈希和配对区间](exp-e4-formal-1214.md)

## 2026-12-18 E4.5 四臂路由器确认结果

在 `aaf551d` 上，使用真实 BGE-M3、Qwen3-Reranker-0.6B 与百炼 1214 完成 100 道确认题、88 个支持段落组。R1、R4.1、R4.2、R3 的 F1 分别为 0.3912、0.4688、0.4611、0.4930。规则和逻辑回归都只触发 55% 的选择请求，R4.2 相对 R4.1 的配对 ΔF1 为 −0.0077（95% CI [−0.0498, +0.0310]）。R4.2 的费用点估计也略高于 R4.1。隔离约束使确认集只含 99 道 2-hop 与 1 道 3-hop，结论适用于该样本分布。610 笔调用全部结算、答案零截断、费用 ¥1.691394（含 10 题 Pilot）。34 项定向测试与 Ruff 通过，结果提交 `dd1488b`。[报告、配对统计和 Pareto 曲线](exp-e45-router-report.md)

## 2026-12-18 E4.6 迭代检索

构建 `1422756` 用 BGE-M3 二次召回、Qwen3 重排和百炼 1214 完成 R1/R3/R5 配对。历史高跳诊断 60 题（40 道 3-hop，20 道 4-hop）中，R5−R3 ΔF1 为 +0.0167，95% CI [−0.0140, +0.0485]。新确认集排除 720 个已曝光题及相交的支持段落连通组、单跳子题 ID，实际确认 38 道 2-hop、2 道 3-hop。R5−R3 ΔF1 为 +0.0158，95% CI [−0.0074, +0.0482]，R5 相对 R3 增加约 ¥0.001283/题。候选池完整证据覆盖 97.5%→100%，答案可见覆盖均为 60%。费用 ¥1.557698，含两批 10 题 Pilot，无未确认占款或截断。[结果与复现](exp-e46-iterative-retrieval-report.md)


## 2026-12-20 Wave 7

Wave 7A Saga V4 completed DEV60×2 with 568 settled provider calls, 1,144,628 prompt tokens, 37,041 completion tokens and ¥2.585584. PASS was 101/120, order-ownership redlines 0, Guard false blocks 0, but 4 S-dimension failures remained and the paired comparison with the 89/120 joint baseline had p=0.12753296, so the independent 60×2 gate remained NOT_RUN. Deterministic isolated PostgreSQL conformance passed 7/7 cases across T2, T4 and T8 with zero provider calls.

Wave 7B and 7C remained NOT_RUN after strict official MuSiQue-Ans isolation. The audit found eligible 2-hop=11,088, 3-hop=253 and 4-hop=0 after all DEV, prior question, single-hop decomposition and transitive support-group exclusions. No hop substitution was made. Wave 7B offline CoT contract audit found 0/120 historical R6b-cot rows with a valid evidence_chain, and no new provider calls were dispatched. Wave 7D produced a content-free 17-FP diagnosis and remained BLOCKED/NOT_RUN because no frozen v3.2 deterministic hard-gate rule set existed.
