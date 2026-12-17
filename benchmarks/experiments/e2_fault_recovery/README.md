# E2 — 工具故障恢复与执行可靠性实验

- `mock_aftersales.py` — 独立轻量 mock 售后 HTTP 服务（6 个端点，T1/T2/T3 三档能力）
- `stage1_simulator.py` — 10 故障 × 3 能力 × 5 策略 × 20 次 = 3,000 次确定性仿真
- `run_stage1.py` — 产出 `docs/reviews/evidence/exp-e2/stage1_summary.json` 与 `stage1_runs.json`

```bash
python -m benchmarks.experiments.e2_fault_recovery.run_stage1
python -m pytest tests/unit/test_e2_fault_recovery.py -q
```

完整报告：`docs/reviews/exp-e2-report.md`。
