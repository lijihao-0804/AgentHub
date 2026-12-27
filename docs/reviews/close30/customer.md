# 客服可靠性复核

基线 `ff4741c3`。历史部分只核对仓库报告、统计代码与汇总算术，未重判逐条回答。新增实测只用本地合成数据。下文的工单和退款都没有进入外部业务系统。

**推荐表述**　隔离客服多轮挑战中，60 题每题做两次，冻结 V1 通过 80/120，Saga V4.2 通过 110/120，净增 25 个百分点。20 题改善，2 题退步，38 题持平。当前代码另做了工单提交故障注入，证实相同的“结果未知”可能对应零行或一行，不能凭超时重发。两项证据分别衡量历史系统表现和当前执行器行为。

## 哪些旧数字能复用

| 说法 | 核对结果 | 必须带上的限定 |
|---|---|---|
| 100 题、600 回合，pass³ 34% → 79% | [E3 原报告][e3]的 HOLDOUT100，B0 与 B1 各 100 题 × 3 次。按题三次全过 34 → 79，至少一次通过 42 → 84。配对胜负平 45/0/55，原报 95% 区间 +35 至 +54 个百分点，双侧精确 McNemar `2/2^45 ≈ 5.68×10⁻¹⁴` | **仅作 Oracle V2 历史成绩**。600 是两臂试验总数，另有 1,345 个交互轮、2,180 次模型请求。红线 26 → 1，未通过零红线门槛 |
| 单成功模型成本降低 53.5% | V2 单次试验通过 112/300 → 244/300。[成本函数][cost]用本臂总估价除以成功次数，含失败开销。`1 − 0.011136/0.023942 = 53.49%` | 分母是通过的试验次数，不能除以 34 或 79。按四舍五入的单价反推两臂约 ¥2.68 → ¥2.72，合计原报 ¥5.398648。**总估价没有减半**。未核供应商账单，换判分器须重算 |
| 多轮 60 题 66.7% → 91.7% | [V1 挑战报告][v1]、[Saga V4.2 报告][saga]及[执行驱动][runner]一致。8 类脚本，两侧各 120 次，真实模型 DeepSeek V4.1 Flash 1214，合成业务。原报按题配对 bootstrap 95% 区间 +15.00 至 +35.83 个百分点 | 可作跨批冻结基线对照。独立组已有 V1 运行记录。V1 报告用 IndependentBusinessOracle V3，候选报告用 SagaCompensationOracleV3，[驱动按模式选评分器][oracle]。未证明两臂经同一评分器重判，不能称全新双盲同批实验、pass² 或线上成功率 |

### 换评分器之后

[E3 末节][e3]记录同批轨迹按 Oracle V3 离线重评。原 100 题的通过/失败/不可判从 B0 的 **95/205/0** 到 B1 的 **210/61/29**。把不可判留在分母，仅计已确认通过，单次为 31.7% → 70.0%。即使候选所有成功都集中到整题，最多也只够 70 题三次全过。不能把 79% 沿用到 V3。

同一报告的**另一份新编 100 题**更有参考价值。上一版与“修订提示词加归属校验”在 V2 下三次全过 73 → 100 题。V3 下两臂分别为 **219/59/22 → 287/13/0**，单次确认通过 73.0% → 95.7%。仅据计数也能给出稳定性的保守界限。100 题每题三次，若通过 P 次，三次全过题数在 `max(0, P−200)` 至 `floor(P/3)` 之间，因为未全过的题最多贡献两次。两臂分别为 **19–73 和 87–95** 题，确认全过至少净增 14 题。即使把基线 22 次不可判全算成功，基线上界也只有 80 题。这里给的是计数界限，精确配对数和置信区间仍缺逐题信息。不能把两批 100 题串成一条成长曲线。

### 多轮工单为什么改善

- [分组表][saga]逐列相加为 80 和 110。同单多故障多过 7 次，取消后重确认多过 9 次，相似客户识别多过 10 次，合计贡献净增量的 26/30。信息不足与越权混合仍为 12/16。候选有 9 次失败和 1 次不可判。预设红线 4 → 0，误拦 9 → 0，不能推断真实风险为零。
- 实验同时改变审批前拦截、同单撤销补偿、状态投影和回复校验。当前[装配入口](../../../apps/agent_run_composition.py)仅在提供取消意图来源时装配[撤单执行器](../../../packages/support/ticket_cancellation.py)。[回复真实性校验](../../../packages/support/reply_truthfulness_guard.py)有实现。不能据历史配置认定线上默认启用全套策略，或把全部收益归于某一护栏。
- [原检验][test]对每题两次的通过率差做双侧符号置换。22 个非平局超过精确枚举阈值 18，原报蒙特卡洛 `5/100001 ≈ 0.000050`。[配对表][saga]中有 32 次由失败变通过，反向 1 次失败和 1 次不可判。恰有 2 题退步，故各损失 1 次。20 题改善共增 32 次，必为 12 题各增 2 次、8 题各增 1 次。非零权重为 12 个 2 和 10 个 1。观察和为 30，绝对和至少 30 的符号组合有 `2×(1+10+45+12)=136` 种。**本次精确复算 p = 136/2²² ≈ 0.0000324**。沿用原报告按题交换的假设，未校正同模板相关性、历次选型或评分差异。

## 新证据回答的是哪一种可靠性

客服 Saga V4.2 和下表评测 V4.2 属于两条实验线。表中箭头只比较同行的对照与候选，各卷不可纵向拼接。

| 来源 | 退款或工具结果 | 解释 |
|---|---|---|
| [评测 V4.1](../evaluation-v41-transactions.md) | 退款五轮整段 10 → 7 /18，三次全过均 2/6 | 基线 90 轮动作全对仍有 8 段声明错误。候选有 46 轮无效提议 |
| [评测 V4.2](../evaluation-v42-decisions.md) | 新卷退款五轮整段 **3 → 20 /21**，三次全过 **1 → 6 /7**。动作 15 → 104 /105，实际记账 3 → 12 笔 | 服务端绑定单目标后减少结构错误。全域配对零负，退款全过净胜 5 个题族，事后双侧精确 p=0.0625。独立题族仅 7 个。三域共 126 个 SQLite 库、69 笔写入，36 次写后丢回执都核实且未重写，36 包含其他领域 |
| [上下文 V4.3](../context-evaluation-v43.md) 与 [V4.4](../context-evaluation-v44.md) | 960 token 下退款单次严格通过 6 → 12 /24。下一卷 43 → 49 /60，三次全过仍 13/20 | 每段评一次新决策。平均次数增加未必改善重复稳定性 |
| [V4.5](../context-evaluation-v45.md)、[V4.6](../context-evaluation-v46.md)、[V4.7](../context-evaluation-v47.md) | V4.5 退款候选 63/72 轮正确，八轮全过 **0/9**。V4.6 整段 8 → 10 /12，V4.7 为 22 → 21 /24 | V4.5 每段都错一次同版冲突，执行门拦下 9 次。V4.6 新卷没有完全覆盖原时序，不能宣称已修复 |
| [V4.8](../context-evaluation-v48.md) 与 [V4.9](../context-evaluation-v49.md) | V4.8 退款八轮整段 34 → 36 /36，12 场景各三遍。V4.9 跨域动态工具办理并确认 93 → 96 /96，但普通读取 144 → 122 /144，整段 189 → 170 /192 | V4.8 固定倒数第二轮办理、末轮核账，收紧字段校验后未重测该满分。V4.9 保留默认策略 |

## 当前代码的离线故障实测

[新增脚本](../../../scripts/customer_outcome_audit.py)调用 [ActionRuntime 和 CreateTicketActionExecutor](../../../packages/tools/actions.py)，每例独立内存 SQLite，复制[客户与工单表](../../../packages/tools/models.py)，JSONB 改用 JSON，同步 SQLAlchemy 会话适配异步接口。模拟已获批输入，提交边界抛出 TimeoutError。另开会话检查全部工单及归属、版本、优先级、状态、幂等键和返回编号。

| 工单场景 | 执行器观察 | 独立查表 |
|---|---|---|
| 合法、同键同参重复 | 均成功，重复调用返回相同编号 | 各库 1 行，各仅 1 次提交尝试 |
| 非法优先级、仅另一工作区有该客户 | 参数拒绝、找不到客户 | 均 0 行，未尝试提交 |
| SQL 已 flush，提交前超时 | 回查无记录，UNKNOWN_OUTCOME | 0 行 |
| 提交后超时 | 回查命中，SUCCEEDED | 1 行 |
| 提交后超时且回查也超时 | UNKNOWN_OUTCOME | 1 行 |

**7/7 场景符合预期**。三种超时各尝试提交一次、回查一次，无二次写入。[负控](../../../tests/unit/test_customer_outcome_audit.py)证明无行却返回成功、真实建单但优先级错误都会判失败。这里没有验证 PostgreSQL 并发、审批到检查点全链路或 Run 最终状态。按[工程规则](../../../AGENTS.md)，未确认效果应转 NEEDS_ATTENTION，后续只查原操作。

退款另跑两条现有路径。[进程内 MCP 演练](../../../scripts/eval4_refund_lab.py)的 7 步共派发两次，产生两笔内存效果，丢回复后的同键请求保持未知且未派发。[SQLite 进程崩溃探针](../../../scripts/eval41_refund_recovery.py)在正常、提交前退出、提交后未送达三种窗口分别查到 **1、0、1** 笔。新进程只读两次一致，其他主体均不可见。中间一例保留未知。记账成功只证明模拟账本状态，不证明资金到账。

### 复现与下一步

仓库根目录运行，增量测试 **35 项通过**。历史统计只需上述汇总，未读旧题面或原始回执。

```powershell
.venv/Scripts/python.exe -B -m scripts.customer_outcome_audit
.venv/Scripts/python.exe -B -m scripts.eval4_refund_lab
.venv/Scripts/python.exe -B -c "from pathlib import Path; from scripts import eval41_refund_recovery as lab; lab._ROOT=Path('.review-local/close30/customer').resolve(); print(lab.run())"
.venv/Scripts/python.exe -B -m pytest --noconftest -p no:cacheprovider tests/unit/test_customer_outcome_audit.py tests/unit/test_e4_refund_lab.py tests/unit/test_refund_store.py
```

参考 [τ-bench 论文](https://arxiv.org/abs/2406.12045)的终态比对和多次稳定性指标，以及 [τ²-bench](https://arxiv.org/abs/2506.07982)的用户和智能体共同改变业务状态的设计。这里没有跑官方榜单。下一次优先冻结同一评分器和两臂版本，在新题中交错安排用户自行撤单、改订单、重复催办及服务端丢回执。按题成组报告三次全过、拒绝正确、应办未办、越权效果、重复写入和未知未结数。再用隔离 PostgreSQL 注入审批落库后、检查点恢复前的失败，核对是否真正进入待处理状态。

[e3]: https://github.com/lijihao-0804/AgentHub/blob/298514899af41384bd304faf2e023b5c3fa3fe26/docs/reviews/exp-e3-report.md
[cost]: https://github.com/lijihao-0804/AgentHub/blob/298514899af41384bd304faf2e023b5c3fa3fe26/benchmarks/experiments/e3_support_optimization/stats.py
[v1]: https://github.com/lijihao-0804/AgentHub/blob/298514899af41384bd304faf2e023b5c3fa3fe26/docs/reviews/exp-e35-challenge-report.md
[saga]: https://github.com/lijihao-0804/AgentHub/blob/298514899af41384bd304faf2e023b5c3fa3fe26/docs/reviews/exp-e35-saga-v42-report.md
[runner]: https://github.com/lijihao-0804/AgentHub/blob/298514899af41384bd304faf2e023b5c3fa3fe26/benchmarks/experiments/e3_support_optimization/saga_v4_run.py
[oracle]: https://github.com/lijihao-0804/AgentHub/blob/298514899af41384bd304faf2e023b5c3fa3fe26/benchmarks/experiments/e3_support_optimization/p1_04_challenge_runner.py
[test]: https://github.com/lijihao-0804/AgentHub/blob/298514899af41384bd304faf2e023b5c3fa3fe26/benchmarks/experiments/e3_support_optimization/p1_04_task3_run.py
