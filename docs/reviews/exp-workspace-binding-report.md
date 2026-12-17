# 已配置工作区 API 接入（2026-12-17）

## 找到两个带可用 API 的旧工作区

| | NJU Research Workspace | Research |
|---|---|---|
| workspace id | `d474f52e-6db7-4666-a88e-ca768238db9f` | `d14d783d-fc2c-4bef-9a9f-dcccaec28667` |
| org | Nanjing University Research | Verification Org |
| 用户成员 | owner research@nju.local | 2030309470@qq.com（DEVELOPER，本账号） |
| credential | `aliyun-deepseek` openai-compatible，base_url …aliyuncs.com/compatible-mode/v1，与 .env key 相同 | `DeepSeek` deepseek，base_url https://api.deepseek.com，另一把 35 字符 key |
| model profile | deepseek-v4.1-flash-1017，T=0，max_tokens 2048 | deepseek-chat，T=0.2，max_tokens 2048 |
| 已有资产 | agent “NJU 科研智能体 (16工具)”、6 versions、16 tools | 5 agents（含 **Customer Support Agent**）、3 datasets |
| probe | 200 / usage 7+2 | **200**（response model deepseek-flash）/ usage 7+2 |

两个 credential 都解密成功并 **200 OK**（`docs/reviews/evidence/exp-workspace-model-binding.json`
与 `exp-workspace-model-binding-research.json`；只写 SHA-256 前缀 fingerprint，无 secret 落盘）。
`Research` 是主账号 2030309470@qq.com 所在、且有 Customer Support Agent 的工作区；
`NJU Research Workspace` 的 credential 与 `.env` AGENTHUB_RAG_API_KEY 完全一致。
两者都可直接用于实验调用（`benchmarks/experiments/workspace_model_binding.py` 的
`resolve_workspace_model(workspace_id)`）。

## 已直接「加进去」

`benchmarks/experiments/workspace_e0_import.py` 已把冻结 E0 DEV 60 题转为 INTERACTIVE
EvaluationDataset 条目，并分别导入二者、PUBLISHED（同 content_hash
`c52a91f941237714f127f3222015eb51a917692edb3dd65be7ba1a169a7c43c8`、60 items）：

| workspace | dataset id | version id |
|---|---|---|
| NJU Research Workspace | `a57e4c30-6650-4290-9361-7db2578f3aa1` | `20b7e291-4838-4c33-860e-945a20a38f7b` |
| Research | `ea70ea5c-9998-4805-8551-a00b8172ef48` | `476a010b-d6cb-4c2e-82a2-a2e3d02621ad` |

证据：`docs/reviews/evidence/exp-workspace-e0-import.json`。

## 限制

该导入只到 E0 DEV 60 题（未导 HOLDOUT）。正式 E3a/E3b、E4 R0–R4 仍需要
interactive runner（API server/worker 调度）的接线；API 凭证本身已确认可用。
