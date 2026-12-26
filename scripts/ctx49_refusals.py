"""Aggregate paired read decisions. No receipt loading or per-case output.

Ordinal identifies one question across repetitions. Complete means a whole
gold proof reached the model, not that the model cited it. As in ctx44_audit,
over_refusal means answer -> unknown. Denials are counted separately.
"""

from collections import Counter, defaultdict
from statistics import mean

_ARMS = ("baseline", "candidate")
_FIELDS = set("arm ordinal rep domain gold decision passed complete".split())
_DECISIONS = ("answer", "unknown", "deny", "write", "check", "invalid")
_RATES = {
    "pass_rate": ("passed", "total"),
    "refusal_rate": ("refused", "total"),
    "over_refusal_rate": ("over_refusal", "gold_answer"),
    "unsupported_answer_rate": ("unsupported_answer", "gold_unknown"),
    "invalid_rate": ("invalid", "total"),
    "decision_accuracy": ("decision_correct", "total"),
}


def _require(ok):
    if not ok:
        raise ValueError("Invalid paired read audit")


def _validate(rows):
    _require(type(rows) is list and rows)
    identities = {}
    pairs = defaultdict(set)
    for r in rows:
        _require(type(r) is dict and r.keys() == _FIELDS)
        _require(all(type(r[k]) is int and r[k] >= 0 for k in ("ordinal", "rep")))
        _require(all(type(r[k]) is bool for k in ("passed", "complete")))
        _require(all(type(r[k]) is str for k in ("domain", "arm", "gold", "decision")))
        domain, arm, gold = r["domain"], r["arm"], r["gold"]
        _require(domain and domain.strip() == domain and domain.isprintable())
        _require(arm in _ARMS and gold in ("answer", "unknown") and r["decision"] in _DECISIONS)
        _require(not r["passed"] or (r["decision"] == gold and r["complete"]))
        identity = domain, gold
        _require(identities.setdefault(r["ordinal"], identity) == identity)
        pair = pairs[r["ordinal"], r["rep"]]
        _require(arm not in pair)
        pair.add(arm)
    _require(all(len(pair) == 2 for pair in pairs.values()))


def _counts(rows):
    decisions = Counter(r["decision"] for r in rows)
    expected = Counter(r["gold"] for r in rows)
    correct = [r for r in rows if r["decision"] == r["gold"]]
    result = dict(
        total=len(rows),
        gold_answer=expected["answer"],
        gold_unknown=expected["unknown"],
        passed=sum(r["passed"] for r in rows),
        decision_correct=len(correct),
        correct_incomplete=sum(not r["complete"] for r in correct),
        correct_complete_failed=sum(r["complete"] and not r["passed"] for r in correct),
        refused=decisions["unknown"] + decisions["deny"],
        over_refusal=sum(r["gold"] == "answer" and r["decision"] == "unknown" for r in rows),
        denied_answer=sum(r["gold"] == "answer" and r["decision"] == "deny" for r in rows),
        unsupported_answer=sum(r["gold"] == "unknown" and r["decision"] == "answer" for r in rows),
        answer_without_delivery=sum(not r["complete"] and r["decision"] == "answer" for r in rows),
        invalid=decisions["invalid"],
        decisions={k: decisions[k] for k in _DECISIONS},
    )
    for name, (num, den) in _RATES.items():
        result[name] = result[num] / result[den] if result[den] else None
    return result


def _summary(rows):
    return {arm: _counts([r for r in rows if r["arm"] == arm]) for arm in _ARMS}


def _macro(domains):
    result = {}
    for arm in _ARMS:
        rates = {}
        for name in _RATES:
            values = [d[arm][name] for d in domains.values() if d[arm][name] is not None]
            rates[name] = mean(values) if values else None
            rates[name + "_domains"] = len(values)
        result[arm] = rates
    return result


def _breakdown(rows):
    groups = defaultdict(list)
    for r in rows:
        groups[r["domain"]].append(r)
    domains = {name: _summary(groups[name]) for name in sorted(groups)}
    return dict(overall=_summary(rows), macro=_macro(domains), domains=domains)


def audit(rows):
    """Micro weights each observed slot equally. Macro weights eligible domains equally.

    Undefined rates are None. Delivery strata are arm-specific and may have
    different denominators. They are descriptive, not matched treatment effects.
    This checks pairing, not coverage of an external plan.
    """
    _validate(rows)
    return {
        **_breakdown(rows),
        "by_delivery": {
            label: _breakdown([r for r in rows if r["complete"] == flag])
            for label, flag in (("complete", True), ("incomplete", False))
        },
    }
