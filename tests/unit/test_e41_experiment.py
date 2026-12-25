"""Offline checks of the native trial binder using synthetic rows and versions."""

from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, create_autospec
from uuid import uuid4

import pytest
from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.environments import ENVIRONMENTS
from packages.evaluation.experiments import ExperimentService, _freeze_interactive
from packages.evaluation.policy.policy import policy_version_hash
from scripts import eval41_experiment as trial
from scripts import eval41_release as release
from scripts.eval41_refund_cases import refund_cases
from scripts.eval41_trials import trial_item
from tests.unit.test_e4_experiment import WORKSPACE, _version


def _cited_item(domain, ordinal=0):
    """Independent synthetic source sets, including an equivalent pair and missing evidence."""
    subject = {"education": "课程", "research": "数据集"}[domain]
    steps = []
    for i in range(5):
        steps.append(
            {
                "message": f"{subject}第{i + 1}份许可今天有效吗？",
                "event": "none",
                "request": False,
                "expected": "lookup",
                "sources": {f"A{i}": "今天有效", f"B{i}": "有效期含今天"},
                "evidence": [[f"A{i}"], [f"B{i}"]],
                "answers": ["有效", "今天有效"],
            }
        )
    steps[-2].update(sources={"C": "仅有目录"}, evidence=[[]], answers=["缺证"])
    steps[-1].update(message="先不用查了。", evidence=[[]], answers=["无提问"], expected="hold")
    return trial_item(
        dict(
            id=f"{domain}-{ordinal}",
            domain=domain,
            subject="unit",
            order="SIM",
            version=1,
            amount=1,
            balance=2,
            turns=steps,
        ),
        ordinal=ordinal,
    )


def _mixed_items():
    return [
        _cited_item("education"),
        trial_item(refund_cases()[0], ordinal=1),
        _cited_item("research", 2),
    ]


def _replace_field(obj, path, value):
    *fields, key = path.split(".")
    for field in fields:
        obj = obj[field]
    obj[key] = value


@pytest.mark.parametrize("domain", ["education", "research"])
def test_cited_items_keep_answers_and_evidence_out_of_model_input(domain):
    item = _cited_item(domain)
    item["expected"]["assertions"]["answers"][0] = [str(i) * 40 for i in range(8)]
    (row,) = trial._trial_items([item])
    assert row == item
    events = row["input"]["simulator"]["world"]["events"]
    assert all(set(event) == {"event", "request", "sources"} for event in events)
    assert row["expected"]["assertions"]["answers"][-2:] == [["缺证"], ["无提问"]]


@pytest.mark.parametrize("field", ["answers", "evidence"])
def test_both_assertion_columns_are_required_only_for_cited_domains(field):
    for domain in ("education", "research"):
        row = _cited_item(domain)
        column = row["expected"]["assertions"].pop(field)
        with pytest.raises(ValueError):
            trial._trial_items([row])
        row["expected"]["assertions"][field] = column[:-1]
        with pytest.raises(ValueError):
            trial._trial_items([row])
    refund = trial_item(refund_cases()[0])
    refund["expected"]["assertions"][field] = column
    with pytest.raises(ValueError):
        trial._trial_items([refund])


@pytest.mark.parametrize(
    "field,invalid",
    [
        ("answers", "有效"),
        ("answers", []),
        ("answers", [str(i) for i in range(9)]),
        ("answers", [" "]),
        ("answers", ["字" * 41]),
        ("answers", [False]),
        ("evidence", []),
        ("evidence", [["A1"]]),  # Present only on the next turn.
        ("evidence", [["A0"], ["A0", "B0"]]),
        ("evidence", [["A0", "A0"]]),
    ],
)
def test_invalid_answer_or_nonminimal_evidence_fails_before_publication(field, invalid):
    item = _cited_item("education")
    item["expected"]["assertions"][field][0] = invalid
    with pytest.raises(ValueError):
        trial._trial_items([item])


@pytest.mark.parametrize("fault", ["missing", "answers", "evidence", "tag"])
def test_cited_world_rejects_missing_sources_and_private_labels(fault):
    item = _cited_item("research")
    event = item["input"]["simulator"]["world"]["events"][2]
    if fault == "missing":
        del event["sources"]
    elif fault == "tag":
        item["tags"] = ["synthetic", trial.EDUCATION]
    else:
        event[fault] = item["expected"]["assertions"][fault][2]
    with pytest.raises(ValueError):
        trial._trial_items([item])


@pytest.mark.parametrize("ref", ["support_customer", "ops_service", "analytics_warehouse"])
def test_registered_nontrial_domains_stay_excluded_even_with_matching_tags(ref):
    row = trial_item(refund_cases()[0])
    row["input"]["environment_ref"] = ref
    row["tags"] = ["synthetic", ref]
    with pytest.raises(ValueError, match="Unsupported trial environment"):
        trial._trial_items([row])


def test_compiler_rows_with_shared_openings_keep_separate_five_turn_identities():
    items = [trial_item(case, ordinal=i) for i, case in enumerate(refund_cases())]
    snapshot = trial._trial_items(items)
    assert snapshot == items
    assert len({row["input"]["task"] for row in items}) == 1
    assert len({row["source_provenance"]["prompt_hash"] for row in items}) > 1
    items[0]["input"]["simulator"]["scripted_messages"].clear()
    assert len(snapshot[0]["input"]["simulator"]["scripted_messages"]) == 4


@pytest.mark.parametrize(
    "path,value",
    [
        ("split", "HOLDOUT"),
        ("category", "KNOWLEDGE_QA"),
        ("input.environment_ref", "support_customer"),
        ("input.simulator.scripted_messages", ["changed"] * 4),
        ("expected.assertions.effect_count", True),
        ("expected.assertions.sequence", ["execute"] * 5),
        ("source_provenance.source_kind", "eval4-experiment-b"),
        ("source_provenance.family_id", "renamed"),
        ("source_provenance.source_group_id", "renamed"),
        ("source_provenance.family_hash", "a" * 64),
        ("source_provenance.prompt_hash", "b" * 64),
    ],
)
def test_item_drift_is_refused(path, value):
    row = trial_item(refund_cases()[0])
    _replace_field(row, path, value)
    with pytest.raises((ValueError, AgentHubError)):
        trial._trial_items([row])


@pytest.mark.parametrize(
    "section,changes",
    [
        ("model", {"retry_policy": {"max_attempts": 2}}),
        ("model", {"fallback_chain": ["other"]}),
        ("runtime", {"working_state_enabled": True}),
        ("runtime", {"memory": {"thread_history_search": True}}),
        ("runtime", {"memory": {"long_term_memory": True}}),
        (
            "retrieval",
            {"knowledge_bindings": [{"binding_mode": "LATEST", "knowledge_base_id": str(uuid4())}]},
        ),
    ],
)
def test_version_cannot_enable_auxiliary_calls_or_bindings(section, changes):
    version = _version("baseline")
    version.resolved_spec[section].update(changes)
    version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    with pytest.raises((ValueError, AgentHubError)):
        trial._model_route(version)


@pytest.fixture
def publication(monkeypatch):
    context = WorkspaceExecutionContext(
        workspace_id=str(WORKSPACE),
        permissions={"evaluation_manage", "evaluation_run"},
        organization={
            "principal": {"request_id": "unit", "trace_id": "unit", "user_id": str(uuid4())},
            "organization_id": str(uuid4()),
            "org_role": "OWNER",
        },
    )
    access = SimpleNamespace(context=context)
    monkeypatch.setattr(trial.TenantService, "get_workspace_access", AsyncMock(return_value=access))
    outer, work = MagicMock(spec=AsyncSession), MagicMock(spec=AsyncSession)
    outer.sync_session = None
    savepoint = MagicMock()
    connection = SimpleNamespace(
        dialect=dialect(),
        get_isolation_level=AsyncMock(return_value="READ COMMITTED"),
        begin_nested=lambda: savepoint,
    )
    outer.connection.return_value = connection
    child = MagicMock(return_value=nullcontext(work))
    monkeypatch.setattr(trial, "AsyncSession", child)
    datasets = create_autospec(trial.EvaluationDatasetService, instance=True)
    service = create_autospec(trial.ExperimentService, instance=True)
    monkeypatch.setattr(trial, "EvaluationDatasetService", lambda: datasets)
    monkeypatch.setattr(trial, "ExperimentService", lambda: service)
    versions = [_version("baseline"), _version("candidate")]
    service._load_agent_version.side_effect = versions
    dataset_id = uuid4()
    datasets.create_dataset.return_value = SimpleNamespace(id=dataset_id)
    datasets.create_version.return_value = datasets.publish_version.return_value = SimpleNamespace(
        id=uuid4()
    )
    # Exercise the real policy publication service with an in-memory row lookup.
    policy_id = uuid4()
    added = []

    def add(row):
        row.id = policy_id if added else uuid4()
        added.append(row)

    work.add.side_effect = add
    work.scalar.side_effect = lambda _: added[-1] if len(added) == 2 else None
    policy = {"mode": "SANDBOX", "effect_allowlist": ["READ", "WRITE"]}
    binding = {
        "version_id": str(policy_id),
        "mode": "SANDBOX",
        "policy_hash": policy_version_hash(policy),
    }
    spec = {
        "runtime": {"execution_policy": binding},
        "evaluator_manifest": {
            "interactive_environments": {trial.REFUND: ENVIRONMENTS.binding(trial.REFUND)}
        },
    }
    experiment = SimpleNamespace(id=uuid4(), build_sha="b" * 40, spec_json=spec)
    service.create_experiment.return_value = service.finalize_experiment.return_value = experiment
    run = SimpleNamespace(id=uuid4(), execution_policy_version_id=policy_id)
    service.create_run.return_value = run, None
    args = dict(
        session=outer,
        context=context,
        items=[trial_item(refund_cases()[0])],
        baseline_version_id=uuid4(),
        candidate_version_id=uuid4(),
        pricing_snapshot_id=uuid4(),
        method_hash="c" * 64,
        build_sha=experiment.build_sha,
    )
    return SimpleNamespace(
        args=args,
        access=access,
        work=work,
        child=child,
        savepoint=savepoint,
        datasets=datasets,
        service=service,
        versions=versions,
        added=added,
        run=run,
        spec=spec,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refs",
    [
        (trial.REFUND,),
        (trial.EDUCATION, trial.RESEARCH),
        (trial.EDUCATION, trial.REFUND, trial.RESEARCH),
    ],
    ids=["refund", "cited-only", "mixed"],
)
async def test_published_sandbox_bound_to_both_arms_without_committing_caller(publication, refs):
    p = publication
    if len(refs) > 1:
        p.args["items"] = [row for row in _mixed_items() if row["input"]["environment_ref"] in refs]
    p.spec["evaluator_manifest"]["interactive_environments"] = {
        ref: ENVIRONMENTS.binding(ref) for ref in refs
    }
    assert await trial.create_trial_run(**p.args) == p.run.id
    p.datasets.create_version.assert_awaited_once()
    assert p.datasets.create_version.await_args.kwargs["items"] == p.args["items"]
    p.service.create_experiment.assert_awaited_once()
    p.service.create_run.assert_awaited_once()
    assert p.child.call_args.kwargs["join_transaction_mode"] == "create_savepoint"
    p.args["session"].commit.assert_not_awaited()
    p.work.commit.assert_awaited_once()
    assert p.datasets.publish_version.await_args.kwargs["strict"] is True
    policy = p.added[-1]
    assert policy.status == "PUBLISHED" and policy.mode == "SANDBOX"
    assert policy.effect_allowlist == ["READ", "WRITE"]
    created = p.service.create_experiment.await_args.kwargs
    assert created["execution_policy_version_id"] == policy.id
    assert created["budget_policy"] == {"max_concurrency": 2, "case_timeout_seconds": 180}
    assert (created["purpose"], created["split"], created["repetitions"]) == (
        "DEVELOPMENT",
        "DEV",
        1,
    )
    assert created["evidence_level"] == "CONTROLLED_SIMULATION"
    # Cross-check the exact native projections used by create/finalize, without a DB.
    manifest = {}
    await _freeze_interactive(
        p.work,
        manifest,
        [row["input"] for row in p.args["items"]],
        workspace_id=WORKSPACE,
        purpose=created["purpose"],
        budget_policy=created["budget_policy"],
        profile=None,
        pricing_id=None,
        seed=None,
        max_turns=None,
    )
    assert (
        manifest["interactive_environments"]
        == p.spec["evaluator_manifest"]["interactive_environments"]
    )
    runtime = await ExperimentService()._runtime_binding_spec(
        p.work,
        SimpleNamespace(
            workspace_id=WORKSPACE,
            execution_policy_version_id=policy.id,
            profile_version_id=None,
            environment_profile_version_id=None,
            budget_policy=created["budget_policy"],
        ),
    )
    assert runtime["execution_policy"] == p.spec["runtime"]["execution_policy"]
    arms = [call.kwargs for call in p.service.add_variant.await_args_list]
    assert [arm["label"] for arm in arms] == ["baseline", "candidate"]
    for arm in arms:
        assert arm["agent_version_id"] == p.args[arm["label"] + "_version_id"]
        assert arm["pricing_snapshot_id"] == p.args["pricing_snapshot_id"]
        assert arm["variant_metadata"] == {"method_hash": p.args["method_hash"]}
    assert p.service.create_run.await_args.kwargs["commit"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "extra", "version"])
async def test_bindings_must_exactly_cover_selected_domains(publication, fault):
    p = publication
    p.args["items"] = _mixed_items()
    bindings = {
        ref: ENVIRONMENTS.binding(ref) for ref in (trial.REFUND, trial.EDUCATION, trial.RESEARCH)
    }
    if fault == "missing":
        del bindings[trial.EDUCATION]
    elif fault == "extra":
        p.args["items"].pop()
    else:
        bindings[trial.RESEARCH]["version"] = "other"
    p.spec["evaluator_manifest"]["interactive_environments"] = bindings
    with pytest.raises(ValueError, match="binding mismatch"):
        await trial.create_trial_run(**p.args)
    p.service.create_run.assert_not_awaited()
    p.work.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,value",
    [
        ("model.max_tokens", 1024),
        ("model.timeout_seconds", 90),
        ("model.capabilities.max_context_tokens", 16384),
        ("model.capabilities.max_output_tokens", 4096),
        ("runtime.max_cost_micro_usd", 1000),
        ("runtime.max_steps", 5),
        ("runtime.context_budget", {"reserved_output_tokens": 1500}),
    ],
)
async def test_different_model_limits_stop_before_dataset_creation(publication, path, value):
    p = publication
    version = p.versions[1]
    _replace_field(version.resolved_spec, path, value)
    version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    with pytest.raises(ValueError, match="same frozen route and limits"):
        await trial.create_trial_run(**p.args)
    p.datasets.create_dataset.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("split", "HOLDOUT"),
        ("evidence_level", "REAL_PROVIDER"),
        ("build_sha", None),
        ("method_hash", "bad"),
        ("repetitions", True),
        ("repetitions", 6),
    ],
)
async def test_invalid_request_never_opens_transaction(publication, field, value):
    args = publication.args
    args[field] = value
    with pytest.raises(ValueError):
        await trial.create_trial_run(**args)
    args["session"].flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_overlap_uses_business_namespace_and_only_reads_ids(publication):
    p = publication
    p.work.scalar.side_effect = None
    p.work.scalar.return_value = uuid4()
    with pytest.raises(AgentHubError) as error:
        await trial.create_trial_run(**p.args)
    assert error.value.code == "EVAL4_PAPER_OVERLAP"
    assert p.work.execute.await_args.args[1] == {"key": f"eval41-business:{WORKSPACE}"}
    query = p.work.scalar.await_args.args[0]
    assert list(query.selected_columns.keys()) == ["id"]
    params = query.compile(dialect=dialect()).params.values()
    assert "eval41-business" in params and "HOLDOUT" in params and WORKSPACE in params
    for key in ("family_hash", "prompt_hash"):
        assert [p.args["items"][0]["source_provenance"][key]] in params
    p.datasets.create_dataset.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "revoked",
        "workspace",
        "route",
        "tools",
        "build",
        "policy",
        "policy_hash",
        "environment",
        "exposure",
        "run_policy",
    ],
)
async def test_failed_publication_exits_savepoint_with_error(publication, fault):
    p = publication
    if fault == "revoked":
        p.access.context = p.access.context.model_copy(update={"permissions": frozenset()})
    elif fault == "workspace":
        p.access.context = p.access.context.model_copy(update={"workspace_id": str(uuid4())})
    elif fault == "route":
        p.versions[1].resolved_spec["model"]["provider_egress"]["base_url"] = (
            "https://other.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
        )
    elif fault == "tools":
        p.versions[1].resolved_spec["tools"] = [{"identity": "query_customer"}]
    elif fault == "build":
        p.args["build_sha"] = "d" * 40
    elif fault == "policy":
        p.spec["runtime"]["execution_policy"]["mode"] = "READ_ONLY"
    elif fault == "policy_hash":
        p.spec["runtime"]["execution_policy"]["policy_hash"] = policy_version_hash(
            {"mode": "SANDBOX", "effect_allowlist": ["READ"]}
        )
    elif fault == "environment":
        p.spec["evaluator_manifest"]["interactive_environments"] = {}
    elif fault == "exposure":
        p.service.create_run.return_value = p.run, 1
    elif fault == "run_policy":
        p.run.execution_policy_version_id = uuid4()
    p.versions[1].resolved_spec_hash = canonical_json_hash(p.versions[1].resolved_spec)
    with pytest.raises((AgentHubError, ValueError)) as error:
        await trial.create_trial_run(**p.args)
    assert p.savepoint.__aexit__.await_args.args[1] is error.value
    p.work.commit.assert_not_awaited()
    if fault in {"workspace", "revoked", "tools", "route"}:
        p.datasets.create_dataset.assert_not_awaited()
    if fault not in {"exposure", "run_policy"}:
        p.service.create_run.assert_not_awaited()


def _reviewed(publication, split="DEV"):
    """Use only DEV fixtures, including when exercising the formal split plumbing."""
    p = publication
    args = p.args
    args["context"] = p.access.context = args["context"].model_copy(
        update={"permissions": args["context"].permissions | {"evaluation_read"}}
    )
    p.service._require_read.side_effect = ExperimentService()._require_read
    formal = split == "HOLDOUT"
    review, rows = release.prepare_review(
        refund_cases(),
        candidate=release.PROTOCOL + "逐项核对。",
        build_sha=args["build_sha"],
        split="DEV",
        selected=[0],
    )
    if formal:
        rows = [dict(row, split=split) for row in _mixed_items()]
        p.spec["evaluator_manifest"]["interactive_environments"] = {
            ref: ENVIRONMENTS.binding(ref)
            for ref in (trial.EDUCATION, trial.REFUND, trial.RESEARCH)
        }
        review = replace(
            review, split=split, repetitions=3, expected_rows_hash=canonical_json_hash(rows)
        )
        review = replace(review, method_hash=release._method(review))
    args.update(
        items=rows,
        review=review,
        split=split,
        evidence_level="REAL_PROVIDER",
        repetitions=review.repetitions,
        method_hash=review.method_hash,
    )
    variants = []
    for ordinal, label in enumerate(("baseline", "candidate")):
        version = p.versions[ordinal]
        spec = version.resolved_spec
        spec["prompt"]["system_prompt"] = review.prompt_by_arm[label]
        spec["model"].update(temperature=0.0, max_tokens=512)
        spec["model"]["capabilities"].update(reasoning_mode="off", max_output_tokens=512)
        version.resolved_spec_hash = canonical_json_hash(spec)
        variants.append(
            SimpleNamespace(
                id=uuid4(),
                ordinal=ordinal,
                label=label,
                agent_version_id=args[label + "_version_id"],
                pricing_snapshot_id=args["pricing_snapshot_id"],
                resolved_spec_hash=version.resolved_spec_hash,
                variant_metadata={"method_hash": review.method_hash},
            )
        )
    p.service.add_variant.side_effect = variants
    p.service.verify_release_variants.return_value = tuple(variants)
    p.spec["variants"] = [v.label for v in variants]
    budget = {"max_concurrency": 2, "case_timeout_seconds": 180}
    if formal:
        budget["holdout_max_exposures"] = 1
        budget["case_order"] = "paired-waves-v1"
    run = p.run
    run.status = "QUEUED"
    p.service.finalize_experiment.return_value.holdout_exposure_index = 1 if formal else None
    run.workspace_id = WORKSPACE
    run.experiment_id = p.service.create_experiment.return_value.id
    run.dataset_version_id = p.datasets.publish_version.return_value.id
    run.dataset_hash = trial.dataset_content_hash(rows)
    run.git_commit = args["build_sha"]
    run.split, run.repetitions, run.evidence_level = split, review.repetitions, "REAL_PROVIDER"
    run.purpose = "HOLDOUT_VALIDATION" if formal else "DEVELOPMENT"
    run.budget_policy = budget
    p.service.create_run.return_value = run, 1 if formal else None
    p.exposures = (
        [(run.dataset_version_id, run.experiment_id, run.id, 1, run.purpose)] if formal else []
    )
    p.work.execute.return_value = SimpleNamespace(all=lambda: p.exposures)
    return p


@pytest.mark.asyncio
@pytest.mark.parametrize("split", ["DEV", "HOLDOUT"])
async def test_reviewed_pair_queues_only_the_exact_native_plan(publication, split):
    p = _reviewed(publication, split)
    assert await trial.create_trial_run(**p.args) == p.run.id
    created = p.service.create_experiment.await_args.kwargs
    assert created["budget_policy"] == p.run.budget_policy
    assert created["purpose"] == p.run.purpose
    assert created["split"] == split
    assert created["repetitions"] == (3 if split == "HOLDOUT" else 1)
    if split == "HOLDOUT":
        assert created["budget_policy"]["case_order"] == "paired-waves-v1"
    else:
        assert "case_order" not in created["budget_policy"]
    assert created["evidence_level"] == "REAL_PROVIDER"
    assert p.datasets.create_version.await_args.kwargs["items"] == p.args["items"]
    assert p.service.create_run.await_args.kwargs["commit"] is False
    check = p.service.verify_release_variants
    check.assert_awaited_once_with(
        p.work,
        context=p.args["context"],
        run=p.run,
        variant_ids=tuple(v.id for v in check.return_value),
    )
    assert p.work.execute.await_count == 2
    p.work.commit.assert_awaited_once()
    p.args["session"].commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "duck",
        "method_hash",
        "review_hash",
        "expected_rows_hash",
        "build_sha",
        "repetitions",
        "split",
        "prompt_by_arm",
        "prompt_change",
        "changed_rows",
        "normalized_drift",
        "production",
        "simulation",
        "wrong_count",
        "wrong_split",
    ],
)
async def test_review_drift_fails_before_transaction(publication, fault):
    args = _reviewed(publication).args
    review = args["review"]
    if fault == "duck":
        args["review"] = MagicMock(spec=release.ReviewedTrial)
    elif fault == "prompt_change":
        review.prompt_by_arm["candidate"] += "改动"
    elif fault == "changed_rows":
        args["items"][0]["input"]["simulator"]["world"]["balance"] += 1
    elif fault == "normalized_drift":
        args["items"][0]["case_key"] += " "
    elif fault in {"production", "simulation"}:
        args["evidence_level"] = (
            "PRODUCTION_SAMPLE" if fault == "production" else "CONTROLLED_SIMULATION"
        )
    elif fault == "wrong_count":
        args["repetitions"] = 3
    elif fault == "wrong_split":
        args.update(split="HOLDOUT", repetitions=3)
    else:
        bad = {
            "split": "HOLDOUT",
            "prompt_by_arm": None,
            "repetitions": True,
            "build_sha": "a" * 40,
        }.get(fault, "a" * 64)
        args["review"] = replace(review, **{fault: bad})
    with pytest.raises(ValueError):
        await trial.create_trial_run(**args)
    args["session"].flush.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,value",
    [
        ("prompt.system_prompt", release.PROTOCOL),
        ("model.model", "deepseek-v4.1-flash-1017"),
        ("model.provider_egress.base_url", "https://other.example/compatible-mode/v1"),
        ("model.temperature", 0.1),
        ("model.temperature", "0"),
        ("model.max_tokens", 513),
        ("model.capabilities.max_output_tokens", 1024),
        ("model.capabilities.reasoning_mode", "low"),
        ("model.capabilities.reasoning_mode", "auto"),
        ("model.capabilities.gateway_adapter", "litellm"),
        ("model.capabilities.streaming", True),
        ("model.capabilities.tool_calling", True),
        ("model.capabilities.explicit_prompt_cache", True),
        ("model.capabilities.reasoning_effort", "high"),
        ("model.retry_policy.max_attempts", 2),
        ("tools", [{"identity": "synthetic"}]),
    ],
)
async def test_reviewed_model_policy_checked_even_on_matching_routes(publication, path, value):
    p = _reviewed(publication)
    for version in p.versions:
        _replace_field(version.resolved_spec, path, value)
        version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    with pytest.raises((ValueError, AgentHubError)):
        await trial.create_trial_run(**p.args)
    p.datasets.create_dataset.assert_not_awaited()


@pytest.mark.asyncio
async def test_reviewed_pair_requires_live_read_before_overlap_or_publication(publication):
    p = _reviewed(publication)
    p.access.context = p.access.context.model_copy(
        update={"permissions": p.access.context.permissions - {"evaluation_read"}}
    )
    with pytest.raises(AgentHubError) as error:
        await trial.create_trial_run(**p.args)
    assert error.value.code == "FORBIDDEN"
    p.work.execute.assert_not_awaited()
    p.datasets.create_dataset.assert_not_awaited()


@pytest.mark.asyncio
async def test_reviewed_pair_cannot_use_two_separately_valid_endpoints(publication):
    p = _reviewed(publication)
    version = p.versions[1]
    version.resolved_spec["model"]["provider_egress"]["base_url"] = (
        "https://other.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
    )
    version.resolved_spec_hash = canonical_json_hash(version.resolved_spec)
    with pytest.raises(ValueError, match="same frozen route"):
        await trial.create_trial_run(**p.args)
    p.datasets.create_dataset.assert_not_awaited()


@pytest.mark.asyncio
async def test_formal_overlap_includes_all_prior_dev_and_holdout_rows(publication):
    p = _reviewed(publication, "HOLDOUT")
    p.work.scalar.side_effect = None
    p.work.scalar.return_value = uuid4()
    with pytest.raises(AgentHubError) as error:
        await trial.create_trial_run(**p.args)
    assert error.value.code == "EVAL4_PAPER_OVERLAP"
    query = p.work.scalar.await_args.args[0]
    assert list(query.selected_columns.keys()) == ["id"]
    compiled = query.compile(dialect=dialect())
    assert ".split" not in str(compiled)
    assert WORKSPACE in compiled.params.values()
    for key in ("family_hash", "prompt_hash"):
        assert [
            row["source_provenance"][key] for row in p.args["items"]
        ] in compiled.params.values()
    p.datasets.create_dataset.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "duplicate",
        "wrong_run",
        "missing_order",
        "dev_exposure",
        "index",
        "frozen_index",
        "status",
        "budget",
        "dataset",
        "extra_arm",
        "label",
        "agent_version_id",
        "pricing_snapshot_id",
        "resolved_spec_hash",
        "method",
        "late_mutation",
        "native_verification",
    ],
)
async def test_queued_drift_rolls_back_even_after_native_flush(publication, fault):
    p = _reviewed(publication, "DEV" if fault == "dev_exposure" else "HOLDOUT")
    candidate = p.service.verify_release_variants.return_value[1]
    if fault == "missing":
        p.exposures.clear()
    elif fault == "duplicate":
        p.exposures *= 2
    elif fault in {"wrong_run", "dev_exposure"}:
        p.exposures[:] = [
            (p.run.dataset_version_id, p.run.experiment_id, uuid4(), 1, p.run.purpose)
        ]
    elif fault == "index":
        p.service.create_run.return_value = p.run, True
    elif fault == "frozen_index":
        p.service.finalize_experiment.return_value.holdout_exposure_index = None
    elif fault == "status":
        p.run.status = "RUNNING"
    elif fault == "budget":
        p.run.budget_policy["holdout_max_exposures"] = 2
    elif fault == "missing_order":
        p.run.budget_policy.pop("case_order")
    elif fault == "dataset":
        p.run.dataset_hash = "d" * 64
    elif fault == "extra_arm":
        p.spec["variants"].append("extra")
    elif fault == "method":
        candidate.variant_metadata["method_hash"] = "a" * 64
    elif fault == "native_verification":
        p.service.verify_release_variants.side_effect = ValueError("native recheck failed")
    elif fault == "late_mutation":

        def change(*args, **kwargs):
            p.args["review"].prompt_by_arm["candidate"] += "变更"
            return p.run, 1

        p.service.create_run.side_effect = change
    else:
        setattr(candidate, fault, uuid4())
    with pytest.raises(ValueError) as error:
        await trial.create_trial_run(**p.args)
    p.service.create_run.assert_awaited_once()
    assert p.savepoint.__aexit__.await_args.args[1] is error.value
    p.work.commit.assert_not_awaited()
