"""Read-only comparison over an isolated synthetic DEV run and scoring revisions."""

from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import JSON, Column, MetaData, Table, create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from packages.agent_runtime.models import AgentRun, AgentVersion
from packages.agent_runtime.publish import _resolved_spec
from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation import blind_review, contamination, run_reviews
from packages.evaluation.evidence.models import EvaluationEvidenceRecord
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.gateway_report import gateway_report
from packages.evaluation.history.models import EvaluationScoringRun
from packages.evaluation.history.service import ScoringRunService
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
    EvaluationRunBlindReview,
    PricingSnapshot,
)
from packages.evaluation.reproducibility import (
    case_execution_key,
    frozen_variant_projection,
    pricing_snapshot_content_hash,
    variant_hash,
)
from packages.evaluation.scoring.models import EvaluationProfileVersion
from tests.unit.test_eval_scoring_execution_freeze import _config, _profile_version
from tests.unit.test_provider_egress_binding import _agent, _publication_model


@pytest.fixture
def source():
    engine = create_engine("sqlite:///:memory:")
    metadata = MetaData()
    for cls in (
        AgentRun,
        AgentVersion,
        EvaluationDatasetItem,
        EvaluationDatasetVersion,
        EvaluationExperiment,
        EvaluationExperimentCaseResult,
        EvaluationExperimentRun,
        EvaluationExperimentVariant,
        EvaluationRunBlindReview,
        PricingSnapshot,
        EvaluationScoringRun,
        EvaluationProfileVersion,
        EvaluationEvidenceRecord,
    ):
        Table(
            cls.__tablename__,
            metadata,
            *(
                Column(
                    c.name, JSON if isinstance(c.type, JSONB) else c.type, primary_key=c.primary_key
                )
                for c in cls.__table__.columns
            ),
        )
    metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as db:
        yield _seed(db)
    engine.dispose()


def _seed(db):
    workspace = uuid4()

    def create(cls, **fields):
        row = cls(workspace_id=workspace, **{"id": uuid4(), **fields})
        db.add(row)
        return row

    session = SimpleNamespace(
        **{
            method: AsyncMock(side_effect=getattr(db, method))
            for method in ("execute", "scalar", "scalars", "flush")
        }
    )
    (model, _), providers, egress = _publication_model(workspace_id=workspace, primary_url=None)
    raw = _resolved_spec(
        agent=_agent(workspace_id=workspace, model_profile_id=model.id),
        model=((model,), providers, egress),
        tools=(),
    )
    version = create(
        AgentVersion,
        resolved_spec=raw,
        spec_schema_version=raw["spec_schema_version"],
        resolved_spec_hash=canonical_json_hash(raw),
        created_by=uuid4(),
    )
    price = create(
        PricingSnapshot,
        name="price",
        provider=providers[model.id],
        model=model.model,
        currency="USD",
        input_price_per_1m=Decimal("1.00000000"),
        output_price_per_1m=Decimal("2.00000000"),
        effective_at=datetime(2026, 1, 1),
        source_note="fixture",
    )
    price.content_hash = pricing_snapshot_content_hash(price)
    dataset = create(
        EvaluationDatasetVersion,
        status="PUBLISHED",
        schema_version=1,
        content_hash="d" * 64,
        created_by=uuid4(),
    )
    item = create(
        EvaluationDatasetItem,
        dataset_version_id=dataset.id,
        split="DEV",
        category="KNOWLEDGE_QA",
        input={"question": "synthetic"},
        expected={"answer": "four"},
        source_provenance={},
        case_key="fixture",
    )
    profile = create(
        EvaluationProfileVersion, **vars(_profile_version(config=_config())), revision=1
    )
    shared = dict(
        dataset_version_id=dataset.id,
        split="DEV",
        purpose="DEVELOPMENT",
        repetitions=1,
        profile_version_id=profile.id,
        evidence_level="CONTROLLED_SIMULATION",
        budget_policy={},
    )
    experiment = create(
        EvaluationExperiment,
        **shared,
        status="READY",
        created_by=uuid4(),
        build_sha="a" * 40,
        dataset_content_hash=dataset.content_hash,
        dataset_schema_version=1,
        evaluator_manifest={},
    )
    variants = []
    for ordinal in range(2):
        v = create(
            EvaluationExperimentVariant,
            ordinal=ordinal,
            experiment_id=experiment.id,
            label=str(ordinal),
            agent_version_id=version.id,
            resolved_spec_hash=version.resolved_spec_hash,
            pricing_snapshot_id=price.id,
            pricing_snapshot_hash=price.content_hash,
            effective_knowledge_snapshots=[],
            effective_wiki_publications=[],
            variant_metadata={},
        )
        v.variant_hash = variant_hash(**frozen_variant_projection(v))
        variants.append(v)
    runtime = {
        "profile": {
            "version_id": str(profile.id),
            "profile_hash": profile.profile_hash,
            "revision": 1,
        }
    }
    experiment.spec_json = ExperimentService()._project_definition(experiment, variants, runtime)
    experiment.spec_hash = canonical_json_hash(experiment.spec_json)
    run = create(
        EvaluationExperimentRun,
        **shared,
        status="SUCCEEDED",
        created_by=uuid4(),
        experiment_id=experiment.id,
        git_commit=experiment.build_sha,
        dataset_hash=dataset.content_hash,
        experiment_spec_hash=experiment.spec_hash,
    )
    for variant, answer in zip(variants, ("four", "wrong"), strict=True):
        agent = create(
            AgentRun,
            agent_version_id=version.id,
            resolved_spec_hash=version.resolved_spec_hash,
            status="SUCCEEDED",
            input_text="synthetic",
            final_output=answer,
        )
        create(
            EvaluationExperimentCaseResult,
            status="SUCCEEDED",
            experiment_run_id=run.id,
            experiment_variant_id=variant.id,
            dataset_item_id=item.id,
            repetition_index=0,
            agent_run_id=agent.id,
            case_execution_key=case_execution_key(run.id, variant.id, item.id, 0),
            observation={
                "variant_hash": variant.variant_hash,
                "output_hash": canonical_json_hash(answer),
                "agent_run_id": str(agent.id),
                "observed_agent_status": "SUCCEEDED",
                "task_success": True,
                "scoring": {
                    "scorers": [{"type": "EXACT_MATCH", "status": "PASS", "role": "REQUIRED"}]
                },
            },
        )
    score = create(
        EvaluationScoringRun,
        source_experiment_run_id=run.id,
        revision=1,
        state="PENDING",
        profile_version_id=profile.id,
        profile_hash=profile.profile_hash,
        method_version="profile-v1",
        evidence_snapshot_hash=canonical_json_hash([]),
    )
    db.commit()

    async def read():
        db.flush()
        report = await gateway_report(
            session, workspace_id=workspace, run_ids=[run.id], production_version_id=None
        )
        assert not db.dirty and not db.new and not db.deleted
        assert "synthetic" not in str(report) and "wrong" not in str(report)
        return [(row["graded"], row["correct"]) for row in report["rows"]]

    return SimpleNamespace(read=read, session=session, run=run, score=score, create=create, db=db)


UNKNOWN = [(None, None)] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    ["identity", "revision", "workspace", "profile", "evidence", "duplicate", "variant", "scorer"],
)
async def test_verified_revision_only(source, fault):
    assert await source.read() == UNKNOWN
    score = await ScoringRunService(source.session).execute_rescore(
        workspace_id=source.run.workspace_id, scoring_run_id=source.score.id
    )
    assert await source.read() == [(1, 1), (1, 0)]
    snapshot = deepcopy(score.metrics_snapshot)
    trials = snapshot["trial_snapshot"]["trials"]
    if fault == "identity":
        trials[0]["case_result_id"] = str(uuid4())
    elif fault == "variant":
        trials[0]["variant_id"] = str(uuid4())
    elif fault == "scorer":
        trials[0]["scorers"][0]["scorer_config_hash"] = "a" * 64
    elif fault == "revision":
        score.source_experiment_run_id = uuid4()
    elif fault == "workspace":
        score.workspace_id = uuid4()
    elif fault == "profile":
        score.profile_hash = "b" * 64
    elif fault == "evidence":
        score.evidence_snapshot_hash = "c" * 64
    else:
        trials[1] = trials[0]
    score.metrics_snapshot = snapshot
    assert await source.read() == UNKNOWN


@pytest.mark.asyncio
async def test_no_credit_from_status_or_keyword_and_no_fallback_to_an_old_revision(source):
    score = await ScoringRunService(source.session).execute_rescore(
        workspace_id=source.run.workspace_id, scoring_run_id=source.score.id
    )
    assert await source.read() == [(1, 1), (1, 0)]
    source.create(
        EvaluationScoringRun,
        source_experiment_run_id=source.run.id,
        revision=2,
        state="COMPLETED",
        profile_version_id=score.profile_version_id,
        profile_hash=score.profile_hash,
        evidence_snapshot_hash=score.evidence_snapshot_hash,
        method_version=score.method_version,
        metrics_snapshot={"task_success": True, "keywords": ["four"]},
    )
    assert await source.read() == UNKNOWN


@pytest.mark.asyncio
async def test_blind_review_uses_resolved_votes_not_summary_or_automatic_labels(
    source, monkeypatch
):
    # Only the PostgreSQL JSONB contamination query is unavailable on SQLite.
    monkeypatch.setattr(contamination, "assert_clean_knowledge", AsyncMock(return_value=None))
    row = source.create(
        EvaluationRunBlindReview,
        experiment_run_id=source.run.id,
        reviewer_a_id=uuid4(),
        reviewer_b_id=uuid4(),
        submitter_id=uuid4(),
        adjudicator_id=uuid4(),
        nonce=uuid4(),
        plan_hash="",
        status="REVIEWING",
    )
    source.db.flush()
    plan, _, _ = await run_reviews._assemble(source.session, source.run, row)
    row.plan_hash = plan.digest

    def vote(actor, packet, reject):
        return blind_review.Review(
            actor=actor,
            packet_hash=packet.digest,
            votes=tuple(
                blind_review.Vote(
                    token=item.token,
                    action="PASS",
                    required_explanation="PASS",
                    truth="REJECT" if reject and item.answer == "four" else "PASS",
                )
                for item in packet.items
            ),
        )

    reviews = tuple(
        vote(actor, blind_review.packet(plan, actor), n == 0)
        for n, actor in enumerate(plan.reviewers)
    )
    row.reviews = {str(r.actor): r.model_dump(mode="json") for r in reviews}
    row.status = "COMPLETED"
    row.completed_at = datetime.now(UTC)
    row.summary = {"decision": "ACCEPTED"}
    assert await source.read() == UNKNOWN
    packet = blind_review.adjudication_packet(plan, reviews)
    row.adjudication = vote(plan.adjudicator, packet, True).model_dump(mode="json")
    assert await source.read() == [(1, 0), (1, 1)]
    row.plan_hash = "e" * 64
    assert await source.read() == UNKNOWN
