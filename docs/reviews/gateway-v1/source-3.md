# G3 连接复用与可观测性

**结论**　保留 AgentHub 的跨请求连接池和逐次出站授权。借鉴 Bifrost 分段计时与在途计数的做法，舍弃共享 SDK、代理配置和按首块判断可见输出的方案。

## 上游证据

maximhq/bifrost 固定提交 `1c061d1482ac5392adba2014a88d07049c4e1938`。[OpenAI 提供方](https://github.com/maximhq/bifrost/blob/1c061d1482ac5392adba2014a88d07049c4e1938/core/providers/openai/openai.go#L30-L96) 持有普通与流式两个客户端，配置每主机连接上限和空闲寿命，流式读取单独控制空闲超时。[遥测插件](https://github.com/maximhq/bifrost/blob/1c061d1482ac5392adba2014a88d07049c4e1938/plugins/telemetry/main.go#L1459-L1473) 按非终块序号区分首块和后续间隔，[HTTP 后置钩子](https://github.com/maximhq/bifrost/blob/1c061d1482ac5392adba2014a88d07049c4e1938/plugins/telemetry/main.go#L960-L970) 在流结束后兜底释放在途计数。

本阶段只借鉴设计。若分发上游代码或衍生作品，按 [Apache-2.0 第 4 条](https://github.com/maximhq/bifrost/blob/1c061d1482ac5392adba2014a88d07049c4e1938/LICENSE#L89-L125) 附许可证、标明修改、保留适用声明，并按需转附上游 NOTICE。

## 本仓落点

AgentHub `6f9725ca6` 的 `packages/model_gateway/adapters/litellm/provider_http.py` 每次尝试新建 SDK，生产路径按事件循环共享 HTTP/1.1 单连接槽。提供方、端点、私网网段和自定义策略身份划分作用域，每域 8 槽，每循环 64 槽，寿命 60 秒，空闲 20 秒。租约持续到响应关闭。

排队后即使命中热连接也重新授权 DNS，地址集改变即换池。新连接固定授权 IP、核对对端，保留原域名验 TLS，拒绝 Host/SNI 覆盖、环境代理和重定向，每次尝试最多派发一次。

建议在 `_Registry.lease` 分测等待和授权耗时，在 finally 归还在途计数。同目录 `adapter.py` 单记首个可见文本，首块不可决定回退。指标仅用有限枚举，不采集正文、密钥或 URL。沿用 `tests/unit/test_provider_http_pooling.py` 补测取消后计数归零。
