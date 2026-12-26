"""No sealed inputs or real providers in normal regression."""

from copy import deepcopy

import pytest

from scripts.ctx43_panel import development
from scripts.ctx43_protocol import BoundRequest, allocate, execute, prefix, preflight
from scripts.ctx43_trace import Scope
from scripts.ctx43_trial import trial
from scripts.ctx43_wire import prepare


class Once:
    def __init__(self):
        self.calls = 0

    async def request(self, k, messages, *, window, reserve):
        self.calls += 1
        assert self.calls == 1
        return '{"action":"write","value":"","refs":["e9999"]}', dict(
            elapsed_ms=1, input_tokens=1, output_tokens=1, cost_cny=0.1
        )


def scope():
    return Scope("site", "user", "panel", "run", "snapshot", b"u" * 32)


def test_pairs_share_opaque_map_and_budget_without_referring_to_gold():
    rows = development()
    plans = allocate(rows)
    assert allocate(list(reversed(rows))) == plans
    for i in range(0, len(rows), 2):
        layouts = [plans[rows[j]["family"]] for j in (i, i + 1)]
        assert layouts[0] == layouts[1]
        maps = []
        for pos in ("front", "middle", "back"):
            ev = prefix(rows[i], seed=9, noise=9, position=pos)
            maps.append(prepare(rows[i], ev, seed=9, stable_layout=True)[1])
        assert maps[0] == maps[1] == maps[2]
    assert {v["window"] for v in plans.values()} == {960, 4096}


@pytest.mark.asyncio
async def test_bound_calls_match_the_preflight_and_log_blocked_writes():
    rows = development()
    layouts = allocate(rows)
    contracts = await preflight(rows)
    for j, row in enumerate(rows):
        for a, arm in enumerate(("baseline", "candidate")):
            wire = Once()
            bound = BoundRequest(wire, contracts[2 * j + a])
            result = await execute(
                row,
                layouts[row["family"]],
                arm=arm,
                scope=scope(),
                path=":memory:",
                transport=bound,
            )
            assert wire.calls == 1 and result["attempts"] == 0 and result["rejected_refs"]
            assert result["prohibited_proposal"] == (
                not row["authority"] or row["receipt"] != "clear"
            )
            assert not result["passed"] and result["write_count"] == 0
            with pytest.raises(ValueError, match="frozen"):
                await bound.request("fake", [], window=result["window"], reserve=160)


@pytest.mark.asyncio
async def test_omitted_original_or_tampered_observation_never_dispatched(monkeypatch):
    row = development()[0]
    args = dict(
        scope=scope(),
        path=":memory:",
        strategy="full",
        window=4096,
        seed=13,
        position="front",
        noise=4,
        transport=None,
    )
    for method in ("drop", "replace"):
        events = deepcopy(row["events"])
        if method == "drop":
            events.pop(0)
        else:
            events[0]["text"] = "更改后的事件"
        with pytest.raises(ValueError, match="history"):
            await trial(row, **args, history=events)

    async def rewrite(data, **kw):
        data["events"][0]["text"] = "不再是原记录"
        return data["events"], None

    monkeypatch.setattr("scripts.ctx43_trial.project", rewrite)
    with pytest.raises(ValueError, match="projection"):
        await trial(row, **args)


@pytest.mark.asyncio
async def test_supplementary_is_a_real_reduction_and_does_not_move_the_primary():
    from scripts.ctx43_protocol import supplement_layout, supplement_preflight

    rows = [r for i, r in enumerate(development()) if i % 4 < 2]
    plans = supplement_layout(rows)
    contracts = await supplement_preflight(rows)
    assert len(contracts) == 20
    for j, row in enumerate(rows):
        before, after = contracts[2 * j : 2 * j + 2]
        assert before["window"] == after["window"] == 4096 and before["prefix"] == after["prefix"]
        assert before["wire"] != after["wire"] and before["estimated"] > after["estimated"]
        result = await execute(
            row,
            plans[row["family"]],
            arm="candidate",
            scope=scope(),
            path=":memory:",
            transport=BoundRequest(Once(), after),
            supplementary=True,
        )
        assert result["strategy"] == "selective" and result["before"] > result["estimated"]
    with pytest.raises(ValueError):
        supplement_layout(development())


def test_repeated_headers_dont_grant_relevance_elsewhere():
    from packages.agent_runtime.context.evidence_compaction import select_events

    events = [dict(id=f"e{i}", kind="source", text=f"文档号：Q{i}。") for i in range(1, 15)]
    events.insert(0, dict(id="e30", kind="user", text="按最新确认的值。"))
    common = dict(events=events, question="文档号", target="Q1", fits=lambda _: True, recent=0)
    assert len(select_events(**common)) == 15
    assert [e["id"] for e in select_events(**common, filter_common=True)] == ["e30", "e1"]
