# E3 — 客服智能体持续优化

- `taxonomy.py` — A01–A12 失败归因表（A11/A12 剥离）
- `manifest.py` — 实验 manifest 与候选注册表。模型和生成参数由主代理配置，不由 preflight 固定。
- `preflight.py` — 纯离线 E3b 结构预检。校验 B0 与冻结胜者的已解析参数逐字段一致、已发布 HOLDOUT 数据集结构有效且历史曝光数明确为零、单实验预算不超过 CNY 30。曝光计数缺失或无法确认时拒绝通过。错误只返回结构化代码和字段路径，不回显观察值或样题。
- `stats.py` — Win/Loss/Tie、paired bootstrap CI、exact McNemar、pass^k
- `run_status.py` — 写 `docs/reviews/evidence/exp-e3/{experiment_manifest,e3_status}_1214.json`

E3b manifest 在 v1 冻结 manifest 基础上增加 `holdout_candidate`，值来自 E3a 已冻结的胜者标签。可在本地直接调用：

```python
from benchmarks.experiments.e3_support_optimization.manifest import build_manifest
from benchmarks.experiments.e3_support_optimization.preflight import (
    preflight_formal_protocol,
)

candidate_label = frozen_e3a_winner_label
manifest = {**build_manifest(), "holdout_candidate": candidate_label}  # 本地读取当前 Git SHA
arms = {
    "B0": {
        "resolved_parameters": b0_resolved_parameters,
        "pricing": b0_pricing_fields,
    },
    candidate_label: {
        "resolved_parameters": winner_resolved_parameters,
        "pricing": winner_pricing_fields,
    },
}
dataset_metadata = {
    "status": "PUBLISHED",
    "dataset_version_id": published_version_id,
    "content_hash": published_content_hash,
    "split_counts": {"DEV": dev_count, "HOLDOUT": holdout_count},
    "prior_holdout_exposure_count": 0,  # 必须来自权威曝光记录，未知时不得填 0
}
run_plan = {
    "split": "HOLDOUT",
    "repetitions": manifest["repetitions"],
    "total_cost_cny": planned_total_cost_cny,
}
result = preflight_formal_protocol(manifest, arms, dataset_metadata, run_plan)
print(result)
```

Preflight 不锁定模型小版本、温度、thinking 模式或 token 上限，只要求 B0 与候选臂的完整已解析参数字段和值一致。`total_cost_cny` 是本次实验两臂及所有重复运行的总预算，超过 CNY 30 或缺失、无效时不通过。HOLDOUT 历史曝光计数必须由曝光记录提供，缺失、未知或非零均不通过。

此函数检查内存中的冻结元数据。`platform_run.py` 接入正式实验创建、运行和平台曝光记录，
并要求 HOLDOUT 使用已完成的 VAL40 报告中的冻结 B1。VAL 的判分和红线记录随结果报告保留。
`rehearsal` 使用确定性模型替身，
`pilot`、`dev`、`val` 和 `holdout` 使用冻结的百炼配置，通过同一个实验账本预留实际调用费用。
各阶段将实验身份、逐轮聚合字段和统计结果写入项目本地运行目录。正式 HOLDOUT 在派发前还会
按来源 case key 核查两个本机数据库的历史实验与曝光记录。

1214 下的正式 DEV60、VAL40 和 HOLDOUT100 配对均已完成。HOLDOUT 的 B1 pass³ 为 79%，
B0 为 34%，B1 在 S07 有 1 次红线。完整的分场景表和验收判定见 `docs/reviews/exp-e3-report.md`。
