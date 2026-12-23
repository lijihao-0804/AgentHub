# G1 · New API 渠道与计费盘点

**结论**　沿用 AgentHub 的 LiteLLM 适配器和逐次尝试预算。借鉴渠道分派、参数收敛与差额结算，独立实现，不引入 New API 服务或代码。

核读 QuantumNous/new-api [v1.0.0-rc.53](https://github.com/QuantumNous/new-api/commit/0143253591179419b6a1a374ee8e350018dd6c66)（`0143253591179419b6a1a374ee8e350018dd6c66`）。[LICENSE](https://github.com/QuantumNous/new-api/blob/0143253591179419b6a1a374ee8e350018dd6c66/LICENSE) 为 AGPLv3，修改版通过网络提供交互时须关注第 13 条源码提供义务。[README](https://github.com/QuantumNous/new-api/blob/0143253591179419b6a1a374ee8e350018dd6c66/README.md#L323-L335) 另列第 7 条署名及界面可见原项目链接要求。上游 One API 的 MIT 许可不能代替本项目许可。

## 源码与本仓落点

以下路径相对 `packages/model_gateway/`。

- **渠道**　[relay/relay_adaptor.go](https://github.com/QuantumNous/new-api/blob/0143253591179419b6a1a374ee8e350018dd6c66/relay/relay_adaptor.go#L49-L63) 按 API 类型选实现，[channel/adapter.go](https://github.com/QuantumNous/new-api/blob/0143253591179419b6a1a374ee8e350018dd6c66/relay/channel/adapter.go#L17-L29) 分开请求转换、发送与响应解析。保留 `contracts.py` 的中立契约，供应商差异收在 `adapters/litellm/`，舍弃 Gin 上下文耦合。首个可见输出后的故障仍由 `gateway.py` 阻止透明切换。
- **参数**　[common/override.go](https://github.com/QuantumNous/new-api/blob/0143253591179419b6a1a374ee8e350018dd6c66/relay/common/override.go#L461-L516) 支持设置、删除、移动字段及改请求头。建议在 `capabilities.py` 校验能力，由适配器按白名单映射参数。拒绝透传任意覆盖规则，防止改写认证头或绕过预算所用的输出上限。
- **计费**　[helper/price.go](https://github.com/QuantumNous/new-api/blob/0143253591179419b6a1a374ee8e350018dd6c66/relay/helper/price.go#L81-L128) 按输入估算和倍率计算预扣，[service/billing_session.go](https://github.com/QuantumNous/new-api/blob/0143253591179419b6a1a374ee8e350018dd6c66/service/billing_session.go#L43-L96) 按实际与预扣之差结算，会话内防重。沿用 `run_budget_adapter.py` 逐次预留，按冻结价表核对用量。跨进程防重依赖持久账本，结果未知时保留待核对状态。

## 依赖治理

AgentHub 0.1.0（`6f9725ca6`）的 `pyproject.toml` 限定 Python 3.12、LiteLLM ≥1.60 且 <2，`uv.lock` 锁定 1.101.0，CI 执行 `uv sync --locked`。本阶段零新增依赖。后续升级应复核锁文件差异，回归流式切换与预算账本测试。
