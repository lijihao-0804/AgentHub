# AgentHub 实验总方案执行状态（2026-12-17）

按 `experiment_master_plan.md` 连续推进。分支栈：

`exp/e0-support-dataset-oracle` → `exp/e1-evaluator-accuracy` → `exp/e2-fault-recovery`
→ `exp/e3-support-optimization` → `exp/e4-rag-e2e`（当前 HEAD）

| 阶段 | 状态 | 报告 | 关键数字 |
|---|---|---|---|
| E0 | 完成 | [exp-e0-report.md](exp-e0-report.md) | 210 题（10/60/40/100），跨 split 0 重叠，17 tests，smoke 10/10；cost pilot ¥0.002898 → 210 题推算 ¥0.0609 |
| E1 | 完成（含 natural rollout） | [exp-e1-report.md](exp-e1-report.md) | 500 controlled + 60 natural；FPR_all A 0 / B=C .4286 / D .2286 / E 0；E coverage 1.0、FNR 0；κ A .85 / B 1.0 |
| E2 | Stage 1 + 轻量 Stage 2 完成 | [exp-e2-report.md](exp-e2-report.md) | 3,000 次仿真；E R_duplicate 0.000、R_auto .633、R_manual .267；Stage2 120 回合 LLM 回放：B dup45/E dup0 |
| E3 | 脚手架 + 轻量 DEV 筛查 + API 实测 E3a v4 基线 + B1 候选 + **配对 3 重复(216 trials)** + **VAL24 配对**；官方 E3a/E3b 未运行 | [exp-e3-report.md](exp-e3-report.md) | 3-rep：B0 pass^3 .500 / B1 1.000（W/L/T 18/0/18，p=7.6e-6）；**VAL24：B0 16/24 vs B1 23/24**（W/L/T 7/0/17，p=.0156）；已修 interactive binding bug |
| E4 | 正式五臂已跑完主批 200 题和独立 120 题，完成结果表 | [正式 E4 五臂结果](exp-e4-formal-1214.md) | 独立 F1：R0 .2452 / R1 .2821 / R2 .2688 / R3 .3846 / R4 .3320。R3 对 R0 的配对 ΔF1 +.1395，95% CI [.0321, .2629] |

- CNY 账本已知估价小计 **¥8.667452**，另有 E4 未核实费用锁定 **¥0.243426**。正式 E4 占用 **¥7.260170 / ¥30**。旧 E3 API 轮次另按 USD 记录，case result 定价小计 **USD 0.14539358**，去重 Agent Run 估算小计 **USD 0.11507890**。这两个 USD 口径覆盖同批请求，供应商账单和两次未终结运行仍待核销。见 [E3 API 预检](evidence/exp-e3-api-preflight-20261217.json)。
- E0、E1、E2 保留已结项的实验结论，沿用报告记录的覆盖范围和局限，无需因模型快照变化补跑。
- 后续百炼统一 `deepseek-v4.1-flash-1214`，温度 0、关闭思考。短 JSON 上限 256 token，E3 正式交互 2048，E4 证据选择和答案生成各 1024。E3 正式评测从 B0 重新建立同模型基线。
- 新发布的本机 E3 暂存数据集版本 `371a5adc…` 覆盖 S01–S10，100 条均为 `HOLDOUT`，平台曝光记录为 0。正式验收仍需完整业务证据接线。[发布与 split 核查](evidence/exp-e3-holdout100-staging.json)
- 旧 HOLDOUT60 版本 `ceab1205…` 的 60 条均标记为 `DEV`。本机数据库按来源 case key 未找到结果或该版本运行，E3 命名数据集也未发现正式曝光记录。正式验收需绑定纠正标记后新发布的版本。
- 全部 5 个新测试文件 36 passed；`ruff check` clean；用户 WIP 未动。
- 已接通两个带可用 API 的旧工作区：**NJU Research Workspace**（d474f52e…，aliyun-deepseek 同 .env key）与 **Research**（d14d783d…，deepseek 凭证，含 Customer Support Agent）；两者 probe 200，均导入 E0 DEV 60 数据集（`exp-workspace-e0-import.json`）。
- 仍待完成 E3a/E3b 的 1214 全场景配对和正式 HOLDOUT。E1 自然轨迹与 E2 Stage 2 的运行覆盖仍按相应结项报告解释。
- 证据目录：`docs/reviews/evidence/exp-e0…exp-e4/`；代码：`benchmarks/experiments/`。
