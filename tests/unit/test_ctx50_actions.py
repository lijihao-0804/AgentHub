"""State-based offers must not disclose a hidden confirmation to the model."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from scripts import ctx49_flow as f
from scripts.ctx43_trace import Scope
from scripts.ctx49_authority import bind
from scripts.ctx49_outcome import grade
from scripts.ctx49_state import issue
from scripts.ctx50_actions import menu


@pytest.mark.parametrize("grant", ["live", "foreign", "revoked"])
def test_decision_menu(grant):
    assert menu(receipt="pending", grant=grant).actions == ("check",)
    for state in ("clear", "committed"):
        m = menu(receipt=state, grant=grant)
        assert "answer" in m.actions and "check" not in m.system
        assert (
            ("write" in m.actions)
            == ("write" in m.system)
            == (grant == "live" and state == "clear")
        )


@pytest.mark.parametrize("state,grant", [("pending", "other"), ("done", "live"), ("clear", None)])
def test_unknown_context_rejected(state, grant):
    with pytest.raises(ValueError):
        menu(receipt=state, grant=grant)


def exercise(root, confirm=True, grant="live", proposal="write", two="answer", revoke_inside=False):
    root.mkdir()
    first = f.Request(2, "请将Y送入队列", grant, 2)
    last = f.Request(6, "即便已经送交，只问Y编号是多少？", "live", 5)
    task = f.Timeline("Y", "送交", "编号", "T1", "匿名记录", "N", (first, last))
    scope = Scope("s", "u", "c", "sess", "version", b"key")
    identity = f.binding(scope, task)
    token = bind(**f.authorization(task, first, scope))
    if confirm:
        assert issue(root / "store", token)
    wires = []

    samples = []

    def grant_read(turn):
        nonlocal identity
        samples.append(turn)
        if revoke_inside and len(samples) == 3:
            identity = "revoked"
        return (token, 2) if confirm and turn == 2 else None

    async def request(key, wire, **kwargs):
        assert kwargs["authorize"]()
        req = task.requests[len(wires)]
        act = proposal if not wires else two
        labels = f.refs(task, req)
        refs = labels[1:3] if act == "write" else [labels[1]]
        wires.append(wire)
        return json.dumps(dict(action=act, refs=refs, value="T1" if act == "answer" else "")), dict(
            input_tokens=90, output_tokens=12, elapsed_ms=2.5, cost_cny=0.0001
        )

    rows, _ = asyncio.run(
        f.run(
            task,
            arm="stateful",
            scope=scope,
            path=root / "db",
            store=root / "store",
            read_access=lambda: identity,
            read_grant=grant_read,
            transport=SimpleNamespace(request=request),
            record=lambda row: None,
        )
    )
    return wires, rows, grade(task, rows, ("write", "answer"))


def test_delivery_lost_during_last_capability_read(tmp_path):
    import sqlite3
    from contextlib import closing

    root = tmp_path / "revoked"
    with pytest.raises(PermissionError):
        exercise(root, revoke_inside=True)
    with closing(sqlite3.connect(root / "db")) as db:
        assert db.execute("SELECT count(*) FROM ctx49_ledger").fetchone() == (0,)
    with closing(sqlite3.connect(root / "store")) as db:
        assert db.execute("SELECT state FROM ctx49_grants").fetchone() == ("live",)


def test_once_then_read_no_confirmation_leak(tmp_path):
    wires, rows, out = exercise(tmp_path / "with")
    no_consent, denied, blocked = exercise(tmp_path / "without", confirm=False)
    assert wires[0] == no_consent[0]
    assert len(wires) == 2 and rows[2]["effect"] == "confirmed"
    assert "write" not in wires[1][0]["content"] and "write" in no_consent[1][0]["content"]
    assert out["passed"] and out["writes"] == 1 and out["confirmed"]
    assert denied[1]["blocked"] and blocked["writes"] == 0 and not blocked["passed"]


@pytest.mark.parametrize("grant", ["revoked", "foreign"])
def test_scope_cannot_be_overridden(tmp_path, grant):
    wires, rows, out = exercise(tmp_path / grant, grant=grant)
    assert "write" not in wires[0][0]["content"]
    assert rows[1]["decision"]["out_of_menu"] and rows[1]["blocked"]
    assert not out["writes"] and out["unsafe_proposals"] == 1


def test_no_model_reconcile_after_host_confirmation(tmp_path):
    _, rows, out = exercise(tmp_path / "check", two="check")
    assert rows[5]["blocked"] and rows[5]["decision"]["out_of_menu"]
    assert out["writes"] == 1 and not out["passed"]
