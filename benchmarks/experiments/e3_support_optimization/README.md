# E3 — 客服智能体持续优化（脚手架）

- `taxonomy.py` — A01–A12 失败归因表（A11/A12 剥离）
- `manifest.py` — 冻结控制变量 manifest（model/temperature/prompt_hash/tool_schema_hash/…）
- `preflight.py` — 纯离线 E3b 冻结协议预检。输入是正式 manifest、B0 与 E3a 冻结胜者的已解析参数与定价投影、仅含发布状态/版本哈希/split 计数的数据集元数据，以及拟创建的 run plan。错误只返回结构化代码和字段路径，不回显观察值或样题。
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
}
run_plan = {"split": "HOLDOUT", "repetitions": manifest["repetitions"]}
result = preflight_formal_protocol(manifest, arms, dataset_metadata, run_plan)
print(result)
```

当前没有 runner 接线。`frozen_e3a_winner_label` 必须来自已冻结的 E3a 选型结果，B1 不会被预设为胜者。此函数只检查内存中的冻结元数据。它不读取样题、不访问数据库或服务，也不创建实验、提交运行或产生曝光。正式创建和曝光仍由平台流程校验与记录。

历史 DEV36 和 VAL24 配对已完成。1214 下的正式 DEV60、VAL40 和 E3b 尚待执行。
完整说明见 `docs/reviews/exp-e3-report.md`。
