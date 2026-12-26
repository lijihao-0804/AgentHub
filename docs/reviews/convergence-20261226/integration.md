# 两条 AgentHub 开发线的集成与验收

[返回总览](README.md) · [生产接入](production.md) · [整改清单](todo.md)

**已执行方案 C。** 在原工作树创建 `codex/engineering-convergence`，从面试线发起保留双亲的非快进合并。集成点为 `4fa9e1d8506dfb2b1a9315b866cbb79b23920717`。此后仅增加审计文档。原开发分支、main 和站点分支没有被改写。没有发布到生产。

| 角色 | 分支或依据 | 盘点版本 |
|---|---|---|
| 第一父 | `codex/repository-choice-ah` | `4cdcb16cabe298f3dbeafaff806b96734496c7ce` |
| 第二父 | `codex/evaluation-v4` | `49811095afbd4e1cdb0c28b3b8e27294c0c6811c` |
| 共同祖先 | 两侧路径与提交比较起点 | `60b551b5a0ac2edc937b84b8fc49c9d2f06843da` |
| 研究资产起点 | 比共同祖先早七个提交 | `1b972cc7900d3a6d649781a14ccdf3b086aa811b` |
| 默认分支 | `main` | `57f989280bd2fafddbd57938fcf2747ebcab8035` |
| InterviewForge，只读 | `codex/github-workspace-if` | `4c4352fd671a8f33ed4e775a0ca0df659a197b4f` |

面试线较计划中列出的 `1c1af6f1` 多一次比较条件过滤修复。使用现场核实的最新版本。共同祖先后，面试线增加 44 个提交、变化 82 个文件，评测线增加 70 个提交、变化 337 个文件。将两端分别与祖先比较，路径交集为零。合并树 `c4b1801ba34e36cbcf911cb8ca5bee4933323bfe` 与预演一致。对照 4,714 项树记录核对所有 419 个变化路径，包括对象标识、文件模式与删除状态，无冲突解决带来的改写。相对 main，合并点已包含其所有历史，另有 284 个提交。

## 合并选择

| 方案 | 适用情形 | 本次判断 |
|---|---|---|
| A 直接合到一条开发线 | 归属和发布节奏已经统一 | 会改变被暂停的分支，且把两侧的未验收风险带给下一次直接发布 |
| B 选择性迁移 | 只需要少数稳定模块的线上修复 | 不能完整保留试验和业务的共同演进关系，后续容易重复移植和遗漏契约测试 |
| C 独立集成 | 需要完整比较、整体验收和独立回退 | 本次进入此分支。后续尽量只在此线叠加整改，发布前重新检查目标分支漂移，避免长期三线并行 |

没有改动两侧的迁移与依赖声明。隔离 PostgreSQL 实际升级到 `0108_business_trials` 并通过 Alembic 差异检查。对既有生产数据升级、回退、检查点持久层没有实测。本次未增加新 API、数据库表、默认策略或第三方依赖。

## 合并收尾核对表

`4fa9e1d8` 第一父提交为面试线 `4cdcb16c`，第二父提交为评测线 `49811095`。按双亲分别核对 `apps/`、`packages/`、`migrations/`、`pyproject.toml` 和 `uv.lock`，两组变更路径无交集。相对面试线新增五个上下文模块、修改一个指标服务。未发现两线直接覆盖同一业务实现，需关注以下行为边界。

| 核对项 | 集成源码与既有测试证据 | 合并收尾判据 |
|---|---|---|
| 业务入口 | `apps/api/routes/coach.py:141` 的 choose_repository 校验当前绑定和版本，按冻结预算处理当次快照，返回前复查绑定与时效。`tests/integration/test_coach_repository_choice.py:49` 起覆盖身份、同分澄清和过期拒绝。 | 复核调用前后运行数与历史条数不变。该接口只处理提交的快照，不能据此推断已获远程仓库读取权。 |
| 工具授权 | `packages/agent_runtime/context/evidence_gate.py:18` 的 decide 由 `scripts/ctx44_session.py:16` 等评测脚本引用。Coach 的 `apps/api/coach_version.py:63` 要求工具列表为空。`apps/api/routes/coach.py:164` 的 propose_action 以 coach-proposal-v1 预留请求并返回提议。 | 评测证据判定不授予工具执行权。复核 `tests/integration/test_coach_actions.py:165` 的聊天与提议同键冲突，站点审批和实际执行须另验。 |
| 版本与重放 | `apps/api/coach_turns.py:172,193` 区分新请求和已关联重放。`apps/api/coach_version.py:82` 核对版本号与摘要，历史配置仅在 attached_replay 时参与。`apps/api/voice_access.py:93` 走当前版本校验。 | 按 `tests/integration/test_coach_publish.py:120` 核对换版后仅原绑定可回放，旧版本不得新生成。三份 `pyproject.toml:3` 均为 0.1.0，包版本无法证明部署提交或线上配置一致。 |
| 迁移与环境契约 | 三份源码各有 108 个唯一修订，从唯一末端 0108 回溯均遍历全部修订。`migrations/versions/0108_business_trials.py:23` 与 `packages/evaluation/models.py:1241`、`packages/evaluation/environments/registry.py:318` 对齐 transaction-v1。 | 无新增迁移分叉。0108 的 downgrade 在存在该版本记录时主动拒绝。交付前独立核对目标库修订和约束，不承诺可直接降至 0107。 |
| 检索指标兼容 | `packages/evaluation/metrics_service.py:206` 的 _retrieval_trial 调整旧 controlled 样本判定。缺少来源及运行证据的夹具即使附带计费字段也不贡献检索命中或失误。`tests/unit/test_e42_rag_metrics.py:282,321,330` 覆盖纯夹具、绑定冲突和有效冻结绑定。 | 复核纯夹具返回 NOT_AVAILABLE，混合组逐指标核对分母，绑定不符返回 409。旧报表数值变化不能直接解释为检索质量变化。 |

## 实际通过及失败的验证

全部在集成提交上执行。仅使用受控合成数据，正式留出曝光、外部模型调用和云端费用均为零。测试原始记录只保留在本机，下面按每个独立任务的退出状态列报。各行只累计最终成功用例。

| 组 | 内容 | 最终通过 | 状态与边界 |
|---|---|---:|---|
| context | `python -m scripts.dev evaluate --suite context`，164 个文件 | 3,858 | 退出 0。离线夹具，不代表新模型成绩 |
| focused | 52 个单元文件，重点为项目材料、评测网关、开发工具、语音、评测及 RAG | 1,512 | 退出 0，不含集成类 |
| pgmerge | 14 份集成文件，版本、授权、投递、在线来源等 | 41 | 退出 0。另 2 项因 Docker 开关跳过，下一行补测 |
| online | 显式启用隔离数据库的来源验证和工作进程 RLS | 3 | 退出 0，含上行跳过的 2 项 |
| ragchain | 知识入库、切片、检索、引用、冻结、历史与反馈 | 40 | 退出 0。另 1 项因真实检索环境要求跳过，下一行补测 |
| isolation | 检索污染、工作区分权与行级隔离 | 18 | 退出 0，含上行跳过的 1 项 |
| evalchain | 数据集、冻结、合成留出隔离、恢复、审批 | 27 | 退出 0 |
| workerfull | 独立 PostgreSQL、Redis、Qdrant 与实际 Celery 工作进程 | 24 | 退出 0，MCP 远端使用替身 |
| 其他 | 架构、静态导入、DEV 轨迹、材料对照、文档复现示例 | — | 退出 0，未计入用例数 |
| Ruff | 盘点起点至合并点变化中的 411 份 Python 文件 | — | **退出 1**，144 个文件共 145 条 I001，13 条脚本、132 条测试 |

合计 **5,370 单元 + 153 集成 = 5,523 通过**。按文件核过重复。online 重复选中的来源测试前一次全部跳过，isolation 的检索污染测试同理。工具组前两次不重复计数。已运行架构检查，未运行整仓 CI、长测、外部 MCP 或模型实测。

Ruff 全为导入排序。对应文件与评测分支内容一致，合并没有改写其字节。不能将此前局部验证通过当成仓根检查通过。保留原实现，在独立整理提交中按仓根 Ruff 规则修复，复查导入时机、运行结果和脚本方法摘要。本次未做自动修复。合并验收结论为**历史与功能交集可保留，发布仍阻断**。

### 重要的本地隔离事故与处置

第一次工具组没有工作进程，退出 1，22 通过、2 超时。第二次补了工作进程，但没有覆盖工作进程的 Qdrant 配置，退出 1，23 通过、1 超时。**两条合成测试向量误写入了默认本机 Qdrant。** 对照同一时段仅有的两笔写入、唯一标题、分片编号、确定性稀疏和稠密向量及连续版本 140、141 后，仅移除匹配的两个点。清理前后总量 309 到 307。另按路径、摘要与时间核对并清除两个本次产生的本地测试文件。没有清空集合或修改其他记录。

最终重新建立独立的三项依赖、专用队列与工作进程，完整重跑同一组 24 个用例通过，测试服务全部停止。重跑验证的是本次配置，缺省服务误连的预防措施仍需纳入工具。后续启动前须由测试进程和实际工作进程分别回报无敏感信息的资源标识，任一未隔离、未就绪或不匹配即停止，禁止探测性写入共享服务。

### 复查范围与回退

先执行 `git show -s --format="%H %T %P" 4fa9e1d8` 核对提交树和双亲，再以各自父提交与共同祖先做 `git diff --name-status`，最后逐项比对。只读审查无需切换分支。下面是用例文件范围，不能直接在有默认业务资源的进程中执行。集成用例需要可弃用数据库、独立向量集合、文件目录、队列、Redis 与工作进程，且应显式检查跳过数量。

若未开始后续开发，可直接使用保留的源分支，无需倒退数据库。若已共享且决定撤掉评测线，先验证后续提交依赖，再于回退分支评审 `git revert -m 1 4fa9e1d8`，它只撤第二父相对于第一父的效果。保留评测线时对应主父为 2。回退合并会保留历史祖先，之后重引需明确撤销回退或新建修复提交。未执行回退，未强推，未做数据库降级。

<details>
<summary>focused · 52 个文件</summary>

- `tests/unit/test_e42_bridge.py`
- `tests/unit/test_e42_diagnostics.py`
- `tests/unit/test_e42_gold.py`
- `tests/unit/test_e42_qa_coverage.py`
- `tests/unit/test_e42_rag_metrics.py`
- `tests/unit/test_e42_retrieval_dataset.py`
- `tests/unit/test_e42_retrieval_dispatch.py`
- `tests/unit/test_e42_runtime_knowledge.py`
- `tests/unit/test_e42_uncertainty.py`
- `tests/unit/test_e42_visible_receipt.py`
- `tests/unit/test_coach_practice.py`
- `tests/unit/test_coach_presentation_read.py`
- `tests/unit/test_coach_profile_turn.py`
- `tests/unit/test_coach_project_boundaries.py`
- `tests/unit/test_coach_project_check.py`
- `tests/unit/test_coach_project_checks.py`
- `tests/unit/test_coach_project_materials.py`
- `tests/unit/test_coach_project_pairs.py`
- `tests/unit/test_coach_repository_choice.py`
- `tests/unit/test_coach_repository_evidence.py`
- `tests/unit/test_coach_ui_receipt_v4.py`
- `tests/unit/test_practice_probe.py`
- `tests/unit/test_sse_disconnect.py`
- `tests/unit/test_voice_clarification.py`
- `tests/unit/test_voice_continuation.py`
- `tests/unit/test_voice_github_lab.py`
- `tests/unit/test_voice_interview_transport.py`
- `tests/unit/test_voice_materials_lab.py`
- `tests/unit/test_voice_panel_review.py`
- `tests/unit/test_voice_practice.py`
- `tests/unit/test_voice_practice_messages.py`
- `tests/unit/test_voice_project_boundaries.py`
- `tests/unit/test_voice_project_checks.py`
- `tests/unit/test_voice_project_materials.py`
- `tests/unit/test_voice_project_pairs.py`
- `tests/unit/test_voice_rehearsal.py`
- `tests/unit/test_voice_repository_evidence.py`
- `tests/unit/test_voice_review_v3.py`
- `tests/unit/test_devtools.py`
- `tests/unit/test_e4_devtools.py`
- `tests/unit/test_e4_gateway.py`
- `tests/unit/test_eval_v3_claims_api.py`
- `tests/unit/test_eval_v3_claims_bound.py`
- `tests/unit/test_eval_v3_confidence.py`
- `tests/unit/test_eval_v3_dataset_observed.py`
- `tests/unit/test_eval_v3_external_client.py`
- `tests/unit/test_eval_v3_external_fence.py`
- `tests/unit/test_eval_v3_holdout_audit.py`
- `tests/unit/test_eval_v3_inbox.py`
- `tests/unit/test_eval_v3_preference_routes.py`
- `tests/unit/test_eval_v3_voice_binding.py`
- `tests/unit/test_eval_v3_voice_continuity.py`

</details>

<details>
<summary>pgmerge · 14 个文件</summary>

- `tests/integration/test_ctx43_authority.py`
- `tests/integration/test_ctx43_recovery.py`
- `tests/integration/test_e42_visible_case.py`
- `tests/integration/test_coach_interactive.py`
- `tests/integration/test_coach_practice.py`
- `tests/integration/test_coach_practice_delivery.py`
- `tests/integration/test_coach_profile.py`
- `tests/integration/test_coach_project_materials.py`
- `tests/integration/test_coach_repository_choice.py`
- `tests/integration/test_coach_publish.py`
- `tests/integration/test_coach_http.py`
- `tests/integration/test_eval_online_origin.py`
- `tests/integration/test_eval_online_recovery.py`
- `tests/integration/test_history_evidence_membership_m3.py`

</details>

<details>
<summary>online · 2 个文件</summary>

- `tests/integration/test_eval_online_origin.py`
- `tests/integration/test_eval_online_worker_rls.py`

</details>

<details>
<summary>ragchain · 10 个文件</summary>

- `tests/integration/test_m3c_indexing.py`
- `tests/integration/test_m3c_retrieval.py`
- `tests/integration/test_m3e_citation_qa.py`
- `tests/integration/test_revision_chunking_policy.py`
- `tests/integration/test_r8_knowledge_freeze.py`
- `tests/integration/test_review_knowledge_concurrency.py`
- `tests/integration/test_eval_retrieval_contamination.py`
- `tests/integration/test_m4d_streaming_budget.py`
- `tests/integration/test_history_runtime_m3.py`
- `tests/integration/test_eval_v3_inbox_feedback.py`

</details>

<details>
<summary>isolation · 2 个文件</summary>

- `tests/integration/test_eval_retrieval_contamination.py`
- `tests/integration/test_workspace_rls.py`

</details>

<details>
<summary>evalchain · 6 个文件</summary>

- `tests/integration/test_m7a_evaluation_datasets.py`
- `tests/integration/test_m7b_experiments.py`
- `tests/integration/test_eval_holdout_enforced_p3.py`
- `tests/integration/test_e3_runtime_recovery_pg.py`
- `tests/integration/test_coach_chat.py`
- `tests/integration/test_review_dispatch_authority.py`

</details>

<details>
<summary>workerfull · 3 个文件</summary>

- `tests/integration/test_m3b_worker.py`
- `tests/integration/test_enhancement3bc_mcp_write_approval.py`
- `tests/integration/test_m5a_approval_runtime.py`

</details>
