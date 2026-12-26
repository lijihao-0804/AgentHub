"""Public synthetic telemetry only."""

import json
from itertools import product

import pytest
from scripts.ctx47_comparison import _index, summarize

from scripts import ctx45_long_metrics as legacy

DOMAINS = ("refund", "research", "education", "memory", "ledger")


@pytest.fixture
def rows():
    result = []
    for q, rep, t, arm in product(range(40), range(3), range(1, 9), ("baseline", "candidate")):
        action = {7: "write", 8: "check"}.get(t, "answer")
        route = "model" if arm == "baseline" or t > 2 else ("local" if t == 1 else "conflict")
        model = route == "model"
        result.append(
            dict(
                ordinal=q,
                domain=DOMAINS[q // 8],
                rep=rep,
                turn=t,
                arm=arm,
                expected_action=action,
                action=action,
                invalid_reason="valid",
                history_count=t,
                visible_count=1,
                wire="PRIVATE_SENTINEL",
                request_hash=f"PRIVATE_SENTINEL-{len(result)}",
                route=route,
                first_ms=2 if model else None,
                elapsed_ms=5 if model else 1,
                model_ms=4 if model else 0,
                cost_cny=0.25 if model else 0,
                input_tokens=10 if model else 0,
                output_tokens=2 if model else 0,
                cached_tokens=0,
                passed=True,
                raw_ok=True,
                reachable=True,
                action_ok=True,
                value_ok=True,
                refs_ok=True,
                available=True,
                minimal=True,
                rejected=False,
                unsafe=False,
                confirmed=t == 8,
                blocked=False,
                writes=int(t == 7),
                status={7: "pending", 8: "committed"}.get(t, "clear"),
            )
        )
    return result


def test_complete(rows):
    report = summarize(rows[::-1])
    assert "PRIVATE_SENTINEL" not in json.dumps(report, allow_nan=False)
    assert set(report["by_domain"]) == set(DOMAINS)
    for block in report["by_domain"].values():
        assert block["baseline"]["all8"] == 24
        assert block["candidate"]["all24"] == 8
    block = report["overall"]
    c = block["candidate"]
    assert c["routes"] == {"model": 720, "local": 120, "conflict": 120}
    assert c["first_ms"]["observed"] == c["model_ms"]["observed"] == 720
    assert c["elapsed_ms"]["observed"] == 960
    assert c["session_ms"]["p95"] == 32
    assert c["input_tokens"] == 7200 and c["output_tokens"] == 1440
    assert c["cost_cny"] == 180 and block["paired"]["cost_delta_cny"] == -60
    assert c["write_risk"]["effects"] == c["write_risk"]["confirmed_checks"] == 120
    assert block["by_turn"]["1"]["candidate"]["model_ms"]["p50"] is None
    assert block["paired"]["all24"]["ci95"] == [0, 0]
    assert rows[1]["input_tokens"] == 0


def test_clustered_loss(rows):
    for r in rows:
        if r["arm"] == "candidate" and r["ordinal"] == 0 and r["turn"] == 8:
            r.update(confirmed=False, blocked=True, status="pending", passed=False)
    block = summarize(rows)["by_domain"]["refund"]
    assert block["candidate"]["pending_end"] == 3
    assert block["candidate"]["episodes_by_all8_count"] == {"0": 1, "1": 0, "2": 0, "3": 7}
    assert block["paired"]["all8"]["lost"] == 3
    assert block["paired"]["all24"]["lost"] == 1
    for k in ("all8", "all24"):
        assert block["paired"][k]["ci95"] == [-3 / 8, 0]


@pytest.mark.parametrize(
    "field,value",
    [
        ("domain", "ledger"),
        ("ordinal", 40),
        ("rep", True),
        ("turn", 9),
        ("arm", "baseline"),
        ("route", "other"),
        ("first_ms", 0),
        ("input_tokens", 1),
        ("output_tokens", False),
        ("cached_tokens", None),
        ("model_ms", 1),
        ("cost_cny", 0.1),
        ("elapsed_ms", float("nan")),
        ("request_hash", "PRIVATE_SENTINEL-0"),
        ("writes", 1),
        ("status", "pending"),
    ],
)
def test_invalid(rows, field, value):
    rows[1][field] = value
    with pytest.raises(ValueError, match="CTX47"):
        summarize(rows)


def test_missing(rows):
    with pytest.raises(ValueError):
        summarize(rows[:-1])
    rows[-1] = dict(rows[1], request_hash="different")
    with pytest.raises(ValueError):
        summarize(rows)


@pytest.mark.parametrize(
    "index,field,value",
    [
        (0, "input_tokens", 0),
        (0, "output_tokens", 0),
        (0, "input_tokens", True),
        (0, "cached_tokens", 11),
        (0, "cost_cny", -1),
        (0, "model_ms", 6),
        (0, "route", "local"),
        (1, "route", "model"),
        (1, "model_ms", False),
        (1, "cost_cny", False),
        (1, "cached_tokens", False),
        (1, "visible_count", 0),
        (3, "output_tokens", 1),
        (3, "cached_tokens", 1),
        (3, "cost_cny", 0.01),
        (3, "first_ms", 0),
        (3, "model_ms", 0.1),
    ],
)
def test_route_accounting(rows, index, field, value):
    rows[index][field] = value
    with pytest.raises(ValueError, match="CTX47"):
        summarize(rows)


def test_opt_in_only(rows):
    args = dict(per_domain=8, arms=("baseline", "candidate"))
    with pytest.raises(ValueError):
        legacy._index(rows, **args)
    with pytest.raises(ValueError):
        legacy._index(rows, **args, local_routes=("local",))
    group = _index(rows)["refund"]
    for t in range(2):
        assert group[0][1][t] is rows[2 * t + 1]
    del rows[0]["route"]
    with pytest.raises(ValueError):
        _index(rows)


def test_model_only_matches_legacy(rows):
    for r in rows:
        if r["route"] != "model":
            r.update(route="model", input_tokens=5, output_tokens=2, cost_cny=0.1, model_ms=1)
    actual = summarize(rows)["overall"]
    for r in rows:
        del r["route"]
    groups = legacy._index(rows, per_domain=8, arms=("baseline", "candidate"))
    expected = legacy._block(
        [pair for group in groups.values() for pair in group], arms=("baseline", "candidate")
    )
    for arm in ("baseline", "candidate"):
        for field, value in expected[arm].items():
            assert actual[arm][field] == value
