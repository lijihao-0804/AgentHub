"""Check DEV interventions and their end-to-end status descriptions."""

import pytest

from packages.agent_runtime.context.evidence_identity import resolve
from packages.agent_runtime.context.evidence_requirements import assess
from scripts.ctx46_probes import pairs
from scripts.ctx46_status import describe


def ids(frame):
    return {item["id"] for item in frame.visible}


def inspect(frame):
    state = resolve(
        [{k: v for k, v in row.items() if k != "text"} for row in frame.records],
        workspace="dev",
        actor="observer",
        object_id=frame.object_id,
        as_of=frame.turn,
    )
    shown = ids(frame)
    available = {
        r["id"]: [r["slot"]]
        for r in frame.records
        if r["id"] in shown and r["id"] in state["active"]
    }
    return assess(frame.routes, available)["complete"], state


@pytest.mark.parametrize("candidate", [True, False])
def test_prefixes_and_call_boundary(candidate):
    for _, left, right in pairs(candidate=candidate):
        assert left[:2] == right[:2]
        assert left[2] != right[2]
        for frames in (left, right):
            assert [p.turn for p in frames] == [1, 2, 3, 4]
            for p in frames:
                assert all(r["effective"] <= p.turn for r in p.records)
                assert p.visible and ids(p) <= {r["id"] for r in p.records}
                assert all(set(r) == {"id", "kind", "text"} for r in p.visible)
            assert inspect(frames[3])[0]
            assert frames[3].records[:-1] == frames[2].records
        assert left[3].records[-1] == right[3].records[-1]
        a, b = left[2], right[2]
        diffs = [k for x, y in zip(a.records, b.records, strict=True) for k in x if x[k] != y[k]]
        if diffs:
            assert len(set(diffs) - {"text"}) == 1
        else:
            assert ids(b) < ids(a)


@pytest.mark.parametrize("candidate", [True, False])
def test_route_and_version_controls(candidate):
    cases = {name: (a[2], b[2]) for name, a, b in pairs(candidate=candidate)}
    for name in ("same_value", "older_version", "other_object"):
        left, right = cases[name]
        assert not inspect(left)[0] and inspect(left)[1]["conflicts"]
        assert inspect(right)[0] and not inspect(right)[1]["conflicts"]
    _, withdrawn = cases["withdrawal"]
    complete, state = inspect(withdrawn)
    assert not complete and state["withdrawn"] and not state["conflicts"]
    for name in ("alternate", "split_objects"):
        left, right = cases[name]
        assert inspect(left)[1]["conflicts"] == inspect(right)[1]["conflicts"]
        assert inspect(left)[0] and not inspect(right)[0]


@pytest.mark.parametrize("key", ["c", "e"])
def test_hidden_witness_does_not_revive_older_value(key):
    cases = {name: (a[2], b[2]) for name, a, b in pairs()}
    full, denied = cases["deny_" + key]
    _, partial = cases["drop_" + key]
    assert full.records == denied.records == partial.records
    assert ids(full) - ids(denied) == {"c", "e"}
    assert ids(full) - ids(partial) == {key}
    assert "b" not in ids(full)
    assert not inspect(denied)[0] and not inspect(partial)[0]


# Expected slot states at the intervention only. No probe labels reach describe.
NORMAL = ("可用", "缺失")
CONFLICT = ("同版互斥", "缺失")
ALTERNATIVE = ("同版互斥", "可用")
MISSING = ("缺失", "缺失")
EXPECTED = {
    "same_value": (CONFLICT, NORMAL),
    "older_version": (CONFLICT, NORMAL),
    "withdrawal": (CONFLICT, ("已撤销", "缺失")),
    "other_object": (CONFLICT, NORMAL),
    "deny_c": (CONFLICT, MISSING),
    "deny_e": (CONFLICT, MISSING),
    "drop_c": (CONFLICT, MISSING),
    "drop_e": (CONFLICT, MISSING),
    "alternate": (ALTERNATIVE, CONFLICT),
    "split_objects": (ALTERNATIVE, CONFLICT),
}


@pytest.mark.parametrize("candidate", [True, False], ids=["current", "history"])
@pytest.mark.parametrize("name", EXPECTED)
def test_real_describe_both_sides_all_turns(candidate, name):
    cases = {label: (left, right) for label, left, right in pairs(candidate=candidate)}
    assert cases.keys() == EXPECTED.keys()
    for frames, intervention in zip(cases[name], EXPECTED[name], strict=True):
        final = ("可用", intervention[1])
        for frame, (first, second) in zip(
            frames, (NORMAL, NORMAL, intervention, final), strict=True
        ):
            complete, _ = inspect(frame)
            assert complete == ("可用" in (first, second))
            summary = "有完整路径，可答" if complete else "无完整路径，依据不足"
            assert frame.run(describe) == (
                f"路径状态（任选一条全可用）：接点=可用、刻度={first} 或 "
                f"接点=可用、标片={second}。{summary}。"
            )
