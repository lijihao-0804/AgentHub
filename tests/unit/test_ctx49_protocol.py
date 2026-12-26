"""Synthetic CTX49 native bindings. No external DB, corpus or provider."""

import asyncio
import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from scripts import ctx43_experiment as pg
from scripts import ctx49_protocol as protocol
from scripts import ctx49_retrieval as retrieval
from scripts.ctx43_panel import digest
from scripts.ctx48_ablation import STRICT_PROMPT
from tests.unit.test_ctx45_driver import _pair, _slot
from tests.unit.test_ctx47_driver import _build
from tests.unit.test_ctx47_experiment import _cases, dispatch  # noqa: F401

STUDY = "ctx49"
TAG = "ctx49-evidence-v1"
ARMS = {"baseline": "explicit", "candidate": "pathwise"}
DEV = ("education", "ledger", "memory", "refund", "research")
FORMAL = (
    "agronomy",
    "archive",
    "insurance",
    "laboratory",
    "logistics",
    "marine",
    "museum",
    "patent",
)


def _formal():
    return [
        dict(row, domain=domain, family=f"{domain}-synthetic-{i}", object=f"{domain}{i}")
        for domain in FORMAL
        for i in range(12)
        for row in _pair()
    ]


@pytest.mark.parametrize(
    "split,domains,pairs,planned",
    [
        ("DEV", DEV, 2, 120),
        ("HOLDOUT", FORMAL, 12, 1152),
    ],
)
def test_published_shape_and_readback(monkeypatch, split, domains, pairs, planned):
    assert tuple(pg._domains(split, STUDY)) == domains
    assert pg._families_per_domain(split, STUDY) == pairs
    assert protocol.METHOD["domains"] == list(FORMAL)
    cases = _cases() if split == "DEV" else _formal()

    # Keep both public overlap checks active using synthetic DEV material only.
    def read(path, encoding):
        assert path.name == "context_conflicts_v2.json" and encoding == "utf-8"
        return json.dumps(_cases())

    with monkeypatch.context() as patch:
        patch.setattr(pg, "development", _cases)
        patch.setattr(Path, "read_text", read)
        rows = pg._items(cases, split, evidence=STUDY)
    sources = [row["source_provenance"] for row in rows]
    assert all(s["study"] == TAG for s in sources)
    assert Counter(s["domain_hash"] for s in sources) == dict.fromkeys(
        map(digest, domains), 2 * pairs
    )
    assert Counter(s["family_id"] for s in sources).most_common()[-1][1] == 2
    items = [NS(id=i) for i in range(len(rows))]
    variants = [NS(id=i) for i in range(2)]
    assert pg._slot_report(NS(status="QUEUED"), variants, items, [])["planned"] == planned
    with pytest.raises(ValueError):
        pg._items(cases[:-2], split, evidence=STUDY)
    for key, value in (
        ("study", "ctx48-evidence-v1"),
        ("domain_hash", digest("unreviewed")),
        ("side", sources[1]["side"]),
        ("layout", dict(sources[0]["layout"], window=1536.0)),
    ):
        with monkeypatch.context() as patch:
            patch.setitem(sources[0], key, value)
            with pytest.raises(ValueError):
                pg._evidence_pairs(rows, split, STUDY)


def test_shared_strict_prompt_and_distinct_strategies(monkeypatch):
    assert pg._arms(False, STUDY) == {1536: ARMS}
    assert pg._resolved_prompts(STUDY) == dict.fromkeys(ARMS, STRICT_PROMPT)
    for arm in ARMS:
        pg._evidence_prompt(NS(system_prompt=STRICT_PROMPT), arm, STUDY)
        with pytest.raises(ValueError):
            pg._evidence_prompt(NS(system_prompt=pg._resolved_prompts("ctx48")[arm]), arm, STUDY)
    for field in ("PROMPT", "CANDIDATE_PROMPT"):
        monkeypatch.setattr(protocol, field, "替换")
        monkeypatch.setitem(protocol.METHOD, field.lower(), digest("替换"))
    with pytest.raises(ValueError):
        pg._resolved_prompts(STUDY)


@pytest.mark.parametrize(
    "field,bad",
    [
        ("version", "ctx48-1"),
        ("arms", {"1536": dict(ARMS, candidate="expanded")}),
        ("families_per_domain", 16),
        ("families_per_domain", 12.0),
        ("prompt", digest("old")),
        ("candidate_prompt", digest("other")),
    ],
)
def test_reject_method_drift(monkeypatch, field, bad):
    monkeypatch.setitem(protocol.METHOD, field, bad)
    with pytest.raises(ValueError):
        pg._metadata("DEV", "CONTROLLED_SIMULATION", digest("method"), None, evidence=STUDY)


def test_distinct_versions_fail_before_publication():
    with pytest.raises(ValueError, match="shared AgentVersion"):
        asyncio.run(
            pg.create_run(
                None,
                None,
                _cases(),
                baseline_version_id=uuid4(),
                candidate_version_id=uuid4(),
                pricing_snapshot_id=uuid4(),
                build_sha="a" * 40,
                method_hash=digest("m"),
                evidence=STUDY,
            )
        )


@pytest.fixture
def dev(tmp_path):
    return _build(tmp_path, asyncio.run(protocol.preflight(_pair())), evidence=STUDY)


@pytest.mark.parametrize("field", ["agent_version_id", "resolved_spec_hash"])
def test_historical_variants_must_share_version_and_spec(dev, field):
    study, _, _ = dev
    slots = [_slot(study, arm) for arm in ARMS]
    variants = [slot["variant"] for slot in slots]
    assert pg._studies(variants, None, None) == (False, STUDY)
    version = uuid4()
    for variant in variants:
        variant.agent_version_id = version
        variant.resolved_spec_hash = digest("shared")
    pg._shared_version(variants)
    setattr(variants[1], field, uuid4() if field == "agent_version_id" else digest("drift"))
    work = NS(scalars=AsyncMock(return_value=variants))
    with pytest.raises(ValueError, match="shared AgentVersion"):
        asyncio.run(pg._audit(work, slots[0]["run"], "DEV", study.method_hash))


def test_contract_allows_only_consistent_expansion():
    cases = _cases()
    rows = pg._items(cases, "DEV", evidence=STUDY)
    contracts = asyncio.run(protocol.preflight(cases))
    assert len(contracts) == 40
    assert pg._contracts_hash(contracts, rows, STUDY) == digest(contracts)
    base = contracts[0]
    same = dict(base, arm="candidate")
    extra = dict(same, wire=digest("w"), context=digest("c"), size=base["size"] + 1)
    for valid in (same, extra):
        bound = [base, valid, *contracts[2:]]
        assert pg._contracts_hash(bound, rows, STUDY) == digest(bound)
    for key, value in (
        ("arm", "baseline"),
        ("window", 1536.0),
        ("prefix", digest("wrong")),
        ("size", 6001),
        ("size", base["size"] - 1),
        ("context", None),
        ("wire", base["wire"]),
        ("context", base["context"]),
        ("size", base["size"]),
    ):
        with pytest.raises(ValueError, match="preflight"):
            pg._contracts_hash([base, dict(extra, **{key: value}), *contracts[2:]], rows, STUDY)


def test_native_driver_wire_and_receipt(tmp_path):
    contracts = asyncio.run(protocol.preflight(_pair()))
    sent = []
    for index, (arm, strategy) in enumerate(ARMS.items()):
        directory = tmp_path / arm
        directory.mkdir()
        study, request, receipts = _build(directory, contracts, evidence=STUDY)
        slot = _slot(study, arm)
        meta = slot["variant"].variant_metadata
        assert meta["protocol"] == TAG
        assert meta["assignment"] == {"1536": strategy}
        assert meta["protocol_hash"] == digest(protocol.METHOD)
        assert meta["contracts_hash"] == digest(contracts)
        plan = asyncio.run(study.prepare(**slot))
        observed = asyncio.run(plan.execute()).observation
        assert observed["driver_version"] == "ctx49-1"
        assert observed["result_digest"] == digest(receipts[0])
        assert [(r["arm"], r["strategy"]) for r in receipts] == [(arm, strategy)]
        with pytest.raises(RuntimeError, match="reconcile"):
            asyncio.run(plan.execute())
        request.assert_awaited_once()
        assert request.await_args.kwargs == {"window": 1536, "reserve": 160}
        messages = request.await_args.args[1]
        assert messages[0] == {"role": "system", "content": STRICT_PROMPT}
        assert digest(messages) == contracts[index]["wire"]
        assert digest(messages[1:]) == contracts[index]["context"]
        sent.append(messages)
    left, right = sent
    assert left[-1] == right[-1]
    assert len(left) <= len(right) <= len(left) + 3
    stream = iter(right[1:-1])
    assert all(message in stream for message in left[1:-1])


@pytest.mark.parametrize("fault", ["drop", "reverse", "rewrite", "duplicate"])
def test_preflight_rejects_invalid_projection(monkeypatch, fault):
    def broken(events, kept, **kwargs):
        assert kept
        if fault == "drop":
            return kept[1:]
        if fault == "reverse":
            return kept[::-1]
        if fault == "rewrite":
            kept[0]["text"] += "改"
            return kept
        return [*kept, kept[-1]]

    monkeypatch.setattr(retrieval, "expand", broken)
    with pytest.raises(ValueError, match="authorized projection"):
        asyncio.run(protocol.preflight(_pair()))


@pytest.mark.parametrize("fault", ["prompt", "context", "method", "tenant", "strategy"])
def test_drift_after_prepare_blocks_both_plans(monkeypatch, dev, fault):
    study, request, receipts = dev
    slot = _slot(study, "candidate")
    plans = [asyncio.run(study.prepare(**slot)) for _ in range(2)]
    if fault == "prompt":
        monkeypatch.setitem(study.prompts, "candidate", "changed")
    elif fault == "context":
        monkeypatch.setitem(study.contracts[1], "context", digest("changed"))
    elif fault == "method":
        monkeypatch.setitem(protocol.METHOD, "policy", "changed")
    elif fault == "tenant":
        slot["run"].workspace_id = "other"
    else:
        slot["variant"].variant_metadata["assignment"] = {"1536": "explicit"}
    with pytest.raises(ValueError):
        asyncio.run(plans[0].execute())
    with pytest.raises(RuntimeError, match="reconcile"):
        asyncio.run(plans[1].execute())
    request.assert_not_awaited()
    assert study.failed and not receipts


@pytest.mark.parametrize("fault", [None, "version", "contract", "revoked", "downgrade"])
def test_dispatch_rechecks_approved_publication(dispatch, dev, fault):  # noqa: F811
    study, request, _ = dev
    for variant in dispatch.service.list_variants.return_value:
        variant.variant_metadata["protocol"] = TAG
    dispatch.report.update(
        evidence=STUDY,
        agent_version_id=str(uuid4()),
        method_hash=study.method_hash,
        contracts_hash=digest(study.contracts),
    )
    args = dispatch.kwargs
    args.update(driver=study, evidence=STUDY, approved=dispatch.report.copy())
    if fault == "version":
        args["approved"]["agent_version_id"] = str(uuid4())
    elif fault == "contract":
        study.contracts[1]["context"] = digest("changed")
    elif fault == "revoked":
        dispatch.service.verify_release_variants.side_effect = PermissionError()
    elif fault == "downgrade":
        args["evidence"] = "ctx46"
    if fault is None:
        asyncio.run(pg.execute(**args))
        dispatch.service.verify_release_variants.assert_awaited_once()
        dispatch.runner.return_value.execute.assert_awaited_once()
    else:
        with pytest.raises(PermissionError if fault == "revoked" else ValueError):
            asyncio.run(pg.execute(**args))
        dispatch.runner.assert_not_called()
    request.assert_not_awaited()


def test_assignment_mismatch_before_prepare(dev):
    study, request, receipts = dev
    slot = _slot(study, "candidate")
    slot["variant"].variant_metadata["assignment"] = {"1536": "explicit"}
    with pytest.raises(ValueError):
        asyncio.run(study.prepare(**slot))
    request.assert_not_awaited()
    assert not receipts
