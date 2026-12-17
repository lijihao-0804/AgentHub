# E3 — 客服智能体持续优化（脚手架）

- `taxonomy.py` — A01–A12 失败归因表（A11/A12 剥离）
- `manifest.py` — 冻结控制变量 manifest（model/temperature/prompt_hash/tool_schema_hash/…）
- `stats.py` — Win/Loss/Tie、paired bootstrap CI、exact McNemar、pass^k
- `run_status.py` — 写 `docs/reviews/evidence/exp-e3/{experiment_manifest,e3_status}.json`

E3a/E3b 尚未执行（需要 interactive 运行时 + 百炼调用）；本目录只提供可复用的
脚手架与冻结协议，不伪造结果。完整说明见 `docs/reviews/exp-e3-report.md`。
