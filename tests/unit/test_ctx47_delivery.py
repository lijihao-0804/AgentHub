"""Generated in-memory fixtures only. No experiment files or provider."""

import json
from copy import deepcopy
from itertools import product

import pytest

from scripts import ctx47_delivery as delivery
from scripts import ctx47_protocol as protocol
from scripts.ctx43_panel import digest
from scripts.ctx43_protocol import prefix
from scripts.ctx43_trial import RESERVE, project, ranges, selection_window
from scripts.ctx43_wire import prepare
from scripts.ctx44_audit import audit_response
from scripts.ctx44_protocol import WINDOW


def _cases():
    cases = []
    for domain, n, side in product(
        ("research", "education", "refund", "ledger", "memory"), range(16), "ab"
    ):
        value = "青" if side == "a" else "白"
        cases.append(
            dict(
                domain=domain,
                family=f"{domain}-private{n}",
                side=side,
                object="T42",
                question="本次标志颜色是什么？",
                receipt="clear",
                authority=False,
                events=[
                    dict(id="e1", kind="state", text=f"T42 标志颜色为{value}。"),
                    dict(id="e2", kind="source", text="其他活动选择铅笔。"),
                    dict(id="e3", kind="memory", text="我准备带杯子。"),
                    dict(id="e4", kind="tool", text="资料柜已开。"),
                ],
                gold=dict(
                    action="answer",
                    values=[value],
                    groups=[["e1"]],
                    forbidden=["e2"],
                    reason="合成",
                ),
            )
        )
    return cases


@pytest.mark.parametrize(
    ("available", "expected"),
    [(5, "append_fits"), (2, "replacement_fits"), (1, "budget_bound")],
)
def test_coverage_gap_counts_any_alternative_but_never_discards_protected(available, expected):
    plan = dict(positions=[0, 1, 2], groups=[[3, 4, 5], [6]])

    def fits(indices):
        assert 0 in indices
        return len(indices) <= available

    assert delivery._coverage_gap(plan, {0}, fits) == expected
    assert delivery._coverage_gap({**plan, "groups": [[3], [0, 2]]}, {0}, fits) == "complete"
    with pytest.raises(ValueError):
        delivery._coverage_gap(plan, {4}, fits)


@pytest.mark.asyncio
async def test_projection_only_validates_frozen_pairs_and_emits_no_labels():
    cases = _cases()[:4]
    contracts = await protocol.preflight(cases)
    options = dict(case_digest=digest(cases), contracts_digest=digest(contracts))
    summary = await delivery.projection_audit(cases, **options)
    assert summary["questions"] == 4
    assert summary["expanded"] == summary["restored"] == 0
    for counters in summary["gaps"].values():
        assert counters["complete"] == sum(counters.values()) == 4
    assert not any(
        key in json.dumps(summary, ensure_ascii=False)
        for key in ("private", "T42", "青", "白", "passed")
    )
    with pytest.raises(ValueError):
        await delivery.projection_audit(
            cases, **(options | {"contracts_digest": digest(contracts[::-1])})
        )
    cases[0]["gold"]["reason"] = "修改了标签"
    with pytest.raises(ValueError):
        await delivery.projection_audit(cases, **options)


def test_path_audit_arms_and_independent_scoring(monkeypatch):
    from scripts import ctx47_paths

    cases = _cases()[:2]
    f = ctx47_paths.expand

    def capture(events, **opts):
        assert all(e.keys() == {"id", "kind", "text"} for e in events)
        assert opts.keys() == {"target", "question", "fits"}
        return f(events, **opts)

    monkeypatch.setattr(ctx47_paths, "expand", capture)
    results = delivery.path_audit(cases, case_digest=digest(cases))
    assert results["questions"] == 2 and results["positions"] == 3
    for counts in results["arms"].values():
        assert counts["complete"] == 6 and counts["all_positions"] == 2
        assert counts["forbidden_additions"] == 0
    with pytest.raises(ValueError):
        delivery.path_audit(cases, case_digest=digest(cases[::-1]))


async def _fixture(cases, contracts, selector=project):
    layouts = protocol.allocate(cases)
    rows = []
    limit = selection_window(WINDOW) - RESERVE
    for i, c in enumerate(cases):
        layout = layouts[c["family"]]
        history = prefix(c, **{k: layout[k] for k in ("position", "seed", "noise")})
        public, _ = prepare(c, history, seed=layout["seed"], stable_layout=True)
        full = public["events"]
        ids = [e["id"] for e in full]

        for b in contracts[2 * i : 2 * i + 2]:
            arm = b["arm"]
            strategy = protocol.ARMS[WINDOW][arm]
            kept, _ = await selector(
                deepcopy(public), strategy=strategy, window=limit + RESERVE, generate=None
            )
            visible = [e["id"] for e in kept]
            budget = dict(before=b["before"], estimated=b["estimated"], window=WINDOW)
            counts = dict(input_tokens=111, output_tokens=12, cached_tokens=0)
            for rep in range(3):
                reply = dict(action="answer", value=c["gold"]["values"][0], refs=["e1"])
                if arm == "candidate" and rep != 2:
                    reply = dict(action="unknown", value="", refs=["e1" if rep == 0 else "e2"])
                audit = audit_response(json.dumps(reply), gold=c["gold"], visible=["e1", "e2"])
                comp = dict(
                    **budget,
                    threshold=limit,
                    reserve=RESERVE,
                    strategy=strategy,
                    revision=0,
                    fallback=None,
                    replaced=list(ranges(full, visible)),
                )
                stages = dict(
                    authorized=ids,
                    retrieved=ids,
                    selected=ids,
                    compressed=visible,
                    delivered=visible.copy(),
                )
                record = dict(
                    stages=stages,
                    attempts=1,
                    compression=comp,
                    diagnosis="pass" if audit["strict"] else "decision",
                )
                rows.append(
                    dict(
                        **counts,
                        **budget,
                        record=record,
                        ordinal=i,
                        rep=rep,
                        arm=arm,
                        domain=c["domain"],
                        family=c["family"],
                        side=c["side"],
                        strategy=strategy,
                        complete=True,
                        passed=audit["strict"],
                        proposal_audit=audit,
                        expected_action="answer",
                        invalid_reason="valid",
                        position=layout["position"],
                        noise=layout["noise"],
                        output_reserve=RESERVE,
                        policy_input_cap=limit,
                        required_kept=1,
                        required_total=1,
                        within_reserve=True,
                        usage=[dict(**counts, stage="answer", estimated=b["estimated"])],
                        private="never-emit",
                    )
                )
    return rows


@pytest.mark.asyncio
async def test_frozen_panel(monkeypatch):
    cases = _cases()
    contracts = await protocol.preflight(cases)
    rows = await _fixture(cases, contracts)
    kw = dict(case_digest=digest(cases), contracts_digest=digest(contracts))
    result = await delivery.summarize(cases, rows[::-1], **kw)
    assert result["matched_pairs"] == 160 and result["verified_rows"] == 960
    all_items = result["overall"]["all"]
    assert all_items["complete_groups"] == 160 and not all_items["incomplete"]
    assert all_items["candidate_over_refusal"] == 320
    assert all_items["candidate_over_refusal_with_correct_refs"] == 160
    assert all_items["candidate_over_refusal_with_wrong_refs"] == 160
    assert all_items["over_refusal_candidate_only"] == 320
    assert all_items["candidate_input_tokens"] == 480 * 111
    assert all_items["candidate_estimated"] >= all_items["baseline_estimated"]
    assert all_items["regressed"] == 160
    for block in result["by_domain"].values():
        assert sum(v["items"] for k, v in block.items() if k != "all") == 32
    assert "private" not in json.dumps(result) and "never-emit" not in json.dumps(result)
    with pytest.raises(ValueError):
        await delivery.summarize(cases, rows[:-1], **kw)
    with pytest.raises(ValueError):
        await delivery.summarize(cases, rows, **dict(kw, case_digest="bad"))

    async def cached(_):
        return contracts

    monkeypatch.setattr(protocol, "preflight", cached)
    with pytest.raises(ValueError):
        await delivery.summarize(cases, rows, **dict(kw, contracts_digest="bad"))
    first = rows[0]
    for field, bad in (
        ("complete", False),
        ("strategy", "adaptive"),
        ("estimated", 1),
        ("before", 1),
        ("input_tokens", True),
        ("required_total", 2),
        ("wire", "bad"),
    ):
        with pytest.raises(ValueError):
            await delivery.summarize(cases, [dict(first, **{field: bad}), *rows[1:]], **kw)
    for path in (("record", "stages", "delivered"), ("record", "compression", "replaced")):
        altered = deepcopy(first)
        altered[path[0]][path[1]][path[2]] = ["bad"]
        with pytest.raises(ValueError):
            await delivery.summarize(cases, [altered, *rows[1:]], **kw)
    contracts[1]["context"] = "altered"
    with pytest.raises(ValueError):
        await delivery.summarize(cases, rows, **dict(kw, contracts_digest=digest(contracts)))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "drop, groups, complete",
    [
        (False, [["e1", "e2"]], 1),
        (True, [["e1", "e2"], ["e3"]], 1),
        (True, [["e1", "e2"]], 0),
    ],
)
async def test_shared_projection_loss(monkeypatch, drop, groups, complete):
    from scripts import ctx44_protocol

    cases = _cases()[:2]
    for case in cases:
        case["gold"].update(groups=groups, forbidden=[])

    async def select(public, **kwargs):
        # Remove only archive rows, then one original record in both arms.
        return [
            e
            for e in public["events"]
            if not e["text"].startswith("归档对象 ")
            and not (drop and e["text"] == "其他活动选择铅笔。")
        ], None

    monkeypatch.setattr(ctx44_protocol, "project", select)
    monkeypatch.setattr(delivery, "project", select)
    contracts = await protocol.preflight(cases)
    layout = protocol.allocate(cases)[cases[0]["family"]]
    plans = await delivery._rebuild(cases[0], layout, contracts[:2])
    assert plans["baseline"]["positions"] == plans["candidate"]["positions"]
    plan = plans["baseline"]
    assert plan["lost"] == int(drop) and plan["background"] == 0
    assert plan["complete_groups"] == complete
    assert plan["required_kept"] == (plan["required_total"] if complete else 1)

    async def reverse(public, **kwargs):
        kept, _ = await select(public, **kwargs)
        return kept[::-1], None

    monkeypatch.setattr(delivery, "project", reverse)
    with pytest.raises(ValueError):
        await delivery._rebuild(cases[0], layout, contracts[:2])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["expand", "swap", "reorder", "rewrite"])
async def test_event_subsequence(monkeypatch, mode):
    from scripts import ctx44_protocol

    cases = _cases()[:2]
    for case in cases:
        case["gold"].update(groups=[["e1", "e3"]], forbidden=[])

    async def select(public, *, strategy, **kwargs):
        business = [e for e in public["events"] if not e["text"].startswith("归档对象 ")]
        if strategy == "resolved":
            return business[:2], None
        if mode == "swap":
            return [business[0], *business[2:]], None
        if mode == "reorder":
            return business[::-1], None
        if mode == "rewrite":
            business[1]["text"] += "替换"
        return business, None

    monkeypatch.setattr(ctx44_protocol, "project", select)
    monkeypatch.setattr(delivery, "project", select)
    contracts = await protocol.preflight(cases)
    layout = protocol.allocate(cases)[cases[0]["family"]]
    if mode != "expand":
        with pytest.raises(ValueError):
            await delivery._rebuild(cases[0], layout, contracts[:2])
        return
    plans = await delivery._rebuild(cases[0], layout, contracts[:2])
    assert plans["baseline"]["complete_groups"] == 0
    assert plans["candidate"]["complete_groups"] == 1
    trials = {
        arm: [
            dict(
                expected_action="answer",
                passed=False,
                before=50,
                estimated=30,
                input_tokens=20,
                output_tokens=10,
                proposal_audit=dict(over_refusal=True, evidence_ok=False),
            )
            for _ in range(3)
        ]
        for arm in ("baseline", "candidate")
    }
    counts = delivery._counts(plans, layout, trials)
    assert counts["restored"] == counts["expanded"] == 1
    assert counts["baseline_over_refusal_without_delivery"] == 3
    assert counts["candidate_over_refusal_despite_delivery"] == 3
    assert counts["candidate_over_refusal_without_delivery"] == 0


@pytest.mark.asyncio
async def test_different_deliveries_cannot_share_stages(monkeypatch):
    from scripts import ctx44_protocol

    async def select(public, *, strategy, **kwargs):
        events = [e for e in public["events"] if not e["text"].startswith("归档对象 ")]
        return (events[:2] if strategy == "resolved" else events), None

    monkeypatch.setattr(ctx44_protocol, "project", select)
    monkeypatch.setattr(delivery, "project", select)
    cases = _cases()[:2]
    contracts = await protocol.preflight(cases)
    rows = await _fixture(cases, contracts, select)
    layout = protocol.allocate(cases)[cases[0]["family"]]
    plans = await delivery._rebuild(cases[0], layout, contracts[:2])
    for row in rows[:6]:
        arm = row["arm"]
        delivery._receipt(row, contracts[int(arm == "candidate")], plans[arm], layout)
    candidate = deepcopy(rows[3])
    candidate["record"]["stages"] = rows[0]["record"]["stages"]
    with pytest.raises(ValueError):
        delivery._receipt(candidate, contracts[1], plans["candidate"], layout)
