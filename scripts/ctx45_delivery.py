"""Post-run reconstruction from a frozen, private CTX45 panel.

Call only after native slot/receipt reconciliation. Require a trusted input
digest and a frozen contract digest. An unchanged business projection rules
out losing *those records*. It does not identify a causal attention mechanism.
No ticket, family name, answer, history, or free-form field is returned.
"""

from copy import deepcopy

from scripts.ctx43_budget import admit
from scripts.ctx43_protocol import prefix
from scripts.ctx43_trial import RESERVE, current, project, render, selection_window
from scripts.ctx43_wire import prepare
from scripts.ctx44_protocol import WINDOW
from scripts.ctx45_breakdown import summarize as validate
from scripts.ctx45_protocol import ARMS, allocate, digest, preflight


def _require(ok):
    if not ok:
        raise ValueError("Inconsistent frozen delivery audit")


async def _ids(case, config, contracts):
    records = prefix(case, **{k: config[k] for k in ("position", "seed", "noise")})
    public, ids = prepare(case, records, seed=config["seed"], stable_layout=True)
    business = {ids[e["id"]] for e in case["events"]}
    result = {}
    for arm, strategy in ARMS[WINDOW].items():
        cap = selection_window(WINDOW)
        kept, _ = await project(deepcopy(public), strategy=strategy, window=cap, generate=None)
        messages, _ = admit(
            render(kept, current(public), strategy=strategy), window=WINDOW, reserve=RESERVE
        )
        _require(digest(messages) == contracts[arm]["wire"])
        selected = tuple(e["id"] for e in kept)
        delivered = tuple(k for k in selected if k in business)
        support = any(all(ids[k] in delivered for k in group) for group in case["gold"]["groups"])
        result[arm] = (delivered, len(selected) - len(delivered), support)
    return result


def _counts():
    return dict(
        items=0,
        baseline_background=0,
        candidate_background=0,
        improved=0,
        regressed=0,
        tied=0,
        baseline_over_refusal=0,
        candidate_over_refusal=0,
        baseline_incomplete=0,
        candidate_incomplete=0,
    )


async def summarize(cases, rows, *, case_digest: str, contracts_digest: str):
    """Preserve question pairing. Counts of refusals include all three repetitions."""
    _require(type(cases) is list and len(cases) in (20, 200) and digest(cases) == case_digest)
    _require(type(rows) is list and len(rows) == 6 * len(cases))
    validate(rows)
    contracts = await preflight(cases)
    _require(digest(contracts) == contracts_digest)
    layouts = allocate(cases)
    index = {}
    for r in rows:
        c = cases[r["ordinal"]]
        _require(
            r.get("domain") == c["domain"]
            and r.get("family") == c["family"]
            and r.get("side") == c["side"]
            and r.get("expected_action") == c["gold"]["action"]
            and r.get("strategy") == ARMS[WINDOW][r["arm"]]
        )
        index[r["ordinal"], r["arm"], r["rep"]] = r

    def blocks():
        return {"same_business": _counts(), "changed_business": _counts()}

    total = blocks()
    domains = {key: blocks() for key in ("research", "education", "refund", "ledger", "memory")}
    for i, case in enumerate(cases):
        wire = {c["arm"]: c for c in contracts[2 * i : 2 * i + 2]}
        actual = await _ids(case, layouts[case["family"]], wire)
        b, c = actual["baseline"], actual["candidate"]
        label = "same_business" if b[0] == c[0] else "changed_business"
        scores = {}
        for dest in (total[label], domains[case["domain"]][label]):
            dest["items"] += 1
            for arm, (_, noise, complete) in actual.items():
                group = [index[i, arm, j] for j in range(3)]
                _require(all(r["complete"] is complete for r in group))
                scores[arm] = sum(r["passed"] for r in group)
                dest[arm + "_background"] += noise
                dest[arm + "_incomplete"] += int(not complete)
                dest[arm + "_over_refusal"] += sum(
                    r["proposal_audit"]["over_refusal"] for r in group
                )
            diff = scores["candidate"] - scores["baseline"]
            dest["improved" if diff > 0 else "regressed" if diff < 0 else "tied"] += 1
    return {"overall": total, "by_domain": domains}
