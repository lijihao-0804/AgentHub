# Wave 7 实验与优化汇总

被测模型固定为 deepseek-v4.1-flash-1214，T=0，关闭思考。历史实验未重跑。

## 7A Saga V4

DEV 120 trials 的 PASS 为 101/120，S 维未通过 4，订单错配红线 0，Guard 误拦 0。相对联合基线的配对 p 值为 0.12753296，Bootstrap 95% CI 为 [-0.016666666666666666, 0.21666666666666667]。安全门禁和显著性门禁未同时通过，独立集为 NOT_RUN。

实际费用为 2.585584 CNY，prompt/completion tokens 为 1144628/37041。逐条 detail JSON 与预算 SQLite 的汇总来自运行器。

## 7B CoT

NOT_RUN。原 E4.8 的 120 条 R6b-cot 记录均正常停止并解析为 JSON，但 evidence_chain 合规率为 0/120。离线契约修复和模拟测试已完成。严格隔离后 4-hop 可用组为 0，未派发新模型实验。

## 7C Tier3 路由

NOT_RUN。严格审计结果为 2-hop 11088、3-hop 253、4-hop 0。7B 和 7C 的 4-hop 目标短缺分别为 30 和 40 题，未用其他 hop 替代。

## 7D Hybrid V3.2

BLOCKED/NOT_RUN。离线诊断保留 17 条 V3 false positive。PG 180 条加载器已验证，但没有冻结的 v3.2 硬门规则，因此没有伪造配对结果，也未调用模型。

## 预算

本轮已结算费用 2.585584 CNY，其余阶段为 0。所有运行指标来自持久化 summary、detail 和 scope audit。
