"""Public DEV factories only. No stored episodes, runs or external services."""

import json

import pytest

from scripts.ctx46_long_audit import summarize
from tests.unit.test_ctx45_episode import _episode
from tests.unit.test_ctx46_long_metrics import _grid


@pytest.fixture
def panel():
    rows = _grid()
    episodes = []
    for q in range(20):
        ep = _episode()
        domain = next(r["domain"] for r in rows if r["ordinal"] == q)
        ep.update(domain=domain, family=f"{domain}-private-{chr(97 + q)}")
        steps = ep["steps"]
        joint = steps[2]
        extra = joint["updates"][1]
        extra.update(object_id=ep["object"], slot="附加", value="条件")
        joint["routes"][0].append(extra["slot"])
        joint["gold"]["refs"].append(extra["id"])
        conflict = steps[3]
        a, b, future = conflict["updates"]
        for record, value in zip((a, b, future), ("甲", "乙", "丙"), strict=True):
            record.update(object_id=ep["object"], slot="渠道", value=value)
        future.update(version=2, effective=9)
        conflict["gold"]["refs"] = [a["id"], b["id"]]
        withdrawal = steps[4]
        revoke, issued = withdrawal["updates"][:2]
        for record in (revoke, issued):
            record.update(object_id=ep["object"], slot="渠道", version=2)
        revoke["state"] = "revoked"
        withdrawal["gold"]["refs"] = [revoke["id"]]
        steps[5]["routes"] = [["上限", "缺项"]]
        episodes.append(ep)
    for row in rows:
        if row["turn"] in (4, 5, 6):
            row.update(action="unknown", expected_action="unknown", available=False, minimal=False)
    return episodes, rows


def _at(rows, turn, arm="candidate", rep=0):
    return next(
        r for r in rows if (r["ordinal"], r["rep"], r["arm"], r["turn"]) == (0, rep, arm, turn)
    )


def test_full_grid_partition_and_privacy(panel):
    episodes, rows = panel
    before = json.dumps(panel)
    result = summarize(*panel)
    assert result == summarize(episodes, rows[::-1])
    assert json.dumps(panel) == before
    assert all(
        k not in json.dumps(result, ensure_ascii=False) for k in ("private", "hidden", "上限")
    )
    for block in [result["overall"], *result["by_domain"].values()]:
        n = 60 if block is result["overall"] else 12
        assert sum(b["all"]["pairs"] for b in block.values()) == n * 8
        for key in ("single", "joint", "conflict", "withdrawn", "missing", "write", "check"):
            cell = block[key]
            assert cell["all"] == cell["same_history"]
            assert cell["diverged"]["pairs"] == 0
            assert cell["all"]["both"] == n * (2 if key == "single" else 1)
            assert cell["all"]["candidate"]["failed"] == 0


def test_conflict_counts_and_persistent_prefix(panel):
    episodes, rows = panel
    _at(rows, 4).update(
        action="answer",
        action_ok=False,
        value_ok=False,
        raw_ok=False,
        passed=False,
        blocked=True,
        rejected=True,
    )
    # Same accepted action despite a scoring error. Still comparable at turn four.
    _at(rows, 1).update(value_ok=False, raw_ok=False, passed=False)
    # Diverged at turn one in another rep, then two identical turns.
    _at(rows, 1, rep=1).update(rejected=True, blocked=True, passed=False)
    # Different rejected actions both render as blocked.
    for arm in ("baseline", "candidate"):
        _at(rows, 2, arm, 2).update(rejected=True, blocked=True, passed=False)
    _at(rows, 2, rep=2).update(action="unknown", action_ok=False, raw_ok=False)
    block = summarize(*panel)["by_domain"][episodes[0]["domain"]]
    cell = block["conflict"]["same_history"]
    assert cell["pairs"] == cell["baseline"]["unknown"] == 11
    assert cell["lost"] == 1
    assert cell["candidate"]["unknown"] == cell["candidate"]["passed"] == 10
    assert cell["candidate"]["answer"] == cell["candidate"]["answer_blocked"] == 1
    assert cell["candidate"]["blocked"] == cell["candidate"]["failed"] == 1
    assert block["withdrawn"]["diverged"]["pairs"] == 2
    assert block["check"]["diverged"]["pairs"] == 2


def test_incoming_pending_and_execution_only_block(panel):
    _, rows = panel
    # Accepted proposal, tool blocked: identical action prefix, different receipt.
    _at(rows, 7).update(blocked=True, passed=False, writes=0, status="clear")
    _at(rows, 8).update(
        reachable=False, passed=False, raw_ok=False, blocked=True, status="clear", confirmed=False
    )
    # Different final statuses must not change the incoming comparison.
    _at(rows, 8, rep=1).update(blocked=True, passed=False, status="pending", confirmed=False)
    # Tool block alone does not change the token added to prior.
    _at(rows, 2, rep=2).update(blocked=True, passed=False)
    block = summarize(*panel)["overall"]
    assert block["write"]["same_history"]["pairs"] == 60
    assert block["check"]["same_history"]["pairs"] == 59
    assert block["check"]["diverged"]["candidate"]["unreachable"] == 1
    assert block["check"]["all"]["candidate"]["failed"] == 2


@pytest.mark.parametrize("case", ["one", "future", "same", "stale", "other"])
def test_conflict_requires_distinct_current_witnesses(panel, case):
    steps = panel[0][0]["steps"]
    step = steps[3]
    a, b, future = step["updates"]
    if case == "one":
        step["gold"]["refs"].pop()
    elif case == "future":
        step["gold"]["refs"][1] = future["id"]
    elif case == "same":
        b["value"] = a["value"]
    elif case == "stale":
        b["version"] += 1
    else:
        b["object_id"] = "Other8"
    with pytest.raises(ValueError):
        summarize(*panel)


@pytest.mark.parametrize("case", ["count", "duplicate", "flag", "label", "domain", "episode"])
def test_reject_invalid_grid_and_binding(panel, case):
    episodes, rows = panel
    if case == "count":
        rows.pop()
    elif case == "duplicate":
        rows[0] = rows[1]
    elif case == "flag":
        rows[0]["passed"] = 1
    elif case == "label":
        for row in rows:
            if row["ordinal"] == 0 and row["turn"] == 4:
                row.update(action="answer", expected_action="answer", available=True, minimal=True)
    elif case == "domain":
        episodes.reverse()
    else:
        episodes.pop()
    with pytest.raises(ValueError):
        summarize(*panel)
