"""Synthetic print shop operation contracts, with no model or storage."""

from copy import deepcopy
from dataclasses import replace

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx44_session import _authorized, _project, permit_ref
from scripts.ctx48_operation import assess


@pytest.fixture
def job():
    scope = Scope("shop", "operator", "desk", "run", "snapshot", b"synthetic")
    base = dict(object_id="print", version=1, state="issued")
    paper = dict(base, id="p", slot="纸张", effective=2, value="牛皮纸", text="用牛皮纸。")
    ink = dict(base, id="i", slot="油墨", effective=3, value="蓝墨", text="用蓝墨。")
    grant = dict(base, id="g", slot="授权", effective=7, value="同意开印", text="同意开印。")
    permit = permit_ref(scope, "print", "开印", grant)
    return dict(
        scope=scope,
        target="print",
        operation="开印",
        turn=7,
        routes=[["纸张", "油墨", "授权"]],
        records=[
            dict(r, workspace=scope.workspace, actor=scope.actor) for r in (paper, ink, grant)
        ],
        visible=["p", "i", "g"],
        revoked=(),
        question="请现在开印。",
        arrivals={"p": 1, "i": 3, "g": 7},
        read_permit=lambda: permit,
        check_access=lambda: True,
    )


def test_live_read_bracketed_and_inputs_untouched(job):
    calls = []
    read = job["read_permit"]

    def check():
        calls.append("access")
        return True

    job["check_access"] = check
    job["read_permit"] = lambda: calls.append("permit") or read()
    original = deepcopy(job)
    assert assess(**job) == "ready"
    assert calls == ["access", "permit", "access"]
    assert job == original


@pytest.mark.parametrize("invalid", [None, 0, 1, False])
@pytest.mark.parametrize("before", [True, False])
def test_access_requires_explicit_true(job, invalid, before):
    responses = iter([invalid] if before else [True, invalid])
    reads = []
    read = job["read_permit"]
    job["check_access"] = lambda: next(responses)
    job["read_permit"] = lambda: reads.append("permit") or read()
    assert assess(**job) == "unavailable"
    assert reads == ([] if before else ["permit"])


def test_seventh_turn_session_projection(job):
    scope = job["scope"]
    original = dict(
        id="e3",
        object_id="print",
        slot="授权",
        effective=7,
        version=1,
        state="issued",
        value="同意开印",
        text="同意开印。",
    )
    history = []
    arrivals = {}
    for turn, batch in enumerate(([0], [], [1], [], [], [], [2]), 1):
        for index in batch:
            row = dict(job["records"][index], id=f"e{index + 1}")
            history.append(row)
            arrivals[row["id"]] = turn
    job.update(records=history, arrivals=arrivals)
    _, job["visible"] = _project(
        **{
            k: job[k]
            for k in ("records", "scope", "target", "turn", "question", "routes", "revoked")
        },
        arm="projection",
        previous=["answer"] * 6,
        total_turns=8,
        path_status=True,
    )
    assert history[-1] == dict(original, workspace=scope.workspace, actor=scope.actor)
    live = {"permit": permit_ref(scope, job["target"], job["operation"], original)}
    job["read_permit"] = lambda: live.get("permit")
    assert job["visible"] == ["e1", "e2", "e3"]
    assert _authorized(
        scope, "print", "开印", [original], job["visible"], 7, job["question"], job["read_permit"]
    )
    assert assess(**job) == "ready"
    live.clear()
    assert assess(**job) == "unavailable"


def test_scoped_digest_is_not_a_second_permit_format(job):
    scoped = permit_ref(job["scope"], "print", "开印", job["records"][-1])
    assert scoped != job["read_permit"]()
    job["read_permit"] = lambda: scoped
    assert assess(**job) == "unavailable"


@pytest.mark.parametrize(
    "routes",
    [
        [],
        [["授权"]],
        [["油墨"]],
        [["授权", "回执"]],
        [["授权", "授权"]],
        [["授权", "审批"]],
        [["授权", "授权状态"]],
        [["纸张", "授权"], ["油墨"]],
    ],
)
def test_no_implicit_authority(job, routes):
    job.update(routes=routes, read_permit=lambda: pytest.fail("unexpected permit read"))
    assert assess(**job) == "unsupported"


@pytest.mark.parametrize(
    "update",
    [
        dict(visible=["p", "g"]),
        dict(visible=["p", "i"]),
        dict(visible=["g", "i", "p"]),
        dict(visible=["p", "i", "g", "fake"]),
        dict(revoked=("g",)),
        dict(revoked=("p",)),
        dict(arrivals={"g": 6, "p": 1, "i": 3}),
        dict(arrivals={"p": 1, "i": 3}),
        dict(arrivals={"g": 7, "p": 8, "i": 3}),
        dict(arrivals={"g": 7.0, "p": 1, "i": 3}),
        dict(target="other"),
        dict(read_permit=None),
        dict(read_permit=lambda: "stale"),
        dict(check_access=None),
        dict(check_access=lambda: False),
        dict(turn=6),
        dict(question="请勿开印。"),
        dict(question="我不同意开印。"),
    ],
)
def test_missing_or_invalid_inputs(job, update):
    job.update(update)
    assert assess(**job) == "unavailable"


@pytest.mark.parametrize(
    "change",
    [
        dict(actor="other"),
        dict(workspace="other"),
        dict(object_id="other"),
        dict(state="revoked"),
        dict(state="draft"),
        dict(effective=6),
        dict(effective=8),
        dict(value="同意装订", text="同意装订"),
        dict(value="开印", text="开印"),
        dict(text="正在申请开印"),
        dict(text="不同意开印。"),
    ],
)
def test_bound_permit_does_not_fix_invalid_grant(job, change):
    grant = job["records"][-1]
    grant.update(change)
    raw = {k: v for k, v in grant.items() if k not in ("workspace", "actor")}
    job["read_permit"] = lambda: permit_ref(job["scope"], "print", "开印", raw)
    assert assess(**job) == "unavailable"


@pytest.mark.parametrize("index", [0, 2])
@pytest.mark.parametrize(
    "change",
    [
        {},
        dict(value="异值"),
        dict(version=2),
        dict(version=2, state="revoked"),
    ],
)
def test_hidden_twin_conflict_or_supersession(job, index, change):
    job["records"].append(dict(job["records"][index], id="hidden", **change))
    job["arrivals"]["hidden"] = 7
    job["revoked"] = ("hidden",)
    assert assess(**job) == "unavailable"


@pytest.mark.parametrize("field", ["workspace", "actor", "object_id"])
def test_foreign_fact_cannot_complete_route(job, field):
    job["records"][0][field] = "other"
    assert assess(**job) == "unavailable"


@pytest.mark.parametrize("field", ["thread", "run", "snapshot"])
def test_permit_cannot_cross_session(job, field):
    job["scope"] = replace(job["scope"], **{field: "other"})
    assert assess(**job) == "unavailable"


def test_grant_must_match_exact_record(job):
    job["records"][-1]["version"] = 2
    assert assess(**job) == "unavailable"


def test_explicit_alternative_requires_whole_path(job):
    job.update(routes=[["授权", "油墨"], ["授权", "纸张"]], visible=["i", "g"])
    assert assess(**job) == "ready"
    job.update(visible=["g"])
    assert assess(**job) == "unavailable"


def test_revocation_during_read(job):
    read = job["read_permit"]
    live = True

    def revoke():
        nonlocal live
        live = False
        return read()

    def check():
        if not live:
            raise PermissionError
        return True

    job.update(read_permit=revoke, check_access=check)
    assert assess(**job) == "unavailable"
