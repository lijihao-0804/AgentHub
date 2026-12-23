# G5｜供应商注册与发布冻结

**结论**　复用按供应商和模型类型分派的工厂。别名只在发布时解析，执行时以 AgentVersion 的冻结计划为准。

## 官方源码

Vercel AI SDK [ai 7.1.18](https://github.com/vercel/ai/blob/8a7fb480e9c5d286fa1ffaa9542b9c49f0f6b860/packages/ai/package.json#L1-L6)，提交 `8a7fb480e9c5d286fa1ffaa9542b9c49f0f6b860`。[Apache-2.0](https://github.com/vercel/ai/blob/8a7fb480e9c5d286fa1ffaa9542b9c49f0f6b860/LICENSE)。本次仅借鉴设计。若后续分发改编源码，须附许可证、标明修改，保留适用声明及上游提供的相关 NOTICE。

[provider-registry.ts](https://github.com/vercel/ai/blob/8a7fb480e9c5d286fa1ffaa9542b9c49f0f6b860/packages/ai/src/registry/provider-registry.ts#L208-L376) 将供应商适配到 V4，按首个分隔符（默认冒号）拆出供应商，保留模型名内其余冒号。按类型调用工厂，区分供应商缺失与模型缺失。[custom-provider.ts](https://github.com/vercel/ai/blob/8a7fb480e9c5d286fa1ffaa9542b9c49f0f6b860/packages/ai/src/registry/custom-provider.ts#L174-L184) 允许别名未命中时转交原模型名，不能据此推断推理失败可重试。[openai-provider.ts](https://github.com/vercel/ai/blob/8a7fb480e9c5d286fa1ffaa9542b9c49f0f6b860/packages/openai/src/openai-provider.ts#L333-L370) 在工厂确定地址，请求时解析凭据。舍弃环境变量选址和任意请求头覆盖。

## AgentHub 落点（6f9725ca6）

预检与发布共用 [publish.py](https://github.com/lijihao-0804/AgentHub/blob/6f9725ca6645480ab44b069b75bf6c8441319d8a/packages/agent_runtime/publish.py#L455-L536) 的草稿解析，主模型、委派和记忆提取按需分别解析。[模型快照](https://github.com/lijihao-0804/AgentHub/blob/6f9725ca6645480ab44b069b75bf6c8441319d8a/packages/agent_runtime/publish.py#L1031-L1062) 保存主备顺序、参数、能力、重试策略、出口及凭据引用，整份版本化规范经规范 JSON 计算 SHA-256。[frozen.py](https://github.com/lijihao-0804/AgentHub/blob/6f9725ca6645480ab44b069b75bf6c8441319d8a/packages/agent_runtime/frozen.py#L128-L170) 验哈希并核对备链，[gateway.py](https://github.com/lijihao-0804/AgentHub/blob/6f9725ca6645480ab44b069b75bf6c8441319d8a/packages/model_gateway/gateway.py#L1054-L1081) 复核凭据启用、工作区、供应商及已冻结地址。

建议在 `packages/model_gateway/adapters/` 注册白名单工厂，未知绑定拒绝执行。按 [contracts.py](https://github.com/lijihao-0804/AgentHub/blob/6f9725ca6645480ab44b069b75bf6c8441319d8a/packages/model_gateway/contracts.py#L319-L360) 区分旧版缺出口与新版空地址，后者锁定策略内置端点。回归验证改别名不影响旧版、地址漂移被拒、首个可见令牌后禁止静默切换。
