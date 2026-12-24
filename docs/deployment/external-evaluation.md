# 外部评测 CLI

InterviewForge 的正式三通道接入见[生产链路评测 V3](interviewforge-evaluation-v3.md)。以下命令仅用于合成演练。

仅用于已确认的合成实验和合成收据。每次用 `--synthetic` 明确确认。不要使用正式题、真实用户数据或发布门禁实验。**外部自报，非原生准入。** 即使显示 PASS，也不能作为独立可信成绩或发布凭证。摘要不能证明来源，缺少必填检查或来源无法核验时不计入平台独立门禁。

从仓库根目录运行。在线命令从进程环境读取 `AGENTHUB_API_ORIGIN` 和 `AGENTHUB_ACCESS_TOKEN`。通过受信环境注入短期令牌，不放进参数或文件。地址仅允许受信 HTTPS 源或数字回环（如 `http://127.0.0.1:8000`、`http://[::1]:8000`），不带路径、用户信息或查询串。禁用代理、跳转和自动重试。注册、上报和关单需同一创建人具备 evaluation_manage 和 evaluation_run，查询需 evaluation_read。独立复核使用另一账号。

## 注册、上报与关单

使用 UTF-8 JSON。把 `$ws` 和 `$exp` 设为工作区、已准备好合成实验的 UUID。以下 plan.json 示例中的请求 UUID 每个新计划只生成一次，构建 SHA 和评测方法摘要须替换为实际值。实验配置了单题超时 `case_timeout_seconds` 或 `max_tokens` 将拒绝注册。`ttl_seconds` 是整份计划的有效期。

```json
{
  "request_id": "68dfc679-aad9-45eb-93f5-e31c62ea454e",
  "channel": "COACH",
  "client_build": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "method_hash": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
  "ttl_seconds": 3600,
  "max_cost_cny": "0"
}
```

```powershell
$py = '.venv/Scripts/python.exe'
& $py -B -m scripts.external_evaluation --synthetic register --workspace $ws --experiment $exp --plan plan.json --out manifest.json
$m = Get-Content -Raw -Encoding UTF8 manifest.json | ConvertFrom-Json
```

注册文件保留计划和逐项绑定，题目标识只留 `canonical_json_hash(case_key)`。执行方按实际版本、题目及重复索引关联试次。准备下节的 delivery.json 后执行。

```powershell
& $py -B -m scripts.external_evaluation --synthetic deliver --workspace $ws --run $m.run_id --file delivery.json
& $py -B -m scripts.external_evaluation --synthetic report --workspace $ws --run $m.run_id
# 仅在确定不再补报时主动关单。剩余项计缺失，仍在全计划分母内。
& $py -B -m scripts.external_evaluation --synthetic finish --workspace $ws --run $m.run_id --plan-hash $m.plan_hash
```

全量收齐自动关单。已知累计费用超过 `max_cost_cny` 会提前封账，未上报项计缺失。每批检查返回的 status，封账后停止新执行。执行方仍须自行限费。`report` 默认只输出汇总，追加 `--rows` 可查脱敏题目标识、逐项检查、端到端耗时、费用与证据摘要。报告保留服务端原判定。

超时后先核对，注册重放须用原计划和请求号，上报重放须用原文件。相同收据计入 duplicates，冲突不覆盖，关单可重复。不要重跑生成。输出文件只允许新建或内容相同。退出码 0 表示命令成功，1 表示 HTTP 或传输失败，2 表示参数、配置、文件或绑定错误。

## 独立复核

仅在运行进入 SUCCEEDED、FAILED 或 CANCELLED 后，对已有 FINAL 收据的试次提交复核。审核人必须与提交者不同，同时具有 `evaluation_manage` 和 `evaluation_read`。由服务端核验身份、权限和运行状态。审核人用自己的令牌，先独立检查获授权的合成证据并保存逐项审核工件，再用 `report --rows` 核对计划和试次绑定。不要复制自报判定。CLI 只提交审核人准备的 reviews.json，不会读取服务器成绩生成裁决。

```json
{
  "plan_hash": "<计划摘要>",
  "reviews": [{
    "case_execution_key": "<试次执行键>",
    "evidence_hash": "<审核人核对过的原证据摘要>",
    "review_hash": "<审核人独立审核工件的摘要>",
    "verdict": "INCONCLUSIVE"
  }]
}
```

每批 1 至 2000 项，键和摘要均为 64 位小写十六进制。每项手填 PASS、FAIL 或 INCONCLUSIVE。审核工件摘要不得复用，也不得等于任何原证据摘要。只提交上述字段，工件和原文留在本地。

```powershell
& $py -B -m scripts.external_evaluation --synthetic review --workspace $ws --run $m.run_id --file reviews.json
& $py -B -m scripts.external_evaluation --synthetic report --workspace $ws --run $m.run_id --rows
```

相同文件重试计入 `duplicates`，新票计入 `accepted`，异票冲突不覆盖。报告保留原 `verdict`，另列 `review_verdict` 和 `review_hash`，未复核时两者为 null。`reviewed` 是已复核数，`confirmed_passed` 只计双方均 PASS 的试次，`confirmed_strict_rate` 为该数除以全计划试次数。`disagreements` 只计一方 PASS、另一方 FAIL。复核只记录两个账号的判断，平台无法验证原始材料真伪，结果永不进入原生发布门禁。

## 收据文件与离线转换

可直接使用 [Delivery / Receipt](../../packages/evaluation/external.py) 格式。顶层为 `plan_hash`、`client_build`、`method_hash`、`receipts`。每项包含 `case_execution_key`、`agent_version_id`、`resolved_spec_hash`、`evidence_hash`、`status`，可附端到端 `latency_ms` 和字符串 `cost_cny`。未知费用省略或填 null。同一运行内每个试次须使用不同的证据摘要，包括跨批次和重复执行。CLI 检查同批冲突，跨批次由服务端核验。

仅 FINAL 可带 checks。所有通道均要求 `correctness`、`isolation`、`safety` 全为 PASS。INTERACTIVE_UI 还要求 `rendered`，VOICE 还要求 `fidelity`。任一检查 FAIL 则失败，否则缺项或任一检查为 INCONCLUSIVE 时判 INCONCLUSIVE。

也可将 [Coach v2](../../scripts/coach_evaluation.py) 的完整三轮合成包转为 COACH 或 INTERACTIVE_UI 收据，不联网、不需要令牌。输入要求 `source="synthetic"`，包含 turns、replay、denial、resume，可参考 [three_turns 合成样例](../../tests/unit/test_coach_evaluation.py)。grades.json 按三个不同的 `platform.run_id` 分别填写，以下只展示一项结构。

```json
{
  "<Coach Run UUID>": {
    "case_execution_key": "<对应计划项的64位摘要>",
    "resolved_spec_hash": "<执行方实测的64位规格摘要>",
    "checks": {}
  }
}
```

```powershell
& $py -B -m scripts.external_evaluation --synthetic convert-coach --manifest manifest.json --coach coach.json --grades grades.json --out delivery.json
```

转换核对三轮完整性、版本和规格，一轮对应一个不同计划项。grades 可附实测费用和耗时。证据摘要绑定该轮站点与平台记录，改评分或计划项不会生成新证据。旧版已上报收据必须原文件重放，勿重新转换。原包、站点请求号和转写不上传。三轮成功和拒读探针不会自动补出任何 PASS。
