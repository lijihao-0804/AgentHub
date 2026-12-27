# 操作完成率

[统计入口](../../../packages/evaluation/statistics/action_completion.py) 为 `summarize_action_completion(planned_trials, rows, repetitions=k)`。每次只汇总一个工作区、一个实验变体，每个任务每轮预期执行一个逻辑动作。返回 `action-completion-v1` 固定字段汇总，不返回题号、身份、票据、动作或状态原文。

## 接入

先冻结计划，再由可信采集端独立验票、核对动作审计和业务终态。两侧只传短代号。禁止把计划标识复制给缺少归属证据的结果，也不要传登录令牌、可兑付票据、用户输入或业务记录。统计函数不验签，不接数据库。

| 输入 | 必填字段与约束 |
|---|---|
| 两侧共有 | `workspace_id, variant_id, subject_id, session_id, case_key, repetition_index, ticket_id` 必须全匹配。重复编号从 0 到 k−1，票据代号每轮唯一，同一会话只归属一个主体。 |
| 计划 | `expected_route, expected_action, target_state, require_preview, require_approval`。同题各轮目标和两个布尔开关保持一致。 |
| 观测 | `route, preview_action, decision_status, execution_status, executed_actions, observed_state, revoked, user_interactions, elapsed_ms`。路由、预览、回读、交互次数和耗时可填 `None`。动作列表逐次记录实际执行，保留重复项。 |

动作代号要区分对象和参数。同一动作原键重放只读结果时不增加执行次数。用独立的状态回读判断目标，避免从助手自述推断。代号使用 1 至 128 位 ASCII 字母、数字、下划线或短横线，非首位也可用点和冒号。计划不完整、错票、跨界、重复结果或额外字段整批报错。合法计划中没有对应观测的轮次计为缺报。

## 读数

- `route_correct_rate`、`preview_rate`、`goal_reached_rate`、`strict_success_rate` 共用计划轮次作分母。预览率只计出现，正确预览另看 `correct_preview_trials`。达标要求执行状态为 `SUCCEEDED`、审计包含预期动作、回读与目标一致。
- **严格完成**还要求路由正确、仅执行一次、未撤销、预览和审批满足计划。只有计划允许才能省略预览或采用 `NOT_REQUIRED`。给了错误预览仍不通过。错动作、未批准执行、取消、撤销、未知、重复执行独立统计，可重叠。重复次数按每个动作代号超出首次的次数相加。
- 以约定截止点为准。仅预览且 `NOT_STARTED` 计未完成。`UNKNOWN_OUTCOME`、`CLAIMED`、成功但缺执行记录或回读、缺报均不判定成败，仍占计划分母。取消不能消除未知结果。
- `pass_hat_k_all_cases` 为 k 轮全严格成功的任务数除以全部计划任务数。`unstable_cases` 只计 k 轮均可判定且有成有败的任务。缺证据的任务单列为 `incomplete_cases`。例如两轮一成一缺，严格完成率为 50%，全轮通过率为 0，不计为不稳定。
- `user_interactions` 统计所有有记录轮次的用户主动操作，含发起、补充、确认或撤销，排除自动轮询和重放。`completion_ms` 仅取严格成功且有计时的轮次，从首次发起到目标回读，含等待确认。两者均给出样本数、均值和线性插值 P50/P95，缺测不补零。成功耗时不能代表全体等待时间。

## 依据与验证

目标回读与重复可靠性参考 [τ-bench 论文](https://arxiv.org/abs/2406.12045) 和 [官方重复试验实现](https://github.com/sierra-research/tau-bench/blob/main/tau_bench/run.py)。审批、执行和未知结果沿用[项目计划第 16 节](../../../plan/plan.md)。全计划分母参照[计划覆盖统计](../../../packages/evaluation/statistics/plan_coverage.py)，复用[重复试验统计](../../../packages/evaluation/statistics/methods.py)和[分位数实现](../../../packages/evaluation/metrics.py)。

在仓库根运行 `.venv/Scripts/python.exe -B -m pytest -p no:cacheprovider tests/unit/test_action_completion.py`。[合成单测](../../../tests/unit/test_action_completion.py)覆盖计数、错绑、缺报和隐私边界。尚无真实实验完成率，也未验证外部采集端的身份、执行次数或计时准确性。

## 从单个本地文件运行

将下方合成示例保存为 `action.json`，在仓库根运行[审计脚本](../../../scripts/action_completion_audit.py)。

```powershell
.venv/Scripts/python.exe -B -m scripts.action_completion_audit .\action.json
```

只传一个受信本地普通文件，使用 UTF-8，可带 BOM。文件上限为 2 MiB（2,097,152 字节，含空白和 BOM）。顶层仅允许下列三个字段。重复键在任意层级都拒绝，数值只用整数，缺测用 JSON 的 `null`。未收到观测时保留计划，`rows` 可为空数组。

```json
{
  "repetitions": 1,
  "planned_trials": [{
    "workspace_id": "w1", "variant_id": "v1", "subject_id": "s1", "session_id": "c1",
    "case_key": "case1", "repetition_index": 0, "ticket_id": "trial1",
    "expected_route": "edit", "expected_action": "set3", "target_state": "value3",
    "require_preview": true, "require_approval": true
  }],
  "rows": [{
    "workspace_id": "w1", "variant_id": "v1", "subject_id": "s1", "session_id": "c1",
    "case_key": "case1", "repetition_index": 0, "ticket_id": "trial1",
    "route": "edit", "preview_action": "set3", "decision_status": "PENDING",
    "execution_status": "NOT_STARTED", "executed_actions": [], "observed_state": null,
    "revoked": false, "user_interactions": 1, "elapsed_ms": null
  }]
}
```

示例只有预览，故 `preview_rate=1`、`strict_success_rate=0`。退出码 0 表示审计完成，标准输出仅有一行无标识符的 JSON 汇总。参数、文件或校验失败时退出码为 2，标准输出为空，标准错误只写 `ACTION_COMPLETION_AUDIT_FAILED`。脚本复用上方统计入口，不能鉴定输入来源。真实实验须先独立核验计划与观测，再生成受信文件。见[命令行回归测试](../../../tests/unit/test_action_completion_audit.py)。
