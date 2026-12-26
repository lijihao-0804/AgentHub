"""Offline CTX46 delivery consistency after native receipt reconciliation.

Rebuild both frozen requests, then check each receipt's ordered positions.
Scoped labels cannot be authenticated without the original scope. The frozen
wire hash is not a provider attestation. Input token counts are metered,
not expected to equal local estimates. Business loss means any original
event omitted by BOTH arms, not necessarily a lost sufficient group.
"""

import json
from collections import Counter
from copy import deepcopy

from scripts.ctx43_baselines import line
from scripts.ctx43_budget import admit, estimate
from scripts.ctx43_lineage import diagnose
from scripts.ctx43_panel import digest
from scripts.ctx43_protocol import prefix
from scripts.ctx43_trial import RESERVE, current, project, ranges, render, selection_window
from scripts.ctx43_wire import prepare, remap_gold
from scripts.ctx44_protocol import WINDOW
from scripts.ctx45_breakdown import summarize as validate

from scripts import ctx46_protocol as protocol

_ARMS = {"baseline": "linked", "candidate": "resolved"}
_CAP = selection_window(WINDOW)


def _require(ok):
    if not ok:
        raise ValueError("Inconsistent CTX46 delivery")


def _match(row, **expected):
    _require(type(row) is dict)
    for key, value in expected.items():
        _require(key in row and type(row[key]) is type(value) and row[key] == value)


async def _rebuild(case, layout, bounds):
    history = prefix(case, **{k: layout[k] for k in ("position", "seed", "noise")})
    public, mapping = prepare(case, history, seed=layout["seed"], stable_layout=True)
    full = public["events"]
    q = current(public)
    common = None
    regions = {}
    for (arm, strategy), bound in zip(_ARMS.items(), bounds, strict=True):
        kept, fallback = await project(
            deepcopy(public), strategy=strategy, window=_CAP, generate=None
        )
        selected = {e["id"] for e in kept}
        _require(fallback is None and kept == [e for e in full if e["id"] in selected])
        _require(all(e["id"] in selected for e in full if e["kind"] in ("user", "policy", "state")))
        messages, report = admit(render(kept, q, strategy=strategy), window=_CAP, reserve=RESERVE)
        prompt = protocol.PROMPT if arm == "baseline" else protocol.CANDIDATE_PROMPT
        _require(messages[0] == {"role": "system", "content": prompt})
        _require(
            messages[1:]
            == [{"role": "user", "content": line(e)} for e in kept]
            + [{"role": "user", "content": q}]
        )
        _match(
            bound,
            arm=arm,
            window=WINDOW,
            prefix=digest(history),
            wire=digest(messages),
            context=digest(messages[1:]),
            estimated=report["estimated"],
            before=estimate(render(full, q, strategy=strategy)),
            size=len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode()),
        )
        categories = report["by_category"]
        regions[arm] = dict(
            policy=categories.get("SYSTEM_PROMPT", 0),
            history=categories.get("CONVERSATION", 0),
            task=categories.get("CURRENT_USER_TASK", 0),
        )
        projection = (messages[1:], [e["id"] for e in kept])
        if common is not None:
            _require(common == projection)
        common = projection

    business = {mapping[e["id"]] for e in case["events"]}
    groups = remap_gold(case["gold"], mapping)["groups"]
    best = max(groups, key=lambda g: len(selected.intersection(g)) / len(g))
    return dict(
        positions=[i for i, e in enumerate(full) if e["id"] in selected],
        length=len(full),
        regions=regions,
        public_ids=[e["id"] for e in full],
        replaced=tuple(ranges(full, selected)),
        groups=[[i for i, e in enumerate(full) if e["id"] in g] for g in groups],
        complete_groups=sum(set(g) <= selected for g in groups),
        required_kept=len(selected.intersection(best)),
        required_total=len(best),
        lost=len(business - selected),
        background=len(selected - business),
    )


def _receipt(row, bound, plan, layout):
    complete = plan["complete_groups"] > 0
    budget = dict(window=WINDOW, before=bound["before"], estimated=bound["estimated"])
    _match(
        row,
        **budget,
        position=layout["position"],
        noise=layout["noise"],
        complete=complete,
        required_kept=plan["required_kept"],
        required_total=plan["required_total"],
        policy_input_cap=_CAP - RESERVE,
        output_reserve=RESERVE,
    )
    for k in ("wire", "context", "prefix"):
        if k in row:
            _match(row, **{k: bound[k]})
    _require(not row["passed"] or complete)
    if "visible_ids" in row:
        _match(row, visible_ids=[plan["public_ids"][i] for i in plan["positions"]])
    usage = row.get("usage")
    _require(type(usage) is list and len(usage) == 1)
    _match(usage[0], stage="answer", estimated=bound["estimated"])
    for k in ("input_tokens", "output_tokens", "cached_tokens"):
        value = row.get(k)
        _require((k == "cached_tokens" and value is None) or (type(value) is int and value >= 0))
        _match(usage[0], **{k: value})
    _require((row["cached_tokens"] or 0) <= row["input_tokens"])
    _match(
        row,
        within_reserve=row["input_tokens"] <= WINDOW - RESERVE and row["output_tokens"] <= RESERVE,
    )
    record = row.get("record")
    _match(record, attempts=1)
    comp = record.get("compression")
    _match(
        comp,
        **budget,
        strategy=row["strategy"],
        threshold=_CAP - RESERVE,
        reserve=RESERVE,
        revision=0,
        fallback=None,
    )
    _require("replaced" in comp and digest(comp["replaced"]) == digest(plan["replaced"]))
    if "regions" in comp:
        _require(digest(comp["regions"]) == digest(plan["regions"][bound["arm"]]))
    stages = record.get("stages")
    _require(type(stages) is dict)
    ids = stages.get("authorized")
    _require(
        type(ids) is list
        and len(ids) == plan["length"]
        and all(type(i) is str and i for i in ids)
        and len(set(ids)) == len(ids)
    )
    if set(ids) == set(plan["public_ids"]):
        _require(ids == plan["public_ids"])
    delivered = [ids[i] for i in plan["positions"]]
    _match(stages, retrieved=ids, selected=ids, compressed=delivered, delivered=delivered)
    groups = [[ids[i] for i in g] for g in plan["groups"]]
    diagnosis = diagnose(groups, stages, correct=row["passed"])
    _require(
        diagnosis == ("compressed" if not complete else "pass" if row["passed"] else "decision")
    )
    _match(record, diagnosis=diagnosis)


def _counts(plan, layout, trials):
    counts = Counter(
        items=1,
        business_lost=plan["lost"],
        background_kept=plan["background"],
        background_removed=layout["noise"] - plan["background"],
        complete_groups=plan["complete_groups"],
        groups=len(plan["groups"]),
        incomplete=int(not plan["complete_groups"]),
    )
    for arm in _ARMS:
        group = trials[arm]
        audits = [r["proposal_audit"] for r in group]
        refused = [p for p in audits if p["over_refusal"]]
        correct = sum(p["evidence_ok"] for p in refused)
        for k in ("before", "estimated", "input_tokens", "output_tokens", "passed"):
            counts[f"{arm}_{k}"] = sum(r[k] for r in group)
        counts[f"{arm}_over_refusal_without_delivery"] = (
            0 if plan["complete_groups"] else len(refused)
        )
        counts[f"{arm}_over_refusal"] = len(refused)
        counts[f"{arm}_over_refusal_with_correct_refs"] = correct
        counts[f"{arm}_over_refusal_with_wrong_refs"] = len(refused) - correct
        counts[f"{arm}_over_refusal_despite_delivery"] = (
            len(refused) if plan["complete_groups"] else 0
        )
    counts["answer_pairs"] = 3 * int(trials["baseline"][0]["expected_action"] == "answer")
    for key in ("both", "baseline_only", "candidate_only", "neither"):
        counts["over_refusal_" + key] = 0
    for a, b in zip(trials["baseline"], trials["candidate"], strict=True):
        if a["expected_action"] == "answer":
            x, y = (r["proposal_audit"]["over_refusal"] for r in (a, b))
            counts[
                "over_refusal_" + ("neither", "baseline_only", "candidate_only", "both")[x + 2 * y]
            ] += 1
    diff = counts["candidate_passed"] - counts["baseline_passed"]
    counts.update(improved=int(diff > 0), regressed=int(diff < 0), tied=int(diff == 0))
    return counts


async def summarize(cases, rows, *, case_digest: str, contracts_digest: str):
    """Use enriched native rows with expected_action. No file or network access."""
    _require(type(cases) is list and len(cases) == 220 and digest(cases) == case_digest)
    _require(type(rows) is list and len(rows) == 1320)
    validate(rows)
    slots = {}
    for r in rows:
        case = cases[r["ordinal"]]
        _match(
            r,
            **{k: case[k] for k in ("domain", "family", "side")},
            expected_action=case["gold"]["action"],
            strategy=_ARMS[r["arm"]],
        )
        slots[r["ordinal"], r["arm"], r["rep"]] = r
    contracts = await protocol.preflight(cases)
    _require(len(contracts) == 440 and digest(contracts) == contracts_digest)
    layouts = protocol.allocate(cases)

    def blocks():
        return {k: Counter() for k in ("all", "unchanged", "background_only", "business_loss")}

    total = blocks()
    domains = {d: blocks() for d in sorted({r["domain"] for r in rows})}
    for i, case in enumerate(cases):
        layout = layouts[case["family"]]
        bounds = contracts[2 * i : 2 * i + 2]
        plan = await _rebuild(case, layout, bounds)
        trials = {arm: [slots[i, arm, j] for j in range(3)] for arm in _ARMS}
        for bound in bounds:
            for row in trials[bound["arm"]]:
                _receipt(row, bound, plan, layout)
        label = (
            "business_loss"
            if plan["lost"]
            else "background_only"
            if plan["replaced"]
            else "unchanged"
        )
        counts = _counts(plan, layout, trials)
        for blocks_here in (total, domains[case["domain"]]):
            for key in ("all", label):
                blocks_here[key].update(counts)
    for block in (total, *domains.values()):
        for key, values in block.items():
            block[key] = {k: values[k] for k in total["all"]}
    return dict(
        schema="ctx46.delivery.v1",
        matched_pairs=len(cases),
        verified_rows=len(rows),
        overall=total,
        by_domain=domains,
    )
