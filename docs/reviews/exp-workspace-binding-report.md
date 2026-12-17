# 已配置工作区 API 接入（2026-12-17）

## 找到的工作区

**NJU Research Workspace** `d474f52e-6db7-4666-a88e-ca768238db9f`（org Nanjing University Research, owner research@nju.local）：

- provider credential `8e2f9bf6-88f2-4479-931c-45c1f216c7a4`：`openai-compatible` / `aliyun-deepseek`，
  base_url `https://ws-actclc2u6282ierx.cn-beijing.maas.aliyuncs.com/compatible-mode/v1`
  （secret 解密后与 `.env` 的 `AGENTHUB_RAG_API_KEY` 完全相同，SHA-256 前缀 263f64c0ba25，115 字符）
- model profile `0a7b0a64-16b4-4026-97c1-d55615fc577d`：`deepseek-v4.1-flash-1017`，T=0，
  max_tokens 2048，timeout 60，capabilities tool_calling/streaming true, max_context 65536
- 该工作区另有 agent "NJU 科研智能体 (16工具)"（6 versions，16 tools）

另一个旧 "Research" 工作区（`d14d783d`）的 deepseek credential 与 env key 不同（35 字符），不是本次用的 API。

## 已验证可「直接加进去」

- `benchmarks/experiments/workspace_model_binding.py` 通过 DB 解析该 workspace 的 model profile +
  credential 解密并探活：probe `/chat/completions` **status 200**、usage 7/2 tokens
  → `docs/reviews/evidence/exp-workspace-model-binding.json`（无 secret 落盘，只写 fingerprint）。
- `benchmarks/experiments/workspace_e0_import.py` 已把冻结 E0 DEV 60 题转为 INTERACTIVE
  EvaluationDataset 条目导入该 workspace 并 **PUBLISHED**：
  dataset `a57e4c30-6650-4290-9361-7db2578f3aa1` / version `20b7e291-4838-4c33-860e-945a20a38f7b`
  v1 / content_hash `c52a91f941237714f127f3222015eb51a917692edb3dd65be7ba1a169a7c43c8` / 60 items
  → `docs/reviews/evidence/exp-workspace-e0-import.json`。
- 后续 E3/E4 的 LLM 调用可优先用这个 workspace 的绑定（`resolve_workspace_model()`）。

## 限制

该 workspace 原本没有 evaluation datasets；这次只导入 E0 DEV 60 题（未导 HOLDOUT）。
正式 E3a/E3b、E4 R0–R4 仍需完整 interactive runtime 接线；API 凭证已确认可用（不再缺 API）。
