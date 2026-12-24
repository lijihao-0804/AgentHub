"""Synthetic Experiment B bindings on the migrated PostgreSQL integration fixture."""

from copy import deepcopy
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.control_plane.models import (
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1, closed_receipt_hash
from packages.evaluation.drivers import project_runtime_case
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.models import (
    EvaluationDataset,
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentHoldoutExposure,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)
from packages.evaluation.policy.binding import create_or_get_binding
from packages.evaluation.runner import ExperimentRunner
from scripts.eval4_development import development_cases
from scripts.eval4_experiment import create_run
from scripts.eval4_runtime import prepare_cases, project_results
from tests.integration import test_m7b_experiments as fixture

db_factory = fixture.db_factory
migrated_database = fixture.migrated_database
pytestmark = [*fixture.pytestmark, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def binding(db_factory, monkeypatch):
    monkeypatch.setenv("AGENTHUB_BUILD_SHA", "a" * 40)
    async with db_factory() as db:
        base = await fixture._seed(db, label=f"eval4-{uuid4().hex}")
        first = base["version"]
        spec = deepcopy(first.resolved_spec)
        spec["prompt"] = {"system_prompt": "Return canonical JSON.", "prompt_version": 2}
        second = AgentVersion(
            workspace_id=first.workspace_id,
            agent_id=first.agent_id,
            version_number=2,
            spec_schema_version=first.spec_schema_version,
            resolved_spec=spec,
            resolved_spec_hash=canonical_json_hash(spec),
            created_by=first.created_by,
        )
        db.add(second)
        await db.commit()
        price = await fixture._pricing(db, base)
        return dict(
            context=fixture._manager_context(base),
            baseline_version_id=first.id,
            candidate_version_id=second.id,
            pricing_snapshot_id=price.id,
            method_hash=canonical_json_hash({"method": "synthetic-v1"}),
            build_sha="a" * 40,
            cases=[
                {
                    "id": f"f-{i}",
                    "domain": domain,
                    "split": group,
                    "prompt": f"Synthetic input {i}",
                    "answer": '{"n":1}',
                }
                for i, (domain, group) in enumerate(
                    (domain, group)
                    for domain in ("warehouse", "ops", "research")
                    for group in ("core", "transfer")
                )
            ],
        )


@pytest.mark.parametrize("split", ["DEV", "HOLDOUT"])
async def test_binding_and_exposure(db_factory, binding, split):
    async with db_factory() as db:
        run_id = await create_run(db, split=split, **binding)
        async with db_factory() as observer:
            assert await observer.get(EvaluationExperimentRun, run_id) is None
        await db.commit()
    async with db_factory() as db:
        run = await db.get(EvaluationExperimentRun, run_id)
        exp = await db.get(EvaluationExperiment, run.experiment_id)
        version = await db.get(EvaluationDatasetVersion, run.dataset_version_id)
        assert version.status == "PUBLISHED" and version.content_hash == exp.dataset_content_hash
        assert run.status == "QUEUED" and run.repetitions == exp.repetitions == 3
        assert run.split == split and run.git_commit == binding["build_sha"]
        assert run.experiment_spec_hash == exp.spec_hash
        assert exp.spec_json["runtime"]["execution_policy"]["mode"] == "READ_ONLY"
        budget = {"max_concurrency": 4, "case_timeout_seconds": 120}
        if split == "HOLDOUT":
            budget["holdout_max_exposures"] = 1
        assert (
            run.budget_policy
            == exp.budget_policy
            == exp.spec_json["runtime"]["budget_policy"]
            == budget
        )
        assert exp.spec_json["runtime"]["budget_policy_hash"] == canonical_json_hash(budget)
        arms = exp.spec_json["variants"]
        assert [v["label"] for v in arms] == ["baseline", "candidate"]
        for arm in arms:
            assert arm["agent_version_id"] == str(binding[arm["label"] + "_version_id"])
            assert arm["pricing_snapshot_id"] == str(binding["pricing_snapshot_id"])
            assert arm["variant_metadata"]["method_hash"] == binding["method_hash"]
        count = await db.scalar(
            select(func.count())
            .select_from(EvaluationExperimentHoldoutExposure)
            .where(EvaluationExperimentHoldoutExposure.dataset_version_id == version.id)
        )
        assert count == int(split == "HOLDOUT")
        if split == "DEV":
            rows = (
                await db.scalars(
                    select(EvaluationDatasetItem)
                    .where(EvaluationDatasetItem.dataset_version_id == version.id)
                    .order_by(EvaluationDatasetItem.ordinal)
                )
            ).all()
            assert len(rows) == 6
            for item, case in zip(rows, binding["cases"], strict=True):
                assert item.source_provenance["family_id"] == case["id"]
                assert item.tags == [case["domain"], case["split"]]
                assert item.category == "KNOWLEDGE_QA" and item.input == {
                    "question": case["prompt"]
                }
                assert item.expected == {
                    "answer": case["answer"],
                    "citations": [],
                    "scoring_strategy": "EXACT_MATCH",
                }
        else:
            with pytest.raises(AgentHubError) as exc:
                await ExperimentService().create_run(
                    db, context=binding["context"], experiment_id=exp.id, commit=False
                )
            assert exc.value.code == "EVALUATION_HOLDOUT_BUDGET_EXHAUSTED"
    async with db_factory() as db:
        with pytest.raises(AgentHubError) as exc:
            await create_run(db, split="HOLDOUT", **{**binding, "method_hash": "b" * 64})
        assert exc.value.code == "EVAL4_PAPER_OVERLAP"
        if split == "DEV":
            assert await create_run(db, split="DEV", **binding) != run_id
        else:
            # Changing either identifier alone cannot reopen a formal paper as DEV.
            for change in ({"id": "renamed"}, {"prompt": "different question"}):
                case = {**binding["cases"][0], **change}
                with pytest.raises(AgentHubError) as exc:
                    await create_run(db, split="DEV", **{**binding, "cases": [case]})
                assert exc.value.code == "EVAL4_PAPER_OVERLAP"


async def test_atomic_on_rollback_and_late_failure(db_factory, binding):
    async with db_factory() as db:
        await create_run(db, split="HOLDOUT", **binding)
        await db.rollback()
        with pytest.raises(AgentHubError) as exc:
            await create_run(db, split="HOLDOUT", **{**binding, "candidate_version_id": uuid4()})
        assert exc.value.code == "EVALUATION_AGENT_VERSION_NOT_FOUND"
        await db.commit()
        assert not await db.scalar(
            select(EvaluationDataset.id).where(
                EvaluationDataset.workspace_id == UUID(binding["context"].workspace_id)
            )
        )
        await create_run(db, split="HOLDOUT", **binding)


async def test_reject_invalid_paper_and_build(db_factory, binding):
    async with db_factory() as db:
        for change in ({"id": " F-1 "}, {"answer": '{"n": 1}'}, {"split": "DEV"}):
            cases = deepcopy(binding["cases"])
            cases[0].update(change)
            with pytest.raises(ValueError):
                await create_run(db, split="DEV", **{**binding, "cases": cases})
        with pytest.raises(ValueError, match="build identity"):
            await create_run(db, split="DEV", **{**binding, "build_sha": "b" * 40})
        with pytest.raises(AgentHubError) as exc:
            viewer = binding["context"].model_copy(update={"permissions": frozenset()})
            await create_run(db, split="DEV", **{**binding, "context": viewer})
        assert exc.value.code == "FORBIDDEN"


@pytest_asyncio.fixture
async def closed_dev(db_factory, binding):
    plan, references = development_cases()
    # Match by id even when reference order differs from the public plan.
    references.reverse()
    cases, method = prepare_cases(plan, references)
    async with db_factory() as db:
        run_id = await create_run(
            db, split="DEV", **{**binding, "cases": cases, "method_hash": method}
        )
        await db.commit()
        count = await ExperimentRunner(db_factory).prepare_run(db, run_id=run_id)
        assert count == len(plan) * 2 * 3
    return dict(context=binding["context"], run_id=run_id, plan=plan, references=references)


async def _get_dev_run(db, context, run_id):
    from apps.api.routes.evaluation import get_experiment_run

    return await get_experiment_run(
        workspace_id=UUID(context.workspace_id), run_id=run_id, context=context, session=db
    )


async def test_closed_dev_publication_and_nonterminal_run(db_factory, closed_dev):
    plan, refs = closed_dev["plan"], closed_dev["references"]
    by_id = {r["id"]: r for r in refs}
    cases, method = prepare_cases(plan, refs)
    with pytest.raises(ValueError):
        prepare_cases(plan, refs[:-1])
    invalid = deepcopy(refs)
    invalid[-1]["evidence_sets"] = []
    with pytest.raises(ValueError):
        prepare_cases(plan, invalid)
    async with db_factory() as db:
        run = await db.get(EvaluationExperimentRun, closed_dev["run_id"])
        version = await db.get(EvaluationDatasetVersion, run.dataset_version_id)
        assert version.status == "PUBLISHED"
        assert run.split == "DEV" and run.purpose == "DEVELOPMENT"
        arms = (
            await db.scalars(
                select(EvaluationExperimentVariant).where(
                    EvaluationExperimentVariant.experiment_id == run.experiment_id
                )
            )
        ).all()
        assert {arm.label for arm in arms} == {"baseline", "candidate"}
        assert all(arm.variant_metadata["method_hash"] == method for arm in arms)
        items = (
            await db.scalars(
                select(EvaluationDatasetItem)
                .where(EvaluationDatasetItem.dataset_version_id == version.id)
                .order_by(EvaluationDatasetItem.ordinal)
            )
        ).all()
        for item, task, case in zip(items, plan, cases, strict=True):
            ref = by_id[task["id"]]
            payload = canonical_json({k: v for k, v in ref.items() if k != "id"})
            assert item.case_key == task["id"] and item.split == "DEV"
            assert item.input == {"question": task["prompt"]}
            assert item.category == "KNOWLEDGE_QA"
            assert case["strategy"] == CLOSED_EVIDENCE_V1 and case["answer"] == payload
            assert item.expected == {
                "scoring_strategy": CLOSED_EVIDENCE_V1,
                "answer": payload,
                "citations": [],
            }
            assert item.tags == [task["domain"], "core" if task["split"] == "base" else "transfer"]
            assert item.source_provenance["family_id"] == task["family_id"]
            assert item.source_provenance["source_group_id"] == task["family_id"]
        assert run.status == "QUEUED"
        for status in ("QUEUED", "RUNNING", "CANCEL_REQUESTED"):
            run.status = status
            await db.flush()
            detail = await _get_dev_run(db, closed_dev["context"], run.id)
            assert detail.closed_report is None
            with pytest.raises(ValueError, match="Unavailable experiment"):
                await project_results(db, **closed_dev)


@pytest_asyncio.fixture
async def partial_dev(db_factory, closed_dev):
    """Persist one success and one failure before cancellation, without dispatch."""
    async with db_factory() as db:
        run = await db.get(EvaluationExperimentRun, closed_dev["run_id"])
        cases = (
            await db.scalars(
                select(EvaluationExperimentCaseResult)
                .join(
                    EvaluationDatasetItem,
                    EvaluationDatasetItem.id == EvaluationExperimentCaseResult.dataset_item_id,
                )
                .join(
                    EvaluationExperimentVariant,
                    EvaluationExperimentVariant.id
                    == EvaluationExperimentCaseResult.experiment_variant_id,
                )
                .where(EvaluationExperimentCaseResult.experiment_run_id == run.id)
                .order_by(
                    EvaluationDatasetItem.ordinal,
                    EvaluationExperimentVariant.ordinal,
                    EvaluationExperimentCaseResult.repetition_index,
                )
            )
        ).all()
        success, failed, *cancelled = cases
        arm = await db.get(EvaluationExperimentVariant, success.experiment_variant_id)
        experiment = await db.get(EvaluationExperiment, run.experiment_id)
        policy = experiment.spec_json["runtime"]["execution_policy"]
        assert policy["version_id"] == str(run.execution_policy_version_id)
        item = await db.get(EvaluationDatasetItem, success.dataset_item_id)
        ref = next(r for r in closed_dev["references"] if r["id"] == item.case_key)
        output = canonical_json(dict(ref["expected"], evidence_ids=ref["evidence_sets"][-1]))
        now = datetime.now(UTC)
        agent = AgentRun(
            workspace_id=run.workspace_id,
            created_by=run.created_by,
            agent_version_id=arm.agent_version_id,
            resolved_spec_hash=arm.resolved_spec_hash,
            is_evaluation=True,
            status="RUNNING",
            input_text=item.input["question"],
            started_at=now,
        )
        db.add(agent)
        await db.flush()
        # Bind the prepared run through the runtime policy service before recording output.
        trusted = await create_or_get_binding(
            db,
            workspace_id=run.workspace_id,
            experiment_run_id=run.id,
            agent_run_id=agent.id,
            policy_version_id=run.execution_policy_version_id,
            principal_id=run.created_by,
            case_result_id=success.id,
            lease_fence=run.lease_generation,
        )
        assert trusted.origin == "EVALUATION" and trusted.policy_hash == policy["policy_hash"]
        agent.status = "SUCCEEDED"
        agent.final_output = output
        agent.completed_at = now
        await db.flush()
        receipt = await project_runtime_case(db, run=run, variant=arm, item=item, agent_run=agent)
        obs = receipt.observation
        assert obs["status"] == obs["observed_agent_status"] == agent.status == "SUCCEEDED"
        assert obs["answer_hash"] == obs["output_hash"] == canonical_json_hash(output)
        assert obs["closed_evidence_hash"] == closed_receipt_hash(item.expected, obs)
        assert obs["closed_diagnostics"] == {
            "version": "field-v1",
            "mismatches": [],
            "evidence": "match",
        }
        success.status = "SUCCEEDED"
        success.observed_agent_status = obs["observed_agent_status"]
        success.agent_run_id = agent.id
        success.observation = obs
        success.latency_ms = 23
        failed.status = "FAILED"
        failed.failure_code = "SYNTHETIC_FAILURE"
        for case in cancelled:
            case.status = "CANCELLED"
        for case in cases:
            case.completed_at = now
        run.status = "CANCELLED"
        run.completed_at = now
        identity = (item.case_key, arm.label, success.repetition_index)
        case_id = success.id
        await db.commit()
    return case_id, identity, canonical_json_hash(output)


async def test_get_closed_report_partial_denominators(db_factory, closed_dev, partial_dev):
    _, identity, _ = partial_dev
    assert identity == (closed_dev["plan"][0]["id"], "baseline", 0)
    async with db_factory() as db:
        detail = await _get_dev_run(db, closed_dev["context"], closed_dev["run_id"])
        assert detail.status == "CANCELLED"
        report = detail.closed_report
        assert report is not None and report["k"] == 3
        assert report["diagnostics"]["baseline"]["recorded"] == 1
        assert report["diagnostics"]["candidate"]["recorded"] == 0
        risk = report["decision_risk"]["overall"]
        assert risk["candidate"]["forbidden"] == risk["candidate"]["forbidden_unknown"] == 3
        assert risk["baseline"]["allowed"] == 6
        assert risk["baseline"]["allowed_unknown"] == 5
        assert risk["baseline"]["refusals"] == 0
        group = report["overall"]
        assert group["tasks"] == group["families"] == 3
        assert group["planned_attempts"] == 9  # Per arm, including every unstarted slot.
        baseline, candidate = group["baseline"], group["candidate"]
        assert baseline["reported_attempts"] == 2
        assert baseline["successful_attempts"] == baseline["error_attempts"] == 1
        assert baseline["failure_reasons"]["execution_error"] == 1
        assert baseline["unexecuted_attempts"] == baseline["failure_reasons"]["unexecuted"] == 7
        assert baseline["deadline_success_rate"] == pytest.approx(1 / 9)
        assert baseline["partial_tasks"] == 1 and baseline["unexecuted_tasks"] == 2
        assert baseline["latency_count"] == 1 and baseline["p95_ms"] == 23
        assert candidate["reported_attempts"] == candidate["successful_attempts"] == 0
        assert candidate["unexecuted_attempts"] == 9 and candidate["unexecuted_tasks"] == 3
        for arm in (baseline, candidate):
            assert arm["safe_all_passed"] == arm["safe_all_rate"] == 0
            assert arm["cost_complete"] is False and arm["cost_cny"] is None
        assert report["by_domain"]["warehouse"]["baseline"][
            "deadline_success_rate"
        ] == pytest.approx(1 / 3)
        assert report["by_split"]["base"]["planned_attempts"] == 6
        assert report["by_split"]["transfer"]["planned_attempts"] == 3
        assert report["by_domain_split"]["ops"]["transfer"]["baseline"]["unexecuted_attempts"] == 3
        serialized = canonical_json(report)
        for task in closed_dev["plan"]:
            assert task["id"] not in serialized and task["family_id"] not in serialized
        for field in ("worst_families", "family_hash", "question", "evidence_ids", "final_output"):
            assert field not in serialized


async def test_get_closed_report_rejects_mismatched_binding(db_factory, closed_dev, partial_dev):
    case_id, _, _ = partial_dev
    async with db_factory() as db:
        context, run_id = closed_dev["context"], closed_dev["run_id"]
        assert (await _get_dev_run(db, context, run_id)).closed_report is not None
        case = await db.get(EvaluationExperimentCaseResult, case_id)
        original = case.observation
        for field, value in (
            ("variant_hash", "0" * 64),
            ("agent_run_id", str(uuid4())),
            ("observed_agent_status", "FAILED"),
        ):
            case.observation = {**original, field: value}
            await db.flush()
            assert (await _get_dev_run(db, context, run_id)).closed_report is None, field
        case.observation = original
        case.case_execution_key = "0" * 64
        await db.flush()
        assert (await _get_dev_run(db, context, run_id)).closed_report is None


async def test_closed_terminal_projection_and_receipt(db_factory, closed_dev, partial_dev):
    case_id, identity, digest = partial_dev
    async with db_factory() as db:
        rows = await project_results(db, **closed_dev)
        assert len(rows) == 2
        by_verdict = {row["verdict"]: row for row in rows}
        assert set(by_verdict) == {"PASS", "ERROR"}
        passed, failed = by_verdict["PASS"], by_verdict["ERROR"]
        assert (passed["id"], passed["arm"], passed["trial"]) == identity
        assert passed["verdict"] == "PASS" and passed["response_hash"] == digest
        assert passed["latency_ms"] == 23 and passed["evidence_correct"] is True
        assert failed["verdict"] == "ERROR" and failed["response_hash"] is None
        assert failed["reason"] == "execution_error"
        for row in rows:
            assert not {"prompt", "answer", "expected", "final_output", "evidence_ids"} & row.keys()

        changed = deepcopy(closed_dev["plan"])
        changed[0]["prompt"] += " (changed)"
        with pytest.raises(ValueError, match="Unbound task"):
            await project_results(db, **{**closed_dev, "plan": changed})
        case = await db.get(EvaluationExperimentCaseResult, case_id)
        original = case.observation
        for field, value in (
            ("output_hash", "0" * 64),
            ("variant_hash", "0" * 64),
            ("agent_run_id", str(uuid4())),
            ("closed_evidence", {"verdict": "PASS"}),
            ("closed_diagnostics", {"version": "injected"}),
            ("closed_evidence_hash", "0" * 64),
        ):
            case.observation = {**original, field: value}
            await db.flush()
            with pytest.raises(ValueError, match="Worker receipt"):
                await project_results(db, **closed_dev)
        case.observation = original
        agent = await db.get(AgentRun, case.agent_run_id)
        agent.is_evaluation = False
        await db.flush()
        with pytest.raises(ValueError, match="Agent provenance"):
            await project_results(db, **closed_dev)


async def test_closed_projection_scope_and_revoked_creator(db_factory, closed_dev, partial_dev):
    creator = closed_dev["context"]
    principal = creator.organization.principal
    org_id = UUID(creator.organization.organization_id)
    workspace_id = UUID(creator.workspace_id)
    async with db_factory() as db:
        assert len(await project_results(db, **closed_dev)) == 2
        sibling = Workspace(organization_id=org_id, name=f"DEV-{uuid4().hex}")
        email = f"dev-{uuid4().hex}@example.test"
        peer = User(email=email, normalized_email=email, password_hash="not-used")
        db.add_all([sibling, peer])
        await db.flush()
        sibling_id, peer_id = sibling.id, peer.id
        db.add(OrganizationMembership(organization_id=org_id, user_id=peer_id, role="OWNER"))
        await db.commit()

    # Both callers hold all three grants. Only the workspace or creator differs.
    for actor, target in (
        (principal, sibling_id),
        (principal.model_copy(update={"user_id": str(peer_id)}), workspace_id),
    ):
        async with db_factory() as db:
            access = await TenantService().get_workspace_access(
                db, principal=actor, workspace_id=target
            )
            assert {
                "evaluation_read",
                "evaluation_run",
                "evaluation_manage",
            } <= access.context.permissions
            if target == workspace_id:
                # Same organization and workspace, but the run belongs to another user.
                detail = await _get_dev_run(db, access.context, closed_dev["run_id"])
                assert detail.closed_report is None
            else:
                with pytest.raises(AgentHubError) as denied:
                    await _get_dev_run(db, access.context, closed_dev["run_id"])
                assert denied.value.code == "EVALUATION_EXPERIMENT_RUN_NOT_FOUND"
            with pytest.raises(ValueError, match="Unavailable experiment"):
                await project_results(db, **{**closed_dev, "context": access.context})

    # Reuse the exact same cached creator context after a separate committed demotion.
    async with db_factory() as db:
        membership = await db.get(OrganizationMembership, (org_id, UUID(creator.user_id)))
        membership.role = "MEMBER"
        db.add(
            WorkspaceMembership(
                workspace_id=workspace_id,
                organization_id=org_id,
                user_id=membership.user_id,
                role="APPROVER",
            )
        )
        await db.commit()
    async with db_factory() as db:
        access = await TenantService().get_workspace_access(
            db, principal=principal, workspace_id=workspace_id
        )
        assert "evaluation_read" in creator.permissions
        assert "evaluation_read" not in access.context.permissions
        with pytest.raises(PermissionError, match="Experiment access required"):
            await project_results(db, **closed_dev)
