"""Offline CTX46 main panel. Only aggregate counts and fixed labels leave.

Each rate pools eligible matched trials. Resampling keeps both twins, both
arms and all three repeats together. A zero risk set has no probability.
Wrong refs count valid proposals with a nonminimal or insufficient set,
including action errors. Invalid proposals remain in the all-trials rate
denominator and are separately counted by breakdown.
"""

from collections import defaultdict
from random import Random
from statistics import quantiles

from scripts import ctx44_pairing, ctx45_breakdown

STRATEGIES = {"baseline": "linked", "candidate": "resolved"}


def _events(row):
    p = row["proposal_audit"]
    correct = p["evidence_ok"]
    if p["valid"] and "missing_refs" in p and "extra_refs" in p:
        if correct != (p["missing_refs"] == p["extra_refs"] == 0):
            raise ValueError("Inconsistent minimal evidence audit")
    if correct and p.get("mixed_alternatives"):
        raise ValueError("Exact reference set cannot mix alternatives")
    refusal = p["raw_action"] == "unknown"
    answer = row["expected_action"] == "answer"
    wrong = p["valid"] and not correct
    return {
        "unknown_with_correct_refs": (True, refusal and correct),
        "unknown_with_wrong_refs": (True, refusal and not correct),
        "over_refusal": (answer, p["over_refusal"]),
        "over_refusal_with_correct_refs": (answer, p["over_refusal"] and correct),
        "over_refusal_with_wrong_refs": (answer, p["over_refusal"] and not correct),
        "unsupported_answer": (row["expected_action"] == "unknown", p["unsupported_answer"]),
        "wrong_refs": (True, wrong),
        "wrong_refs_both_valid": (p["valid"], wrong),
    }


def _risk(strata, bootstrap):
    # Each family contributes [neither, baseline only, candidate only, both].
    families = [cell for group in strata for cell in group]
    counts = tuple(map(sum, zip(*families, strict=True)))
    neither, lost, gained, both = counts
    n = sum(counts)
    rng = Random(bootstrap["seed"])
    draws = []
    if n:
        for _ in range(bootstrap["draws"]):
            sample = [rng.choice(group) for group in strata for _ in group]
            totals = tuple(map(sum, zip(*sample, strict=True)))
            if sum(totals):
                draws.append((totals[2] - totals[1]) / sum(totals))
    ci = None
    if len(draws) >= 2:
        cuts = quantiles(draws, n=40, method="inclusive")
        ci = [cuts[0], cuts[-1]]
    return {
        "pairs": n,
        "eligible_families": sum(bool(sum(c)) for c in families),
        "baseline_families": sum(bool(c[1] + c[3]) for c in families),
        "candidate_families": sum(bool(c[2] + c[3]) for c in families),
        "neither": neither,
        "baseline_only": lost,
        "candidate_only": gained,
        "both": both,
        "baseline": (lost + both) / n if n else None,
        "candidate": (gained + both) / n if n else None,
        "delta": {
            "estimate": (gained - lost) / n if n else None,
            "ci95": ci,
            "degenerate": ci[0] == ci[1] if ci else None,
            "defined_draws": len(draws),
        },
    }


def summarize(rows: list[dict]) -> dict:
    """Require enriched attempt rows with strategy, family, side and expected_action."""
    if type(rows) is not list or len(rows) != 1320:
        raise ValueError("Expected the complete CTX46 panel")
    breakdown = ctx45_breakdown.summarize(rows)
    slots = {}
    for row in rows:
        if "side" not in row or row.get("protocol", "ctx46-1") != "ctx46-1":
            raise ValueError("Missing twin side or incompatible protocol")
        if row.get("strategy") != STRATEGIES[row["arm"]]:
            raise ValueError("Unbound CTX46 strategy")
        slots[row["ordinal"], row["rep"], row["arm"]] = row

    groups = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: [0] * 4)))
    for (q, rep, arm), row in slots.items():
        if arm != "baseline":
            continue
        other = _events(slots[q, rep, "candidate"])
        for name, (eligible, a) in _events(row).items():
            allowed, b = other[name]
            cell = groups[name][row["domain"]][row["family"]]
            if eligible and allowed:
                cell[int(a) + 2 * int(b)] += 1

    paired = ctx44_pairing.summarize(rows, families_per_domain=22)
    for block in [paired["overall"], *paired["by_domain"].values()]:
        block["risks"] = {}
    for name, domains in groups.items():
        strata = []
        for domain, families in sorted(domains.items()):
            group = [families[key] for key in sorted(families)]
            strata.append(group)
            paired["by_domain"][domain]["risks"][name] = _risk([group], paired["bootstrap"])
        paired["overall"]["risks"][name] = _risk(strata, paired["bootstrap"])
    return {
        **paired,
        "schema": "ctx46.metrics.v1",
        "protocol": "ctx46-1",
        "strategies": STRATEGIES.copy(),
        "breakdown": breakdown,
    }
