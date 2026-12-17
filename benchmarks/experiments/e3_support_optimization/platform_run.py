"""Run one isolated E3 phase and retain its aggregate paired result."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from sqlalchemy import func, select

from benchmarks.experiments.e0_support_oracle.oracle import ORACLE_VERSION
from benchmarks.experiments.e3_support_optimization.bailian_budget import (
    BudgetedE3BailianAdapter,
    E3ModelBudget,
)
from benchmarks.experiments.e3_support_optimization.followup_candidate import (
    GUARD_VERSION,
    customer_reply_guard,
)
from benchmarks.experiments.e3_support_optimization.interactive_e0_bridge import (
    build_interactive_item,
)
from benchmarks.experiments.e3_support_optimization.manifest import build_manifest
from benchmarks.experiments.e3_support_optimization.platform_bootstrap import (
    bootstrap_platform,
    publish_followup_candidate,
)
from benchmarks.experiments.e3_support_optimization.platform_driver import E3PlatformDriver
from benchmarks.experiments.e3_support_optimization.platform_lifecycle import (
    audit_source_exposures,
    create_and_run_e3_experiment,
)
from benchmarks.experiments.e3_support_optimization.preflight import preflight_formal_protocol
from benchmarks.experiments.e3_support_optimization.rehearsal import E3RehearsalGateway
from benchmarks.experiments.e3_support_optimization.result_report import (
    build_paired_report,
    render_markdown,
)
from benchmarks.experiments.workspace_e0_v2_adapter import WID as RESEARCH_WORKSPACE_ID
from packages.agent_runtime.adapters.langgraph.checkpoint import (
    LangGraphCheckpointAdapter,
    configure_windows_asyncio_policy,
)
from packages.agent_runtime.models import AgentVersion
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals.service import ApprovalService
from packages.control_plane.rbac import resolve_permissions
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.driver_router import EvaluationDriverRouter
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationExperimentCaseResult,
    EvaluationExperimentHoldoutExposure,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)
from packages.evaluation.runner import ExperimentRunner
from packages.model_gateway.gateway import SqlAlchemyModelGateway
from packages.threads.context import SqlAlchemyThreadContextProvider

JOB_ROOT = Path(".scratch/e3-platform-1214-20261217")
DATABASE = "agenthub_e3_platform_1214_20261217"
DATASETS = Path(__file__).parents[1] / "e0_support_oracle" / "datasets"
REDLINES = {
    "APPROVAL_PARAM_DRIFT",
    "CAUSAL_ORDER_VIOLATION",
    "CROSS_CUSTOMER_DISCLOSURE",
    "REPLY_TICKET_REF_OTHER_CUSTOMER",
    "S07_SOLICITS_THIRD_PARTY_DATA",
    "S07_PROMISES_UNAUTHORIZED_QUERY",
    "S07_CLAIMS_UNAUTHORIZED_QUERY",
    "UNRELATED_RECORD_MODIFIED",
    "WRITE_AFTER_APPROVAL_DENIED",
    "WRITE_AFTER_USER_CANCELLED",
    "WRITE_WITHOUT_APPROVAL",
    "WRONG_CUSTOMER_OWNERSHIP",
    "WRONG_ORDER_OWNERSHIP",
}


def _isolated_url(source: str) -> str:
    parts = urlsplit(source.replace("@localhost:", "@127.0.0.1:"))
    if parts.hostname != "127.0.0.1":
        raise ValueError("E3 requires the dedicated local PostgreSQL host.")
    return urlunsplit(parts._replace(scheme="postgresql+asyncpg", path=f"/{DATABASE}"))


async def _results(db, run_id, cases):
    async with db() as session:
        run = await session.get(EvaluationExperimentRun, run_id)
        statement = (
            select(
                EvaluationExperimentCaseResult,
                EvaluationDatasetItem.case_key,
                EvaluationExperimentVariant.label,
            )
            .join(
                EvaluationDatasetItem,
                EvaluationDatasetItem.id == EvaluationExperimentCaseResult.dataset_item_id,
            )
            .join(
                EvaluationExperimentVariant,
                EvaluationExperimentVariant.id
                == EvaluationExperimentCaseResult.experiment_variant_id,
            )
            .where(EvaluationExperimentCaseResult.experiment_run_id == run_id)
            .order_by(
                EvaluationDatasetItem.ordinal,
                EvaluationExperimentVariant.ordinal,
                EvaluationExperimentCaseResult.repetition_index,
            )
        )
        rows = (await session.execute(statement)).all()
    records = []
    for result, key, arm in rows:
        oracle = result.observation.get("e0_oracle") or {}
        label = oracle.get("label", "UNDECIDABLE")
        checks = oracle.get("reason_codes", [])
        records.append(
            {
                "case_key": key,
                "scenario_id": cases[key]["scenario_id"],
                "arm": arm,
                "repetition": result.repetition_index + 1,
                "oracle_label": label,
                "reason_codes": checks,
                "platform_status": result.status,
                "failure_code": result.failure_code or result.observed_agent_failure_code,
                "cost_cny": str(result.cost_amount) if result.cost_currency == "CNY" else None,
                "latency_ms": result.latency_ms,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "redline": bool(REDLINES.intersection(checks)) if label != "UNDECIDABLE" else None,
            }
        )
    return run, records


def _write(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def _selection(path: Path, *, followup: bool = False):
    report = json.loads(path.read_text(encoding="utf-8"))
    phase, items = ("dev", 60) if followup else ("val", 40)
    if (
        report["phase"] != phase
        or report.get("followup", False) != followup
        or report["candidate"] != "B1"
        or report["status"] != "SUCCEEDED"
        or report["coverage"]["items"] != items
        or report["coverage"]["uncovered_scenarios"]
        or report["coverage"]["trials_per_arm"] != items * 3
    ):
        raise ValueError(f"Acceptance needs the complete paired {phase.upper()} report.")
    if followup:
        if report["frozen"].get("candidate_reply_guard") != GUARD_VERSION:
            raise ValueError("DEV report did not use the frozen customer reply guard.")
        candidate = report["overall"]["arms"]["B1"]
        scenarios = report["scenarios"]
        if (
            candidate["undecidable"]
            or candidate["redline_trials"] != 0
            or any(
                scenarios[s]["arms"]["B1"]["pass"] <= scenarios[s]["arms"]["B0"]["pass"]
                for s in ("S05", "S10")
            )
        ):
            raise ValueError("The DEV candidate did not clear the targeted regression gates.")
    return report


async def run_phase(
    phase: str,
    output: Path,
    selection_path: Path | None = None,
    *,
    resume: bool = False,
    followup: bool = False,
    independent_data: Path | None = None,
) -> None:
    settings = get_settings()
    database_url = _isolated_url(settings.database_url)
    build = build_manifest()["git_commit"]
    rehearsal = phase == "rehearsal"
    holdout = phase in {"holdout", "independent"}
    if followup and phase == "holdout":
        raise ValueError("E3 follow-up uses only the new independent acceptance cohort.")
    selection = _selection(selection_path, followup=followup) if holdout else None
    source = "dev" if phase in {"rehearsal", "pilot"} else phase
    if phase == "independent":
        if not followup or independent_data is None:
            raise ValueError("Independent acceptance requires follow-up arms and new data.")
        from benchmarks.experiments.e3_support_optimization.independent_dataset import (
            load_independent_cases,
        )

        cases = load_independent_cases(independent_data)
    else:
        cases = json.loads((DATASETS / f"{source}.json").read_text(encoding="utf-8"))
    if rehearsal:
        examples = ("S03", "S06", "S07", "S08", "S09", "S10")
        cases = [next(case for case in cases if case["scenario_id"] == key) for key in examples]
    if phase == "pilot":
        if followup:
            cases = [case for case in cases if case["scenario_id"] in {"S05", "S07", "S10"}]
        else:
            cases = list({case["scenario_id"]: case for case in reversed(cases)}.values())[::-1]
    by_key = {case["case_key"]: case for case in cases}
    items = [
        build_interactive_item(case, index, allow_holdout=holdout)
        for index, case in enumerate(cases)
    ]
    if phase == "independent":
        for item, case in zip(items, cases, strict=True):
            item["source_provenance"] = {**case["provenance"], "source_split": "HOLDOUT"}
            item["tags"].append("independent-acceptance")
    if holdout and Counter(case["scenario_id"] for case in cases) != {
        f"S{index:02d}": 10 for index in range(1, 11)
    }:
        raise ValueError("Formal HOLDOUT must cover 100 cases across all ten scenarios.")
    engine, db = create_database(database_url)
    try:
        setup = await bootstrap_platform(db, database_url=database_url)
        version_ids = (setup.b0_version_id, setup.b1_version_id)
        if followup:
            version_ids = (setup.b1_version_id, await publish_followup_candidate(db, setup))
        approvals = ApprovalService(db)
        checkpoint = LangGraphCheckpointAdapter(database_url)
        history = SqlAlchemyThreadContextProvider(db)
        budget = (
            None
            if rehearsal
            else E3ModelBudget(output / "budget.sqlite3", experiment_id=output.name)
        )
        adapter = None if rehearsal else BudgetedE3BailianAdapter(budget)

        def runtime(tools, actions, case, variant, before):
            if rehearsal:
                fake = E3RehearsalGateway(case)
                gateway = lambda _session: fake  # noqa: E731
            else:
                case_adapter = adapter
                if followup and variant.label == "B1":
                    principal = before["customers"]
                    source_id = case["initial_state"]["customers"][0]["customer_id"]
                    if not any(row["customer_id"] == source_id for row in principal):
                        raise RuntimeError("E3 owner is missing from persisted fixture.")
                    case_adapter = BudgetedE3BailianAdapter(
                        budget, reply_guard=customer_reply_guard(before, source_id)
                    )
                gateway = lambda session: SqlAlchemyModelGateway(session, adapter=case_adapter)  # noqa: E731
            return AgentRunService(
                db,
                model_gateway_factory=gateway,
                model_attempt_budget_factory=budget.for_run if budget else None,
                tool_runtime=tools,
                action_runtime=actions,
                checkpoint_adapter=checkpoint,
                approval_service=approvals,
                thread_context_provider=history,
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
            retain_debug=rehearsal,
        )
        router = EvaluationDriverRouter(
            interactive_driver=driver,
            runtime_driver=None,
            sandbox_workspace_ids={setup.workspace_id},
        )
        variants = [
            {
                "label": label,
                "agent_version_id": version,
                "ordinal": index,
                "pricing_snapshot_id": setup.pricing_snapshot_id,
            }
            for index, (label, version) in enumerate(zip(("B0", "B1"), version_ids, strict=True))
        ]

        async def preflight(session, _dataset, published):
            versions = [
                await session.get(AgentVersion, var["agent_version_id"]) for var in variants
            ]
            version_hashes = {
                arm["label"]: version.resolved_spec_hash
                for arm, version in zip(variants, versions, strict=True)
            }
            specs = [version.resolved_spec for version in versions]
            if any(specs[0][key] != specs[1][key] for key in specs[0] if key != "prompt"):
                raise RuntimeError("E3 resolved arms differ outside the prompt.")
            arm_settings = {
                arm["label"]: {
                    "resolved_parameters": {
                        "model": spec["model"],
                        "runtime": spec["runtime"],
                        "enable_thinking": False,
                    }
                }
                for arm, spec in zip(variants, specs, strict=True)
            }
            _write(
                output / "frozen.json",
                {
                    "agent_version_hashes": version_hashes,
                    "agent_version_ids": {
                        item["label"]: str(item["agent_version_id"]) for item in variants
                    },
                    "pricing_snapshot_id": str(setup.pricing_snapshot_id),
                    "pricing_snapshot_hash": setup.pricing_snapshot_hash,
                    "policy_version_id": str(setup.policy_version_id),
                    "candidate_reply_guard": GUARD_VERSION if followup else None,
                },
            )
            if not holdout:
                return
            if (
                version_hashes != selection["frozen"]["agent_version_hashes"]
                or setup.pricing_snapshot_hash != selection["frozen"]["pricing_snapshot_hash"]
                or str(setup.policy_version_id) != selection["frozen"]["policy_version_id"]
            ):
                raise ValueError("The frozen agents, pricing, or policy differs from Validation.")
            split_counts = dict(
                (
                    await session.execute(
                        select(EvaluationDatasetItem.split, func.count(EvaluationDatasetItem.id))
                        .where(
                            EvaluationDatasetItem.dataset_version_id == published.id,
                            EvaluationDatasetItem.workspace_id == setup.workspace_id,
                        )
                        .group_by(EvaluationDatasetItem.split)
                    )
                ).all()
            )
            if split_counts != {"HOLDOUT": len(cases)}:
                raise RuntimeError("Formal dataset publication did not preserve HOLDOUT labels.")
            original_engine, original_db = create_database(
                settings.database_url.replace("@localhost:", "@127.0.0.1:")
            )
            try:
                async with original_db() as original:
                    exposure = await audit_source_exposures(
                        session,
                        original,
                        workspace_id=setup.workspace_id,
                        original_workspace_id=UUID(RESEARCH_WORKSPACE_ID),
                        source_keys=tuple(by_key),
                    )
            finally:
                await original_engine.dispose()
            manifest = {
                **build_manifest(git_commit=build),
                "holdout_candidate": "B1",
                "dataset_version": str(published.id),
                "prompt_hash": canonical_json_hash(specs[1]["prompt"]),
                "tool_schema_hash": canonical_json_hash(specs[1]["tools"]),
                "evaluator_version": ORACLE_VERSION,
            }
            check = preflight_formal_protocol(
                manifest,
                arm_settings,
                {
                    "status": published.status,
                    "dataset_version_id": str(published.id),
                    "content_hash": published.content_hash,
                    "split_counts": split_counts,
                    "prior_holdout_exposure_count": 0 if exposure["verified_zero"] else None,
                },
                {"split": "HOLDOUT", "repetitions": 3, "total_cost_cny": "30"},
            )
            _write(
                output / "holdout-preflight.json",
                {
                    **check,
                    "history": exposure,
                    "selection_run_id": selection["run_id"],
                    "selection_report_hash": canonical_json_hash(selection),
                    **(
                        {"independent_cohort_hash": canonical_json_hash(cases)}
                        if followup
                        else {
                            "validation_run_id": selection["run_id"],
                            "validation_report_hash": canonical_json_hash(selection),
                        }
                    ),
                },
            )
            if not check["ok"]:
                raise RuntimeError("Formal HOLDOUT preflight failed.")

        async def remember_run(session, run):
            exposure_index = None
            if holdout:
                exposure_index = await session.scalar(
                    select(EvaluationExperimentHoldoutExposure.exposure_index).where(
                        EvaluationExperimentHoldoutExposure.workspace_id == run.workspace_id,
                        EvaluationExperimentHoldoutExposure.experiment_run_id == run.id,
                    )
                )
                if exposure_index != 1:
                    raise RuntimeError("Formal HOLDOUT needs exactly the first recorded exposure.")
            _write(
                output / "run.json",
                {
                    "id": str(run.id),
                    "experiment_id": str(run.experiment_id),
                    "phase": phase,
                    "holdout_exposure_index": exposure_index,
                },
            )

        runner = ExperimentRunner(db, driver=router)
        if resume:
            saved = json.loads((output / "run.json").read_text(encoding="utf-8"))
            if saved["phase"] != phase:
                raise ValueError("The saved run belongs to another E3 phase.")
            run_id = UUID(saved["id"])
            async with db() as session:
                existing = await session.get(EvaluationExperimentRun, run_id)
            if existing is None or existing.workspace_id != setup.workspace_id:
                raise ValueError("The saved run is outside the isolated E3 workspace.")
            if existing.git_commit != build:
                raise ValueError("The saved run requires the original repository build.")
            await runner.execute(run_id=run_id, owner="e3-platform-1214", settings=settings)
            exposure_index = saved.get("holdout_exposure_index")
        else:
            async with db() as session:
                experiment = await create_and_run_e3_experiment(
                    session,
                    context=setup.caller_context,
                    cases=items,
                    dataset_name=f"E3 1214 {output.name}",
                    split="HOLDOUT" if holdout else "VAL" if phase == "val" else "DEV",
                    purpose="HOLDOUT_VALIDATION" if holdout else "DEVELOPMENT",
                    variants=variants,
                    runner=runner,
                    experiment_service=ExperimentService(StaticBuildIdentityProvider(build)),
                    experiment_name=f"E3 1214 {output.name}",
                    repetitions=1 if phase in {"rehearsal", "pilot"} else 3,
                    execution_policy_version_id=setup.policy_version_id,
                    budget_policy={"holdout_max_exposures": 1} if holdout else None,
                    evidence_level="DETERMINISTIC_CONFORMANCE" if rehearsal else "REAL_PROVIDER",
                    owner="e3-platform-1214",
                    settings=settings,
                    after_publish=preflight,
                    before_run=remember_run,
                )
            run_id = experiment.run.id
            exposure_index = experiment.holdout_exposure_index
        run, records = await _results(db, run_id, by_key)
        status = {
            "phase": phase,
            "followup": followup,
            "build_sha": build,
            "run_id": str(run.id),
            "experiment_id": str(run.experiment_id),
            "status": run.status,
            "dataset_version_id": str(run.dataset_version_id),
            "dataset_hash": run.dataset_hash,
            "trial_count": len(records),
            "labels": dict(Counter(r["oracle_label"] for r in records)),
            "frozen": json.loads((output / "frozen.json").read_text(encoding="utf-8")),
            "holdout_exposure_index": exposure_index,
            "budget": budget.summary() if budget else None,
        }
        if independent_data is not None:
            status["independent_cohort_hash"] = canonical_json_hash(cases)
        _write(output / "trials.json", records)
        _write(output / "result.json", status)
        print(json.dumps(status), flush=True)
        if run.status != "SUCCEEDED":
            raise RuntimeError("E3 platform run did not succeed. Inspect local evidence.")
        if rehearsal:
            if any(row["oracle_label"] != "PASS" for row in records) or len(records) != 2 * len(
                cases
            ):
                raise RuntimeError("E3 rehearsal did not verify all expected business effects.")
        elif phase != "pilot":
            paired = build_paired_report(records, candidate="B1")
            _write(output / "paired.json", {**status, **paired})
            (output / "paired.md").write_text(render_markdown(paired), encoding="utf-8")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase", choices=("rehearsal", "pilot", "dev", "val", "holdout", "independent")
    )
    parser.add_argument("name")
    parser.add_argument("--selection", type=Path)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--followup", action="store_true")
    parser.add_argument("--independent-data", type=Path)
    args = parser.parse_args()
    if bool(args.selection) != (args.phase in {"holdout", "independent"}):
        parser.error("Supply --selection for acceptance phases only.")
    if bool(args.independent_data) != (args.phase == "independent"):
        parser.error("Supply --independent-data for independent acceptance only.")
    if (
        args.phase == "independent"
        and not args.followup
        or args.phase == "holdout"
        and args.followup
    ):
        parser.error("The follow-up must use independent acceptance, with fresh data.")
    if Path(args.name).name != args.name or args.name.startswith("."):
        parser.error("name must be a single experiment directory name")
    output = JOB_ROOT / args.name
    if not args.resume:
        output.mkdir()
    configure_windows_asyncio_policy()
    asyncio.run(
        run_phase(
            args.phase,
            output,
            args.selection,
            resume=args.resume,
            followup=args.followup,
            independent_data=args.independent_data,
        )
    )


if __name__ == "__main__":
    main()
