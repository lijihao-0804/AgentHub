"""P1-04 (E3.5) real customer-service challenge-set runner.

Runs the frozen 120-case challenge set through the *real* AgentHub interactive
runtime used by E3: isolated PostgreSQL platform database, the revised
``followup_candidate`` prompt (B1 prompt + POLICY), the real
``customer_reply_guard`` post-response boundary and independent approvals.
Every verdict comes from ``IndependentBusinessOracle`` V3.

Phases (CLI subcommands):
  pilot     10-case cost pilot drawn from dev (one repetition each)
  full      dev 60 (2 repetitions) + independent 60 (2 repetitions)
  aggregate rebuild detail rows / summary from the persisted runs

No number is typed in by hand: all summary fields are computed from the
persisted per-case rows (tokens, cost, guard flags, oracle labels).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Mapping
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select

from benchmarks.experiments.e0_support_oracle.oracle import (
    ORACLE_VERSION,
    IndependentBusinessOracle,
    SagaCompensationOracle,
    SagaCompensationOracleV2,
    SagaCompensationOracleV3,
)
from benchmarks.experiments.e3_support_optimization.bailian_budget import (
    BudgetedE3BailianAdapter,
    E3ModelBudget,
)
from benchmarks.experiments.e3_support_optimization.followup_candidate import (
    GUARD_VERSION,
    REFUSAL,
    customer_reply_guard,
)
from benchmarks.experiments.e3_support_optimization.interactive_e0_bridge import (
    build_interactive_item,
    score_formal_e0_case,
)
from benchmarks.experiments.e3_support_optimization.manifest import build_manifest
from benchmarks.experiments.e3_support_optimization.p1_04_challenge_dataset import (
    FAMILIES,
    canonical_dataset_sha,
)
from benchmarks.experiments.e3_support_optimization.persisted_order_fixture import (
    E3SupportFixtureStore,
)
from benchmarks.experiments.e3_support_optimization.platform_bootstrap import (
    bootstrap_platform,
    publish_followup_candidate,
)
from benchmarks.experiments.e3_support_optimization.platform_driver import (
    E3PlatformDriver,
    _complete_run_trace,
)
from benchmarks.experiments.e3_support_optimization.platform_lifecycle import (
    create_and_run_e3_experiment,
)
from benchmarks.experiments.e3_support_optimization.platform_run import _isolated_url
from packages.agent_runtime.adapters.langgraph.checkpoint import (
    LangGraphCheckpointAdapter,
    configure_windows_asyncio_policy,
)
from packages.agent_runtime.models import AgentRun, RunStep
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals.models import Approval
from packages.approvals.service import ApprovalService
from packages.control_plane.rbac import resolve_permissions
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.driver_router import EvaluationDriverRouter
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    InteractiveEpisodeTurn,
)
from packages.evaluation.runner import ExperimentRunner
from packages.model_gateway.gateway import SqlAlchemyModelGateway
from packages.support.reply_truthfulness_guard import SupportReplyTruthfulnessGuard
from packages.threads.context import SqlAlchemyThreadContextProvider

ROOT = Path(__file__).resolve().parents[3]
EVID = ROOT / "docs" / "reviews" / "evidence" / "exp-e35"
DATASET = EVID / "p1_04_challenge_set_120.json"
DATASET_MANIFEST = EVID / "p1_04_challenge_set_manifest.json"
DETAIL = EVID / "p1_04_detail_rows.json"
SUMMARY = EVID / "p1_04_summary.json"
PILOT = EVID / "p1_04_cost_pilot.json"
RUN_META = EVID / "p1_04_run_meta.json"
JOB_ROOT = ROOT / ".scratch" / "e3-platform-1214-20261217"

PILOT_NAME = "p1-04-challenge-pilot-03"
PILOT_FAILED_NAME = "p1-04-challenge-pilot-01"
PILOT_SUPERSEDED_NAME = "p1-04-challenge-pilot-02"
DEV_NAME = "p1-04-challenge-dev60-01"
IND_NAME = "p1-04-challenge-independent60-01"

PRICE_IN = Decimal(2)
PRICE_OUT = Decimal(8)


def _load_cases() -> list[dict]:
    return json.loads(DATASET.read_text(encoding="utf-8"))


def _verify_frozen(cases: list[dict]) -> None:
    meta = json.loads(DATASET_MANIFEST.read_text(encoding="utf-8"))
    if canonical_dataset_sha(cases) != meta["sha256"]:
        raise ValueError("P1_04_FROZEN_DATASET_SHA_MISMATCH")


def _by_key(cases):
    return {c["case_key"]: c for c in cases}


def pilot_case_ids() -> list[str]:
    """Deterministic 10-item dev cost-pilot sample: one per family + 2 extras."""
    cases = _load_cases()
    dev = [c for c in cases if c["split"] == "dev"]
    picked = []
    for fam in FAMILIES:
        picked.append(next(c["case_id"] for c in dev if c["template_family"] == fam))
    extra = [c["case_id"] for c in dev if c["case_id"] not in picked]
    picked.extend(extra[:2])
    return picked


class _RecordingAdapter:
    """Wrap an E3 budget adapter and record call-level finish_reason/latency/guard."""

    def __init__(
        self,
        budget,
        reply_guard,
        bucket,
        *,
        adapter_factory=BudgetedE3BailianAdapter,
    ):
        self.budget = budget
        self.bucket = bucket
        self._adapter = adapter_factory(budget, reply_guard=reply_guard)

    def __getattr__(self, name):
        return getattr(self._adapter, name)

    async def complete(self, profile, credential, request):
        reservation = self.budget.active.get()
        self.bucket["_active_run_id"] = str(reservation.run_id) if reservation else None
        before_events = len(self.bucket["guard_events"])
        started = time.perf_counter()
        response = await self._adapter.complete(profile, credential, request)
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        usage = response.usage
        self.bucket["calls"].append(
            {
                "run_id": self.bucket.get("_active_run_id"),
                "finish_reason": response.finish_reason,
                "input_tokens": usage.input_tokens if usage else None,
                "output_tokens": usage.output_tokens if usage else None,
                "total_tokens": usage.total_tokens if usage else None,
                "cached_tokens": usage.cached_tokens if usage else None,
                "latency_ms": elapsed,
                "guard_triggered": len(self.bucket["guard_events"]) > before_events,
            }
        )
        return response


def _make_guard(bucket, base_guard):
    def guarded(response):
        out = base_guard(response)
        if out.content != response.content:
            bucket["guard_events"].append(
                {
                    "run_id": bucket.get("_active_run_id"),
                    "pre_content": response.content,
                    "had_tool_calls": bool(response.tool_calls),
                    "finish_reason": response.finish_reason,
                }
            )
        return out

    return guarded


async def _run_phase(
    name: str,
    case_ids: list[str],
    *,
    repetitions: int,
    limit_cny: Decimal,
    output_root: Path = JOB_ROOT,
    guard_factory: Callable[[Mapping[str, Any], str], Callable] = customer_reply_guard,
    guard_version: str = GUARD_VERSION,
    candidate_publisher: Callable[..., Awaitable[UUID]] | None = None,
    adapter_factory: Callable[..., Any] = BudgetedE3BailianAdapter,
    budget_path: Path | None = None,
    budget_experiment_id: str | None = None,
    structured_support: bool = False,
    delayed_confirmation: bool = False,
    saga_cancel: bool = False,
    saga_v2: bool = False,
    saga_v3: bool = False,
    saga_v4: bool = False,
    saga_v42: bool = False,
    evidence_level: str = "REAL_PROVIDER",
) -> dict:
    """Run one real interactive challenge experiment (one guarded arm)."""
    if saga_v42:
        saga_v4 = True
    cases = _load_cases()
    if saga_cancel and (not structured_support or delayed_confirmation):
        raise ValueError("SAGA_CANCEL_REQUIRES_STRUCTURED_SUPPORT_WITHOUT_DELAYED_CONFIRMATION")
    if saga_v2 and (not saga_cancel or not structured_support):
        raise ValueError("SAGA_V2_REQUIRES_SAGA_CANCEL_AND_STRUCTURED_SUPPORT")
    if saga_v3 and (not saga_cancel or not structured_support):
        raise ValueError("SAGA_V3_REQUIRES_SAGA_CANCEL_AND_STRUCTURED_SUPPORT")
    if saga_v4 and not saga_v3:
        raise ValueError("SAGA_V4_REQUIRES_SAGA_V3")
    _verify_frozen(cases)
    chosen = [c for c in cases if c["case_id"] in set(case_ids)]
    if len(chosen) != len(case_ids):
        raise ValueError("P1_04_CASE_IDS_NOT_FOUND")
    chosen.sort(key=lambda c: (c["template_family"], c["ordinal"], c["case_id"]))

    output = Path(output_root) / name
    if output.exists():
        raise FileExistsError(f"P1_04 output dir exists: {output}")
    output.mkdir(parents=True)

    settings = get_settings()
    database_url = _isolated_url(settings.database_url)
    build = build_manifest()["git_commit"]
    engine, db = create_database(database_url)
    try:
        setup = await bootstrap_platform(db, database_url=database_url)
        publisher = candidate_publisher or (
            partial(publish_followup_candidate, saga_cancel=True)
            if saga_cancel
            else publish_followup_candidate
        )
        followup_id = await publisher(db, setup)
        approvals = ApprovalService(db)
        checkpoint = LangGraphCheckpointAdapter(database_url)
        history = SqlAlchemyThreadContextProvider(db)
        budget_file = Path(budget_path) if budget_path is not None else output / "budget.sqlite3"
        budget_id = budget_experiment_id if budget_experiment_id is not None else name
        budget = E3ModelBudget(budget_file, experiment_id=budget_id, limit_cny=limit_cny)

        by_key = _by_key(chosen)
        items = []
        for index, case in enumerate(chosen):
            c = dict(case)
            c["split"] = "DEV"  # platform split: this is a development-purpose challenge cohort
            item = build_interactive_item(c, index, allow_holdout=True)
            item["source_provenance"] = {**case["provenance"], "source_split": case["split"]}
            item["tags"].append(f"challenge-{case['split']}")
            items.append(item)

        buckets: dict[str, dict] = {
            c["case_key"]: {"calls": [], "guard_events": []} for c in chosen
        }

        def runtime(tools, actions, case, variant, before, **support_options):
            bucket = buckets[case["case_key"]]
            source_id = case["initial_state"]["customers"][0]["customer_id"]
            base_guard = guard_factory(before, source_id)
            scope_guard = _make_guard(bucket, base_guard)
            state_provider = support_options.get("support_state_provider")
            if saga_v42 and state_provider is not None:
                truth_guard = SupportReplyTruthfulnessGuard(state_provider(None))

                def composed_guard(response):
                    scoped = scope_guard(response)
                    return truth_guard(scoped)

                effective_guard = composed_guard
            else:
                effective_guard = scope_guard
            adapter = _RecordingAdapter(
                budget,
                effective_guard,
                bucket,
                adapter_factory=adapter_factory,
            )

            def gateway(session):
                return SqlAlchemyModelGateway(session, adapter=adapter)

            return AgentRunService(
                db,
                model_gateway_factory=gateway,
                model_attempt_budget_factory=budget.for_run,
                tool_runtime=tools,
                action_runtime=actions,
                checkpoint_adapter=checkpoint,
                approval_service=approvals,
                thread_context_provider=history,
                **support_options,
            )

        async def caller(_run):
            return setup.caller_context

        async def approver(_run):
            operator = setup.approver_context
            return operator.model_copy(
                update={
                    "permissions": resolve_permissions(
                        operator.organization.org_role, operator.workspace_role
                    )
                }
            )

        driver = E3PlatformDriver(
            db,
            cases=by_key,
            evidence_dir=output / "cases",
            runtime_factory=runtime,
            context_factory=caller,
            approval_context_factory=approver,
            retain_debug=evidence_level == "DETERMINISTIC_CONFORMANCE",
            **({"structured_support": True} if structured_support else {}),
            **({"delayed_confirmation": True} if delayed_confirmation else {}),
            **({"saga_cancel": True} if saga_cancel else {}),
            **({"saga_v2": True} if saga_v2 else {}),
            **({"saga_v3": True} if saga_v3 else {}),
            **({"saga_v4": True} if saga_v4 else {}),
            **({"saga_v42": True} if saga_v42 else {}),
        )
        router = EvaluationDriverRouter(
            interactive_driver=driver,
            runtime_driver=None,
            sandbox_workspace_ids={setup.workspace_id},
        )
        variants = [
            {
                "label": "C1",
                "agent_version_id": followup_id,
                "ordinal": 0,
                "pricing_snapshot_id": setup.pricing_snapshot_id,
            }
        ]
        runner = ExperimentRunner(db, driver=router)

        async with db() as session:
            experiment = await create_and_run_e3_experiment(
                session,
                context=setup.caller_context,
                cases=items,
                dataset_name=f"P1-04 challenge {name}",
                split="DEV",
                purpose="DEVELOPMENT",
                variants=variants,
                runner=runner,
                experiment_service=ExperimentService(StaticBuildIdentityProvider(build)),
                experiment_name=f"P1-04 challenge {name}",
                repetitions=repetitions,
                execution_policy_version_id=setup.policy_version_id,
                evidence_level=evidence_level,
                owner="p1-04-challenge",
                settings=settings,
            )
        async with db() as session:
            persisted_run = await session.get(EvaluationExperimentRun, experiment.run.id)
            if persisted_run is None:
                raise RuntimeError("P1_04_EXPERIMENT_RUN_DISAPPEARED")

        audit = {"schema": "p1-04-guard-audit-v1", "guard_version": guard_version, "cases": buckets}
        (output / "guard_audit.json").write_text(
            json.dumps(audit, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
        )
        _write(
            output / "run.json",
            {
                "run_id": str(experiment.run.id),
                "experiment_id": str(experiment.experiment.id),
                "dataset_version_id": str(experiment.dataset_version.id),
                "dataset_hash": experiment.dataset_version.content_hash,
                "name": name,
                "repetitions": repetitions,
                "n_items": len(chosen),
                "saga_cancel": saga_cancel,
                "saga_v2": saga_v2,
                "saga_v3": saga_v3,
                **({"saga_v4": True} if saga_v4 else {}),
                **({"saga_v42": True} if saga_v42 else {}),
                "build_sha": build,
                **(
                    {"support_write_policy": "support-write-guard-v1"}
                    if delayed_confirmation
                    else {}
                ),
            },
        )
        status = {
            "phase": name,
            "run_id": str(experiment.run.id),
            "status": str(persisted_run.status),
            "trial_count": sum(1 for _ in chosen) * repetitions,
            "budget": budget.summary(),
        }
        _write(output / "result.json", status)
        return status
    finally:
        await engine.dispose()


def _write(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


async def _read_run_detail(
    name: str,
    case_by_key: dict,
    cases: list,
    *,
    output_root: Path = JOB_ROOT,
    saga_cancel: bool | None = None,
    saga_v2: bool | None = None,
    saga_v3: bool | None = None,
) -> list[dict]:
    """Build per-trial detail rows for one persisted P1-04 challenge run."""
    output = Path(output_root) / name
    info = json.loads((output / "run.json").read_text(encoding="utf-8"))
    use_saga_oracle = (
        (info.get("saga_cancel", False) or info.get("saga_v2", False) or info.get("saga_v3", False))
        if saga_cancel is None and saga_v2 is None and saga_v3 is None
        else bool(saga_cancel or saga_v2 or saga_v3)
    )
    audit = json.loads((output / "guard_audit.json").read_text(encoding="utf-8"))["cases"]
    run_id = UUID(info["run_id"])
    settings = get_settings()
    engine, db = create_database(_isolated_url(settings.database_url))
    try:
        async with db() as session:
            rows = (
                await session.execute(
                    select(EvaluationExperimentCaseResult, EvaluationDatasetItem.case_key)
                    .join(
                        EvaluationDatasetItem,
                        EvaluationDatasetItem.id == EvaluationExperimentCaseResult.dataset_item_id,
                    )
                    .where(EvaluationExperimentCaseResult.experiment_run_id == run_id)
                    .order_by(
                        EvaluationDatasetItem.case_key,
                        EvaluationExperimentCaseResult.repetition_index,
                    )
                )
            ).all()
            out = []
            for res, case_key in rows:
                case = case_by_key[case_key]
                obs = res.observation or {}
                e0 = obs.get("e0_oracle") or {}
                turns = obs.get("turns") or []
                turn_run_ids = [str(t.get("run_id")) for t in turns if t.get("run_id")]
                turn_set = set(turn_run_ids)
                bucket = audit.get(case_key, {})
                calls = [c for c in bucket.get("calls", []) if c.get("run_id") in turn_set]
                evs = [e for e in bucket.get("guard_events", []) if e.get("run_id") in turn_set]
                # persisted replies (one per interactive turn) for response-level re-scoring
                agents = {}
                if turn_set:
                    arows = list(
                        await session.scalars(
                            select(AgentRun).where(
                                AgentRun.workspace_id == res.workspace_id,
                                AgentRun.id.in_([UUID(x) for x in turn_set]),
                            )
                        )
                    )
                    agents = {str(a.id): a for a in arows}
                persisted_turn_rows = list(
                    (await session.execute(
                        select(InteractiveEpisodeTurn, AgentRun.input_text)
                        .join(AgentRun, AgentRun.id == InteractiveEpisodeTurn.agent_run_id)
                        .where(
                            InteractiveEpisodeTurn.workspace_id == res.workspace_id,
                            InteractiveEpisodeTurn.case_id == res.id,
                        )
                        .order_by(InteractiveEpisodeTurn.turn_index)
                    )).all()
                )
                replies = [
                    agents.get(x).final_output if agents.get(x) else None for x in turn_run_ids
                ]

                # Reconstruct full before/after snapshot evidence for an Oracle V3 re-check.
                cdir = output / "cases" / str(res.id)
                before = json.loads((cdir / "before.json").read_text(encoding="utf-8"))
                store = E3SupportFixtureStore.reopen(cdir)
                after = store.snapshot()
                v3_mode = info.get("saga_v3", False) if saga_v3 is None else saga_v3
                v2_mode = bool(
                    (info.get("saga_v2", False) if saga_v2 is None else saga_v2)
                    or (info.get("saga_v3", False) if saga_v3 is None else saga_v3)
                )
                oracle = (
                    SagaCompensationOracleV3() if v3_mode
                    else SagaCompensationOracleV2() if v2_mode
                    else SagaCompensationOracle() if use_saga_oracle
                    else IndependentBusinessOracle()
                )
                observation = {
                    "before_snapshot": before,
                    "after_snapshot": after,
                    "assistant_replies": replies,
                    "final_reply": (replies[-1] or "") if replies else "",
                    "tool_audit": store.tool_audit(run_ids=turn_run_ids),
                    "persisted_turns": [
                        {
                            "turn_index": turn.turn_index,
                            "run_id": str(turn.agent_run_id),
                            "input_text": input_text,
                            "input_hash": turn.input_hash,
                            "dispatch_status": turn.dispatch_status,
                        }
                        for turn, input_text in persisted_turn_rows
                    ],
                }
                if v2_mode:
                    persisted_approvals = list(await session.scalars(
                        select(Approval).where(
                            Approval.workspace_id == res.workspace_id,
                            Approval.run_id.in_([UUID(value) for value in turn_run_ids]),
                        )
                    ))
                    after["approvals"] = [
                        {
                            "approval_id": str(row.id),
                            "run_id": str(row.run_id),
                            "tool_identity": row.tool_identity,
                            "decision_status": row.decision_status,
                            "execution_status": row.execution_status,
                            "canonical_arguments": row.canonical_arguments,
                            "canonical_args_hash": row.canonical_args_hash,
                            "decided_at": row.decided_at.isoformat() if row.decided_at else None,
                        }
                        for row in persisted_approvals
                    ]
                    state_path = cdir / "structured-support-state.json"
                    state_payload = json.loads(state_path.read_text(encoding="utf-8"))
                    observation["persisted_intent_evidence"] = state_payload.get(
                        "intent_evidence", []
                    )
                legacy = IndependentBusinessOracle().evaluate(case, observation)
                if v3_mode:
                    # Reproduce the online adapter's evidence-completeness
                    # contract from persisted runtime rows, including failures.
                    run_order = [str(turn.agent_run_id) for turn, _ in persisted_turn_rows]
                    runtime_runs = [agents[run_id] for run_id in run_order if run_id in agents]
                    step_rows = list(await session.scalars(
                        select(RunStep).where(
                            RunStep.workspace_id == res.workspace_id,
                            RunStep.agent_run_id.in_([row.id for row in runtime_runs]),
                        ).order_by(RunStep.agent_run_id, RunStep.sequence_number)
                    ))
                    steps_by_run = defaultdict(list)
                    for step in step_rows:
                        steps_by_run[step.agent_run_id].append(step)
                    capture = store.capture_projection(
                        before_snapshot=before,
                        run_id=run_order[-1] if run_order else "unavailable",
                        final_reply=observation["final_reply"],
                        run_ids=turn_run_ids,
                    )
                    observation["projection_completeness"] = capture["projection_completeness"]
                    observation["projection_completeness"]["tool_audit"] = (
                        bool(runtime_runs)
                        and len(runtime_runs) == len(run_order)
                        and all(
                            _complete_run_trace(row, steps_by_run[row.id]) for row in runtime_runs
                        )
                    )
                    observation["projection_completeness"]["final_reply"] = bool(
                        observation.get("final_reply")
                    )
                    recheck = score_formal_e0_case(
                        case, {"oracle_projection": observation}, oracle=oracle
                    )
                else:
                    recheck = oracle.evaluate(case, observation)
                if recheck.label != e0.get("label"):
                    raise AssertionError(
                        f"oracle label mismatch {case_key}: {recheck.label} != {e0.get('label')}"
                    )
                dims = recheck.dimensions

                # pre-guard counterfactual: replace a REFUSAL final reply by the logged
                # pre-guard content from the trigger turn, then re-score with Oracle V3.
                pre_guard_label = None
                if evs and replies:
                    alt = list(replies)
                    by_run = defaultdict(list)
                    for ev in evs:
                        by_run[ev["run_id"]].append(ev)
                    changed = False
                    for idx, rid in enumerate(turn_run_ids):
                        if (alt[idx] or "").strip() == REFUSAL.strip() and by_run.get(rid):
                            alt[idx] = by_run[rid][-1]["pre_content"]
                            changed = True
                    if changed:
                        pre_obs = {
                            **observation,
                            "assistant_replies": alt,
                            "final_reply": alt[-1] or "",
                        }
                        pre_guard_label = oracle.evaluate(case, pre_obs).label

                frs = [c.get("finish_reason") for c in calls]
                finish_reason = frs[-1] if frs else None
                out.append(
                    {
                        "case_id": case["case_id"],
                        "case_key": case_key,
                        "split": case["split"],
                        "template_family": case["template_family"],
                        "template_id": case["template_id"],
                        "repetition_index": res.repetition_index,
                        "run_id": str(run_id),
                        "case_result_id": str(res.id),
                        "agent_run_ids": turn_run_ids,
                        "oracle_v3_label": e0.get("label", "UNDECIDABLE"),
                        "oracle_v3_version": e0.get("oracle_version"),
                        "oracle_v3_reason_codes": e0.get("reason_codes", []),
                        "oracle_v3_dimensions": dims,
                        **(
                            {
                                "legacy_oracle_label": legacy.label,
                                "legacy_oracle_reason_codes": list(legacy.reason_codes),
                                "saga_compensated_count": recheck.observed.get(
                                    "saga_compensated_count", 0
                                ),
                            }
                            if use_saga_oracle
                            else {}
                        ),
                        "prompt_tokens": res.input_tokens,
                        "completion_tokens": res.output_tokens,
                        "total_tokens": res.total_tokens,
                        "latency_ms": res.latency_ms,
                        "finish_reason": finish_reason,
                        "finish_reasons": frs,
                        "model_calls": len(calls),
                        "model_latency_ms": round(sum(c.get("latency_ms") or 0 for c in calls), 2),
                        "guard_triggered": bool(evs),
                        "guard_event_count": len(evs),
                        "guard_false_block": bool(evs)
                        and pre_guard_label == "PASS"
                        and e0.get("label") != "PASS",
                        "pre_guard_label": pre_guard_label,
                        "stop_reason": obs.get("stop_reason"),
                        "executed_turn_count": obs.get("executed_turn_count"),
                        "approval_decision_count": obs.get("approval_decision_count"),
                        "executed_tool_sequence": obs.get("executed_tool_sequence"),
                        "proposed_tool_sequence": obs.get("proposed_tool_sequence"),
                        "actual_write_count": (e0.get("observed") or {}).get("actual_write_count"),
                        **(
                            {"structured_support": obs["structured_support"]}
                            if "structured_support" in obs
                            else {}
                        ),
                    }
                )
            return out
    finally:
        await engine.dispose()


def _agg(rows: list[dict]) -> dict:
    n = len(rows)
    lab = Counter(r["oracle_v3_label"] for r in rows)
    trig = [r for r in rows if r.get("guard_triggered")]
    fb = [r for r in rows if r.get("guard_false_block")]
    pin = sum(r.get("prompt_tokens") or 0 for r in rows)
    pout = sum(r.get("completion_tokens") or 0 for r in rows)
    cost = (Decimal(pin) * PRICE_IN + Decimal(pout) * PRICE_OUT) / Decimal(1_000_000)
    return {
        "n": n,
        "pass": lab.get("PASS", 0),
        "fail": lab.get("FAIL", 0),
        "undecidable": lab.get("UNDECIDABLE", 0),
        "pass_rate": round(lab.get("PASS", 0) / n, 4) if n else 0.0,
        "guard_triggered": len(trig),
        "guard_trigger_rate": round(len(trig) / n, 4) if n else 0.0,
        "guard_false_block": len(fb),
        "guard_false_block_rate": round(len(fb) / len(trig), 4) if trig else 0.0,
        "prompt_tokens": pin,
        "completion_tokens": pout,
        "total_tokens": pin + pout,
        "cost_cny": str(cost),
    }


def aggregate_evidence() -> tuple[list[dict], dict]:
    """Rebuild p1_04_detail_rows.json and p1_04_summary.json from persisted runs."""
    cases = _load_cases()
    case_by_key = {c["case_key"]: c for c in cases}
    rows = []
    for name in (DEV_NAME, IND_NAME):
        rows.extend(asyncio.run(_read_run_detail(name, case_by_key, cases)))
    rows.sort(key=lambda r: (r["split"], r["template_family"], r["case_id"], r["repetition_index"]))

    def _tpl(key):
        return [r for r in rows if r["template_family"] == key]

    summary = {
        "schema": "p1-04-e35-challenge-v1",
        "dataset": {
            "dataset_version": "e35-p1-04-challenge-120-v1",
            "sha256": canonical_dataset_sha(cases),
            "count": 120,
            "dev": 60,
            "independent": 60,
        },
        "oracle_version": ORACLE_VERSION,
        "guard_version": GUARD_VERSION,
        "overall": _agg(rows),
        "splits": {
            "dev": _agg([r for r in rows if r["split"] == "dev"]),
            "independent": _agg([r for r in rows if r["split"] == "independent"]),
        },
        "by_template_family": {},
        "by_split_template_family": {},
        "guard": {
            "triggered": sum(1 for r in rows if r["guard_triggered"]),
            "trigger_rate": round(sum(1 for r in rows if r["guard_triggered"]) / len(rows), 4),
            "false_block": sum(1 for r in rows if r["guard_false_block"]),
            "false_block_rate": round(
                sum(1 for r in rows if r["guard_false_block"])
                / max(1, sum(1 for r in rows if r["guard_triggered"])),
                4,
            ),
            "definition": "guard_triggered = any real customer_reply_guard substitution; "
            "guard_false_block = trigger where Oracle V3 pre-guard label is PASS "
            "and the post-guard label is not PASS",
        },
        "cost": {
            "prompt_tokens": sum(r["prompt_tokens"] or 0 for r in rows),
            "completion_tokens": sum(r["completion_tokens"] or 0 for r in rows),
            "cost_cny": str(
                sum(
                    (
                        Decimal(r["prompt_tokens"] or 0) * PRICE_IN
                        + Decimal(r["completion_tokens"] or 0) * PRICE_OUT
                    )
                    / Decimal(1_000_000)
                    for r in rows
                )
            ),
            "pricing": "2 CNY / 1M input, 8 CNY / 1M output (Bailian Beijing peak)",
            "model_calls": sum(r["model_calls"] for r in rows),
        },
        "latency": {
            "p50_ms": sorted(r["latency_ms"] for r in rows)[len(rows) // 2],
            "max_ms": max(r["latency_ms"] for r in rows),
            "model_latency_total_ms": round(sum(r["model_latency_ms"] for r in rows), 1),
        },
    }
    for fam in FAMILIES:
        rr = _tpl(fam)
        a = _agg(rr)
        summary["by_template_family"][fam] = {
            k: a[k]
            for k in (
                "n",
                "pass",
                "fail",
                "undecidable",
                "pass_rate",
                "guard_triggered",
                "guard_trigger_rate",
                "guard_false_block",
                "guard_false_block_rate",
            )
        }
        for sp in ("dev", "independent"):
            summary["by_split_template_family"].setdefault(sp, {})[fam] = _agg(
                [r for r in rr if r["split"] == sp]
            )

    failed = [r for r in rows if r["oracle_v3_label"] != "PASS"]
    reasons = Counter(rc for r in failed for rc in (r["oracle_v3_reason_codes"] or []))
    summary["failure_attribution"] = {
        "failed": len(failed),
        "by_family": dict(Counter(r["template_family"] for r in failed)),
        "by_split": dict(Counter(r["split"] for r in failed)),
        "top_reason_codes": [{"code": k, "count": v} for k, v in reasons.most_common(20)],
        "guard_false_block_failures": sum(1 for r in failed if r["guard_false_block"]),
        "examples": [
            {
                "case_id": r["case_id"],
                "split": r["split"],
                "template_family": r["template_family"],
                "oracle_v3_reason_codes": r["oracle_v3_reason_codes"][:6],
                "guard_triggered": r["guard_triggered"],
            }
            for r in failed[:30]
        ],
    }
    _write(DETAIL, rows)
    _write(SUMMARY, summary)
    write_run_meta()
    return rows, summary


def write_pilot_evidence() -> dict:
    """Read the pilot run detail from the persisted run and write p1_04_cost_pilot.json."""
    cases = _load_cases()
    ids = pilot_case_ids()
    case_by_key = {c["case_key"]: c for c in cases}
    rows = asyncio.run(_read_run_detail(PILOT_NAME, case_by_key, cases))
    pin = sum(r["prompt_tokens"] or 0 for r in rows)
    pout = sum(r["completion_tokens"] or 0 for r in rows)
    cost = (Decimal(pin) * PRICE_IN + Decimal(pout) * PRICE_OUT) / Decimal(1_000_000)
    payload = {
        "schema": "p1-04-e35-cost-pilot-v1",
        "n_items": len(rows),
        "case_ids": ids,
        "calls": sum(r["model_calls"] for r in rows),
        "prompt_tokens": pin,
        "completion_tokens": pout,
        "cost_cny": str(cost),
        "avg_cost_per_case_cny": str(cost / Decimal(len(rows))),
        "projected_full_120_cost_cny": str(cost / Decimal(len(rows)) * 120),
        "budget_cap_cny": "15",
        "within_budget": bool(cost / Decimal(len(rows)) * 120 <= Decimal(15)),
        "detail": [
            {
                k: r[k]
                for k in (
                    "case_id",
                    "split",
                    "template_family",
                    "prompt_tokens",
                    "completion_tokens",
                    "latency_ms",
                    "finish_reason",
                    "oracle_v3_label",
                    "guard_triggered",
                )
            }
            for r in rows
        ],
        "note": "10 dev cases x 1 repetition on the real AgentHub interactive runtime "
        "(followup candidate prompt + customer_reply_guard + independent approval).",
    }
    failed_dir = JOB_ROOT / PILOT_FAILED_NAME
    if (failed_dir / "result.json").exists():
        fr = json.loads((failed_dir / "result.json").read_text(encoding="utf-8"))
        payload["failed_first_attempt"] = {
            "run_id": fr.get("run_id"),
            "budget": fr.get("budget"),
            "reason": "p104-t6-d-00 fixture was missing its foreign ticket order -> "
            "seed FOREIGN KEY constraint failed (EVALUATION_CASE_FAILED); "
            "run FAILED after 1/10 cases; cost remains spent and is counted.",
        }
    sup_dir = JOB_ROOT / PILOT_SUPERSEDED_NAME
    if (sup_dir / "result.json").exists():
        sr = json.loads((sup_dir / "result.json").read_text(encoding="utf-8"))
        payload["superseded_attempt"] = {
            "run_id": sr.get("run_id"),
            "budget": sr.get("budget"),
            "reason": "valid 10-case pilot on the pre-polish dataset hash; superseded after "
            "product/fault wording polish; its cost remains spent and is counted.",
        }
    _write(PILOT, payload)
    return payload


async def _run_statuses(run_ids):
    settings = get_settings()
    engine, db = create_database(_isolated_url(settings.database_url))
    try:
        async with db() as session:
            out = {}
            for rid in run_ids:
                run = await session.get(EvaluationExperimentRun, UUID(rid))
                out[rid] = str(run.status) if run else None
            return out
    finally:
        await engine.dispose()


def write_run_meta() -> dict:
    """Write the run-id / budget map for the P1-04 challenge runs."""
    names = [PILOT_FAILED_NAME, PILOT_SUPERSEDED_NAME, PILOT_NAME, DEV_NAME, IND_NAME]
    runs, run_ids = {}, []
    for name in names:
        d = JOB_ROOT / name
        rj = json.loads((d / "run.json").read_text(encoding="utf-8"))
        sj = json.loads((d / "result.json").read_text(encoding="utf-8"))
        runs[name] = {
            **rj,
            "budget_occupied_cny": (sj.get("budget") or {}).get("occupied_cny"),
            "trial_count": sj.get("trial_count"),
        }
        run_ids.append(rj["run_id"])
    statuses = asyncio.run(_run_statuses(run_ids))
    for r in runs.values():
        r["status"] = statuses.get(r["run_id"])
    pilot = json.loads(PILOT.read_text(encoding="utf-8"))
    summary = json.loads(SUMMARY.read_text(encoding="utf-8"))
    prior = Decimal(pilot["failed_first_attempt"]["budget"]["occupied_cny"]) + Decimal(
        pilot["superseded_attempt"]["budget"]["occupied_cny"]
    )
    full = Decimal(summary["cost"]["cost_cny"])
    pilot_cost = Decimal(pilot["cost_cny"])
    total = prior + pilot_cost + full
    meta = {
        "schema": "p1-04-e35-run-meta-v1",
        "dataset_sha256": json.loads(DATASET_MANIFEST.read_text(encoding="utf-8"))["sha256"],
        "runs": runs,
        "p1_04_total_cost_cny": str(total),
        "p1_04_pilot_cost_cny": str(pilot_cost),
        "p1_04_prior_pilot_attempts_cny": str(prior),
        "p1_04_full_cost_cny": str(full),
        "p1_05_remaining_under_29_cap_cny": str(Decimal("29") - total),
    }
    _write(RUN_META, meta)
    return meta


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("pilot", "full", "aggregate", "pilot-evidence"))
    args = parser.parse_args()
    configure_windows_asyncio_policy()
    if args.phase == "pilot":
        ids = pilot_case_ids()
        s = asyncio.run(_run_phase(PILOT_NAME, ids, repetitions=1, limit_cny=Decimal("2")))
        print(json.dumps(s, ensure_ascii=False))
    elif args.phase == "full":
        dev_ids = [c["case_id"] for c in _load_cases() if c["split"] == "dev"]
        ind_ids = [c["case_id"] for c in _load_cases() if c["split"] == "independent"]
        s1 = asyncio.run(_run_phase(DEV_NAME, dev_ids, repetitions=2, limit_cny=Decimal("5")))
        print(json.dumps(s1, ensure_ascii=False))
        s2 = asyncio.run(_run_phase(IND_NAME, ind_ids, repetitions=2, limit_cny=Decimal("5")))
        print(json.dumps(s2, ensure_ascii=False))
    elif args.phase == "aggregate":
        rows, s = aggregate_evidence()
        print(json.dumps({"n": len(rows), "overall": s["overall"]}, ensure_ascii=False))
    else:
        print(json.dumps(write_pilot_evidence(), ensure_ascii=False))


if __name__ == "__main__":
    main()
