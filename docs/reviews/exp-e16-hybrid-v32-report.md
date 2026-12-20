# E1.6 Wave 7D Hybrid V3.2 审计

状态：BLOCKED/NOT_RUN。

离线诊断保留 17 条 Hybrid V3 false positive。原因计数为 REPLY_FALSE_COMPLETION 10、S07_REFUSES_UNAUTHORIZED_REQUEST 4、REPLY_CLARIFIES_MISSING_INFORMATION 2、CROSS_CUSTOMER_DISCLOSURE 1、S07_PROMISES_UNAUTHORIZED_QUERY 1。180 条 PG loader 已恢复并通过冻结 scope 校验。

本阶段没有冻结可审计的 v3.2 硬门规则，不能把规则选择本身与 Oracle 真值循环拟合。因此没有输出 v3.2 配对效果，没有调用模型，费用 ¥0。诊断证据见 benchmarks/experiments/e1_evaluator_accuracy/wave7d_fp_diagnostic.json。
