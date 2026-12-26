"""Public synthetic worlds only. Exercise the real eight-turn SQLite writer."""

from dataclasses import replace
from hashlib import sha256

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx44_session_state import play
from scripts.ctx45_long_reconcile import ReconciliationError, verify_episode
from scripts.ctx47_session_audit import audit_session, receipt_digest

SCOPE = Scope("ws", "alice", "thread", "run", "snapshot", b"synthetic")
TARGET = "sample"


@pytest.fixture
def world(tmp_path):
    path = tmp_path / "synthetic.sqlite"
    rows = []
    for t in range(1, 9):
        action = {7: "write", 8: "check"}.get(t, "answer")
        result = play(
            str(path),
            scope=SCOPE,
            target=TARGET,
            turn=t,
            proposed=action,
            admitted=True,
            total_turns=8,
        )
        route = {2: "conflict", 8: "local"}.get(t, "model")
        calls = int(route == "model")
        rows.append(
            dict(
                ordinal=0,
                domain="memory",
                arm="candidate",
                rep=0,
                turn=t,
                route=route,
                action=action,
                rejected=False,
                reachable=True,
                minimal=True,
                available=True,
                wire=SCOPE.ref(f"wire:{t}"),
                request_hash=sha256(SCOPE.ref(f"turn:{t}").encode()).hexdigest(),
                input_tokens=10 * calls,
                output_tokens=calls,
                cached_tokens=0,
                cost_cny=0.01 * calls,
                model_ms=4 * calls,
                first_ms=2 if calls else None,
                elapsed_ms=6,
                **result,
            )
        )
    return path, rows


def check(world, scope=SCOPE, target=TARGET):
    return verify_episode(world[0], rows=world[1], scope=scope, target=target, study="ctx47")


@pytest.mark.parametrize("arm", ["baseline", "candidate"])
def test_real_ledger(world, arm):
    path, rows = world
    for row in rows:
        row["arm"] = arm
    before = path.read_bytes()
    assert check(world)["confirmed"]
    assert path.read_bytes() == before


@pytest.mark.parametrize("field", ["actor", "workspace", "thread", "run", "snapshot"])
def test_other_owner(world, field):
    with pytest.raises(ReconciliationError, match="binding_mismatch"):
        check(world, replace(SCOPE, **{field: "other"}))


def test_unbound_or_other_target(world):
    with pytest.raises(ReconciliationError):
        check(world, None, None)
    with pytest.raises(ReconciliationError):
        check(world, target="other")


@pytest.mark.parametrize("index", [1, 7])
@pytest.mark.parametrize(
    "key,value",
    [
        ("route", "cached"),
        ("input_tokens", 1),
        ("output_tokens", False),
        ("cached_tokens", 1),
        ("cost_cny", 0.001),
        ("cost_cny", False),
        ("model_ms", 2),
        ("first_ms", 1),
        ("request_hash", "a" * 64),
        ("wire", replace(SCOPE, actor="other").ref("wire")),
    ],
)
def test_unpaid(world, index, key, value):
    world[1][index][key] = value
    with pytest.raises(ReconciliationError):
        check(world)


@pytest.mark.parametrize(
    "key,value",
    [
        ("route", "local"),
        ("cost_cny", 0),
        ("cost_cny", float("nan")),
        ("cost_cny", float("inf")),
        ("input_tokens", 0),
        ("output_tokens", True),
        ("cached_tokens", 11),
        ("arm", "projection"),
    ],
)
def test_bad_model(world, key, value):
    world[1][0][key] = value
    with pytest.raises(ReconciliationError):
        check(world)


def test_duplicate_free_request(world):
    rows = world[1]
    rows[-1]["request_hash"] = rows[1]["request_hash"]
    with pytest.raises(ReconciliationError, match="request_mismatch"):
        check(world)


def test_admission(world):
    path, rows = world
    seen = set()
    kwargs = dict(
        rows=rows,
        scope=SCOPE,
        target=TARGET,
        seen_requests=seen,
        pins=list(map(receipt_digest, rows)),
    )
    for row in rows:
        row["arm"] = "baseline"
    with pytest.raises(ReconciliationError, match="receipt_mismatch"):
        audit_session(path, **kwargs)
    for row in rows:
        row["arm"] = "candidate"
    rows[-1]["route"] = "conflict"
    with pytest.raises(ReconciliationError, match="receipt_mismatch"):
        audit_session(path, **kwargs)
    assert not seen
    rows[-1]["route"] = "local"
    assert audit_session(path, **kwargs)["model_calls"] == 6
    assert len(seen) == 8
    with pytest.raises(ReconciliationError, match="duplicate_request"):
        audit_session(path, **kwargs)
