# E3 官方运行：E0 数据集 → interactive 环境适配分析（2026-12-17）

来自 live API 尝试的根因（`exp-e3-live-api-run-attempt.json`）：

1. `EVALUATION_SANDBOX_REQUIRED`：需设置 `AGENTHUB_EVALUATION_SANDBOX_WORKSPACE_IDS`（已解决）。
2. `EVALUATION_BINDING_MISSING`：Research 的旧 Customer Support Agent 调 `get_order`，
   而 `support_fixture` 的 evaluation binding 只识别 E0 设计的
   `query_customer` / `query_tickets` / `create_ticket`。
3. E0 数据集的 `initial_state`（orders/tickets）不在 support_fixture 的数据库表里：
   `packages/tools/models.py` 只有 `Customer`/`Ticket`，没有 `Order`；
   `SupportFixtureEnvironment` 只支持 `seed_open_ticket` 一种 seed。
4. 交互模拟器支持 `__CUSTOMER_REF__` 占位符（`interactive_driver.py:80` 替换），
   敏感事实用 `simulator.private_facts={"customer_ref": "__CUSTOMER_REF__"}` +
   `triggers={"customer_ref": ["客户编号", ...]}`；我们导入的 input.simulator 没有这些。
5. 多轮：E0 的 `turns` 被 join 成单个 `task`，`simulator.fallback` 只会重复兜底句，
   无法复原 S08/S09/S10 的原始多轮。

## 结论/下一步

正式 E3a 需要：
- 新建一个 **E0 Support Agent version**：system prompt 用 E0 政策（查重/审批/越权/取消），
  tool bindings 仅 `query_customer` + `create_ticket`（workspace 里有这两个 tool revision：
  `2747d18b-230b-445f-87df-e6ef2f6e2384`、`da77d230-e046-42c5-aa97-c40db0ab7fca`）；
  用 Research 的 deepseek model profile。
- 经 `create_version` 做 **dataset v2 adapter**：把 E0 `initial_state` 的 ticket 映射到
  `seed_open_ticket`、订单信息写进 `simulator.private_facts`、多轮 `turns` 写为
  `simulator.triggers`；不能完整表达的 order 字段需在报告注明（当前环境无 Order 表）。
- 用新 agent version + 新 dataset version 重建 experiment（上一实验 c797…/run 7b80…已
  cancel；worker1 在取消时因 checkpoint CancelledError 退出，worker2 仍在）。

这是 E3 官方运行现在唯一缺的两项接线；不再缺 API/worker。
