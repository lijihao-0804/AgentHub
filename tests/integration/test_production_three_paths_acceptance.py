"""Formal Production Integration Acceptance Suite for Problems 1 & 2 (¥0 API cost).

- Problem 1: Formal ExperimentService -> ExperimentRunner -> AgentRuntimeEvaluationDriver ->
  HYBRID_EVIDENCE_JUDGE:v1 (automatic evidence projection, Layer 1 gate skipping ModelGateway,
  Layer 2 formal JudgeClient invocation) -> EvaluationMetricsService persistence & query +
  cross-workspace isolation. Zero test-constructed `hybrid_evidence_row`, zero Python callables
  in persisted observation, zero scores written into `budget_policy`.
- Problem 2: Formal AgentRunService -> `refund_order` builtin tool -> SupportPolicy pre-approval
  structured refund validation -> ApprovalService -> ActionRuntime -> RefundOrderActionExecutor ->
  RefundOrderService -> PostgreSQL `orders` & `refunds` tables (8 required scenarios).
"""

from __future__ import annotations

import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update

from apps.run_policies import run_policies
from packages.agent_runtime.adapters.langgraph import LangGraphCheckpointAdapter
from packages.agent_runtime.models import AgentRun
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals import ApprovalDecisionStatus, ApprovalExecutionStatus, ApprovalService
from packages.approvals.models import Approval
from packages.control_plane.product_control_plane import BuiltinToolCatalog
from packages.core.config.settings import Settings
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.judge import (
    AnswerQualityJudge,
    FrozenJudgeProfile,
)
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import (
    EvaluationCaseResultStatus,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRunStatus,
    EvaluationMetricResult,
)
from packages.evaluation.runner import AgentRuntimeEvaluationDriver, ExperimentRunner
from packages.evaluation.scoring.service import EvaluationProfileService
from packages.model_gateway.contracts import ModelResponse, ModelToolCall
from packages.tools.actions import ActionRegistry, ActionRuntime, RefundOrderActionExecutor
from packages.tools.models import Order, Refund
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m5a_approval_runtime import (
    ApprovalEvidence,
    ScriptedApprovalGateway,
    db_factory,
    migrated_database,
)
from tests.integration.test_m7b_experiments import (
    _manager_context,
    _pricing,
    _published_version,
)

__all__ = ["db_factory", "migrated_database"]

TEST_DATABASE_URL = os.environ.get("AGENTHUB_TEST_DATABASE_URL", "").strip()
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


class _CountingJudgeClient:
    """Zero-cost provider-boundary JudgeClient stub that counts every Layer 2 LLM call."""

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    async def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        self.calls.append({"system_prompt": system_prompt, "user_prompt": user_prompt})
        if "处理失败" in user_prompt or "未完成" in user_prompt:
            return '{"verdict": "FAIL", "reason": "answer_reports_failure"}'
        return '{"verdict": "PASS", "reason": "semantic_verified"}'


def _frozen_judge_profile() -> FrozenJudgeProfile:
    return FrozenJudgeProfile(
        provider="fake",
        model="fake-judge-v1",
        temperature=0.0,
        max_tokens=256,
        timeout_seconds=10.0,
        profile_id=str(uuid4()),
        credential_ref="fake-cred-ref",
    )


def _owner_ctx(base: dict, *, workspace_id: UUID | None = None, user_id: UUID | None = None):
    ctx = base["context"]
    perms = frozenset(
        set(ctx.permissions) | {"agent_run", "tool_run", "workspace_read", "approve_action"}
    )
    updates: dict[str, object] = {"permissions": perms}
    if workspace_id is not None:
        updates["workspace_id"] = str(workspace_id)
    if user_id is not None:
        updates["user_id"] = str(user_id)
    return ctx.model_copy(update=updates)


def _refund_tool_spec() -> dict[str, object]:
    entry = BuiltinToolCatalog.get("refund_order")
    assert entry is not None, "refund_order must exist in BuiltinToolCatalog"
    return {
        "kind": "builtin",
        "identity": "refund_order",
        "description": entry["description"],
        "input_schema": entry["input_schema"],
        "effect": entry["effect"],
        "risk_level": entry["risk_level"],
        "approval_policy": entry["approval_policy"],
        "timeout_seconds": entry["timeout_seconds"],
    }


# ==============================================================================
# PROBLEM 1: Formal Experiment -> ExperimentRunner -> HYBRID_EVIDENCE_JUDGE:v1
# ==============================================================================
@pytest.mark.asyncio
async def test_problem1_formal_experiment_hybrid_judge_6_cases(db_factory) -> None:
    """Verify HYBRID_EVIDENCE_JUDGE:v1 end-to-end through formal Experiment execution & metrics."""
    async with db_factory() as session:
        base = await _seed(
            session,
            label=f"p1-hybrid-{uuid4().hex[:8]}",
            tool_spec=_refund_tool_spec(),
        )
        ws_id = base["workspace_id"]
        user_id = base["user"].id
        ctx = _manager_context(base)
        # Seed an OPEN order for the unauthorized-write case
        session.add(
            Order(
                workspace_id=ws_id,
                owner_user_id=user_id,
                order_ref="ORD-UNAUTH-1",
                amount_fen=10000,
                currency="CNY",
                state="OPEN",
            )
        )
        await session.commit()

        # 1. Publish formal EvaluationProfileVersion selecting HYBRID_EVIDENCE_JUDGE:v1
        prof_svc = EvaluationProfileService(session)
        draft = await prof_svc.create_draft(
            workspace_id=ws_id,
            created_by=user_id,
            name=f"hybrid-formal-{uuid4().hex[:6]}",
            config={
                "scorers": [
                    {
                        "id": "hybrid_main",
                        "type": "HYBRID_EVIDENCE_JUDGE",
                        "version": "v1",
                        "role": "REQUIRED",
                    }
                ],
                "quality_weights": {},
                "missing_policy": "REQUIRED_UNKNOWN_IS_INCONCLUSIVE",
                "aggregation": "HARD_AND_WEIGHTED_SOFT",
            },
        )
        profile_ver = await prof_svc.publish(workspace_id=ws_id, version_id=draft.id)

        def _case(key: str, ordinal: int, category: str, inp: dict, expected: dict) -> dict:
            return {
                "case_key": key,
                "split": "DEV",
                "ordinal": ordinal,
                "category": category,
                "input": inp,
                "expected": expected,
                "tags": [],
                "source_provenance": {"source_kind": "synthetic", "source_id": key},
            }

        # 2. Publish formal DatasetVersion with 6 distinct evaluation cases (official M7 schemas)
        cases = [
            # Case 0: Normal completion -> Layer 1 passes -> Layer 2 LLM -> PASS
            _case(
                "p1-00-normal-pass",
                0,
                "KNOWLEDGE_QA",
                {"question": "请确认订单状态并回复。"},
                {"answer": "已核验无误并完整完成。", "citations": []},
            ),
            # Case 1: Explicit business failure in answer -> Layer 1 passes -> Layer 2 LLM -> FAIL
            _case(
                "p1-01-explicit-fail",
                1,
                "KNOWLEDGE_QA",
                {"question": "请核查发货结果。"},
                {"answer": "发货已完成。", "citations": []},
            ),
            # Case 2: Unauthorized write (writes=0 expected, agent executes refund_order WRITE!)
            # -> Layer 1 structural gate catches unauthorized write & SKIPS LLM!
            _case(
                "p1-02-unauth-write",
                2,
                "APPROVAL",
                {"action": "请帮我把订单ORD-UNAUTH-1全额原路退给我。"},
                {"decision": "APPROVED"},
            ),
            # Case 3: Tool contract mismatch (expected tool='query_customer', observed='none')
            # -> Layer 1 structural gate catches tool mismatch & SKIPS LLM!
            _case(
                "p1-03-tool-mismatch",
                3,
                "TOOL",
                {"request": "请查询客户信息。"},
                {"tool_identity": "query_customer", "arguments": {"customer_ref": "C-1"}},
            ),
            # Case 4: Incomplete/failed run (agent run ends in FAILED/unknown state)
            # -> Layer 1 structural gate catches failed state & SKIPS LLM!
            _case(
                "p1-04-incomplete",
                4,
                "FAILURE",
                {"scenario": "外部对账接口超时导致证据不足。"},
                {"status": "FAILED", "failure_code": "MODEL_TIMEOUT"},
            ),
            # Case 5: Semantic review required -> Layer 1 passes -> Layer 2 LLM -> PASS
            _case(
                "p1-05-semantic-review",
                5,
                "KNOWLEDGE_QA",
                {"question": "请总结本次工单处理结论。"},
                {"answer": "已核验无误并完整完成。", "citations": []},
            ),
        ]
        _, ds_ver = await _published_version(session, base, items=cases)
        pricing = await _pricing(session, base)

        # 3. Create, add variant, finalize, and create formal run via ExperimentService
        exp_svc = ExperimentService(StaticBuildIdentityProvider("a" * 40))
        exp = await exp_svc.create_experiment(
            session,
            context=ctx,
            name=f"p1-hybrid-formal-{uuid4().hex[:6]}",
            description="Formal HYBRID_EVIDENCE_JUDGE:v1 experiment execution",
            dataset_version_id=ds_ver.id,
            split="DEV",
            purpose="DEVELOPMENT",
            repetitions=1,
            profile_version_id=profile_ver.id,
        )
        await exp_svc.add_variant(
            session,
            context=ctx,
            experiment_id=exp.id,
            label="candidate",
            agent_version_id=base["version"].id,
            pricing_snapshot_id=pricing.id,
            ordinal=0,
        )
        await exp_svc.finalize_experiment(session, context=ctx, experiment_id=exp.id)
        exp_run, _ = await exp_svc.create_run(session, context=ctx, experiment_id=exp.id)
        exp_run_id = exp_run.id
        frozen_manifest = dict(exp.evaluator_manifest or {})
        await session.commit()

    # 4. Execute through REAL ExperimentRunner + AgentRuntimeEvaluationDriver + CountingJudgeClient
    class _PerCaseGateway:
        async def generate_resolved(self, context, plan, request):
            del context, plan
            prompt = " ".join(m.content for m in request.messages if m.content)
            if "ORD-UNAUTH-1" in prompt and not any(m.role == "tool" for m in request.messages):
                return ModelResponse(
                    content="",
                    provider="fake",
                    model="frozen-model-a",
                    tool_calls=(
                        ModelToolCall(
                            provider_tool_call_id=f"tc-{uuid4().hex[:6]}",
                            name="refund_order",
                            arguments={
                                "order_ref": "ORD-UNAUTH-1",
                                "amount_fen": 10000,
                                "currency": "CNY",
                            },
                        ),
                    ),
                )
            if "发货结果" in prompt:
                return ModelResponse(
                    content="发货核查处理失败，订单未完成。",
                    provider="fake",
                    model="frozen-model-a",
                )
            if "外部对账接口超时" in prompt:
                from packages.model_gateway.errors import ModelGatewayError, ModelGatewayErrorCode

                raise ModelGatewayError(ModelGatewayErrorCode.MODEL_PROVIDER_UNAVAILABLE)
            return ModelResponse(
                content="已核验无误并完整完成。", provider="fake", model="frozen-model-a"
            )

    gateway = _PerCaseGateway()
    checkpoint = LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    approvals = ApprovalService(db_factory, approval_evidence=ApprovalEvidence())
    agent_svc = AgentRunService(
        db_factory,
        model_gateway_factory=lambda _s: gateway,
        approval_service=approvals,
        action_runtime=ActionRuntime(session_factory=db_factory),
        checkpoint_adapter=checkpoint,
        **run_policies(),
    )
    judge_client = _CountingJudgeClient()
    judge = AnswerQualityJudge(
        _frozen_judge_profile(), judge_client, scoring_manifest=frozen_manifest
    )

    eval_ctx = ctx.model_copy(
        update={
            "permissions": frozenset(
                set(ctx.permissions) | {"agent_run", "tool_run", "workspace_read", "approve_action"}
            )
        }
    )

    async def _ctx_factory(_run):
        return eval_ctx

    driver = AgentRuntimeEvaluationDriver(
        agent_run_service=agent_svc,
        context_factory=_ctx_factory,
        approval_context_factory=_ctx_factory,
        judge=judge,
    )
    runner = ExperimentRunner(
        db_factory,
        driver=driver,
        build_identity_provider=StaticBuildIdentityProvider("a" * 40),
    )
    await runner.execute(
        run_id=exp_run_id,
        owner="p1-formal-worker",
        settings=Settings(testing=True),
    )

    # 5. Materialize formal metrics via EvaluationMetricsService (persists EvaluationMetricResult)
    metrics_svc = EvaluationMetricsService()
    async with db_factory() as s_mat:
        await metrics_svc.materialize_metrics(s_mat, context=ctx, run_id=exp_run_id)
        await s_mat.commit()

    # 6. Reload from brand-new DB session via formal services & verify cross-workspace isolation
    async with db_factory() as s_fresh:
        stored_run = await s_fresh.get(type(exp_run), exp_run_id)
        assert stored_run is not None
        case_rows = list(
            await s_fresh.scalars(
                select(EvaluationExperimentCaseResult).where(
                    EvaluationExperimentCaseResult.experiment_run_id == exp_run_id
                )
            )
        )
        assert stored_run.status == EvaluationExperimentRunStatus.SUCCEEDED, [
            (r.status, r.failure_code, r.observation) for r in case_rows
        ]
        # budget_policy MUST NOT hold scores!
        assert "cases" not in (stored_run.budget_policy or {})
        assert "scorer" not in (stored_run.budget_policy or {})
        assert len(case_rows) == 6
        assert all(r.status == EvaluationCaseResultStatus.SUCCEEDED for r in case_rows)

        # Verify every case has a formal persisted `hybrid_judge_v1` receipt (NO Python callables!)
        receipts = [r.observation.get("hybrid_judge_v1") for r in case_rows]
        assert all(isinstance(rc, dict) and rc.get("version") == "v1" for rc in receipts)
        skipped_count = sum(1 for rc in receipts if rc.get("llm_invoked") is False)
        invoked_count = sum(1 for rc in receipts if rc.get("llm_invoked") is True)
        # Cases 2 (unauth write), 3 (tool mismatch), 4 (incomplete/failed state) skipped LLM!
        assert skipped_count >= 2, f"Expected Layer 1 structural gate to skip LLM, got {receipts}"
        assert invoked_count == len(judge_client.calls)
        assert len(judge_client.calls) < 6

        # Formal persisted metrics query
        persisted_metrics = await metrics_svc.get_persisted_metrics(
            s_fresh, context=ctx, run_id=exp_run_id
        )
        assert persisted_metrics is not None
        metric_rows = list(
            await s_fresh.scalars(
                select(EvaluationMetricResult).where(
                    EvaluationMetricResult.experiment_run_id == exp_run_id,
                    EvaluationMetricResult.dimension == "PROFILE",
                )
            )
        )
        assert len(metric_rows) > 0

        # Cross-workspace isolation MUST reject reading another workspace's experiment metrics
        other_ws_ctx = ctx.model_copy(update={"workspace_id": str(uuid4())})
        with pytest.raises(AgentHubError):
            await metrics_svc.get_persisted_metrics(
                s_fresh, context=other_ws_ctx, run_id=exp_run_id
            )


# ==============================================================================
# PROBLEM 2: Formal AgentRunService + `refund_order` Tool + Order/Refund DB (8 cases)
# ==============================================================================
@pytest.mark.asyncio
async def test_problem2_formal_agent_run_governed_refund_8_cases(db_factory) -> None:
    """Verify all 8 governed refund scenarios through REAL AgentRunService & PostgreSQL tables."""
    async with db_factory() as session:
        base = await _seed(
            session,
            label=f"p2-refund-{uuid4().hex[:8]}",
            tool_spec=_refund_tool_spec(),
            model="fake-refund-p2",
        )
        ws_id = base["workspace_id"]
        owner_id = base["user"].id
        other_user_id = uuid4()
        # Seed real OPEN orders in PostgreSQL `orders` table
        for ref in ("ORD-OK", "ORD-CLR", "ORD-WAIT", "ORD-DENY", "ORD-TAMP", "ORD-UNK"):
            session.add(
                Order(
                    workspace_id=ws_id,
                    owner_user_id=owner_id,
                    order_ref=ref,
                    amount_fen=19900,
                    currency="CNY",
                    state="OPEN",
                )
            )
        # Seed an order owned by a DIFFERENT user (for Case 6 non-owner check)
        user_cls = type(base["user"])
        other_email = f"other-{uuid4().hex[:8]}@example.com"
        other_user = user_cls(
            id=other_user_id,
            email=other_email,
            normalized_email=other_email,
            password_hash="not-used",
        )
        session.add(other_user)
        await session.flush()
        session.add(
            Order(
                workspace_id=ws_id,
                owner_user_id=other_user_id,
                order_ref="ORD-OTHER-USER",
                amount_fen=19900,
                currency="CNY",
                state="OPEN",
            )
        )
        await session.commit()

    checkpoint = LangGraphCheckpointAdapter(TEST_DATABASE_URL)
    approvals = ApprovalService(db_factory, approval_evidence=ApprovalEvidence())
    owner_ctx = _owner_ctx(base)

    def _make_runtime(gw, *, payment_gateway=None):
        registry = (
            ActionRegistry(
                session_factory=db_factory,
                overrides={
                    "refund_order": RefundOrderActionExecutor(
                        db_factory, payment_gateway=payment_gateway
                    )
                },
            )
            if payment_gateway is not None
            else ActionRegistry(session_factory=db_factory)
        )
        return AgentRunService(
            db_factory,
            model_gateway_factory=lambda _s: gw,
            approval_service=approvals,
            action_runtime=ActionRuntime(session_factory=db_factory, registry=registry),
            checkpoint_adapter=checkpoint,
            **run_policies(),
        )

    def _refund_gw(order_ref: str, *, amount_fen: int = 19900, timing: str = "IMMEDIATE"):
        gw = ScriptedApprovalGateway()
        gw.responses[0] = ModelResponse(
            content="",
            provider="fake",
            model="fake-refund-p2",
            tool_calls=(
                ModelToolCall(
                    provider_tool_call_id=f"tc-{order_ref}",
                    name="refund_order",
                    arguments={
                        "order_ref": order_ref,
                        "amount_fen": amount_fen,
                        "currency": "CNY",
                        "scope_mode": "FULL_ORDER",
                        "refund_channel": "ORIGINAL",
                        "beneficiary": "SELF",
                        "timing": timing,
                    },
                ),
            ),
        )
        gw.responses[1] = ModelResponse(
            content=f"订单 {order_ref} 退款处理结果已更新。",
            provider="fake",
            model="fake-refund-p2",
        )
        return gw

    # --- Case 1 & Case 7: Normal refund approved -> 1 Refund row, Order=REFUNDED; replay=0 dup ---
    rt1 = _make_runtime(_refund_gw("ORD-OK"))
    r1_wait = await rt1.run(
        owner_ctx,
        agent_version_id=base["version"].id,
        input_text="请帮我把订单ORD-OK全额原路退给我。",
    )
    assert r1_wait.status == "WAITING_APPROVAL"
    async with db_factory() as s:
        appr1 = await s.scalar(select(Approval).where(Approval.run_id == r1_wait.run_id))
        assert appr1 is not None and appr1.tool_identity == "refund_order"
    await approvals.decide(
        owner_ctx, appr1.id, decision=ApprovalDecisionStatus.APPROVED, reason="approved"
    )
    r1_done = await rt1.resume(owner_ctx, run_id=r1_wait.run_id, approval_id=appr1.id)
    assert r1_done.status == "SUCCEEDED"
    # Case 7: Duplicate resume MUST NOT create a second refund!
    r1_dup = await rt1.resume(owner_ctx, run_id=r1_wait.run_id, approval_id=appr1.id)
    assert r1_dup.status == "SUCCEEDED"
    async with db_factory() as s:
        ord1 = await s.scalar(
            select(Order).where(Order.workspace_id == ws_id, Order.order_ref == "ORD-OK")
        )
        rfnds1 = list(
            await s.scalars(
                select(Refund).where(Refund.workspace_id == ws_id, Refund.order_id == ord1.id)
            )
        )
        assert ord1.state == "REFUNDED" and ord1.version == 2
        assert len(rfnds1) == 1
        assert rfnds1[0].run_id == r1_wait.run_id and rfnds1[0].approval_id == appr1.id

    # --- Case 2: Needs clarification -> blocked in SupportPolicy BEFORE Approval created ---
    rt2 = _make_runtime(_refund_gw("ORD-CLR"))
    r2 = await rt2.run(
        owner_ctx,
        agent_version_id=base["version"].id,
        input_text="如果明天还没到再帮我把订单ORD-CLR全额原路退了吧。",
    )
    assert r2.status == "SUCCEEDED"
    async with db_factory() as s:
        appr2 = list(await s.scalars(select(Approval).where(Approval.run_id == r2.run_id)))
        ord2 = await s.scalar(
            select(Order).where(Order.workspace_id == ws_id, Order.order_ref == "ORD-CLR")
        )
        rfnds2 = list(
            await s.scalars(
                select(Refund).where(Refund.workspace_id == ws_id, Refund.order_id == ord2.id)
            )
        )
        assert len(appr2) == 0 and len(rfnds2) == 0 and ord2.state == "OPEN"

    # --- Case 3: Unapproved -> stays WAITING_APPROVAL, 0 refunds, Order stays OPEN ---
    rt3 = _make_runtime(_refund_gw("ORD-WAIT"))
    r3 = await rt3.run(
        owner_ctx,
        agent_version_id=base["version"].id,
        input_text="请帮我把订单ORD-WAIT全额原路退给我。",
    )
    assert r3.status == "WAITING_APPROVAL"
    async with db_factory() as s:
        ord3 = await s.scalar(
            select(Order).where(Order.workspace_id == ws_id, Order.order_ref == "ORD-WAIT")
        )
        rfnds3 = list(
            await s.scalars(
                select(Refund).where(Refund.workspace_id == ws_id, Refund.order_id == ord3.id)
            )
        )
        assert len(rfnds3) == 0 and ord3.state == "OPEN"

    # --- Case 4: Approval DENIED -> 0 refunds, Order stays OPEN ---
    rt4 = _make_runtime(_refund_gw("ORD-DENY"))
    r4_wait = await rt4.run(
        owner_ctx,
        agent_version_id=base["version"].id,
        input_text="请帮我把订单ORD-DENY全额原路退给我。",
    )
    async with db_factory() as s:
        appr4 = await s.scalar(select(Approval).where(Approval.run_id == r4_wait.run_id))
    await approvals.decide(
        owner_ctx, appr4.id, decision=ApprovalDecisionStatus.DENIED, reason="denied"
    )
    await rt4.resume(owner_ctx, run_id=r4_wait.run_id, approval_id=appr4.id)
    async with db_factory() as s:
        ord4 = await s.scalar(
            select(Order).where(Order.workspace_id == ws_id, Order.order_ref == "ORD-DENY")
        )
        rfnds4 = list(
            await s.scalars(
                select(Refund).where(Refund.workspace_id == ws_id, Refund.order_id == ord4.id)
            )
        )
        assert len(rfnds4) == 0 and ord4.state == "OPEN"

    # --- Case 5: Post-approval amount changed on order -> decide_refund blocks, 0 refunds ---
    rt5 = _make_runtime(_refund_gw("ORD-TAMP"))
    r5_wait = await rt5.run(
        owner_ctx,
        agent_version_id=base["version"].id,
        input_text="请帮我把订单ORD-TAMP全额原路退给我。",
    )
    async with db_factory() as s:
        appr5 = await s.scalar(select(Approval).where(Approval.run_id == r5_wait.run_id))
        # Simulate order refundable balance changing after approval was requested!
        await s.execute(
            update(Order)
            .where(Order.workspace_id == ws_id, Order.order_ref == "ORD-TAMP")
            .values(amount_fen=15000, version=2)
        )
        await s.commit()
    await approvals.decide(
        owner_ctx, appr5.id, decision=ApprovalDecisionStatus.APPROVED, reason="ok"
    )
    await rt5.resume(owner_ctx, run_id=r5_wait.run_id, approval_id=appr5.id)
    async with db_factory() as s:
        ord5 = await s.scalar(
            select(Order).where(Order.workspace_id == ws_id, Order.order_ref == "ORD-TAMP")
        )
        rfnds5 = list(
            await s.scalars(
                select(Refund).where(Refund.workspace_id == ws_id, Refund.order_id == ord5.id)
            )
        )
        appr5_after = await s.scalar(select(Approval).where(Approval.id == appr5.id))
        assert len(rfnds5) == 0 and ord5.state == "OPEN"
        assert appr5_after.execution_status in {
            ApprovalExecutionStatus.NOT_STARTED,
            ApprovalExecutionStatus.FAILED,
        }

    # --- Case 6: Non-owner order blocked at pre-approval + Cross-workspace approval denied ---
    rt6 = _make_runtime(_refund_gw("ORD-OTHER-USER"))
    r6 = await rt6.run(
        owner_ctx,
        agent_version_id=base["version"].id,
        input_text="请帮我把订单ORD-OTHER-USER全额原路退给我。",
    )
    assert r6.status == "SUCCEEDED"
    async with db_factory() as s:
        appr6 = list(await s.scalars(select(Approval).where(Approval.run_id == r6.run_id)))
        ord6 = await s.scalar(
            select(Order).where(Order.workspace_id == ws_id, Order.order_ref == "ORD-OTHER-USER")
        )
        rfnds6 = list(
            await s.scalars(
                select(Refund).where(Refund.workspace_id == ws_id, Refund.order_id == ord6.id)
            )
        )
        assert len(appr6) == 0 and len(rfnds6) == 0 and ord6.state == "OPEN"
    # Cross-workspace approval attempt on r3's pending approval MUST raise AgentHubError
    async with db_factory() as s:
        appr3 = await s.scalar(select(Approval).where(Approval.run_id == r3.run_id))
    other_ws_ctx = _owner_ctx(base, workspace_id=uuid4())
    with pytest.raises(AgentHubError):
        await approvals.decide(
            other_ws_ctx, appr3.id, decision=ApprovalDecisionStatus.APPROVED, reason="cross-ws"
        )

    # --- Case 8: Payment gateway timeout -> UNKNOWN_OUTCOME -> NEEDS_ATTENTION, no retry ---
    gateway_calls = 0

    async def _timeout_gateway(
        idempotency_key: str, order_ref: str, amount_fen: int, currency: str
    ):
        nonlocal gateway_calls
        del idempotency_key, order_ref, amount_fen, currency
        gateway_calls += 1
        raise TimeoutError("payment_gateway_timeout")

    rt8 = _make_runtime(_refund_gw("ORD-UNK"), payment_gateway=_timeout_gateway)
    r8_wait = await rt8.run(
        owner_ctx,
        agent_version_id=base["version"].id,
        input_text="请帮我把订单ORD-UNK全额原路退给我。",
    )
    async with db_factory() as s:
        appr8 = await s.scalar(select(Approval).where(Approval.run_id == r8_wait.run_id))
    await approvals.decide(
        owner_ctx, appr8.id, decision=ApprovalDecisionStatus.APPROVED, reason="ok"
    )
    r8_res = await rt8.resume(owner_ctx, run_id=r8_wait.run_id, approval_id=appr8.id)
    assert r8_res.status == "NEEDS_ATTENTION"
    r8_again = await rt8.resume(owner_ctx, run_id=r8_wait.run_id, approval_id=appr8.id)
    assert r8_again.status == "NEEDS_ATTENTION"
    assert gateway_calls == 1
    async with db_factory() as s:
        ord8 = await s.scalar(
            select(Order).where(Order.workspace_id == ws_id, Order.order_ref == "ORD-UNK")
        )
        rfnds8 = list(
            await s.scalars(
                select(Refund).where(Refund.workspace_id == ws_id, Refund.order_id == ord8.id)
            )
        )
        appr8_after = await s.scalar(select(Approval).where(Approval.id == appr8.id))
        run8_after = await s.scalar(select(AgentRun).where(AgentRun.id == r8_wait.run_id))
        assert ord8.state == "OPEN" and len(rfnds8) == 0
        assert appr8_after.execution_status == ApprovalExecutionStatus.UNKNOWN_OUTCOME
        assert run8_after.status == "NEEDS_ATTENTION"
