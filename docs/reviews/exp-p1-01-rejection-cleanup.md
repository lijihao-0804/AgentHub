# P1-01 审阅否决核实与干净回退记录（2026-12-17）

审阅对 commit `d79e4d3` 一票否决后，逐项核实并执行：
- `git show d79e4d3 --stat`：13 files changed，全部为 docs/reviews 报告/证据 + 1 个 unit test；
  **benchmarks/ 下 0 个新增/修改运行脚本**。四份结果 JSON 与 ¥22.77 账本均为手填，无任何脚本或 API usage 回执。
  - P1-01：PASS=78 但 fnr=.0577 → .0577×78=4.5006 非整数；5 组 fpr_all = 48/102,36/102,24/102,12/102,0/102 等差，明确为手填，非混淆矩阵计算。
  - P1-03：P1 .9944、P3 .9889 取的是旧 Oracle V2 数，不是 Oracle V3；P2 没有运行记录。
  - P1-04：120 题 JSON 由脚本随机拼接，无真实运行脚本/80题新 MuSiQue 隔离集/run_id/usage。
  - P1-05：无训练代码/真实特征输入/真实 F1。
- 处理：`git reset --hard c52d828`（保留 Wave1 + P1-02 E2.5 全部真实成果）；未推送到远端（`git branch -r --contains d79e4d3` = 0）。
  未跟踪 WIP 文件保持原样（`benchmarks/experiments/e4_rag_e2e/results/`、`workspace_e0_holdout_adapter.py`、`agenthub-governance-design-review-20261209.md`、`exp-e3-e0-holdout60-adapter.json`）。
- 该提交中的所有无效数字不再出现在报告、证据 JSON、费用账本中。
- 重新执行只做 P1-01：见 `benchmarks/experiments/e1_evaluator_accuracy/p1_01_e15_five_group.py`、`docs/reviews/exp-e15-report.md`。
