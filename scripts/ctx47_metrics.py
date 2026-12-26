"""CTX47 native matched panel. Only fixed labels and aggregate metrics leave.

Both arms share a prompt. Strategy identifies the arm even for legacy rows
without protocol. The 2-family DEV grid cannot stand in for a full panel.
"""

from collections import defaultdict

from scripts import ctx44_pairing, ctx45_breakdown, ctx46_metrics

STRATEGIES = {"baseline": "resolved", "candidate": "adaptive"}
_FAMILIES = 16
_PROTOCOL = "ctx47-1"


def _validate_panel(rows):
    if type(rows) is not list or len(rows) != 5 * _FAMILIES * 2 * 3 * 2:
        raise ValueError("Expected the complete CTX47 panel")
    for row in rows:
        if type(row) is not dict:
            raise ValueError("Expected a CTX47 attempt")
        arm = row.get("arm")
        window = row.get("window", 1536)
        if (
            type(arm) is not str
            or arm not in STRATEGIES
            or row.get("strategy") != STRATEGIES[arm]
            or row.get("protocol", _PROTOCOL) != _PROTOCOL
            or row.get("evidence", "ctx47") != "ctx47"
            or type(window) is not int
            or window != 1536
            or row.get("side") not in ("a", "b")
        ):
            raise ValueError("Incompatible CTX47 trial binding")


def _add_risks(rows, paired):
    # The shared validators have checked the complete grid and twin membership.
    slots = {(r["ordinal"], r["rep"], r["arm"]): r for r in rows}
    groups = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: [0] * 4)))
    for (q, rep, arm), row in slots.items():
        if arm != "baseline":
            continue
        other = ctx46_metrics._events(slots[q, rep, "candidate"])
        for name, (eligible, a) in ctx46_metrics._events(row).items():
            allowed, b = other[name]
            # Keep zero-eligible families in the domain sampling frame.
            cell = groups[name][row["domain"]][row["family"]]
            if eligible and allowed:
                cell[int(a) + 2 * int(b)] += 1

    for block in [paired["overall"], *paired["by_domain"].values()]:
        block["risks"] = {}
    for name, domains in groups.items():
        strata = []
        for domain, families in sorted(domains.items()):
            group = [families[key] for key in sorted(families)]
            strata.append(group)
            paired["by_domain"][domain]["risks"][name] = ctx46_metrics._risk(
                [group], paired["bootstrap"]
            )
        paired["overall"]["risks"][name] = ctx46_metrics._risk(strata, paired["bootstrap"])


def summarize(rows: list[dict]) -> dict:
    """Pair by question and repeat, resampling complete families within domains."""
    _validate_panel(rows)
    breakdown = ctx45_breakdown.summarize(rows, families_per_domain=_FAMILIES)
    paired = ctx44_pairing.summarize(rows, families_per_domain=_FAMILIES)
    _add_risks(rows, paired)
    return {
        **paired,
        "schema": "ctx47.metrics.v1",
        "protocol": _PROTOCOL,
        "strategies": STRATEGIES.copy(),
        "breakdown": breakdown,
    }
