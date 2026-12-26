"""Generated in-memory fixtures only. No experiment files or provider."""

import json
from copy import deepcopy
from itertools import product

import pytest

from scripts import ctx46_delivery as delivery
from scripts import ctx46_protocol as protocol
from scripts.ctx43_panel import digest
from scripts.ctx43_protocol import prefix
from scripts.ctx43_trial import RESERVE, project, ranges, selection_window
from scripts.ctx43_wire import prepare
from scripts.ctx44_audit import audit_response
from scripts.ctx44_protocol import WINDOW


def _cases():
    cases = []
    for domain, n, side in product(
        ("research", "education", "refund", "ledger", "memory"), range(22), "ab"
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


async def _fixture(cases, contracts):
    layouts = protocol.allocate(cases)
    rows = []
    limit = selection_window(WINDOW) - RESERVE
    for i, c in enumerate(cases):
        layout = layouts[c["family"]]
        history = prefix(c, **{k: layout[k] for k in ("position", "seed", "noise")})
        public, _ = prepare(c, history, seed=layout["seed"], stable_layout=True)
        full = public["events"]
        kept, _ = await project(
            deepcopy(public), strategy="linked", window=limit + RESERVE, generate=None
        )
        ids = [e["id"] for e in full]
        visible = [e["id"] for e in kept]
        for b in contracts[2 * i : 2 * i + 2]:
            arm = b["arm"]
            strategy = protocol.ARMS[WINDOW][arm]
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
    assert result["matched_pairs"] == 220 and result["verified_rows"] == 1320
    all_items = result["overall"]["all"]
    assert all_items["complete_groups"] == 220 and not all_items["incomplete"]
    assert all_items["candidate_over_refusal"] == 440
    assert all_items["candidate_over_refusal_with_correct_refs"] == 220
    assert all_items["candidate_over_refusal_with_wrong_refs"] == 220
    assert all_items["over_refusal_candidate_only"] == 440
    assert all_items["candidate_input_tokens"] == 660 * 111
    assert all_items["candidate_estimated"] != all_items["baseline_estimated"]
    assert all_items["regressed"] == 220
    for block in result["by_domain"].values():
        assert sum(v["items"] for k, v in block.items() if k != "all") == 44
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
        ("strategy", "resolved"),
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
    plan = await delivery._rebuild(cases[0], layout, contracts[:2])
    assert plan["lost"] == int(drop) and plan["background"] == 0
    assert plan["complete_groups"] == complete
    assert plan["required_kept"] == (plan["required_total"] if complete else 1)

    async def reverse(public, **kwargs):
        kept, _ = await select(public, **kwargs)
        return kept[::-1], None

    monkeypatch.setattr(delivery, "project", reverse)
    with pytest.raises(ValueError):
        await delivery._rebuild(cases[0], layout, contracts[:2])
