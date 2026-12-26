"""Synthetic native bindings. No provider client, external database or dataset."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import UUID

import pytest

from scripts import ctx43_driver as driver
from scripts import ctx43_experiment as native
from scripts import ctx47_protocol as old
from scripts import ctx48_protocol as protocol
from scripts import ctx48_reasoning
from scripts.ctx43_panel import digest
from tests.unit.test_ctx45_driver import _pair, _slot
from tests.unit.test_ctx47_driver import _BoundStub, _build
from tests.unit.test_ctx47_experiment import dispatch  # noqa: F401

STUDY = "ctx48"


@pytest.fixture
def contracts():
    return asyncio.run(protocol.preflight(_pair()))


@pytest.fixture
def dev(tmp_path, contracts):
    return _build(tmp_path, contracts, evidence=STUDY)


def test_only_system_message_changes(tmp_path, contracts):
    sent = []
    for index, (arm, strategy, prompt) in enumerate(
        (
            ("baseline", "matched", old.CANDIDATE_PROMPT),
            ("candidate", "composed", ctx48_reasoning.PROMPT),
        )
    ):
        directory = tmp_path / arm
        directory.mkdir()
        study, request, receipts = _build(directory, contracts, evidence=STUDY)
        args = _slot(study, arm)
        meta = args["variant"].variant_metadata
        assert meta["assignment"] == {"1536": strategy}
        assert meta["protocol_hash"] == digest(protocol.METHOD)
        plan = asyncio.run(study.prepare(**args))
        result = asyncio.run(plan.execute())
        assert result.observation["driver_version"] == "ctx48-1"
        assert [r["strategy"] for r in receipts] == [strategy]
        request.assert_awaited_once()
        assert request.await_args.kwargs == {"window": 1536, "reserve": 160}
        messages = request.await_args.args[1]
        assert messages[0] == {"role": "system", "content": prompt}
        assert digest(messages) == contracts[index]["wire"]
        assert digest(messages[1:]) == contracts[index]["context"]
        sent.append(messages)
    assert sent[0][0] != sent[1][0]
    assert sent[0][1:] == sent[1][1:]


@pytest.mark.parametrize("arm", ["baseline", "candidate"])
def test_agent_prompt_cannot_be_swapped(arm):
    prompts = {"baseline": old.CANDIDATE_PROMPT, "candidate": ctx48_reasoning.PROMPT}
    spec = SimpleNamespace(system_prompt=prompts.pop(arm))
    native._evidence_prompt(spec, arm, STUDY)
    spec.system_prompt = next(iter(prompts.values()))
    with pytest.raises(ValueError, match="prompt"):
        native._evidence_prompt(spec, arm, STUDY)


def test_shared_version_rejected_before_publication():
    version = UUID(int=1)
    with pytest.raises(ValueError, match="Distinct instruction"):
        asyncio.run(
            native.create_run(
                None,
                None,
                _pair(),
                baseline_version_id=version,
                candidate_version_id=version,
                pricing_snapshot_id=UUID(int=2),
                build_sha="a" * 40,
                method_hash=digest(protocol.METHOD),
                evidence=STUDY,
            )
        )


@pytest.mark.parametrize("duplicate", ["agent_version_id", "resolved_spec_hash"])
def test_historical_read_rejects_collapsed_arms(dev, duplicate):
    study, _, _ = dev
    left, right = [_slot(study, arm)["variant"] for arm in ("baseline", "candidate")]
    for i, variant in enumerate((left, right), 1):
        variant.agent_version_id = UUID(int=i)
        variant.resolved_spec_hash = digest(str(i))
    setattr(right, duplicate, getattr(left, duplicate))
    work = SimpleNamespace(scalars=AsyncMock(return_value=[left, right]))
    run = _slot(study, "baseline")["run"]
    with pytest.raises(ValueError, match="distinct instructions"):
        asyncio.run(native._audit(work, run, "DEV", study.method_hash))


@pytest.mark.parametrize("field", ["context", "wire", "size", "prefix", "window"])
def test_pair_contract_is_more_than_a_wire_hash(dev, contracts, field):
    study, _, _ = dev
    rows = [
        native._row(row, i, "DEV", study.layouts[row["family"]], evidence=STUDY)
        for i, row in enumerate(study.rows)
    ]
    assert native._contracts_hash(contracts, rows, STUDY) == digest(contracts)
    contracts[1][field] = {
        "context": digest("different evidence"),
        "wire": contracts[0]["wire"],
        "size": contracts[1]["size"] + 1,
        "prefix": digest("other"),
        "window": 1537,
    }[field]
    with pytest.raises(ValueError, match="preflight"):
        native._contracts_hash(contracts, rows, STUDY)


@pytest.mark.parametrize(
    "part,field,value",
    [
        ("run", "workspace_id", "other"),
        ("variant", "workspace_id", "other"),
        ("item", "workspace_id", "other"),
        ("case_identity", "workspace_id", "other"),
        ("case_identity", "generation", 2),
        ("case_identity", "repetition_index", True),
        ("item", "ordinal", False),
        ("item", "dataset_version_id", "other"),
        ("variant", "label", "baseline"),
    ],
)
def test_slot_binding(dev, part, field, value):
    study, request, receipts = dev
    args = _slot(study, "candidate")
    setattr(args[part], field, value)
    with pytest.raises(ValueError):
        asyncio.run(study.prepare(**args))
    request.assert_not_awaited()
    assert not receipts


@pytest.mark.parametrize("change", ["tenant", "prompt", "wire", "transport", "method"])
def test_invalidated_plan_cannot_redispatch_same_slot(dev, monkeypatch, change):
    study, request, receipts = dev
    args = _slot(study, "candidate")
    plan = asyncio.run(study.prepare(**args))
    sibling = asyncio.run(study.prepare(**args))
    replacement = AsyncMock()
    with monkeypatch.context() as patch:
        if change == "tenant":
            patch.setattr(args["run"], "workspace_id", "other")
        elif change == "prompt":
            patch.setitem(study.prompts, "candidate", old.CANDIDATE_PROMPT)
        elif change == "wire":
            patch.setitem(study.contracts[1], "wire", study.contracts[0]["wire"])
        elif change == "transport":
            patch.setattr(study, "transport", SimpleNamespace(request=replacement))
        else:
            patch.setitem(protocol.METHOD, "policy", "changed")
        with pytest.raises(ValueError):
            asyncio.run(plan.execute())
    assert study.failed
    for prepared in (plan, sibling):
        with pytest.raises(RuntimeError, match="reconcile"):
            asyncio.run(prepared.execute())
    request.assert_not_awaited()
    replacement.assert_not_awaited()
    assert not receipts


def test_lost_response_never_sends_twice(dev):
    study, request, receipts = dev
    args = _slot(study, "baseline")
    plan = asyncio.run(study.prepare(**args))
    request.side_effect = TimeoutError("synthetic loss")
    with pytest.raises(TimeoutError):
        asyncio.run(plan.execute())
    with pytest.raises(RuntimeError, match="reconcile"):
        asyncio.run(plan.execute())
    request.assert_awaited_once()
    assert study.failed and not receipts


def test_fabricated_tenant_binding_rechecked_before_call(tmp_path, contracts, monkeypatch):
    monkeypatch.setattr(driver, "ContextTransport", _BoundStub)
    study, request, receipts = _build(tmp_path, contracts, evidence=STUDY, factory=_BoundStub)
    args = _slot(study, "candidate")
    # Simulate the provider gate only. All inputs come from the synthetic DEV pair.
    args["run"].split = "HOLDOUT"
    args["run"].evidence_level = "REAL_PROVIDER"
    layout = study.layouts[study.rows[0]["family"]]
    monkeypatch.setattr(
        driver, "trial_kwargs", Mock(return_value=dict(layout, strategy="composed"))
    )
    verify = study.transport.verify_trial
    verify.side_effect = [True, 1]
    plan = asyncio.run(study.prepare(**args))
    with pytest.raises(ValueError, match="provider"):
        asyncio.run(plan.execute())
    assert verify.call_args_list == [call("w"), call("w")]
    request.assert_not_awaited()
    assert study.failed and not receipts


@pytest.mark.parametrize("change", ["key", "role", "prompt", "reserve", "window", "context"])
def test_matching_digest_does_not_authorize_wrong_request(dev, change):
    study, request, _ = dev
    messages = [
        {"role": "system", "content": study.prompts["candidate"]},
        {"role": "user", "content": "合成记录"},
    ]
    if change == "role":
        messages[1]["role"] = "assistant"
    if change == "prompt":
        messages[0]["content"] = study.prompts["baseline"]
    bound = dict(study.contracts[1], wire=digest(messages), context=digest(messages[1:]))
    if change == "context":
        bound["context"] = digest("different ordered evidence")
    transport = driver._LinkedRequest(
        study.transport, bound, "answer", prompts=study.prompts, study=STUDY
    )
    with pytest.raises(ValueError):
        asyncio.run(
            transport.request(
                "other" if change == "key" else "answer",
                messages,
                window=1537 if change == "window" else 1536,
                reserve=159 if change == "reserve" else 160,
            )
        )
    request.assert_not_awaited()


def test_legacy_protocol_still_reads_and_dispatches(tmp_path):
    contracts = asyncio.run(old.preflight(_pair()))
    study, request, _ = _build(tmp_path, contracts, evidence="ctx47")
    variants = [_slot(study, arm)["variant"] for arm in ("baseline", "candidate")]
    assert native._studies(variants, None, None) == (False, "ctx47")
    with pytest.raises(ValueError):
        native._studies(variants, None, STUDY)
    for variant in variants:
        variant.agent_version_id = UUID(int=1)
        variant.resolved_spec_hash = digest("shared")
    native._shared_version(variants)
    plan = asyncio.run(study.prepare(**_slot(study, "candidate")))
    assert asyncio.run(plan.execute()).observation["driver_version"] == "ctx47-1"
    assert request.await_args.args[1][0]["content"] == old.CANDIDATE_PROMPT


@pytest.fixture
def approval(dispatch, dev):  # noqa: F811
    """Reuse the fake publication boundary, keeping execute and verify_run live."""
    study, _, _ = dev
    variants = dispatch.service.list_variants.return_value
    for index, (variant, key) in enumerate(
        zip(variants, ("agent_version_id", "candidate_version_id"), strict=True), 1
    ):
        variant.variant_metadata["protocol"] = "ctx48-evidence-v1"
        variant.agent_version_id = UUID(int=index)
        dispatch.report[key] = str(variant.agent_version_id)
    dispatch.report.update(
        evidence=STUDY, contracts_hash=digest(study.contracts), method_hash=study.method_hash
    )
    dispatch.kwargs.update(
        evidence=STUDY, driver=study, method_hash=study.method_hash, approved=dispatch.report.copy()
    )
    return dispatch


def test_approval_revalidates_both_variants_before_dispatch(approval):
    asyncio.run(native.execute(**approval.kwargs))
    service = approval.service
    variants = service.list_variants.return_value
    assert variants[0].agent_version_id != variants[1].agent_version_id
    service.verify_release_variants.assert_awaited_once_with(
        approval.session,
        context=approval.kwargs["context"],
        run=approval.run,
        variant_ids=tuple(v.id for v in variants),
    )
    approval.runner.return_value.execute.assert_awaited_once()


@pytest.mark.parametrize("key", ["agent_version_id", "candidate_version_id"])
@pytest.mark.parametrize("fault", ["missing", "stale", "collapsed", "swapped"])
def test_each_approved_version_is_mandatory_and_ordered(approval, key, fault):
    approved = approval.kwargs["approved"]
    other = "candidate_version_id" if key == "agent_version_id" else "agent_version_id"
    if fault == "missing":
        del approved[key]
    elif fault == "stale":
        approved[key] = str(UUID(int=3))
    elif fault == "collapsed":
        approved[key] = approved[other]
    else:
        approved[key], approved[other] = approved[other], approved[key]
    with pytest.raises(ValueError, match="approved publication"):
        asyncio.run(native.execute(**approval.kwargs))
    approval.service.verify_release_variants.assert_awaited_once()
    approval.runner.assert_not_called()


@pytest.mark.parametrize("indices", [(0,), (1,), (0, 1)])
def test_context_drift_after_approval_even_when_arms_match(approval, indices):
    contracts = approval.kwargs["driver"].contracts
    for i in indices:
        contracts[i]["context"] = digest("substituted context")
    with pytest.raises(ValueError, match="wire contracts"):
        asyncio.run(native.execute(**approval.kwargs))
    approval.runner.assert_not_called()


@pytest.mark.parametrize("fault", ["missing", "tenant", "live_workspace", "revoked"])
def test_approval_cannot_replace_live_authorization(approval, fault):
    args = approval.kwargs
    if fault == "missing":
        args["context"] = None
    elif fault == "tenant":
        args["approved"]["workspace_id"] = str(UUID(int=7))
    elif fault == "live_workspace":
        approval.run.workspace_id = UUID(int=7)
    else:
        approval.service.verify_release_variants.side_effect = PermissionError("revoked")
    with pytest.raises(PermissionError if fault == "revoked" else ValueError):
        asyncio.run(native.execute(**args))
    approval.runner.assert_not_called()
