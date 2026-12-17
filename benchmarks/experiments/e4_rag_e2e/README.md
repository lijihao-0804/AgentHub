# E4 — RAG 端到端质量与自适应成本优化（协议脚手架 + 候选池基线）

- `protocol.py` — R0–R4 五臂、R4 自适应特征、必报指标、4-hop 漏斗阶段
- `analyze_candidates.py` — 用冻结 MuSiQue confirmation candidate pool 复算候选池基线
  → `docs/reviews/evidence/exp-e4/candidate_pool_baseline.json`

R0–R4 端到端生成尚未运行（需真实生成模型 + consumer_replay 接线）；本轮只做了
免费候选池诊断，没有伪造生成结果。完整说明见 `docs/reviews/exp-e4-report.md`。
