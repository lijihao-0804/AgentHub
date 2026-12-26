"""Aggregate a complete CTX44 through CTX47 experiment without emitting individual identifiers.

accuracy counts attempts, all3/any3 count questions. Cost per success includes
failed attempts. Common successes match question AND repetition. For first-token
comparisons both observations must exist. Delta quantiles summarize paired
differences, not differences between marginal quantiles.
"""

from collections import defaultdict
from math import fsum, isfinite

from scripts.ctx43_cost import _latency
from scripts.ctx43_stats import paired

_ARMS = ("baseline", "candidate")
_FIELDS = {
    "ordinal",
    "family",
    "domain",
    "arm",
    "rep",
    "passed",
    "elapsed_ms",
    "first_ms",
    "cost_cny",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
}


def _index(
    rows: list[dict], families_per_domain: int, *, diagnostics: bool = False
) -> tuple[dict, dict]:
    if type(families_per_domain) is not int or families_per_domain not in (10, 16, 20, 22):
        raise ValueError(
            "expected 10 or 20 families per domain for legacy studies, 22 for CTX46, 16 for CTX47"
        )
    question_count = 5 * families_per_domain * 2
    attempts = question_count * 3 * len(_ARMS)
    if type(rows) is not list or len(rows) != attempts:
        raise ValueError(f"expected exactly {attempts} attempts")
    required = (
        _FIELDS if not diagnostics else {"ordinal", "rep", "arm", "family", "domain", "passed"}
    )
    slots = {}
    sides = {}
    native = families_per_domain == 16
    explicit = native or (
        families_per_domain == 22 and any(type(r) is dict and "side" in r for r in rows)
    )
    # Reduced metrics projections may omit strategy throughout the panel.
    strategies = native and any(type(r) is dict and "strategy" in r for r in rows)
    owners = {}
    questions = defaultdict(set)
    domains = defaultdict(set)
    for row in rows:
        if type(row) is not dict or not required <= row.keys():
            raise ValueError("missing attempt fields")
        q, rep, arm = row["ordinal"], row["rep"], row["arm"]
        family, domain = row["family"], row["domain"]
        if (
            type(q) is not int
            or not 0 <= q < question_count
            or type(rep) is not int
            or rep not in (0, 1, 2)
            or type(arm) is not str
            or arm not in _ARMS
            or type(row["passed"]) is not bool
            or any(
                type(s) is not str or not s.isprintable() or not s or s != s.strip()
                for s in (family, domain)
            )
        ):
            raise ValueError("invalid attempt identity or outcome")
        if native:
            if domain not in ("refund", "research", "education", "memory", "ledger"):
                raise ValueError("invalid CTX47 domain")
            expected = "resolved" if arm == "baseline" else "adaptive"
            if strategies and row.get("strategy") != expected:
                raise ValueError("invalid CTX47 strategy")
        if (q, rep, arm) in slots:
            raise ValueError("duplicate attempt")
        if owners.setdefault(q, (family, domain)) != (family, domain):
            raise ValueError("inconsistent question membership")
        slots[q, rep, arm] = row
        questions[family].add(q)
        domains[domain].add(family)
        if explicit:
            side = row.get("side")
            if type(side) is not str or side not in ("a", "b"):
                raise ValueError("invalid twin side")
            if sides.setdefault((family, side), q) != q:
                raise ValueError("inconsistent twin side")
        if diagnostics:
            continue
        for key in ("elapsed_ms", "first_ms", "cost_cny"):
            value = row[key]
            if key == "first_ms" and value is None:
                continue
            if type(value) not in (int, float) or value < 0 or not isfinite(value):
                raise ValueError("invalid cost or timing")
        if row["first_ms"] is not None and row["first_ms"] > row["elapsed_ms"]:
            raise ValueError("first output exceeds elapsed time")
        for key in ("input_tokens", "output_tokens", "cached_tokens"):
            value = row[key]
            if key == "cached_tokens" and value is None:
                continue
            if type(value) is not int or value < 0 or not isfinite(value):
                raise ValueError("invalid token count")
        if row["cached_tokens"] is not None and row["cached_tokens"] > row["input_tokens"]:
            raise ValueError("cache exceeds input")

    # Distinct in-range slots exhaust the grid. Each family must belong to one domain.
    if (
        len(domains) != 5
        or any(len(group) != families_per_domain for group in domains.values())
        or len(questions) != 5 * families_per_domain
        or any(len(group) != 2 for group in questions.values())
    ):
        raise ValueError("unbalanced or cross-domain families")
    return slots, questions


def _usage(rows: list[dict]) -> dict:
    successes = sum(row["passed"] for row in rows)
    total = fsum(row["cost_cny"] for row in rows)
    cache = [row["cached_tokens"] for row in rows if row["cached_tokens"] is not None]
    return {
        **_latency(rows),
        "successes": successes,
        "cost_cny": total,
        "failed_cost_cny": fsum(row["cost_cny"] for row in rows if not row["passed"]),
        "cost_per_success_cny": total / successes if successes else None,
        "input_tokens": sum(row["input_tokens"] for row in rows),
        "output_tokens": sum(row["output_tokens"] for row in rows),
        "cached_tokens": sum(cache) if len(cache) == len(rows) else None,
        "cache_observed": len(cache),
    }


def _enrich(block: dict, pairs: list[tuple]) -> None:
    common = [(a, b) for a, b in pairs if a["passed"] and b["passed"]]
    comparison = {"pairs": len(common)}
    for i, arm in enumerate(_ARMS):
        block[arm].update(_usage([pair[i] for pair in pairs]))
        comparison[arm] = _latency(
            [
                {
                    "elapsed_ms": pair[i]["elapsed_ms"],
                    "first_ms": pair[i]["first_ms"]
                    if all(r["first_ms"] is not None for r in pair)
                    else None,
                }
                for pair in common
            ]
        )
    comparison["delta"] = _latency(
        [
            {
                key: b[key] - a[key] if a[key] is not None and b[key] is not None else None
                for key in ("elapsed_ms", "first_ms")
            }
            for a, b in common
        ]
    )
    # Opposite-signed paired differences can overflow during interpolation.
    for field in ("elapsed_ms", "first_ms"):
        for key in ("p50", "p95"):
            value = comparison["delta"][field][key]
            if value is not None and not isfinite(value):
                raise ValueError("paired latency exceeds numeric range")
    block["common_success"] = comparison


def summarize(rows: list[dict], *, families_per_domain: int = 10) -> dict:
    """Return overall and by_domain statistics with paired family percentile CIs.

    Use 20 families for CTX45, 22 for CTX46 and 16 with explicit sides for CTX47.
    The legacy small_sample warning uses a separate threshold of 10 families.
    """
    try:
        slots, questions = _index(rows, families_per_domain)
        outcomes = []
        groups = defaultdict(list)
        for q in range(2 * len(questions)):
            for rep in (0, 1, 2):
                pair = tuple(slots[q, rep, arm] for arm in _ARMS)
                groups[pair[0]["domain"]].append(pair)
                for row in pair:
                    outcomes.append(
                        {
                            "family": row["family"],
                            "domain": row["domain"],
                            "side": row["side"]
                            if families_per_domain == 16
                            else ("a" if q == min(questions[row["family"]]) else "b"),
                            "window": 1,
                            "arm": row["arm"],
                            "rep": rep,
                            "passed": row["passed"],
                        }
                    )
        stats = paired(outcomes)
        result = stats["windows"]["1"]
        _enrich(result["overall"], [pair for group in groups.values() for pair in group])
        for domain, group in groups.items():
            _enrich(result["by_domain"][domain], group)
    except OverflowError as exc:
        raise ValueError("measurement exceeds numeric range") from exc
    return {"schema": "ctx44.paired.v1", "bootstrap": stats["bootstrap"], **result}
