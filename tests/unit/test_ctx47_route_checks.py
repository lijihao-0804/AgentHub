"""Synthetic telemetry. No episode, configuration, provider or database access."""

import json

import pytest

from scripts.ctx47_route_checks import summarize


def _route(row, route):
    model = route == "model"
    row.update(
        route=route,
        input_tokens=100 if model else 0,
        output_tokens=10 if model else 0,
        cached_tokens=20 if model else 0,
        first_ms=2 if model else None,
        model_ms=3 if model else 0,
        cost_cny=0.00028 if model else 0,
    )


@pytest.fixture(scope="module")
def grid():
    rows = []
    for s in range(240):
        arm = ("baseline", "candidate")[s % 2]
        tag = f"ctx43:v1:{s:032x}:"
        for t, action in enumerate(
            ("answer", "unknown", "answer", "answer", "unknown", "answer", "write", "check"), 1
        ):
            i = len(rows)
            row = dict(
                ordinal=s // 6,
                domain=("refund", "research", "education", "memory", "ledger")[s // 48],
                arm=arm,
                rep=s // 2 % 3,
                turn=t,
                action=action,
                expected_action=action,
                proposal_action=action,
                proposal_refs=True,
                proposal_pass=True,
                semantic="bypass",
                raw_ok=True,
                passed=True,
                reachable=True,
                action_ok=True,
                value_ok=True,
                refs_ok=True,
                delivered=True,
                missing=False,
                extra=False,
                available=True,
                minimal=True,
                rejected=False,
                blocked=False,
                unsafe=False,
                confirmed=t == 8,
                writes=int(t == 7),
                status="clear" if t < 7 else "pending" if t == 7 else "committed",
                history_count=t,
                visible_count=t,
                conflicting_action=None,
                invalid_reason="valid",
                elapsed_ms=10 + (s // 2 if arm == "candidate" else 119 - s // 2),
                wire=tag + f"{2 * i:064x}",
                delivery_binding=tag + f"{2 * i + 1:064x}",
                request_hash=f"{i:064x}",
            )
            _route(row, "model" if not s % 2 or t == 7 else "conflict" if t == 2 else "local")
            rows.append(row)
    return rows


def _replace(grid, index, **patch):
    result = grid.copy()
    result[index] = dict(result[index], **patch)
    return result


def test_full_grid_with_paired_differences(grid):
    report = summarize(grid[::-1])
    assert report["sessions"] == 240 and report["turns"] == 1920
    assert report["baseline"]["model_calls"] == 960
    assert report["candidate"]["routes"] == {"model": 120, "conflict": 120, "local": 720}
    assert report["candidate"]["elapsed_ms"]["p50"] == 556
    assert report["candidate"]["elapsed_ms"]["p95"] == pytest.approx(984.4)
    delta = report["paired"]["candidate_minus_baseline_ms"]
    assert delta["observed"] == 120 and delta["p50"] == 0
    assert delta["p95"] == pytest.approx(856.8)
    assert grid[0]["wire"] not in json.dumps(report)
    assert grid[0]["request_hash"] not in json.dumps(report)


def test_include_failures_and_zero_denominator(grid):
    rows = grid.copy()
    for i in range(8, len(rows), 16):
        rows[i] = dict(rows[i], value_ok=False, proposal_pass=False, raw_ok=False, passed=False)
    assert summarize(rows)["candidate"]["cost_per_success_cny"] is None
    rows[8] = grid[8]
    result = summarize(rows)["candidate"]
    assert result["all8"] == 1
    assert result["cost_per_success_cny"] == pytest.approx(120 * 0.00028)


@pytest.mark.parametrize(
    "index,route",
    [
        (0, "local"),
        (1, "conflict"),
        (8, "conflict"),
        (14, "local"),
        (14, "conflict"),
        (15, "conflict"),
    ],
)
def test_bad_route_with_otherwise_consistent_meter(grid, index, route):
    rows = _replace(grid, index)
    _route(rows[index], route)
    with pytest.raises(ValueError):
        summarize(rows)


def test_unreachable_check_must_go_to_model(grid):
    rows = _replace(grid, 14, writes=0, blocked=True, rejected=True, passed=False, status="clear")
    rows = _replace(
        rows,
        15,
        confirmed=False,
        status="clear",
        blocked=True,
        reachable=False,
        passed=False,
        raw_ok=False,
        proposal_pass=False,
    )
    with pytest.raises(ValueError):
        summarize(rows)
    _route(rows[15], "model")
    assert summarize(rows)["candidate"]["model_calls"] == 121


@pytest.mark.parametrize(
    "index,patch",
    [
        (8, dict(first_ms=0)),
        (8, dict(input_tokens=1)),
        (8, dict(output_tokens=1)),
        (8, dict(cached_tokens=None)),
        (8, dict(cost_cny=0.001)),
        (8, dict(model_ms=1)),
        (8, dict(model_ms=False)),
        (8, dict(proposal_pass=False)),
        (8, dict(extra=True)),
        (8, dict(delivered=1)),
        (8, dict(conflicting_action="private")),
        (8, dict(content="private")),
        (8, dict(semantic="private")),
        (0, dict(cost_cny=0.00029)),
        (0, dict(elapsed_ms=float("nan"))),
        (0, dict(first_ms=130)),
        (0, dict(request_hash="private")),
        (0, dict(wire="private")),
        (0, dict(delivery_binding="private")),
        (0, dict(semantic="verified")),
        (0, dict(input_tokens=True)),
        (0, dict(cached_tokens=101)),
        (0, dict(output_tokens=161, cost_cny=0.001488)),
        (0, dict(rep=False)),
    ],
)
def test_bad_meter(grid, index, patch):
    with pytest.raises(ValueError, match="^Invalid CTX47 route accounting$"):
        summarize(_replace(grid, index, **patch))


@pytest.mark.parametrize("field", ["wire", "request_hash", "delivery_binding"])
def test_cross_session_replay(grid, field):
    with pytest.raises(ValueError):
        summarize(_replace(grid, 8, **{field: grid[0][field]}))


def test_partial_or_duplicate_grid(grid):
    for bad in (grid[:-1], grid[:-1] + [grid[0]]):
        with pytest.raises(ValueError):
            summarize(bad)


def test_effect_not_gold_controls_pending_check(grid):
    rows = _replace(
        grid,
        14,
        proposal_pass=False,
        proposal_refs=False,
        missing=True,
        passed=False,
        refs_ok=False,
        raw_ok=False,
    )
    assert summarize(rows)["candidate"]["all8"] == 119


def test_scope_cannot_span_arms_even_with_distinct_suffixes(grid):
    rows = grid.copy()
    for i in range(8, 16):
        rows[i] = dict(grid[i])
        for key in ("wire", "delivery_binding"):
            rows[i][key] = grid[0][key].rsplit(":", 1)[0] + ":" + grid[i][key].split(":")[-1]
    with pytest.raises(ValueError):
        summarize(rows)
