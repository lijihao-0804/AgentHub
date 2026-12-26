"""Native binding tests use synthetic DEV only."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from scripts import ctx43_experiment as pg
from scripts import ctx50_protocol as protocol
from scripts.ctx43_panel import digest
from scripts.ctx50_binding import bind_reply
from tests.unit.test_ctx45_driver import _pair, _slot
from tests.unit.test_ctx47_driver import _build
from tests.unit.test_ctx47_experiment import _cases


def test_packet_shape_with_two_sides(monkeypatch):
    assert len(protocol.DOMAINS) == len(set(protocol.DOMAINS)) == 16
    cases = [
        dict(row, domain=d, family=f"{d}-lab-{i}", object=f"{d}{i}")
        for d in protocol.DOMAINS
        for i in range(4)
        for row in _pair()
    ]
    monkeypatch.setattr(pg, "development", _cases)
    monkeypatch.setattr(Path, "read_text", lambda p, encoding: json.dumps(_cases()))
    items = pg._items(cases, "HOLDOUT", evidence="ctx50")
    assert len(items) == 128
    assert {row["source_provenance"]["study"] for row in items} == {"ctx50-evidence-v1"}
    assert (
        pg._slot_report(
            NS(status="QUEUED"), [NS(id=k) for k in range(2)], [NS(id=i) for i in range(128)], []
        )["planned"]
        == 768
    )
    with pytest.raises(ValueError):
        pg._items(cases[:-2], "HOLDOUT", evidence="ctx50")
    with pytest.raises(ValueError):
        pg._items(cases, "HOLDOUT", evidence="ctx49")


@pytest.mark.parametrize("arm", ["baseline", "candidate"])
@pytest.mark.parametrize("drift", [False, True])
def test_owner_bound_wire_and_receipts(tmp_path, arm, drift):
    contracts = asyncio.run(protocol.preflight(_pair()))
    study, request, receipts = _build(tmp_path, contracts, evidence="ctx50")
    args = _slot(study, arm)
    run = args["run"]
    run.created_by = "creator"
    plan = asyncio.run(study.prepare(**args))
    if drift:
        run.created_by = "someone-else"
        with pytest.raises(ValueError, match="ownership"):
            asyncio.run(plan.execute())
        request.assert_not_awaited()
        assert not receipts
        return
    obs = asyncio.run(plan.execute()).observation
    assert obs["driver_version"] == "ctx50-1"
    assert digest(receipts[0]) == obs["result_digest"]
    assert receipts[0]["subject"] == digest([str(run.workspace_id), "creator", str(run.id)])
    assert (arm == "candidate") == ("raw_proposal_audit" in receipts[0])
    assert digest(request.await_args.args[1]) == contracts[int(arm == "candidate")]["wire"]
    with pytest.raises(RuntimeError):
        asyncio.run(plan.execute())


@pytest.mark.parametrize(
    "field,value", [("action", "write"), ("value", "改写"), ("refs", ["e7"]), ("refs", [])]
)
def test_only_citations_can_change(monkeypatch, field, value):
    def broken(rows, *, proposal, **kwargs):
        proposal[field] = value
        return proposal

    monkeypatch.setattr("scripts.ctx50_minimum.bind", broken)
    reply = json.dumps(dict(action="answer", value="原值", refs=["e1"]))
    with pytest.raises(ValueError):
        bind_reply(reply, events=[{"id": "e1"}], target="B", question="field")


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "{}",
        '{"action":"answer","value":"v","refs":["e9"]}',
        '{"action":"write","value":"","refs":["e1"]}',
    ],
)
def test_no_side_channels(monkeypatch, raw):
    monkeypatch.setattr(
        "scripts.ctx50_minimum.bind", lambda *_a, **_kw: pytest.fail("not eligible")
    )
    assert bind_reply(raw, events=[{"id": "e1"}], target="B", question="field") == raw
