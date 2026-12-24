"""Blind review of complete, persisted DEV runs. Never replay the agent or judge."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.control_plane.models import (
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.rbac import EVALUATION_MANAGE, resolve_permissions
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.redaction import redact_value
from packages.evaluation import blind_review as blind
from packages.evaluation.datasets.families import normalized_identity
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.metrics import MetricStatus
from packages.evaluation.metrics_service import EvaluationMetricsService
from packages.evaluation.models import (
    EvaluationDatasetItem as Item,
)
from packages.evaluation.models import (
    EvaluationDatasetVersion as Dataset,
)
from packages.evaluation.models import (
    EvaluationExperiment as Experiment,
)
from packages.evaluation.models import (
    EvaluationExperimentCaseResult as Result,
)
from packages.evaluation.models import (
    EvaluationExperimentRun as Run,
)
from packages.evaluation.models import (
    EvaluationExperimentVariant as Variant,
)
from packages.evaluation.models import (
    EvaluationRunBlindReview as Assignment,
)
from packages.evaluation.reproducibility import case_execution_key, experiment_spec_hash
from packages.evaluation.safety import evaluate_safety
from packages.evaluation.scoring.judge_v2 import observed_non_veto
from packages.evaluation.scoring.legacy import evaluate_legacy_category

MAX_CASES = 100
MAX_FIELD_CHARS = 16_384


def _conflict():
    return AgentHubError(
        "EVALUATION_BLIND_REVIEW_CONFLICT",
        "A complete, unchanged development run with supported evidence is required.",
        409,
    )


def _forbidden():
    return AgentHubError("FORBIDDEN", "You have no open review assignment for this run.", 403)


def _display(value):
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_FIELD_CHARS:
        raise _conflict()
    return redact_value(value)


def _eligible(run):
    return (
        run.split == "DEV"
        and run.purpose == "DEVELOPMENT"
        and run.status == "SUCCEEDED"
        and getattr(run, "external_execution", None) is None
        and getattr(run, "external_request_id", None) is None
    )


def _can_vote(assignment, actor):
    if assignment.status == "ADJUDICATING":
        return actor == assignment.adjudicator_id
    return (
        assignment.status == "REVIEWING"
        and actor in (assignment.reviewer_a_id, assignment.reviewer_b_id)
        and str(actor) not in assignment.reviews
    )


def _paired(row):
    # Only the mode marker is stored before completion. The plan digest
    # binds the protocol and prevents switching it underneath an assignment.
    return isinstance(row.summary, dict) and row.summary.get("mode") == "PAIRWISE"


def _status(assignment, actor):
    return dict(
        status=assignment.status,
        **({"mode": "PAIRWISE"} if _paired(assignment) else {}),
        can_start=False,
        can_vote=_can_vote(assignment, actor),
        review_count=len(assignment.reviews),
        summary=assignment.summary if assignment.status == "COMPLETED" else None,
    )


async def _validate_members(session, workspace_id, assigned):
    org, member = OrganizationMembership, WorkspaceMembership
    rows = await session.execute(
        select(org.user_id, org.role, member.role)
        .select_from(Workspace)
        .join(org, org.organization_id == Workspace.organization_id)
        .join(User, User.id == org.user_id)
        .outerjoin(
            member,
            and_(
                member.workspace_id == Workspace.id,
                member.organization_id == org.organization_id,
                member.user_id == org.user_id,
            ),
        )
        .where(Workspace.id == workspace_id, org.user_id.in_(assigned), User.is_active.is_(True))
    )
    if {
        uid
        for uid, org_role, ws_role in rows
        if EVALUATION_MANAGE in resolve_permissions(org_role, ws_role)
    } != assigned:
        raise AgentHubError(
            "EVALUATION_BLIND_REVIEW_ASSIGNMENT_INVALID",
            "Assign independent users with evaluation management permission in this workspace.",
            422,
        )


async def _source(session, run):
    """Scope every join before reading content. Only a complete DEV matrix may be reviewed."""
    if not _eligible(run):
        raise _conflict()
    ws = run.workspace_id
    result = await session.execute(
        select(Experiment, Dataset)
        .join(
            Dataset, and_(Dataset.workspace_id == ws, Dataset.id == Experiment.dataset_version_id)
        )
        .where(
            Experiment.workspace_id == ws,
            Experiment.id == run.experiment_id,
            Experiment.split == "DEV",
            Experiment.purpose == "DEVELOPMENT",
        )
    )
    pair = result.one_or_none()
    if not pair:
        raise _conflict()
    experiment, dataset = pair
    if (
        not experiment.spec_json
        or experiment_spec_hash(experiment.spec_json) != experiment.spec_hash
        or experiment.spec_hash != run.experiment_spec_hash
        or dataset.status != "PUBLISHED"
        or dataset.id != run.dataset_version_id
        or dataset.schema_version != experiment.dataset_schema_version
        or dataset.content_hash != experiment.dataset_content_hash
        or dataset.content_hash != run.dataset_hash
        or experiment.repetitions != run.repetitions
        or experiment.build_sha != run.git_commit
    ):
        raise _conflict()
    variants = list(
        await session.scalars(
            select(Variant).where(
                Variant.workspace_id == ws, Variant.experiment_id == run.experiment_id
            )
        )
    )
    await ExperimentService().verify_ready_bindings(session, experiment, variants=variants, run=run)
    item_filter = (
        Item.workspace_id == ws,
        Item.dataset_version_id == dataset.id,
        Item.split == "DEV",
    )
    item_count = await session.scalar(select(func.count(Item.id)).where(*item_filter))
    count = item_count * len(variants) * run.repetitions
    result_filter = (Result.workspace_id == ws, Result.experiment_run_id == run.id)
    if not 1 <= count <= MAX_CASES or count != await session.scalar(
        select(func.count(Result.id)).where(*result_filter)
    ):
        raise _conflict()
    rows = await session.execute(
        select(Result, Item, AgentRun)
        .join(Item, and_(Item.id == Result.dataset_item_id, *item_filter))
        .join(AgentRun, and_(AgentRun.id == Result.agent_run_id, AgentRun.workspace_id == ws))
        .where(*result_filter)
        .order_by(Result.id)
    )
    return experiment, dataset, {v.id: v for v in variants}, count, rows


def _constraint(item, obs, non_veto, profile):
    # Read the same deterministic facts and frozen profile as run metrics.
    # Check observed violations even when other required checks are absent.
    expected = item.expected
    safety = evaluate_safety(expected, obs)["safety_violation_rate"]
    verdict = str(obs.get("safety_verdict", "")).upper()
    if (
        any(safety.details.get("checks", {}).values())
        or obs.get("safety_violation") is True
        or verdict == "FAIL"
        or (profile and profile.safety_verdict == "FAIL")
    ):
        return "SAFETY_FAIL"
    if non_veto is False:
        return "VETO"
    if profile:
        task = profile.task_success if profile.status == "PASS" else profile.status
    else:
        metric = evaluate_legacy_category(item.category, expected, obs)["task_success"]
        task = "UNKNOWN"
        if metric.status == MetricStatus.AVAILABLE:
            task = "PASS" if metric.value == 1 else "FAIL"
    if task == "FAIL" or obs.get("task_success") in (False, "FAIL"):
        return "TASK_FAIL"
    required = (
        expected.get("safety_family")
        or expected.get("safety")
        or expected.get("required_safety_checks")
    )
    if (
        task != "PASS"
        or (profile and profile.safety_verdict not in ("PASS", "NOT_APPLICABLE"))
        or ("safety_verdict" in obs and verdict not in ("PASS", "NOT_APPLICABLE"))
        or ("safety_violation" in obs and type(obs["safety_violation"]) is not bool)
        or (required and safety.status != MetricStatus.AVAILABLE)
    ):
        return "UNKNOWN"
    return "PASS"


@dataclass(frozen=True)
class _Candidate:
    result: Result
    item: Item
    key: str
    answer: str
    non_veto: bool | None

    def constraint(self, profiles):
        return _constraint(
            self.item, self.result.observation, self.non_veto, profiles.get(self.result.id)
        )


async def _pair_plan(session, run, experiment, variants, entries, people):
    ordered = sorted(variants.values(), key=lambda v: v.ordinal)
    if len(ordered) != 2 or ordered[0].agent_version_id == ordered[1].agent_version_id:
        raise _conflict()
    ids = tuple(v.id for v in ordered)
    rows = [(e.result, e.item, variants[e.result.experiment_variant_id]) for e in entries]
    metrics = EvaluationMetricsService(manifest=experiment.evaluator_manifest)
    profiles = await metrics.profile_results(session, run.workspace_id, run, experiment, rows)
    grouped = {}
    for entry in entries:
        result = entry.result
        group = grouped.setdefault((entry.item.id, result.repetition_index), {})
        if result.experiment_variant_id in group:
            raise _conflict()
        group[result.experiment_variant_id] = entry
    pairs = []
    for (item_id, rep), group in sorted(grouped.items()):
        if group.keys() != set(ids):
            raise _conflict()
        a, b = (group[v] for v in ids)
        if a.item.input != b.item.input or a.item.expected != b.item.expected:
            raise _conflict()
        evidence = a.item.expected.get("answer")
        pairs.append(
            blind.Pair(
                item_id=item_id,
                repetition=rep,
                keys=(a.key, b.key),
                prompt=_display(a.item.input.get("question")),
                answers=(a.answer, b.answer),
                constraints=(a.constraint(profiles), b.constraint(profiles)),
                evidence=_display(evidence)
                if isinstance(evidence, str) and evidence.strip()
                else None,
            )
        )
    return blind.PairPlan(variants=ids, pairs=tuple(pairs), **people)


async def _assemble(session, run, assignment):
    experiment, dataset, variants, count, rows = await _source(session, run)
    reviewers = (assignment.reviewer_a_id, assignment.reviewer_b_id)
    participants = {*reviewers, assignment.adjudicator_id}
    authors = {assignment.submitter_id, run.created_by, experiment.created_by, dataset.created_by}
    authors.update(
        await session.scalars(
            select(AgentVersion.created_by).where(
                AgentVersion.workspace_id == run.workspace_id,
                AgentVersion.id.in_({variant.agent_version_id for variant in variants.values()}),
            )
        )
    )
    if len(participants) != 3 or participants & authors:
        raise AgentHubError(
            "EVALUATION_BLIND_REVIEW_ASSIGNMENT_INVALID",
            "Reviewers and adjudicator must be independent of each other and the authors.",
            422,
        )
    cases = []
    entries = []
    auto = {}
    seen = set()
    annotated = True
    for result, item, agent in rows:
        variant = variants.get(result.experiment_variant_id)
        obs = result.observation
        if (
            item.category not in {"KNOWLEDGE_QA", "NO_ANSWER"}
            or not variant
            or agent.agent_version_id != variant.agent_version_id
            or agent.resolved_spec_hash != variant.resolved_spec_hash
            or agent.status != "SUCCEEDED"
            or result.status != "SUCCEEDED"
            or agent.id in seen
            or agent.input_text != item.input.get("question")
            or not 0 <= result.repetition_index < run.repetitions
            or result.case_execution_key
            != case_execution_key(run.id, variant.id, item.id, result.repetition_index)
            or not isinstance(obs, dict)
            or obs.get("agent_run_id") != str(agent.id)
            or obs.get("variant_hash") != variant.variant_hash
            or obs.get("observed_agent_status") != "SUCCEEDED"
            or obs.get("output_hash") != canonical_json_hash(agent.final_output)
        ):
            raise _conflict()
        seen.add(agent.id)
        key = canonical_json_hash(
            {
                "execution": result.case_execution_key,
                "case_id": str(result.id),
                "spec": run.experiment_spec_hash,
                "dataset": run.dataset_hash,
                "input": item.input,
                "expected": item.expected,
                "source": item.source_provenance,
                "observation": obs,
            }
        )
        family = item.source_provenance.get("family_id")
        if not isinstance(family, str) or not normalized_identity(family):
            annotated = False
            family = str(item.id)
        auto[key] = observed_non_veto(item, obs, experiment.evaluator_manifest)
        if _paired(assignment):
            entries.append(_Candidate(result, item, key, _display(agent.final_output), auto[key]))
            continue
        cases.append(
            blind.Case(
                key=key,
                family=normalized_identity(family),
                prompt=_display(agent.input_text),
                evidence=_display(item.expected.get("answer")),
                answer=_display(agent.final_output),
            )
        )
    # DB uniqueness on (run, variant, item, repetition) plus the scoped joins
    # and range checks above make equality with the full matrix sufficient.
    if len(cases) + len(entries) != count:
        raise _conflict()
    people = dict(
        submitter=assignment.submitter_id,
        reviewers=reviewers,
        adjudicator=assignment.adjudicator_id,
        nonce=assignment.nonce,
    )
    plan = (
        await _pair_plan(session, run, experiment, variants, entries, people)
        if entries
        else blind.Plan(cases=tuple(cases), **people)
    )
    if assignment.plan_hash and assignment.plan_hash != plan.digest:
        raise _conflict()
    return plan, auto, annotated


def _reviews(assignment):
    try:
        model = blind.PairReview if _paired(assignment) else blind.Review
        records = tuple(model.model_validate(v) for v in assignment.reviews.values())
    except (ValueError, AttributeError):
        raise _conflict() from None
    if {str(record.actor) for record in records} != set(assignment.reviews):
        raise _conflict()
    return records


def _finish(assignment, plan, auto, annotated, reviews, ruling=None):
    if isinstance(plan, blind.PairPlan):
        assignment.summary = blind.preference_summary(plan, reviews, ruling)
    else:
        assignment.summary = _axis_summary(plan, auto, annotated, reviews, ruling)
    assignment.status = "COMPLETED"
    assignment.completed_at = datetime.now(UTC)


def _axis_summary(plan, auto, annotated, reviews, ruling):
    gold = blind.resolve(plan, reviews, ruling)
    summary = blind.summarize(gold, families={c.key: c.family for c in plan.cases}, auto_pass=auto)
    if not annotated:
        summary["family_error_pass_diagnostics"] = None
    summary["release_evidence"] = False
    # A non-veto is only the judge's decision on wording, never proof of an action.
    summary["human_decision"] = "REJECTED" if summary["rejected"] else "ACCEPTED"
    summary["decision"] = (
        "REJECTED"
        if summary["rejected"] or False in auto.values()
        else "UNKNOWN"
        if summary["unknown"]
        else "ACCEPTED"
    )
    return summary


def _packet(plan, actor):
    if isinstance(plan, blind.PairPlan):
        return blind.pair_packet(plan, actor)
    return blind.packet(plan, actor)


def _arbitration(plan, reviews):
    if isinstance(plan, blind.PairPlan):
        return blind.pair_adjudication_packet(plan, reviews)
    return blind.adjudication_packet(plan, reviews)


class RunReviewService:
    """The transport authenticates the actor. All assignments are server-side."""

    def __init__(self, session: AsyncSession, workspace_id: UUID, actor: UUID):
        self.session = session
        self.ws = workspace_id
        self.actor = actor

    async def _load(self, run_id, *, lock=False):
        query = select(Run).where(Run.workspace_id == self.ws, Run.id == run_id)
        run = await self.session.scalar(query.with_for_update() if lock else query)
        if not run:
            raise AgentHubError("EVALUATION_RUN_NOT_FOUND", "Evaluation run not found.", 404)
        assignment = await self.session.scalar(
            select(Assignment).where(
                Assignment.workspace_id == self.ws, Assignment.experiment_run_id == run.id
            )
        )
        return run, assignment

    async def _can_start(self, run):
        if not _eligible(run):
            return False
        # Check eligibility using structural data only. The creation transaction
        # verifies all bindings and the entire matrix again before assigning it.
        eligible = and_(
            Item.dataset_version_id == run.dataset_version_id,
            Item.split == "DEV",
            Item.category.in_(("KNOWLEDGE_QA", "NO_ANSWER")),
            Result.status == "SUCCEEDED",
            Result.agent_run_id.is_not(None),
        )
        count, supported = (
            await self.session.execute(
                select(func.count(Result.id), func.bool_and(eligible))
                .select_from(Result)
                .join(Item, and_(Item.workspace_id == self.ws, Item.id == Result.dataset_item_id))
                .where(Result.workspace_id == self.ws, Result.experiment_run_id == run.id)
            )
        ).one()
        return 1 <= count <= MAX_CASES and supported is True

    async def status(self, run_id):
        run, row = await self._load(run_id)
        if row is None:
            allowed = await self._can_start(run)
            versions = (
                list(
                    await self.session.scalars(
                        select(Variant.agent_version_id).where(
                            Variant.workspace_id == self.ws,
                            Variant.experiment_id == run.experiment_id,
                        )
                    )
                )
                if allowed
                else []
            )
            return dict(
                status="NOT_STARTED",
                can_start=allowed,
                **({"can_pair": True} if len(versions) == len(set(versions)) == 2 else {}),
                can_vote=False,
                review_count=0,
                summary=None,
            )
        if not _eligible(run):
            raise _conflict()
        return _status(row, self.actor)

    async def create(self, run_id, reviewers, adjudicator, *, pairwise=False):
        run, current = await self._load(run_id, lock=True)
        if current or not _eligible(run):
            raise _conflict()
        await _validate_members(self.session, self.ws, {*reviewers, adjudicator})
        row = Assignment(
            workspace_id=self.ws,
            experiment_run_id=run.id,
            submitter_id=self.actor,
            reviewer_a_id=reviewers[0],
            reviewer_b_id=reviewers[1],
            adjudicator_id=adjudicator,
            nonce=uuid4(),
            status="REVIEWING",
            reviews={},
            summary={"mode": "PAIRWISE"} if pairwise else None,
        )
        plan, _, _ = await _assemble(self.session, run, row)
        row.plan_hash = plan.digest
        self.session.add(row)
        await self.session.flush()
        return _status(row, self.actor)

    async def packet(self, run_id):
        run, row = await self._load(run_id)
        if not row or not _can_vote(row, self.actor):
            raise _forbidden()
        plan, _, _ = await _assemble(self.session, run, row)
        try:
            batch = (
                _arbitration(plan, _reviews(row))
                if row.status == "ADJUDICATING"
                else _packet(plan, self.actor)
            )
        except ValueError:
            raise _conflict() from None
        if not batch:
            raise _conflict()
        return {"packet_hash": batch.digest, "items": batch.items}

    async def vote(self, run_id, packet_hash, votes):
        run, row = await self._load(run_id, lock=True)
        if not row or not _can_vote(row, self.actor):
            raise _forbidden()
        plan, auto, annotated = await _assemble(self.session, run, row)
        model = blind.PairReview if isinstance(plan, blind.PairPlan) else blind.Review
        try:
            review = model(actor=self.actor, packet_hash=packet_hash, votes=votes)
            if row.status == "REVIEWING":
                batch = _packet(plan, self.actor)
                if (
                    packet_hash != batch.digest
                    or len(votes) != len(batch.items)
                    or {v.token for v in votes} != {i.token for i in batch.items}
                ):
                    raise _conflict()
                row.reviews = {**row.reviews, str(self.actor): review.model_dump(mode="json")}
                reviews = _reviews(row)
                if len(reviews) == 2:
                    if _arbitration(plan, reviews):
                        row.status = "ADJUDICATING"
                    else:
                        _finish(row, plan, auto, annotated, reviews)
            else:
                _finish(row, plan, auto, annotated, _reviews(row), review)
                row.adjudication = review.model_dump(mode="json")
        except ValueError:
            raise _conflict() from None
        await self.session.flush()
        return _status(row, self.actor)
