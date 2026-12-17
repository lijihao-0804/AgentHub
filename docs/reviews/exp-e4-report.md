# E4 实验报告：RAG 端到端质量与自适应成本优化

- 日期：2026-12-17
- 分支：`exp/e4-rag-e2e`（基于 `exp/e3-support-optimization`）
- 实现 commit：`ce92295`（RAG e2e protocol scaffold + MuSiQue candidate-pool baseline）
- 证据：`docs/reviews/evidence/exp-e4/`
- 交付目录：`benchmarks/experiments/e4_rag_e2e/`

## 1. 状态：仅协议脚手架 + 候选池基线；R0–R4 未运行

E4 的 R0–R4 五臂端到端生成需要真实生成模型调用与 `consumer_replay` 接线，本轮
**未运行**（¥0，无伪造数据）。已完成：协议定义（`protocol.py`）与冻结
MuSiQue confirmation candidate pool 的免费基线诊断（`analyze_candidates.py`）。

## 2. 复用的冻结候选池（200 题，139 组）

`benchmarks/public_rag/results/consumer-rag-20261023/confirmation-candidates-1/run.jsonl`
（`candidate_pool_baseline.json`）：

| 项 | 值 |
|---|---:|
| queries / groups | 200 / 139 |
| hop 分布 | 2-hop 114；3-hop 59；4-hop 27 |
| plain_small best_evidence_recall / complete / precision | 0.7550 / 0.5100 / 0.3894 |
| heading_fill best_evidence_recall / complete / precision | 0.9221 / 0.8000 / 0.2023 |
| 4-hop complete evidence（heading_fill） | **0.3333**（2-hop .9474，3-hop .7288） |
| 4-hop n | 27 |

**4-hop 是最大损失段**：完整证据覆盖 4-hop 仅 33.3%，2-hop 94.7%。这是 E4 要定位的
4-hop 漏斗损失（原始语料 → 候选召回 → 重排保留 → 策略选中 → 上下文送达 → 模型利用）。

### 2.1 4-hop 漏斗分层诊断（`funnel_4hop.json`）

| hop | n | plain_small best_recall / complete | heading_fill best_recall / complete / fulltext |
|---|---:|---|---|
| 2 | 114 | .8202 / .6754 | .9737 / .9474 / .9605 |
| 3 | 59 | .7288 / .3898 | .8927 / .7288 / .8475 |
| 4 | 27 | .5370 / .0741 | .7685 / .3333 / .7315 |

4-hop 的 `best_evidence_recall` 还有 .7685，但**完整证据集只有 .3333**：损失主要在
「重排保留→完整证据」这一环，而不是候选召回；下一步（正式 R0–R4）应先解决完整证据覆盖。
（注：仅为候选池诊断，不含原始语料阶段。）

## 3. 预登记的 E4 协议（`protocol.py`）

| 臂 | 方案 |
|---|---|
| R0 | BGE 基线（已有检索，补端到端生成） |
| R1 | qwen3-rerank（已有检索，补端到端生成） |
| R2 | qwen3-rerank + MMR 多样性选择（λ 在开发子集调优） |
| R3 | qwen3-rerank + LLM 互补证据选择（enable_thinking=False） |
| R4 | qwen3-rerank + 自适应互补证据选择（运行时特征触发） |

R4 的 5 个运行时可见特征：`topk_mean_similarity`、`rerank_score_entropy`、
`rerank_score_gap`、`source_document_count`、`query_entity_coverage`（见
`protocol.ADAPTIVE_FEATURES` / `adaptive_trigger`）。
固定生成：`deepseek-v4.1-flash-1017`, temperature=0, enable_thinking=False, 统一
answer JSON 格式。必报 7 指标（`REQUIRED_METRICS`）：visible_evidence_recall,
complete_evidence_coverage, answer_em, answer_f1, extra_llm_call_share,
p95_latency_ms, cost_per_item_cny。防过拟合：另抽 100–200 题未参与调参的 MuSiQue 样本
做独立确认（未执行）。4-hop 漏斗 6 阶段（`FUNNEL_STAGES`）。

## 3.1 已有确认答案基线（参考，非本轮 R0–R4）

`prior_confirmation_baseline.py` 从上一里程碑 `confirmation-answers-1/report.json`
（200 题/139 组）提取了已确认答案臂，**只作参考对照，不是本轮 R0–R4 的结果**：

| 已有臂 | token_f1 | exact_match | evidence_recall | complete_evidence_set |
|---|---:|---:|---:|---:|
| legacy5 | 0.2792 | 0.2000 | 0.5904 | 0.2550 |
| legacy5_aligned | 0.3863 | 0.3000 | 0.7829 | 0.5400 |
| structured5 | 0.3939 | 0.3150 | 0.7829 | 0.5400 |
| no_rag | 0.0100 | 0.0000 | 0.0000 | 0.0000 |
| gold_budgeted | 0.6283 | 0.4800 | 1.0000 | 1.0000 |

已写 `docs/reviews/evidence/exp-e4/prior_confirmation_baseline.json`。
该表可用于给 R0–R4 设定参考量级（effective ceiling / floor），但不能替代 R0–R4。

## 3.2 R4 自适应特征可用性审计（免费）

`adaptive_feature_audit.py` → `adaptive_feature_audit.json`（200 题，基于
`confirmation-candidates-1` 的 heading_fill 重排分）：

| 特征 | p50 | p90 | p99 |
|---|---:|---:|---:|
| topk_mean_similarity_proxy（mean rerank 分） | -1.4852 | 0.8865 | 4.1961 |
| rerank_score_entropy | 0.1028 | 0.5143 | 0.7228 |
| rerank_score_gap | 3.0244 | 8.1113 | 12.1602 |
| source_document_count（top5） | 5 | 5 | 5 |

结论：entropy/gap 有足够离散度，可作 R4 触发特征；`source_document_count` 在 top5
恒为 5（不具区分度）；`query_entity_coverage` 因候选池无 snippet 文本暂不可算
（标注 unavailable，不从候选池猜测）。阈值尚未调（未在 dev 调参）。

## 3.3 Answer 生成路径 pilot（20 题，structured5 既有消息）

`answer_generation_pilot.py` 用 `confirmation-prepared-1` 的 structured5 臂 messages
（固定 `deepseek-v4.1-flash-1017`，T=0）走了 20 题的完整 answer JSON 生成 + `answer_metrics`
（EM/F1，复用既有 `consumer_answer_metrics`）。**是路径 pilot，不是 R0–R4 新臂**：
token_f1 **0.3986**、exact_match **0.3000**、valid_json 0.50，usage 46,163 prompt +
780 completion，¥0.098566（固定种子随机抽 20 题）——与既有全量 structured5（.3939/.3150）
量级一致，说明生成→评分链路可用。

诚实记录：初次用文件前 20 条（非随机）也得过 EM .55/F1 .658（¥0.099864）；该次
非随机不作为主结果，两笔都进预算账本。**R0–R4 五个新臂仍未跑**。

## 4. 局限

- 本轮只有 20 题 structured5 的 answer 生成 pilot（不是 R0–R4 新臂），不构成 R0–R4
  的质量或成本结论（P95 latency/单题 cost/extra LLM share 仍缺）。
- 候选池基线的 complete 覆盖率来自已有 candidate arms，不是本轮新结果。
- 已按 AGENTS.md 将结论/局限追加到 `docs/reviews/AGENTHUB_RAG_PROGRESS.md`。

## 5. 1214 生成配置预检（2026-12-17）

- 后续五臂的答案生成统一使用百炼 `deepseek-v4.1-flash-1214`、温度 `0`、关闭思考、最多 `512`
  输出 token。R3 和触发额外选择的 R4 共用相同模型设置，证据选择步骤上限为 `768` 输出 token。
- 已在 5 道冻结 `structured5` 路径样本上验证新模型。全部返回有效 JSON，输出 18–102 token，0 截断。
  共 11,671 输入和 264 输出 token，按北京忙时费率估价 ¥0.025454。此轮仅校准答案生成路径。
  [1214 小样本结果](evidence/exp-e4/answer_generation_pilot_1214.json)
- 已校验 MuSiQue-Ans DEV 原始数据哈希。按题 ID、组成单跳问题 ID 和相同支持段落的连通组排除
  本地历史 500 题，隔离出 120 道确认题，2/3/4-hop 分别为 60/40/20，共 62 组。选择时未使用
  答案分数，确认题尚未生成。由同一条 DEV 语料划出，报告时保留这一取样口径。
  [独立确认抽样记录](evidence/exp-e4/independent-confirmation-scope-1214.json) · [MuSiQue 原项目](https://github.com/StonyBrookNLP/musique)
- 对历史开发集 160 题运行等预算 MMR 扫描。λ 为 0.25/0.5/0.75/1.0 时，完整证据分别为
  89/96/96/99 题。保留 λ=1.0 的纯排序对照，按完整证据数和平均召回在有冗余惩罚的权重中
  冻结 λ=0.5 给 R2。开发集上完整证据少 3 题，应在正式端到端比较中保留这个负结果。
  [开发集扫描证据](evidence/exp-e4/mmr-development-sweep-1214.json)

## 6. 正式五臂配置（2026-12-17）

证据选择和答案生成均使用百炼 `deepseek-v4.1-flash-1214`、温度 `0`、关闭思考、最多 `1024` 输出 token。
旧候选池元数据确认 `plain_small` 和 `heading_fill` 均经过 BGE reranker。正式 R0 需重建纯 BGE-M3
排名，R1–R4 统一使用真实 Qwen3 重排，覆盖原 200 题及预留 120 题。

- R2 沿用开发扫描冻结的 MMR λ=0.5。R3 从实际重排的前 12 个候选中选择至多 5 个互补片段。
  R4 在词面查询覆盖率低于 0.60 或归一化重排分布熵至少 0.35 时调用同一选择器。阈值在正式派发前固定，
  没有使用确认集的答案分数。选择器无有效结果时回退到重排前 5，并单独报告次数。
- 主 200 题与独立 120 题合计按 ¥30 控制，第二批继承第一批费用。运行器从供应商回执计算忙时费率估价，
  缺回执的请求保持占款并停止新增派发，模型文本和请求账本留本地。

两批正式运行均已收口。HTTP 400 的请求已按上界锁定且跳过重放；续跑继续统计已确认结果。
[正式五臂结果表](exp-e4-formal-1214.md)
