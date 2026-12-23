# G6 · Langfuse 模型追踪与计量

**结论**　每次实际派发单独记录用量、成本来源和时延，按逻辑请求汇总重试与回退。保留现有并发准入与实验冻结价，不引入 Langfuse 服务或正文采集。

## 官方源码与许可

Langfuse 主线快照 `3ffdca491e891faa981e9f47d85cef536a2d5398`。[领域 observations.ts](https://github.com/langfuse/langfuse/blob/3ffdca491e891faa981e9f47d85cef536a2d5398/packages/shared/src/domain/observations.ts#L58-L100) 将模型、父观察、原报与处理后用量及成本关联到 trace。[查询 observations.ts](https://github.com/langfuse/langfuse/blob/3ffdca491e891faa981e9f47d85cef536a2d5398/packages/shared/src/server/repositories/observations.ts#L703-L724) 从开始到生成开始、结束分别计算首 token 时延和总时延，缺时间戳则留空。[calculateModelUsageCosts.ts](https://github.com/langfuse/langfuse/blob/3ffdca491e891faa981e9f47d85cef536a2d5398/packages/shared/src/server/pricing-tiers/calculateModelUsageCosts.ts#L79-L169) 优先采用有效上报成本，否则按档位逐项估算，缓存写入可回落到通用写入价。空用量不选档。

上述文件适用 [MIT Expat](https://github.com/langfuse/langfuse/blob/3ffdca491e891faa981e9f47d85cef536a2d5398/LICENSE#L1-L15)，复制实质代码须保留版权和许可声明。排除根目录、`web/src`、`worker/src`、`packages/shared/src/server` 下各自的 `ee/`，第三方组件遵原许可。本次仅借鉴设计。

## AgentHub 基线 6f9725ca6

- `packages/model_gateway/contracts.py` 约束缓存命中不超过输入量。`adapters/litellm/adapter.py` 归一两种缓存读数字段，优先取 USD 响应估价，流式兜底只按输入输出量估算，可能漏计缓存折扣。建议区分响应估价、按量推算与未知，保留缓存未知和零命中的区别。
- 同包 `gateway.py` 已追踪总耗时、尝试数、回退和用量。建议逐次补记首个可见输出时延，排除空块，未输出留空。`packages/evaluation/pricing.py` 继续按冻结价核算，有缓存专价但缺命中数时不猜价。
- `packages/model_gateway/quota.py` 启用后经 `packages/core/http/quota.py` 用 Redis 限制工作区并发、RPM、TPM 和日月金额。派发按可信上界占额，取消或丢响应也只释放并发槽，追踪估价不用于退款。
