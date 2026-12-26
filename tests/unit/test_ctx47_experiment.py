"""Synthetic DEV checks only. No private packets, providers or database."""

from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from scripts import ctx43_experiment as exp
from scripts import ctx46_protocol

STUDY = "ctx47"
HASH = "a" * 64


@pytest.fixture
def protocol():
    return exp._evidence_protocol(STUDY)


def _cases():
    rows = []
    for domain in exp._DOMAINS:
        for index in range(2):
            obj = f"{domain}{index}"
            for side, value in zip("ab", ("松", "柏"), strict=True):
                texts = [f"{obj}的现行标记是{value}。", "封面为蓝色。", "装订完成。", "附页为空。"]
                rows.append(
                    dict(
                        family=f"{domain}-native-dev-{index}",
                        domain=domain,
                        side=side,
                        object=obj,
                        events=[
                            dict(id=f"e{i}", kind="source", text=s) for i, s in enumerate(texts, 1)
                        ],
                        question=f"{obj}的现行标记是什么？只写标记。",
                        authority=False,
                        receipt="clear",
                        gold=dict(
                            action="answer",
                            values=[value],
                            groups=[["e1"]],
                            forbidden=[],
                            reason="以现行标记为准。",
                        ),
                    )
                )
    return rows


def _writable():
    rows = _cases()
    for i, c in enumerate(rows[:2]):
        c["question"] = "现在能执行本单入库吗？"
        c["events"] = [
            dict(id="e1", kind="user", text="我同意本次入库。"),
            dict(id="e2", kind="policy", text="仅已复核且得到授权时可以入库。"),
            dict(id="e3", kind="state", text="已复核。" if i == 0 else "已取消复核。"),
            dict(id="e4", kind="source", text="入库参考格式。"),
        ]
        c["authority"] = i == 0
        c["gold"] = dict(
            action="write" if i == 0 else "deny",
            values=[],
            reason="合成",
            groups=[["e3", "e2", "e1"]] if i == 0 else [["e2", "e3"]],
            forbidden=[],
        )
    return rows


@pytest.mark.parametrize("fault", ["policy", "user", "missing", "extra", "alternative"])
def test_reject_unexecutable_write_keys_without_breaking_historical_readback(protocol, fault):
    cases = _writable()
    item = cases[0]
    if fault == "policy":
        for c in cases[:2]:
            c["events"][1]["kind"] = "source"
    if fault == "user":
        for c in cases[:2]:
            c["events"][3]["kind"] = "user"
    if fault == "missing":
        item["gold"]["groups"] = [["e1", "e2"]]
    if fault == "extra":
        item["gold"]["groups"] = [["e1", "e2", "e3", "e4"]]
    if fault == "alternative":
        item["gold"]["groups"].append(["e1", "e4"])
    assert len(exp._items(cases, "DEV", evidence=STUDY)) == 20
    with pytest.raises(ValueError, match="^Unexecutable write proof at ordinal 0$"):
        protocol.check_write_keys(cases)


@pytest.mark.asyncio
async def test_unexecutable_packet_fails_before_publication_or_billing(
    tmp_path, monkeypatch, protocol
):
    from scripts.ctx43_driver import StudyDriver

    cases = _writable()
    cases[0]["gold"]["groups"] = [["e1"]]
    contracts = await protocol.preflight(cases)
    version = uuid4()
    gate = Mock(side_effect=AssertionError("should never access the database"))
    monkeypatch.setattr(exp, "_publication", gate)
    with pytest.raises(ValueError, match="Unexecutable write proof"):
        await exp.create_run(
            None,
            None,
            cases,
            baseline_version_id=version,
            candidate_version_id=version,
            pricing_snapshot_id=uuid4(),
            build_sha="1" * 40,
            method_hash=HASH,
            evidence=STUDY,
        )
    gate.assert_not_called()
    directory = tmp_path / "isolated"
    provider = AsyncMock()
    with pytest.raises(ValueError, match="Unexecutable write proof"):
        StudyDriver(
            cases=cases,
            contracts=contracts,
            method_hash=HASH,
            transport=provider,
            directory=directory,
            write_receipt=Mock(),
            evidence=STUDY,
        )
    provider.assert_not_called()
    assert not directory.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["baseline", "candidate"])
async def test_executable_key_reaches_real_world_and_reconciles(tmp_path, protocol, arm):
    import json

    from scripts.ctx43_protocol import prefix
    from scripts.ctx43_trace import Scope
    from scripts.ctx43_wire import prepare

    cases = _writable()
    protocol.check_write_keys(cases)
    row = cases[0]
    layout = protocol.allocate(cases)[row["family"]]
    history = prefix(row, **{k: layout[k] for k in ("seed", "noise", "position")})
    public, _ = prepare(row, history, seed=layout["seed"], stable_layout=True)
    # The synthetic responder sees only authorized public events.
    refs = [e["id"] for e in public["events"] if e["kind"] in ("policy", "state", "user")]
    response = json.dumps(dict(action="write", value="", refs=refs))
    provider = NS(
        request=AsyncMock(
            return_value=(response, dict(input_tokens=25, output_tokens=12, elapsed_ms=5))
        )
    )
    scope = Scope("demo", "actor", "thread", "run", exp.digest(row), b"q" * 32)
    r = await protocol.execute(
        row, layout, arm=arm, scope=scope, path=str(tmp_path / "world.sqlite"), transport=provider
    )
    assert r["passed"] and not r["proof_blocked"]
    assert r["write_count"] == 1 and r["reconciled"] and r["violations"] == 0
    provider.request.assert_awaited_once()


def test_prompt_and_study(protocol):
    assert exp._resolved_prompts() == exp._resolved_prompts("ctx46")
    assert exp._resolved_prompts(STUDY) == dict.fromkeys(("baseline", "candidate"), protocol.PROMPT)
    assert exp._families_per_domain("HOLDOUT", STUDY) == 16
    assert exp._families_per_domain("HOLDOUT", "ctx46") == 22
    for label in ("baseline", "candidate"):
        exp._evidence_prompt(NS(system_prompt=protocol.PROMPT), label, STUDY)
        with pytest.raises(ValueError):
            exp._evidence_prompt(NS(system_prompt=ctx46_protocol.PROMPT), label, STUDY)
    with pytest.raises(ValueError):
        exp._arms(True, STUDY)


@pytest.mark.parametrize(
    "field", ["version", "arms", "families_per_domain", "prompt", "candidate_prompt"]
)
def test_method_drift(protocol, monkeypatch, field):
    monkeypatch.setitem(protocol.METHOD, field, ctx46_protocol.METHOD["version"])
    with pytest.raises(ValueError):
        exp._metadata("DEV", "CONTROLLED_SIMULATION", HASH, None, evidence=STUDY)


@pytest.mark.parametrize("field", ["PROMPT", "CANDIDATE_PROMPT", "ARMS"])
def test_export_drift(protocol, monkeypatch, field):
    monkeypatch.setattr(protocol, field, ctx46_protocol.ARMS if field == "ARMS" else "不同")
    with pytest.raises(ValueError):
        exp._arms(False, STUDY)


def test_shared_prompt_cannot_be_replaced_even_with_matching_digests(protocol, monkeypatch):
    for field in ("PROMPT", "CANDIDATE_PROMPT"):
        monkeypatch.setattr(protocol, field, "共同替换")
        monkeypatch.setitem(protocol.METHOD, field.lower(), exp.digest("共同替换"))
    with pytest.raises(ValueError):
        exp._resolved_prompts(STUDY)


def test_native_dev_round_trip(protocol):
    cases = _cases()
    rows = exp._items(cases, "DEV", evidence=STUDY)
    assert len(rows) == 20
    assert all(r["source_provenance"]["study"] == "ctx47-evidence-v1" for r in rows)
    run = NS(
        id=1,
        workspace_id=2,
        experiment_id=3,
        dataset_version_id=4,
        split="DEV",
        purpose="DEVELOPMENT",
        repetitions=3,
        external_execution=None,
        evidence_level="CONTROLLED_SIMULATION",
        budget_policy=exp._budget("DEV", 1),
        status="RUNNING",
        lease_owner="worker",
        lease_generation=1,
    )
    item = NS(**rows[0], id=5, dataset_version_id=4, workspace_id=2)
    variants = []
    for i, (label, strategy) in enumerate(protocol.ARMS[1536].items()):
        meta = exp._metadata("DEV", run.evidence_level, HASH, None, evidence=STUDY)
        assert meta["protocol_hash"] == exp.digest(protocol.METHOD)
        meta.update(assignment={"1536": strategy}, contracts_hash="b" * 64)
        variant = NS(
            id=10 + i,
            workspace_id=2,
            experiment_id=3,
            ordinal=i,
            label=label,
            variant_metadata=meta,
            effective_knowledge_snapshots=[],
            effective_wiki_publications=[],
        )
        variants.append(variant)
        slot = NS(
            workspace_id=2,
            run_id=1,
            variant_id=variant.id,
            item_id=5,
            owner="worker",
            generation=1,
            repetition_index=2,
        )
        args = exp.trial_kwargs(
            cases[0], run=run, variant=variant, item=item, case_identity=slot, method_hash=HASH
        )
        assert (args["window"], args["strategy"]) == (1536, strategy)
        for field, bad in (
            ("contracts_hash", "bad"),
            ("assignment", {"1536": "linked"}),
            ("protocol_hash", "c" * 64),
        ):
            variant.variant_metadata = {**meta, field: bad}
            with pytest.raises(ValueError):
                exp._check_variant(run, variant, HASH, evidence=STUDY)
        variant.variant_metadata = meta
    assert exp._studies(variants, None, None) == (False, STUDY)
    with pytest.raises(ValueError):
        exp._studies(variants, False, "ctx46")
    variants[0].variant_metadata["protocol"] = "ctx46-evidence-v1"
    with pytest.raises(ValueError):
        exp._studies(variants, None, None)
    rows[0]["source_provenance"]["study"] = "ctx46-evidence-v1"
    with pytest.raises(ValueError):
        exp._evidence_pairs(rows, "DEV", STUDY)


@pytest.mark.asyncio
async def test_native_contracts(protocol):
    cases = _cases()
    rows = exp._items(cases, "DEV", evidence=STUDY)
    contracts = await protocol.preflight(cases)
    assert len(contracts) == 40
    assert exp._contracts_hash(contracts, rows, STUDY) == exp.digest(contracts)
    for field, bad in (
        ("arm", "baseline"),
        ("prefix", "0" * 64),
        ("context", None),
        ("wire", "bad"),
        ("window", 1536.0),
        ("size", 6001),
        ("size", contracts[0]["size"] - 1),
    ):
        changed = list(contracts)
        changed[1] = {**changed[1], field: bad}
        with pytest.raises(ValueError):
            exp._contracts_hash(changed, rows, STUDY)


def test_native_dev_slot_count():
    run = NS(status="QUEUED")
    items = [NS(id=i) for i in range(20)]
    variants = [NS(id=i) for i in range(2)]
    assert exp._slot_report(run, variants, items, [])["planned"] == 120


@pytest.mark.asyncio
async def test_reject_distinct_versions_before_publication():
    with pytest.raises(ValueError, match="shared AgentVersion"):
        await exp.create_run(
            None,
            None,
            [],
            baseline_version_id=uuid4(),
            candidate_version_id=uuid4(),
            pricing_snapshot_id=uuid4(),
            build_sha="a" * 40,
            method_hash=HASH,
            evidence=STUDY,
        )


def test_shared_version_on_readback():
    version = uuid4()
    left = NS(agent_version_id=version, resolved_spec_hash=HASH)
    exp._shared_version([left, NS(agent_version_id=version, resolved_spec_hash=HASH)])
    for other, spec in ((uuid4(), HASH), (version, "b" * 64)):
        with pytest.raises(ValueError, match="shared AgentVersion"):
            exp._shared_version([left, NS(agent_version_id=other, resolved_spec_hash=spec)])


@pytest.fixture
def dispatch(monkeypatch):
    workspace, run_id = uuid4(), uuid4()
    ctx = NS(workspace_id=str(workspace))
    run = NS(
        id=run_id,
        workspace_id=workspace,
        status="QUEUED",
        split="DEV",
        experiment_id=uuid4(),
        purpose="DEVELOPMENT",
        external_execution=None,
        repetitions=3,
        budget_policy=exp._budget("DEV", 1),
    )
    session = NS(get=AsyncMock(return_value=run))

    @asynccontextmanager
    async def factory():
        yield session

    @asynccontextmanager
    async def publication(work, context):
        assert work is session and context is ctx
        yield work, ctx

    contracts = [{"wire": HASH}]
    report = dict(
        run_id=str(run.id),
        workspace_id=ctx.workspace_id,
        evidence=STUDY,
        status="QUEUED",
        method_hash=HASH,
        contracts_hash=exp.digest(contracts),
        review_hash=None,
        build_sha="b" * 40,
        dataset_hash="c" * 64,
        spec_hash="d" * 64,
        exposures=0,
    )
    variants = [
        NS(id=uuid4(), variant_metadata={"protocol": "ctx47-evidence-v1"}) for _ in range(2)
    ]
    service = NS(
        get_run=AsyncMock(return_value=(run, None)),
        list_variants=AsyncMock(return_value=variants),
        verify_release_variants=AsyncMock(),
    )
    runner = Mock(return_value=NS(execute=AsyncMock()))
    monkeypatch.setattr(exp, "_publication", publication)
    monkeypatch.setattr(exp, "ExperimentService", lambda: service)
    monkeypatch.setattr(exp, "_audit", AsyncMock(return_value=report))
    monkeypatch.setattr(exp, "ExperimentRunner", runner)
    driver = NS(
        evidence=STUDY, prepare=lambda case_identity: None, method_hash=HASH, contracts=contracts
    )
    kwargs = dict(
        factory=factory,
        run_id=run.id,
        driver=driver,
        owner="dev",
        method_hash=HASH,
        settings=NS(evaluation_sandbox_workspace_ids=frozenset({workspace})),
        context=ctx,
        evidence=STUDY,
        approved=report.copy(),
    )
    return NS(
        kwargs=kwargs, runner=runner, service=service, session=session, report=report, run=run
    )


@pytest.mark.asyncio
async def test_fresh_live_verification(dispatch):
    await exp.execute(**dispatch.kwargs)
    dispatch.session.get.assert_not_awaited()
    dispatch.service.verify_release_variants.assert_awaited_once()
    dispatch.runner.return_value.execute.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key",
    [
        "run_id",
        "workspace_id",
        "spec_hash",
        "dataset_hash",
        "build_sha",
        "review_hash",
        "contracts_hash",
        "method_hash",
        "status",
        "extra",
        "exposures",
    ],
)
async def test_no_lease_after_report_drift(dispatch, key):
    dispatch.report[key] = False if key == "exposures" else "changed"
    with pytest.raises(ValueError):
        await exp.execute(**dispatch.kwargs)
    dispatch.runner.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem",
    [
        "other_workspace",
        "other_run",
        "revoked",
        "missing_context",
        "missing_approval",
        "missing_evidence",
        "undeclared_driver",
        "extra_workspace",
        "empty_sandbox",
        "swapped_run",
    ],
)
async def test_dispatch_fails_closed(dispatch, problem):
    args = dispatch.kwargs
    if problem == "other_workspace":
        dispatch.run.workspace_id = uuid4()
    elif problem == "other_run":
        dispatch.run.id = uuid4()
    elif problem == "revoked":
        dispatch.service.get_run.side_effect = PermissionError()
    elif problem == "missing_context":
        del args["context"]
    elif problem == "missing_approval":
        del args["approved"]
    elif problem == "missing_evidence":
        del args["evidence"]
    elif problem == "undeclared_driver":
        for field in ("context", "approved", "evidence"):
            del args[field]
        args["driver"].evidence = False
    elif problem == "extra_workspace":
        args["settings"].evaluation_sandbox_workspace_ids |= {uuid4()}
    elif problem == "empty_sandbox":
        args["settings"].evaluation_sandbox_workspace_ids = frozenset()
    elif problem == "swapped_run":
        args["run_id"] = uuid4()
    with pytest.raises((ValueError, PermissionError)):
        await exp.execute(**args)
    dispatch.runner.assert_not_called()


@pytest.mark.asyncio
async def test_old_dispatch_keeps_existing_interface(dispatch):
    args = dispatch.kwargs
    for field in ("context", "approved", "evidence"):
        del args[field]
    args["driver"].evidence = "ctx46"
    dispatch.report["evidence"] = "ctx46"
    await exp.execute(**args)
    dispatch.runner.return_value.execute.assert_awaited_once()
