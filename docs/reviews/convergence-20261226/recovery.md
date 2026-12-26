# 冻结分块和停机核对

[整改清单 07–09](todo.md) · [历史评测边界](evaluation.md) · [入口索引](archive.md)

## 既有实验只读核对

从可信的同一冻结批次获得脱敏计划、离线账本和评分投影，另取三个文件各自的冻结 SHA-256。在副本上执行以下命令。

```powershell
.venv/Scripts/python.exe -B -m scripts.ctx_reconcile --plan plan.json --ledger eval4.sqlite3 --receipts receipts.json --sha256 $planHash $ledgerHash $receiptsHash
```

用 `--help` 查看字段约定。拒绝使用有未合并日志的活动库，不能用复制中的文件拼接结果。命令不创建网关，输出仅含数量、已结估价、原始分母下的缺失界和停止状态。退出 0 表示可读，退出 2 表示输入不可信。只读报告没有发布权限。即使上下界不跨零，也须另外走完整实验门槛。

原 V5.0 的 1,536 槽中 1,131 已计、1 未知、404 未预占。旧版没有单独发送标记，未知不能推定为已到达供应商。演练用全新合成记录，不接触原题、不补发。计量成功也不自动推定评分有效。

## 新实验可选入口

1. 先取得业务授权。由原生数据集发布、正式实验绑定、留出曝光、租户授权和预算服务决定能否执行。在同一评测权限范围内固定一个受保护的登记库，管理员仅首次执行 `scripts.ctx_block_plan.init_registry(path)`。恢复失败或文件缺失时停机，不要重新初始化。该表支持同摘要查重，近似题去重仍在既有数据集预检完成。
2. 由受信调度器将版本、工作区、模型、知识快照、方法、代码、价格、预算、停止规则与题族清单一同纳入冻结摘要。用 `Family` 携带规范题族摘要、领域和两侧、两臂、遍次、决策位置、原逻辑请求键。只传元数据，禁止提前读题。调用 `freeze` 按领域份额交错整族组成块。冻结后不得换键重领。
3. 在 `async with BlockTransport(host, key, directory, plan=plan, ceiling_fen=limit) as client` 内，先调用 `bind_trial` 固定工作区、组织与目的地，再调用 `accept_metered_limits()`。通过 `client.open_block(index, registry=path, publication=version_hash, authorize=check)` 复核当前权限、持久登记，再取得本块题面。凭据由既有密钥设施提供，不写入命令行和报告。
4. 走原 `client.request(..., authorize=check)`。派发前和登记后都重验权限，锁内只做同步校验。单个物理槽预占 2 分且不可转借。一个账本用冻结槽位隔离各块，限制尚未结算的在途数为一，整个块全部评分才开下一块。该保守策略不支持失联后跨块抢跑。遇到未知，保留预占，禁止重试。
5. 原生案例评分事务提交后才能调用 `scripts.ctx_block_bridge.recover_scores`。预期使用同一账本的计量、独立 PostgreSQL 会话及受信计划。仅核对获授权、可逐请求确认的记录，合并的动态轨迹分数不能拆成两张决策票。原生 PG 案例与本地账本没有分布式事务，缺一侧时必须保留缺口。
6. 停机后用相同计划的 `with plan.ledger(directory).reconcile_stopped() as ledger` 核对已提交评分，不能领取或发送。调用 `ledger.seal()` 固定原始结论。封后另用 `append_late` 登记上游已核实的证据摘要。重复不计，冲突要求人工处理。不得用迟到证据回填或对旧题重新派发。

上述库只保护正常并发、重启和意外混用。它以可信调度、受控文件权限及准确的外部摘要为前提，不能抵御有权替换全部账本和登记库的管理员。断进程测试不证明断电、跨主机磁盘故障或外部服务的恰好一次语义。
