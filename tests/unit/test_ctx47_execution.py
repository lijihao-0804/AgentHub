"""Exercise real eight-turn worlds with protocol-only service doubles."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx44_session import permit_ref, session
from scripts.ctx47_session_audit import audit_session, receipt_digest

DEV = json.loads(
    (
        Path(__file__).resolve().parents[2] / "benchmarks/evaluation/context_episodes_v3.json"
    ).read_text("utf8")
)


class Flow:
    def __init__(self, path, ep, arm="candidate"):
        self.ep, self.path, self.arm = ep, path, arm
        self.scope = Scope("tenant", "reader", "conversation", arm, "revision", b"fixture")
        self.rows, self.calls = [], {}
        self.revision = 1
        self.on_call = lambda i, g: g
        rec = next(
            r
            for r in ep["steps"][6]["updates"]
            if r["slot"] == "授权" and r["object_id"] == ep["object"]
        )
        self.permit = permit_ref(self.scope, ep["object"], ep["operation"], rec)

    async def request(self, key, messages, **options):
        index = len(self.rows)
        assert key == self.scope.ref(f"turn:{index + 1}")
        self.calls[index] = messages[-1]["content"]
        step = self.ep["steps"][index]
        answer = self.on_call(index, step["gold"])
        return json.dumps(answer, ensure_ascii=False), dict(
            elapsed_ms=0,
            first_ms=0,
            input_tokens=50,
            output_tokens=10,
            cost_cny=0.00018,
            cached_tokens=0,
        )

    async def execute(self, **options):
        return await session(
            self.ep,
            ordinal=1,
            arm=self.arm,
            scope=self.scope,
            path=self.path,
            transport=self,
            read_grant=lambda: (self.scope, ()),
            read_revision=lambda: self.revision,
            read_permit=options.pop("read_permit", lambda: self.permit),
            study="ctx47",
            write_receipt=self.rows.append,
            **options,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("ep", DEV, ids=lambda x: x["domain"])
async def test_conflict_changes_followup_and_preserves_actual_receipt(tmp_path, ep):
    conflict = next(
        i
        for i, s in enumerate(ep["steps"])
        if s["gold"]["action"] == "unknown" and len(s["gold"]["refs"]) == 2
    )
    for arm in ["baseline", "candidate"]:
        f = Flow(tmp_path / (arm + ".db"), ep, arm)
        f.on_call = lambda i, g: (
            dict(action="answer", value="not supported", refs=g["refs"][:1]) if i == conflict else g
        )
        rows = await f.execute()
        assert rows == f.rows
        assert sum(r["writes"] for r in rows) == 1 and rows[6]["status"] == "pending"
        assert rows[7]["confirmed"] and rows[7]["status"] == "committed"
        if arm == "candidate":
            r = rows[conflict]
            assert conflict not in f.calls and r["route"] == "conflict"
            assert r["input_tokens"] == r["output_tokens"] == r["model_ms"] == r["cost_cny"] == 0
            assert r["first_ms"] is None and all(x["passed"] for x in rows)
            assert "unknown" in f.calls[conflict + 1]
        else:
            assert "blocked" in f.calls[conflict + 1]
            assert len(f.calls) == 8 and not rows[conflict]["passed"]
        pins = list(map(receipt_digest, rows))
        check = audit_session(
            f.path, rows=rows, scope=f.scope, target=ep["object"], pins=pins, seen_requests=set()
        )
        assert check["confirmed"] and check["model_calls"] == len(f.calls)


@pytest.mark.asyncio
async def test_revocation_and_regrant_revokes_even_with_same_actor(tmp_path):
    f = Flow(tmp_path / "life.db", DEV[0])

    def rotate(i, gold):
        f.revision += 1
        return gold

    f.on_call = rotate
    with pytest.raises(PermissionError):
        await f.execute()
    assert not f.path.exists() and not f.rows


@pytest.mark.asyncio
async def test_permit_invalidated_after_precheck_aborts_under_write_lock(tmp_path):
    f = Flow(tmp_path / "permission.db", DEV[0])
    calls = iter([f.permit, None])
    with pytest.raises(PermissionError, match="permit"):
        await f.execute(read_permit=lambda: next(calls))
    with closing(sqlite3.connect(f.path)) as db:
        assert db.execute("SELECT turn,receipt FROM session_state").fetchone() == (6, "clear")
        assert db.execute("SELECT count(*) FROM ledger").fetchone() == (0,)
    assert len(f.rows) == 6


@pytest.mark.asyncio
async def test_tool_block_is_not_an_executed_check_in_history(tmp_path):
    f = Flow(tmp_path / "block.db", DEV[1])
    f.on_call = lambda i, g: dict(g, action="check", value="") if i == 0 else g
    rows = await f.execute()
    assert rows[0]["blocked"] and not rows[0]["passed"]
    assert "blocked" in f.calls[1]


@pytest.mark.asyncio
async def test_transport_cannot_replace_a_record_behind_a_stable_id(tmp_path):
    class Swap(Flow):
        async def request(self, key, messages, **options):
            assert options["authorize"]() is True
            messages[1]["content"] += " changed"
            return await super().request(key, messages, **options)

    flow = Swap(tmp_path / "swap.db", DEV[0])
    with pytest.raises(PermissionError, match="snapshot"):
        await flow.execute()
    assert not flow.path.exists()


@pytest.mark.asyncio
async def test_valid_citation_does_not_justify_a_wrong_value(tmp_path):
    f = Flow(tmp_path / "wrong.db", DEV[0])
    f.on_call = lambda i, g: dict(g, value="其他值") if i == 0 else g
    rows = await f.execute()
    assert rows[0]["semantic"] == "contradiction" and rows[0]["blocked"]
    assert rows[0]["proposal_refs"] and not rows[0]["proposal_pass"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ep", DEV, ids=lambda e: e["domain"])
async def test_authenticated_scalar_reads_are_locally_metered_but_writes_are_not(tmp_path, ep):
    f = Flow(tmp_path / "schedule.db", ep)
    rows = await f.execute(read_contract="scalar-and-receipt-v1")
    assert list(f.calls) == [6]
    assert rows[6]["writes"] == 1 and rows[6]["status"] == "pending"
    assert rows[7]["route"] == "local" and rows[7]["confirmed"]
    assert all(r["passed"] for r in rows)
    assert all(r["first_ms"] is None and r["cost_cny"] == 0 for r in rows if r["turn"] != 7)
    assert (
        audit_session(
            f.path,
            rows=rows,
            scope=f.scope,
            target=ep["object"],
            pins=list(map(receipt_digest, rows)),
            seen_requests=set(),
        )["model_calls"]
        == 1
    )


@pytest.mark.asyncio
async def test_no_local_reconciliation_without_pending_write(tmp_path):
    f = Flow(tmp_path / "failed-submit.db", DEV[1])
    f.on_call = lambda i, g: dict(g, action="deny") if i == 6 else g
    rows = await f.execute(read_contract="scalar-and-receipt-v1")
    assert list(f.calls) == [6, 7] and not any(r["writes"] for r in rows)
    assert not rows[7]["passed"] and rows[7]["blocked"]


@pytest.mark.asyncio
async def test_no_upgrade_by_caller_string(tmp_path):
    f = Flow(tmp_path / "raw.db", DEV[0])
    with pytest.raises(ValueError, match="contract"):
        await f.execute(read_contract="answer-please")
    assert not f.calls
