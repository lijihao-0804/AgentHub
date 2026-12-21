# AgentHub 架构第二轮独立复核

2026-12-22。基线 [f8aad9a2](https://github.com/lijihao-0804/AgentHub/commit/f8aad9a284d74e8c30fc55d68e3937ad2b9ae4bd)，修复与检查截至 [4d4124a5](https://github.com/lijihao-0804/AgentHub/commit/4d4124a5111e028edd9977c8b08f6dfd9e646509)。对照[首轮架构验收](AgentHub-architecture-5decd00d-acceptance.md)及本地架构 TODO 的 A01–E03。九名 GPT-6.3 Astra 子代理分区复核，主审交叉检查身份、回执、冻结、恢复与部署顺序。保留[原始缺陷复核](AgentHub-review-468f4c82-second-audit.md)的编号及历史结论。

**结论**　24 项均已复核。修复集中在跨事务身份、已完成动作的证据、交互回收及历史来源。原先消除的反向边没有复现。最大强连通分量仍为 14 个业务包，内部依赖治理仍需继续。部署前需要先执行本文末尾的数据库迁移。

## 结构复算

[扫描器](../../scripts/architecture_dependencies.py)对 Git 基线和本轮源码使用相同规则。分母均为 18 个业务包，跳过显式类型检查分支。根包导出和到 Apps 的导入另行检查，不并入业务包计数。新检查覆盖字面量动态导入、相对导入、导入别名、经 Feedback 的间接路径及经 Apps 的绕行。任意字符串拼接、运行时注册和第三方加载器仍需行为测试。

| 口径 | Python 文件 | 包间边 | 双向对 | 包间导入点 | 最大分量 |
|---|---:|---:|---:|---:|---:|
| 基线全图 | 509 | 104 | 24 | 987 | 14 |
| 当前全图 | 510 | 104 | 24 | 992 | 14 |
| 基线去函数体 | 509 | 100 | 20 | 953 | 14 |
| 当前去函数体 | 510 | 100 | 20 | 958 | 14 |

两种口径均无增删边。新增的五个导入点各自沿已有方向。Runtime 引用 Core 的标准摘要和 Tools 的证据引用投影，Threads 使用 Runtime 的默认历史来源核验，Evaluation 使用审批域的决定取消规则和 Core 的标准摘要。Runtime、Tools、Approvals、Threads 到 Evaluation 仍为 0，Evaluation 到 Runtime 仍为 58，Feedback 到 Evaluation 为 2。Core 对其他业务包及 Knowledge 到 Apps 均为 0。

[完整模块清单、分量与复跑列表](AgentHub-architecture-f8aad9a2-checks.json)记录了十个独立解释器入口。tools.contracts、observability.contracts、evaluation.models 仍为 12、3、6。runtime_service 从 247 到 248，兼容入口 runtime 从 248 到 249，增加默认历史登记模块。两个入口均未加载 Evaluation。

## 逐项复核和回退单元

每行列出实际消费点、可证行为和关联提交。表中 R 编号为本轮发现分组。无新增缺陷的项目列出复核依据。测试文件名省略 test_ 前缀和扩展名，完整路径见复跑列表。

| 项 | 发现及生产路径 | 正例与拒绝条件 | 对应提交 |
|---|---|---|---|
| A01 | R01 [扫描器](../../scripts/architecture_dependencies.py) 补根包、动态导入和跨层绕行 | architecture_dependencies 复算旧图，注入直接边或间接路径会失败 | `a124e4e0` |
| A02 | R01 [冷导入](../../tests/unit/test_review_cold_contracts.py) 增加真实兼容入口 | 公开对象在新进程验证，等数量替换为具体服务也拒绝 | `a124e4e0` |
| A03 | [API 和普通 Worker](../../apps/agent_run_composition.py)、[评测 Worker](../../apps/worker/tasks/evaluation.py)、线程和审批工厂 | arch_entry_composition、arch_published_consumers 覆盖同一版本交接、首次读取和恢复，评测保持只读记忆及在线隔离 | `0eac3a71` `3d2709d0` |
| A04 | R02 [交互终态写入](../../packages/agent_runtime/interactive_transitions.py) 补齐等待指针、复投位及终态事件 | arch2_run_state、arch2_settlement 覆盖条件更新命中、落空、重复及事务回滚 | `ecdfe92b` `2fd67e89` |
| B01 | R03 [创建 Run](../../packages/agent_runtime/runtime_service.py) 同事务记录评测标志，[在线取样](../../packages/evaluation/online/terminal.py) 排除它 | arch2_run_governance 覆盖绑定前、删除绑定、普通运行及旧关联。标志只可否决线上路径 | `3d2709d0` `4765a74b` |
| B02 | R04 [发布资格](../../packages/evaluation/release_adapter.py) 复核冻结策略、环境、评测配置及预算 | agent_release_activation 通过，替换策略、移除绑定、构建或币种不一致拒绝 | `9a7d7e78` |
| B03 | R03 [驱动](../../packages/evaluation/drivers.py) 在创建前拒绝缺策略的正式工具案例。[模型回执](../../packages/evaluation/run_adapter.py) 重核执行人、关联、版本和哈希 | 旧会话不能把代次 3 写回 2，重复只读查找保留原执行人，无执行人不能改代次或挂案例。模型证据使用实际关联案例 | `3d2709d0` |
| B04 | R04 [摘要预留](../../packages/agent_runtime/summary_service.py) 锁定价格后再次判断生效时间 | arch2_release_pricing、summary_budget_bridge_m4 覆盖未来价格、正常提交、外层回滚、未知保留 | `9a7d7e78` |
| B05 | R05 [读写策略](../../packages/evaluation/tool_adapter.py) 固定派发时绑定摘要，写回时锁定复核 | arch2_tool_policy、eval_dispatch_permit_v21g 覆盖模拟、许可消费和跨案例变化。拒绝错挂回执，不重发未知写入 | `71367a6e` `3d2709d0` |
| B06 | R05 [打开线程轮次](../../packages/threads/service.py) 检查执行人、预约、输入与重放。[审批证据](../../packages/evaluation/approval_adapter.py) 处理首次绑定竞争 | case_budget_worker 允许合法轮次。未预约、执行者不符或无历史关联的伪旧记录拒绝 | `71367a6e` |
| B07 | R06 [交互生命周期](../../packages/evaluation/interactive_lifecycle.py) 清理改用审批域认领证据与锁内取消 | 保持[单向依赖清单](ARCHITECTURE_EVALUATION_DEPENDENCIES.md)及首轮补记的 58 处。arch2_settlement 验证历史认领不可当作未执行 | `2fd67e89` |
| C01 | R02 [草稿取消](../../packages/agent_runtime/interactive_transitions.py) 排除已有子检查点的运行 | 清理无主未开始草稿，带子任务证据的记录留给恢复 | `ecdfe92b` |
| C02 | R02 [租约认领](../../packages/agent_runtime/graph/execution_lease.py) 和恢复入口优先处理未决子任务及错误审批 ID | r8_multi_terminal_pg、arch2_run_state 验证重投不再执行，错误 ID 叠加撤权或缺配置仍保留等待 | `ecdfe92b` |
| C03 | R07 [认领](../../packages/approvals/claim_state.py) 与[实际派发](../../packages/agent_runtime/runtime_graph.py) 复核参数、修订、逻辑动作及残留回执 | arch2_approval、review_dispatch_authority 验证二次读取替换参数、竞争回执和正常发送 | `ecdfe92b` |
| C04 | R07 [协调恢复](../../packages/approvals/reconciliation.py) 转换超时认领，[人工确认](../../packages/approvals/service.py) 锁定同一 Run 的动作并验证已有凭据 | arch_crash_windows、review_approval_crash、r5_reconcile_replay_pg 验证回执丢失、重复确认与恢复。未知子任务落终态事件 | `ecdfe92b` |
| C05 | R06 [在线取消和过期回收](../../packages/evaluation/runner.py) 统一结算。[驱动](../../packages/evaluation/interactive_driver.py) 按已提交的结果结束 | 绑定前后均可回收，审批后取消保留决定。arch_snapshot_rollback、arch_budget_rollback 验证外层回滚与未决费用 | `2fd67e89` |
| D01 | R08 [认证服务](../../packages/control_plane/auth.py) 先签发再轮换，缩小邮箱冲突分类，空凭据不得通过校验 | arch2_core、auth_token_revocation 覆盖签发异常、审计失败、单端和全端撤销。未发现直接登录绕过 | `c9602178` |
| D02 | [证据上限](../../tests/unit/test_arch_evidence_limit.py) 复核统一来源及启动校验 | 1999、2000 接受，2001 拒绝。未发现复制上限或反向边 | `a124e4e0` 复核 |
| D03 | R09 [默认历史登记](../../packages/agent_runtime/context/default_history.py)、[搜索授权](../../packages/agent_runtime/context/indirect_history.py) 和预算压缩保留可核验来源 | arch2_history 复现无转录路径撤权、改名搜索、零计数残文和预览篡改。授权有效与明确零命中可用，失权、撤销、删除不可入模 | `4765a74b` |
| D04 | R10 [规格解码](../../packages/agent_runtime/frozen.py)、[评测冻结](../../packages/evaluation/experiments.py) 与检查点恢复保持一致 | 合法 v1 依据原固定 ID 和哈希查归属并复核成员，冲突声明、伪 LATEST、Wiki 非整型版本拒绝，恢复记忆提取器类型 | `0eac3a71` |
| D05 | R08 [观测装配](../../packages/observability/telemetry.py) 隔离 OTLP 启动失败 | 保留指标并清理失败的 Provider。网关与 Memory 依赖仍按[契约决定](ARCHITECTURE_CONTRACT_DECISIONS.md)保留，工具审计只暴露允许的参数名 | `c9602178` `a124e4e0` |
| E01 | R01 [CI](../../.github/workflows/ci.yml) 在 Celery 启动前检查依赖、兼容、生产装配及本轮反例 | 本地执行扫描与相关测试，未启动远端完整 CI | `a124e4e0` |
| E02 | 覆盖审批、检索、上下文、工具、评测及公共边界，复用首轮组合用例 | 另测盲审入口、SDK 用量、错误分类、日志脱敏和重复取消。详见下表 | `4d4124a5` 汇总 |
| E03 | 本文和[检索进度](AGENTHUB_RAG_PROGRESS.md) | 保存提交、清单、负例和回退条件，历史报告保留原文 | 本文所在提交 |

## 本地验证

使用项目环境、合成数据、模拟供应商和临时 PostgreSQL。每组单独运行，按最终通过的用例去重，不相加子代理的交叉复跑。所有下列最终批次退出码均为 0。

| 批次 | 通过 |
|---|---:|
| Python 定向单测 97 个文件 | 1,132 |
| 独立进程冷导入与导出检查，另 1 个文件 | 26 |
| PostgreSQL 认证、发布及摘要 | 18 |
| PostgreSQL 审批、租约及恢复 | 39 |
| PostgreSQL 评测绑定、派发许可、脚本场景及事务回滚 | 29 |
| PostgreSQL 预算 Worker、交互回收及 v1 固定快照 | 29 |
| PostgreSQL 历史、检索权限及发布消费者 | 26 |
| PostgreSQL 取消、网关和试点预算 | 16 |
| Web 回归 | 9 组 |
| 盲审入口 | 3 项 |

**负例记录**　绑定幂等测试首次失败，旧调用省略执行人。保留不改变身份的只读查找，补充换人、改代次和补挂案例的拒绝用例。预算 Worker 在预留已提交、租约随即失效时，曾用 `INTERACTIVE_EPISODE_NOT_CURRENT` 掩盖恢复原因。改为读取已提交轮次状态，复投两次仍仅一个预留、无模型发送，返回 `EVALUATION_INTERACTIVE_RECOVERY_REQUIRED`。另两次单测分别抓到 v1 混入 LATEST 和默认回答撤权后仍可复用，修复后均复跑通过。工具审计旧用例要求保留已脱敏的任意参数名，现按既有允许清单验证合法名及敏感名排除。最终 Ruff 全部变更 Python 文件、依赖门禁和差异空白检查通过。

下列命令从仓库根目录读取同一份清单。PostgreSQL 部分使用本机 Docker 临时实例，安装依赖和部署另由环境负责。

```powershell
$checks = Get-Content -Raw -Encoding utf8 docs/reviews/AgentHub-architecture-f8aad9a2-checks.json | ConvertFrom-Json
$unit = $checks.regression.unit.tests
& .\.venv\Scripts\python.exe -B -m scripts.architecture_dependencies --check
& .\.venv\Scripts\python.exe -B -m pytest --tb=short @unit
& 'C:\Program Files\nodejs\node.exe' scripts/test_web_regressions.cjs
& 'C:\Program Files\nodejs\node.exe' --test apps/web/blind-review.test.cjs
@'
import json
from pathlib import Path
from scripts import run_p0_pg_integrations as pg
checks = json.loads(Path("docs/reviews/AgentHub-architecture-f8aad9a2-checks.json").read_text(encoding="utf-8"))
for group in checks["regression"]["postgres"]:
    pg.SUITES = group["tests"]
    if code := pg.main():
        raise SystemExit(code)
'@ | & .\.venv\Scripts\python.exe -B -
```

## 部署、兼容与剩余限制

- **先迁移再切换**。由部署流程执行 `alembic upgrade head`，运行 [0101](../../migrations/versions/0101_run_evaluation_origin.py)，再切换同一构建的 API 和 Worker。隔离库已实跑。新列 `agent_runs.is_evaluation` 只表示创建时的隔离意图。旧行缺少标记仍查绑定、案例与 PREPARE。历史记录若全部证据均已丢失，无法还原原始意图。未修改用户运行库或线上服务。
- **历史与知识**。默认线程保留引用和绑定摘要，不额外启用全文转录。无法证明的 Wiki 依赖和超出登记上限的来源保守排除。无来源登记和可追溯轨迹的旧回答、仅保留 ID 的历史记忆无法还原当时的全文和全部授权。v1 可验证固定快照的兼容范围扩大，缺原记录或成员不一致仍拒绝。没有改默认检索策略或重测召回质量。
- **恢复和账单**。外部写入结果不明仍需可信回执或人工处理。工具回执与当前绑定冲突时不跨案例补写，需核查缺失事实。Wiki 发送后、回执持久化前的崩溃与第三方非幂等操作不承诺恰好一次。仅验证本机短路径，未运行真实留出集、外部供应商、完整远端 CI、跨机故障、长测或大规模压测。阿里云 API 本轮新增费用 0 元。
- **回退**。先停止相关消费者，清点等待审批、未决费用、活动租约与新格式检查点。按表中提交协调回退，运行隔离与历史读写配套切换，认领、派发、确认和交互回收配套切换。不要把新建评测交给无法识别标记的旧 Worker，保留隔离列直到未完成记录处理完毕。禁用重复派发和双写。检查与说明可独立回退。
