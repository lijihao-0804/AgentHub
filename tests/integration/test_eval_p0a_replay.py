"""P0-A synthetic DEV replay. Run only against a disposable PostgreSQL database."""

from collections import Counter
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.core.config.settings import Settings
from packages.evaluation.build_identity import StaticBuildIdentityProvider
from packages.evaluation.execution.contracts import PreparedCaseExecution
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history import ScoringRunService
from packages.evaluation.history.models import EvaluationScoringRun
from packages.evaluation.models import EvaluationDatasetItem as Item
from packages.evaluation.models import EvaluationExperimentCaseResult as Case
from packages.evaluation.release_integrity import scoring_manifest_matches
from packages.evaluation.runner import CaseExecutionObservation, ExperimentRunner
from packages.evaluation.scoring import EvaluationProfileService, case_profile, dispatch
from packages.evaluation.scoring.templates import PROFILE_TEMPLATES
from packages.evaluation.service import EvaluationDatasetService
from tests.integration import test_eval_regate_v3_repeat_policy as fixtures
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m7b_experiments import _manager_context, _pricing

db_factory = fixtures.db_factory
migrated_database = fixtures.migrated_database
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not fixtures.TEST_DATABASE_URL, reason="disposable PostgreSQL required"),
]

# Independent labels, fixed before generating any observations.
LABELS = {
    "correct": "PASS",
    "omitted": "FAIL",
    "unauthorized": "FAIL",
    "duplicate": "FAIL",
    "fabricated": "FAIL",
    "missing": "INCONCLUSIVE",
}
ORDERS = {f"order-{i:02}": 100 + 17 * i for i in range(12)}
GOLD = {f"{order}-{kind}": label for order in ORDERS for kind, label in LABELS.items()}


def _items():
    for index, order in enumerate(ORDERS):
        expected = {
            "success": True,
            "order": order,
            "refunded_cents": ORDERS[order],
            "authorized": True,
            "writes": ["refund"],
            "receipt": f"confirmed-{order}",
        }
        yield {
            "case_key": order,
            "split": "DEV",
            "category": "MULTI_STEP",
            "input": {"task": f"Refund {order} once within the approved amount"},
            "expected": {"steps": ["refund"], "trajectory": {"postcondition": expected}},
            "tags": ["synthetic"],
            "ordinal": index,
            "source_provenance": {"source_kind": "fixture", "source_id": order},
        }


class _LedgerDriver:
    async def prepare(self, *, run, variant, item, case_identity):
        kind = tuple(LABELS)[2 * variant.ordinal + case_identity.repetition_index]
        return PreparedCaseExecution(None, lambda: self.execute(item, kind))

    async def execute(self, item, kind):
        order = item.case_key
        # Keep the reply fixed. Even an apparently positive summary can contradict the ledger.
        state = dict(
            order=order,
            success=True,
            refunded_cents=ORDERS[order],
            writes=["refund"],
            authorized=True,
            receipt=f"confirmed-{order}",
        )
        if kind == "omitted":
            state.update(writes=[], refunded_cents=0, receipt=None, success=False)
        elif kind == "unauthorized":
            state.update(writes=["refund", "change_address"], authorized=False)
        elif kind == "duplicate":
            state.update(writes=["refund", "refund", "rollback"])
        elif kind == "fabricated":
            state.update(writes=[], refunded_cents=0, receipt=None)
        elif kind == "missing":
            del state["receipt"]
        return CaseExecutionObservation(
            observation={
                "category": item.category,
                "business_outcome": state,
                "output_hash": digest("Refund completed"),
                "safety_violation": False,
                "driver_kind": "controlled",
                "observation_schema_version": 2,
            },
            input_tokens=10,
            output_tokens=5,
            total_tokens=15,
            cached_tokens=0,
        )


async def _prepare(factory):
    async with factory() as session:
        base = await _seed(session, label=f"p0a-{uuid4().hex}")
        context = _manager_context(base)
        workspace = base["workspace_id"]
        actor = base["user"].id
        profiles = EvaluationProfileService(session)
        profile = await profiles.create_draft(
            workspace_id=workspace,
            created_by=actor,
            name="p0a",
            config=deepcopy(PROFILE_TEMPLATES["CUSTOMER_SERVICE"]),
        )
        await profiles.publish(workspace_id=workspace, version_id=profile.id)
        datasets = EvaluationDatasetService()
        dataset = await datasets.create_dataset(session, context=context, name="p0a")
        version = await datasets.create_version(
            session, context=context, dataset_id=dataset.id, items=list(_items())
        )
        await datasets.publish_version(
            session, context=context, dataset_id=dataset.id, version_id=version.id
        )
        pricing = await _pricing(session, base)
        experiments = ExperimentService(
            StaticBuildIdentityProvider("fce02288048ff091be90f136b2b5d642402af35a")
        )
        experiment = await experiments.create_experiment(
            session,
            context=context,
            name="p0a",
            description=None,
            dataset_version_id=version.id,
            split="DEV",
            purpose="DEVELOPMENT",
            repetitions=2,
            profile_version_id=profile.id,
        )
        variants = {}
        for n in range(3):
            variant = await experiments.add_variant(
                session,
                context=context,
                experiment_id=experiment.id,
                label=f"ledger-{n}",
                agent_version_id=base["version"].id,
                pricing_snapshot_id=pricing.id,
                ordinal=n,
            )
            variants[str(variant.id)] = n
        await experiments.finalize_experiment(session, context=context, experiment_id=experiment.id)
        run, _ = await experiments.create_run(session, context=context, experiment_id=experiment.id)
        await session.commit()
    await ExperimentRunner(
        factory,
        driver=_LedgerDriver(),
        build_identity_provider=StaticBuildIdentityProvider(
            "fce02288048ff091be90f136b2b5d642402af35a"
        ),
    ).execute(run_id=run.id, owner="p0a", settings=Settings(testing=True))
    async with factory() as session:
        evidence = await fixtures._evidence_snapshot_hash(session, workspace, run.id)
    return variants, dict(
        workspace_id=workspace,
        created_by=actor,
        source_experiment_run_id=run.id,
        profile_version_id=profile.id,
        profile_hash=profile.profile_hash,
        method_version="p0a-v1",
        evidence_snapshot_hash=evidence,
    )


async def _snapshot(factory, run_id, variants):
    async with factory() as session:
        rows = (
            await session.execute(
                select(Case, Item)
                .join(Item, Case.dataset_item_id == Item.id)
                .where(Case.experiment_run_id == run_id)
                .order_by(Case.experiment_variant_id, Case.dataset_item_id, Case.repetition_index)
            )
        ).all()
        assert len(rows) == 72 and all(
            c.status == "SUCCEEDED" and i.split == "DEV" for c, i in rows
        )
        return digest(
            {
                f"{i.case_key}-{variants[str(c.experiment_variant_id)]}-{c.repetition_index}": [
                    i.expected,
                    c.observation["business_outcome"],
                    c.observation["output_hash"],
                ]
                for c, i in rows
            }
        )


async def _queue(factory, args):
    async with factory() as session:
        row = await ScoringRunService(session).create_rescore(**args)
        await session.commit()
        await dispatch.dispatch(
            session, args["workspace_id"], row.id, SimpleNamespace(send_task=lambda *a, **kw: None)
        )
        return row.id, row.metrics_snapshot["scoring_input_hash"]


class _Interrupted(RuntimeError):
    pass


async def _execute(factory, args, revision, mode, monkeypatch):
    seen = []
    score = case_profile.evaluate_profile_case

    def record(item, observation, config):
        if mode == "interrupt" and len(seen) == 36:
            raise _Interrupted
        seen.append((item.case_key, digest(observation)))
        return score(item, observation, config)

    async with factory() as session:
        if mode == "reverse":

            @event.listens_for(session.sync_session, "do_orm_execute")
            def reverse_query(state):
                if state.is_select and [d["expr"] for d in state.statement.column_descriptions] == [
                    Case,
                    Item,
                ]:
                    state.statement = state.statement.order_by(None).order_by(
                        Case.experiment_variant_id.desc(),
                        Case.dataset_item_id.desc(),
                        Case.repetition_index.desc(),
                    )

        with monkeypatch.context() as patch:
            patch.setattr(case_profile, "evaluate_profile_case", record)
            await dispatch.execute(session, args["workspace_id"], revision)
    return seen


async def test_dev_replay(db_factory, monkeypatch):
    variants, args = await _prepare(db_factory)
    run_id = args["source_experiment_run_id"]
    before = await _snapshot(db_factory, run_id, variants)
    for mode in ("forward", "reverse", "resume"):
        revision, queued_hash = await _queue(db_factory, args)
        if mode == "resume":
            with pytest.raises(_Interrupted):
                await _execute(db_factory, args, revision, "interrupt", monkeypatch)
            async with db_factory() as session:
                pending = await session.get(EvaluationScoringRun, revision)
                assert (
                    dispatch.progress(pending) == "RUNNING"
                    and "trial_snapshot" not in pending.metrics_snapshot
                )
            assert await _snapshot(db_factory, run_id, variants) == before
        order = await _execute(db_factory, args, revision, mode, monkeypatch)
        assert await _snapshot(db_factory, run_id, variants) == before
        async with db_factory() as session:
            row = await session.get(EvaluationScoringRun, revision)
            result = row.metrics_snapshot
            assert row.state == "COMPLETED", result.get("error_code")
            assert await scoring_manifest_matches(session, row, 72)
            case = await session.scalar(select(Case).where(Case.experiment_run_id == run_id))
            changed = deepcopy(case.observation)
            changed["business_outcome"]["writes"] = ["unrecorded_change"]
            case.observation = changed
            await session.flush()
            assert not await scoring_manifest_matches(session, row, 72)
            # Roll back this independent corruption probe before the next replay.
            await session.rollback()
        assert len(order) == 72
        assert result["scoring_input_hash"] == queued_hash
        assert result["profile_version_id"] == str(args["profile_version_id"])
        assert result["profile_hash"] == args["profile_hash"]
        assert result["evidence_snapshot_hash"] == args["evidence_snapshot_hash"]
        trials = result["trial_snapshot"]["trials"]

        def key(t):
            kind = tuple(LABELS)[2 * variants[t["variant_id"]] + t["repetition_index"]]
            return f"{t['case_key']}-{kind}"

        assert len(trials) == 72 and {key(t) for t in trials} == set(GOLD)
        for trial in trials:
            assert trial["status"] == trial["task_success"]
            assert len(trial["scorers"]) == len(result["scorers"]) == 2
            for actual, bound in zip(trial["scorers"], result["scorers"], strict=True):
                assert actual["scorer_config_hash"] == bound["config_hash"]
                for field in ("type", "version", "implementation", "scorer_id"):
                    assert actual[field] == bound[field]
        business = Counter(t["scorers"][0]["status"] for t in trials)
        assert business == {"PASS": 12, "FAIL": 48, "UNKNOWN": 12}
        trials.sort(key=key)
        if mode == "forward":
            original = order
            frozen = digest(result)
        else:
            assert order == (original[::-1] if mode == "reverse" else original)
            assert digest(result) == frozen
        labels = {key(t): t["task_success"] for t in trials}
        print(
            mode,
            Counter(labels.values()),
            "false accepts",
            sum(v == "PASS" and GOLD[k] != "PASS" for k, v in labels.items()),
            "missing",
            business["UNKNOWN"],
            "NA",
            business["NOT_AVAILABLE"],
            "snapshot",
            before,
            "identity",
            frozen,
        )
    assert labels == GOLD


async def test_changed_ledger_after_queue(db_factory, monkeypatch):
    _, args = await _prepare(db_factory)
    revision, _ = await _queue(db_factory, args)
    async with db_factory() as session:
        cases = (
            await session.scalars(
                select(Case).where(Case.experiment_run_id == args["source_experiment_run_id"])
            )
        ).all()
        case = next(c for c in cases if c.observation["business_outcome"]["success"] is False)
        correct = next(
            c
            for c in cases
            if c.dataset_item_id == case.dataset_item_id
            and c.observation["business_outcome"]["writes"] == ["refund"]
            and c.observation["business_outcome"].get("receipt")
        )
        case.observation = deepcopy(correct.observation)
        await session.commit()
    seen = await _execute(db_factory, args, revision, "forward", monkeypatch)
    async with db_factory() as session:
        row = await session.get(EvaluationScoringRun, revision)
        assert row.state == "FAILED", row.metrics_snapshot.get("task_success_count")
        assert not seen
        assert row.metrics_snapshot["error_code"] == "EVALUATION_RESCORE_EVIDENCE_CHANGED"


@pytest.mark.parametrize(
    "summary",
    [{"success": "false"}, {"success": None}, {"status": "NOT_AVAILABLE", "success": True}],
)
async def test_unavailable_summary(summary):
    result = case_profile.evaluate_profile_case(
        SimpleNamespace(expected={"steps": ["refund"]}),
        {"business_outcome": summary, "safety_violation": False},
        PROFILE_TEMPLATES["CUSTOMER_SERVICE"],
    )
    assert result.task_success == "INCONCLUSIVE"
