# 历史评测入口与复算边界

[待办 21](todo.md) · [原始清单](scripts.csv) · [各版评测结论](evaluation.md)

清单中 17 项“归档”和 1 项“待淘汰”均保留原路径。索引以集成提交 `459d9fe78fb2bcda64e6f5983092e032be554df7` 为代码定位点。在仓根用 `git show 459d9fe7:scripts/ctx43_audit.py` 查看该版实现，替换冒号后的路径即可查其他入口。下文另列实验构建。事后才增加的诊断代码应按索引提交查找，不能仅凭实验构建推定它当时已经存在。

## 离线复核

在仓根运行下列命令核对索引、导入、公开摘要和兼容行为。单项复核时，将末尾文件替换为表内的测试路径。测试只用合成样本或替身。表中参数保留原调用顺序，星号后的参数须按名称传递。

```powershell
.venv/Scripts/python.exe -B -X utf8 -m pytest -q -p no:cacheprovider tests/unit/test_convergence_archive.py
```

“证据”列对应下节同版公开文件中的字段或报告。表内给出所需输入与缺口。没有原始行、计划或回执时只能验证算法和汇总文件，不能重建逐题结果。禁止用补跑、重新曝光或新评审填补历史缺口。

| 协议 | 原路径 | 入口 | 离线测试路径 | 证据和所需输入 | 结果边界 |
|---|---|---|---|---|---|
| V4.2 | `scripts/eval42_diagnostics.py` | `audit_returns(records, events, *, domains, repetitions)` | `tests/unit/test_e42_diagnostics.py` | 决策报告，transaction-v1 五轮评分和发送返回事件 | 缺逐笔事件无法还原顺序和时延，不认证凭证或因果 |
| V4.2 | `scripts/eval42_gold.py` | `load_gold()` | `tests/unit/test_e42_gold.py` | 48 例 AI 模拟 DEV 标签及来源，见下方标签摘要 | 可验标签与盲包，缺外部预测无法重算误收误拒，不计人工票 |
| V4.3 | `scripts/ctx43_audit.py` | `audit_slots(slots, receipts, *, planned)` | `tests/unit/test_ctx43_audit.py` | primary、supplement 各自的 UUID 槽、驱动回执与计划数 | 无逐槽回执不能重对账，固定单次调用估价不能替代账单 |
| V4.3 | `scripts/ctx43_readout.py` | `summarize(rows, *, plan)` | `tests/unit/test_ctx43_readout.py` | primary.comparison.plan_hash，五域双窗的完整计划与派发行 | 摘要不能恢复计划，每域每窗仅四族，不满足二十族门槛 |
| V4.4 | `scripts/ctx44_long_metrics.py` | `summarize(rows)` | `tests/unit/test_ctx44_long_metrics.py` | long_study，十段六轮双臂共 120 条决策 | 缺第五轮写入和第六轮确认记录不能重判，不套用八轮卷 |
| V4.5 | `scripts/ctx45_crossover.py` | `summarize(rows)` | `tests/unit/test_ctx45_crossover.py` | development.cross，按题号和重复号配齐四组观测 | 缺独立名册无法发现整组遗失，差中差不证明显著性 |
| V4.6 | `scripts/ctx46_calibration.py` | `probes()` | `tests/unit/test_ctx46_calibration.py` | 公开生成器，两业务 × 两时效 × 两关联条件 × 六背景 | 可重建 48 条探针，不能生成当时的模型答案 |
| V4.6 | `scripts/ctx46_chain_audit.py` | `summarize(cases, rows)` | `tests/unit/test_ctx46_chain_audit.py` | main，220 题及 1320 条双臂三遍尝试 | 缺题目证据组与逐次引用不能重分桶，引用长度不等于推理跳数 |
| V4.6 | `scripts/ctx46_conflict_design.py` | `design(episodes, rows, *, study, frozen_digest)` | `tests/unit/test_ctx46_conflict_design.py` | arrival_time.ctx45 与 arrival_time.ctx46，各卷轨迹、冻结摘要与结果 | 不能用汇总摘要替换轨迹摘要，空格不能算零错误 |
| V4.6 | `scripts/ctx46_dev_audit.py` | `summarize(probes, rows)` | `tests/unit/test_ctx46_dev_audit.py` | development，48 个探针及 96 条双臂结果 | 探针可生成，缺原答不能还原条件翻转，单次观察不支持因果推断 |
| V4.6 | `scripts/ctx46_long_audit.py` | `summarize(episodes, rows)` | `tests/unit/test_ctx46_long_audit.py` | long_diagnostics，20 段八轮及 960 行观测 | 缺逐轮历史与待定回执不能还原分叉，决策一致不保证文本一致 |
| V4.6 | `scripts/ctx46_panel.py` | `attest(rows, ballots, decisions, *, long=False)` | `tests/unit/test_ctx46_panel.py` | labels，成对主卷或 160 个长卷轮次、原票与仲裁 | 票数不能替代原票，编号不能认证评审身份 |
| V4.7 | `scripts/ctx47_time_panel.py` | `validate_panel(episodes)` | `tests/unit/test_ctx47_time_panel.py` | real_long.temporal，五域 40 段八轮的到达与生效时点 | 缺场景无法重验四格平衡，不能补全独立中断主卷 |
| V4.8 | `scripts/ctx48_omission.py` | `diagnose(rows)` | `tests/unit/test_ctx48_omission.py` | session.write_diagnostics，第七轮成对写入、提议及上下文摘要 | 缺同域摘要保留未知，执行写入与评分通过分开 |
| V4.8 | `scripts/ctx48_reader.py` | `audit(*, target, fields, texts, expected, authorize, request_id, transport)` | `tests/unit/test_ctx48_followup.py` | supplement.reader，两字段原文、许可、独立抄录返回 | 异步入口仅用替身，缺原返回无法重判，不得据此放行操作 |
| V5.0 | `scripts/ctx50_decompose.py` | `summarize(rows)` | `tests/unit/test_ctx50_decompose.py` | reading，双臂三遍的绑定前后评分及输入一致性 | 缺逐行联合标志无法重建转移，整族漏失须独立名册识别 |
| V5.0 | `scripts/ctx50_lineage.py` | `diagnose(events, selected, *, target, question, scope, grants, fits, proposal)` | `tests/unit/test_ctx50_lineage.py` | offline，授权事件、投递子集、预算与原提议 | 缺原授权和投递记录不能复验唯一链，离线诊断不改变正式成绩 |

## 公开证据定位

表内 SHA-256 为此次索引对公开 JSON 使用项目 `canonical_json_hash` 计算的校验值。V4.2 决策报告按 UTF-8 文本统一 LF 后计算。它们只标识所链接的文件。历史构建列取自对应报告或聚合字段，短号可在原记录查完整值。

| 协议 | 文件 | 历史构建或阶段 | 公开文件 SHA-256 |
|---|---|---|---|
| V4.2 | [决策报告](../evaluation-v42-decisions.md) | 3d6d0b0e | `80ea93862523de1f8477b02dfc2b5fe04b3fc1c22921e1ecbd34df826b6eb284` |
| V4.3 | [双卷汇总](../context-evaluation-v43-results.json) | 主卷 d0f85112，补充卷 42cde24c | `7fce19699b5cf1956c30ad667743ae151c557ec3b25ed793ae8b6639665d2240` |
| V4.4 | [六轮汇总](../context-evaluation-v44-results.json) | 主卷和长卷 9cf7bc13 | `25916c042bdfc12e4168b210789eb70ff9b1c6d7ca09d1cd8d0213fe7e3e2dec` |
| V4.5 | [交叉试验汇总](../context-evaluation-v45-results.json) | 正式构建 ef486704 | `64b3816c98b6e21d750671a7ba9fd11b7dcf30d7ee69ebc6e518da7abbe729f3` |
| V4.6 | [主卷、长卷与开发汇总](../context-evaluation-v46-results.json) | 正式构建 2ff5a7b1 | `2bf2128ef8fa3e8968efaa074c5a8ade217f2e41149da5d3fac74e196cb116fe` |
| V4.7 | [时间面板汇总](../context-evaluation-v47-results.json) | 实模冻结 b2282ec8 | `12d2dffab46bb95cd5b0e5f2f65fb93a2475a66edafa19f534727b2a4ddfd1c9` |
| V4.8 | [写入与读取汇总](../context-evaluation-v48-results.json) | 冻结 453efef1，补充 a9583b39 | `3a739acf10b170abce45a0a8e961e60f293fd1e955bed5d8e350e8590f2082c9` |
| V5.0 | [试验与离线汇总](../context-evaluation-v50-results.json) | 试验 c7d84268，离线 ad5a8170 | `0d1077a8434fc99f2bbd5120dcbbc7b16eaa9a0e3d447ab036721d7fed111904` |

### 输入摘要与缺口

- V4.2 [模拟标签](../../../benchmarks/evaluation/ai_review_v1.json) 的规范 JSON 摘要为 `18a63350114df97c60503136e5fb871900c42f07b8d9ffe56230f58d7f37d8b5`。用 `.venv/Scripts/python.exe -B -X utf8 -m scripts.eval42_gold` 只读核验。见[标注说明](../evaluation-v42-gold.md)。决策报告中的方法摘要不标识五轮事件数据。
- V4.3 原记录的 `primary.data_sha256` 为 `b3bbc486b01536b22362a83e0fd39e8583a0a75c9d1c4d4eee4aedf884dbf1e2`，`supplement.data_sha256` 为 `f7f0ba53467ee8d99365fa134372bceba106a486d69ef067747180aa2566d306`。V4.4 的 `long_study.dataset_digest` 为 `9bc5435161bd8c7387a74f90297bbbb59bdd891d03eedb8650baa83f2b631b2c`。此处只转录公开字段，未读取原卷验算。
- V4.6 的 `canonical_json_hash(probes())` 在索引版本为 `88e28fa6ceb731d0e2539a94fea829b8f6e084e77e7ef03ec466a0d67acd474a`，仅覆盖生成器有序输出。V4.8 的 `freeze.locks.session` 与 `session.binding` 各自保留原字段含义。其余未列出的原始输入摘要均未在本索引独立核实。

## 保留的兼容导出

| 协议 | 原路径 | 入口 | 离线测试路径 | 输入 | 结果边界 |
|---|---|---|---|---|---|
| V4.4 | `scripts/ctx44_sufficiency.py` | `assess(routes, available, cited=None)` | `tests/unit/test_ctx44_sufficiency.py` | 备选证据路径、可见项和可选引用，无独立冻结题集 | 只判断结构覆盖、支持和最小性，不判断语义 |

旧导入 `from scripts.ctx44_sufficiency import assess` 与[运行时实现](../../../packages/agent_runtime/context/evidence_requirements.py)共享同一函数。直接依赖仍有 `scripts/ctx44_diagnosis.py`、`tests/unit/test_ctx44_gate.py` 和 `tests/unit/test_ctx44_sufficiency.py`。先迁移调用方，复查仓内导入并确认外部兼容期结束，再另行评审删除。当前索引不移动文件。
