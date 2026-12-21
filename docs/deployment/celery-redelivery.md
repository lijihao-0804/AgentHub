# Redis 空闲重投验证

AgentHub 使用延迟确认。Celery 5.6.3 的 Windows 同步消费循环以 2 秒为限等待事件。Kombu 5.6.2 的 Redis BRPOP 默认阻塞 1 秒，空响应在 `_brpop_read` 抛出 `Empty`，可反复绕过 `MultiChannelPoller.get` 尾部的 `maybe_restore_messages`。这解释了旧验证中可见性已过期却空等 125 秒的现象。

Windows 的生产 Celery app 将 Redis `polling_interval` 设为 4 秒。该版本将此值用作 BRPOP 阻塞上限，队列收到新消息即可唤醒。同步轮询先超时，空闲时也能执行恢复检查。Linux 默认异步事件循环在注册时检查，随后每 10 秒触发检查。两条路径的 Redis QoS 首次检查后每 10 次才实际扫描一次，Linux 空闲时可能再等约 100 秒。升级 Celery 或 Kombu 时复验上述行为。

无需新增环境变量或调整 Beat。生产可见性仍为 3600 秒，发布时需重启消费进程。可见性到期只代表允许恢复，不能用它推算完成时限。监控最老未确认消息年龄、队列积压和数据库租约。超长任务仍可能重复投递，保留租约、代次围栏和取消检查。

## 本地复验

仅使用本机 Docker 和已缓存的 postgres:16-alpine、redis:7-alpine。夹具固定本机管道或 Unix socket，用随机回环端口创建临时实例。仓库根目录执行以下 PowerShell 命令，Linux 可用相同的环境变量和 .venv/bin/python。

```powershell
$env:AGENTHUB_EVAL07_DOCKER='1'
.venv/Scripts/python.exe -m pytest -s tests/integration/test_eval_celery_delivery.py -k 'visibility or idle'
```

- default 验证实际消费通道为 3600 秒。进程提交后未确认退出 74，重评进入 RUNNING 后退出 75。仅将各自未确认消息的 Redis 索引时间提前一小时，再启动替代进程。
- short 仅将可见性改成 2 秒，自然到期，不改索引。两组均核对原任务 ID、重投标记、四次合成调用和重评结果。
- idle 在驱动中退出 73，保留有效租约并申请取消。替代进程就绪 3 秒后才使未确认消息过期，验证无新消息时仍能重投，原租约与取消请求保持不变。

所有场景使用生产 app、真实 Redis 和 PostgreSQL、合成 DEV 驱动。重投场景开启独立角色 RLS。以上三组只用于快速验证。未覆盖生产负载或多进程池。不要在共享 Redis 修改未确认索引。

## 双消息功能验证

常规复验可运行 `.venv/Scripts/python.exe -m scripts.run_p0_pg_integrations --recovery`。其中双消息场景在进程第一次退出后核对并清除该任务的故障开关，避免相同 ID 重投时再次触发。接替进程使用 2 秒窗口，核对两条原任务的重投、确认、调用次数和重评结果。无需等待一小时。

只有单独指定 `--real-visibility` 才会测试全部进程默认的 3,600 秒窗口。首次长测受重复故障注入影响，修后已验证双消息短窗口。完整默认时长的确认仍未验收。
