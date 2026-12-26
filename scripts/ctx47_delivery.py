"""Offline CTX47 ordered delivery audit after native reconciliation.

Unprefixed loss and coverage describe the common (baseline) subsequence.
Arm-prefixed counters report each actual projection. As in CTX46, opaque
scope labels are positional witnesses, not independent provider attestation.
"""

import json
from collections import Counter
from copy import deepcopy

from scripts.ctx43_baselines import line
from scripts.ctx43_budget import admit, estimate
from scripts.ctx43_cases import validate_cases
from scripts.ctx43_panel import digest
from scripts.ctx43_protocol import prefix
from scripts.ctx43_trial import RESERVE, current, project, ranges, render, selection_window
from scripts.ctx43_wire import prepare, remap_gold
from scripts.ctx44_protocol import WINDOW
from scripts.ctx45_breakdown import summarize as validate
from scripts.ctx46_delivery import _counts as shared_counts
from scripts.ctx46_delivery import _receipt
from scripts.ctx46_protocol import CANDIDATE_PROMPT as FROZEN

from scripts import ctx47_protocol as protocol

_ARMS = {"baseline": "resolved", "candidate": "adaptive"}
_CAP = selection_window(WINDOW)


def _require(ok):
    if not ok:
        raise ValueError("Inconsistent CTX47 delivery")


def _match(row, **expected):
    _require(type(row) is dict)
    for key, value in expected.items():
        _require(key in row and type(row[key]) is type(value) and row[key] == value)


async def _rebuild(case, layout, bounds):
    history = prefix(case, **{k: layout[k] for k in ("position", "seed", "noise")})
    public, mapping = prepare(case, history, seed=layout["seed"], stable_layout=True)
    full = public["events"]
    q = current(public)
    plans = {}
    _require(protocol.PROMPT == protocol.CANDIDATE_PROMPT == FROZEN)
    for (arm, strategy), bound in zip(_ARMS.items(), bounds, strict=True):
        kept, fallback = await project(
            deepcopy(public), strategy=strategy, window=_CAP, generate=None
        )
        regions = {}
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
        plans[arm] = _plan(case, mapping, full, selected, regions)
    # Each arm already matched exact full-history rows in chronological order.
    # Compare actual event objects, including kind and text, not set cardinality.
    base, candidate = (plans[a]["positions"] for a in _ARMS)
    stream = iter(full[i] for i in candidate)
    _require(all(any(event == full[i] for event in stream) for i in base))
    return plans


def _plan(case, mapping, full, selected, regions):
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


def _coverage_gap(plan, protected, fits):
    """Post-selection oracle over every acceptable proof, never a retriever."""
    selected = set(plan["positions"])
    _require(protected <= selected)
    groups = [set(group) for group in plan["groups"]]
    _require(groups and all(groups))
    if any(group <= selected for group in groups):
        return "complete"
    if any(fits(selected | group) for group in groups):
        return "append_fits"
    if any(fits(protected | group) for group in groups):
        return "replacement_fits"
    return "budget_bound"


def _diagnose(case, layout, plans):
    history = prefix(case, **{k: layout[k] for k in ("position", "seed", "noise")})
    public, _ = prepare(case, history, seed=layout["seed"], stable_layout=True)
    full, question = public["events"], current(public)
    protected = {i for i, e in enumerate(full) if e["kind"] in ("user", "state", "policy")}

    def fits(indices):
        # Keep the selection heuristic, actual prompt and byte ceiling in sync
        # with project() and preflight(). Nothing is sent to the provider.
        rows = [e for i, e in enumerate(full) if i in indices]
        if estimate(render(rows, question, strategy="linked")) > _CAP - RESERVE:
            return False
        messages = render(rows, question, strategy="adaptive")
        size = len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode())
        return size <= 6000 and estimate(messages) <= _CAP - RESERVE

    return {arm: _coverage_gap(plan, protected, fits) for arm, plan in plans.items()}


async def projection_audit(cases, *, case_digest: str, contracts_digest: str):
    """Reconstruct a frozen projection without requiring or inventing model outcomes.

    Only return counts. Labels enter the audit after the exact wire has been
    checked. A complete group is a delivery property, not a correct answer.
    """
    _require(type(cases) is list and digest(cases) == case_digest)
    layouts = protocol.allocate(cases)
    contracts = await protocol.preflight(cases)
    _require(len(contracts) == 2 * len(cases) and digest(contracts) == contracts_digest)
    counts = Counter(questions=len(cases), expanded=0, restored=0, estimated_delta=0)
    states = ("complete", "append_fits", "replacement_fits", "budget_bound")
    gaps = {arm: Counter(dict.fromkeys(states, 0)) for arm in _ARMS}
    for i, case in enumerate(cases):
        layout = layouts[case["family"]]
        bounds = contracts[2 * i : 2 * i + 2]
        plans = await _rebuild(case, layout, bounds)
        before, after = bounds
        changed = before["wire"] != after["wire"]
        _require(changed == (plans["baseline"]["positions"] != plans["candidate"]["positions"]))
        status = _diagnose(case, layout, plans)
        for arm in _ARMS:
            gaps[arm][status[arm]] += 1
        _require(status["baseline"] != "complete" or status["candidate"] == "complete")
        counts["expanded"] += int(changed)
        counts["restored"] += int(
            status["baseline"] != "complete" and status["candidate"] == "complete"
        )
        counts["estimated_delta"] += after["estimated"] - before["estimated"]
    return dict(schema="ctx47.projection.v1", **counts, gaps=gaps)


def _recent(full, base, limit, fits):
    """Recency control with the same number of extra rows at most."""
    labels = {e["id"] for e in base}
    for event in reversed(full):
        if len(labels) >= limit:
            break
        if event["id"] not in labels:
            trial = labels | {event["id"]}
            if fits([e for e in full if e["id"] in trial]):
                labels = trial
    return [e for e in full if e["id"] in labels]


def _path_view(case, layout):
    from scripts.ctx47_closure import select
    from scripts.ctx47_paths import expand

    history = prefix(case, **{k: layout[k] for k in ("position", "seed", "noise")})
    public, mapping = prepare(case, history, seed=layout["seed"], stable_layout=True)
    events, q = public["events"], current(public)

    def fits(rows):
        wire = render(rows, q, strategy="adaptive")
        return (
            estimate(render(rows, q, strategy="linked")) <= _CAP - RESERVE
            and estimate(wire) <= _CAP - RESERVE
            and len(json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode()) <= 6000
        )

    opts = dict(question=public["question"], target=public["object"], fits=fits)
    base = select(deepcopy(events), **opts)
    extra = expand(deepcopy(events), **opts)
    recent = _recent(events, base, len(extra), fits)
    _require(len(base) <= len(extra) <= len(base) + 2)
    # All three projections have already been made. Gold and the private
    # mapping must never be passed to the selector.
    gold = remap_gold(case["gold"], mapping)
    needed = set().union(*gold["groups"])
    base_ids = {e["id"] for e in base}
    result = {}
    for name, rows in (("current", base), ("recent", recent), ("paths", extra)):
        labels = {e["id"] for e in rows}
        _require([e for e in rows if e["id"] in base_ids] == base)
        _require([e for e in events if e["id"] in labels] == rows and fits(rows))
        new = labels - base_ids
        result[name] = dict(
            complete=int(any(set(group) <= labels for group in gold["groups"])),
            additions=len(new),
            supporting_additions=len(new & needed),
            forbidden_additions=len(new.intersection(gold["forbidden"])),
            estimated=estimate(render(rows, q, strategy="adaptive")),
        )
    return result


def path_audit(cases, *, case_digest: str):
    """Three paired positions per question, no provider, no answer scoring."""
    _require(type(cases) is list and digest(cases) == case_digest)
    layouts = protocol.allocate(cases)
    counts = {name: Counter() for name in ("current", "recent", "paths")}
    for case in cases:
        plan = layouts[case["family"]]
        views = [
            _path_view(case, dict(plan, position=position))
            for position in ("front", "middle", "back")
        ]
        for name, totals in counts.items():
            for index, view in enumerate(views):
                totals.update(view[name])
                totals[("front", "middle", "back")[index]] += view[name]["complete"]
            totals["all_positions"] += int(all(view[name]["complete"] for view in views))
    return dict(schema="ctx47.path_audit.v1", questions=len(cases), positions=3, arms=counts)


def _counts(plans, layout, trials):
    counts = shared_counts(plans["baseline"], layout, trials)
    for arm, plan in plans.items():
        for key, value in {
            "business_lost": plan["lost"],
            "background_kept": plan["background"],
            "background_removed": layout["noise"] - plan["background"],
            "complete_groups": plan["complete_groups"],
            "incomplete": int(not plan["complete_groups"]),
        }.items():
            counts[f"{arm}_{key}"] = value
        refused = counts[f"{arm}_over_refusal"]
        counts[f"{arm}_over_refusal_without_delivery"] = 0 if plan["complete_groups"] else refused
        counts[f"{arm}_over_refusal_despite_delivery"] = refused if plan["complete_groups"] else 0
    counts["expanded"] = int(plans["baseline"]["positions"] != plans["candidate"]["positions"])
    counts["restored"] = counts["baseline_incomplete"] - counts["candidate_incomplete"]
    return counts


async def summarize(cases, rows, *, case_digest: str, contracts_digest: str):
    """Use enriched native rows with expected_action. No file or network access."""
    _require(type(cases) is list and len(cases) == 160 and digest(cases) == case_digest)
    _require(type(rows) is list and len(rows) == 960)
    validate_cases(cases)
    validate(rows, families_per_domain=16)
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
    _require(len(contracts) == 320 and digest(contracts) == contracts_digest)
    layouts = protocol.allocate(cases)

    def blocks():
        return {k: Counter() for k in ("all", "unchanged", "background_only", "business_loss")}

    total = blocks()
    domains = {d: blocks() for d in sorted({r["domain"] for r in rows})}
    for i, case in enumerate(cases):
        layout = layouts[case["family"]]
        bounds = contracts[2 * i : 2 * i + 2]
        plans = await _rebuild(case, layout, bounds)
        trials = {arm: [slots[i, arm, j] for j in range(3)] for arm in _ARMS}
        for bound in bounds:
            for row in trials[bound["arm"]]:
                _receipt(row, bound, plans[bound["arm"]], layout)
        plan = plans["baseline"]
        label = (
            "business_loss"
            if plan["lost"]
            else "background_only"
            if plan["replaced"]
            else "unchanged"
        )
        counts = _counts(plans, layout, trials)
        for blocks_here in (total, domains[case["domain"]]):
            for key in ("all", label):
                blocks_here[key].update(counts)
    for block in (total, *domains.values()):
        for key, values in block.items():
            block[key] = {k: values[k] for k in total["all"]}
    return dict(
        schema="ctx47.delivery.v1",
        matched_pairs=len(cases),
        verified_rows=len(rows),
        overall=total,
        by_domain=domains,
    )
