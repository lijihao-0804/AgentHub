# E1 — Agent 评测体系准确性与消融实验

目录包含 E1 的冻结样本与五组评分器：

- `build_controlled_set.py` → `datasets/controlled_faulty_set.json`（500 条，10 类）
- `graders.py` → C/D/E 三组确定性评分器
- `metrics.py` → 三分类混淆矩阵与 FPR/FNR/Coverage 公式
- `run_deterministic.py` → 产出 `docs/reviews/evidence/exp-e1/deterministic_metrics.json`
- `run_llm_judges.py` → A/B 两组百炼 LLM Judge（含 10 题 Cost Pilot、50×3 重复一致性）

```bash
python -m benchmarks.experiments.e1_evaluator_accuracy.build_controlled_set
python -m benchmarks.experiments.e1_evaluator_accuracy.run_deterministic
python -m benchmarks.experiments.e1_evaluator_accuracy.run_llm_judges --pilot
python -m benchmarks.experiments.e1_evaluator_accuracy.run_llm_judges --full
python -m benchmarks.experiments.e1_evaluator_accuracy.run_llm_judges --repeat
```

完整结果与分析见 `docs/reviews/exp-e1-report.md`。
