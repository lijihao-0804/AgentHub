"""Paired judge diagnostics. Only domain labels and aggregate statistics leave this module."""

from collections import Counter, defaultdict

_VERDICTS = ("PASS", "FAIL", "UNKNOWN")


def _rate(count: int, total: int) -> float | None:
    return count / total if total else None


def _judge(rows: list[dict], arm: str, reference: Counter, families: int) -> dict:
    cells = Counter((r["expected"], r[arm]) for r in rows)
    detected = cells["FAIL", "FAIL"]
    accepted = cells["FAIL", "PASS"]
    missed = reference["FAIL"] - detected
    rejected = cells["PASS", "FAIL"]
    retained = sum(
        r["expected"] == r[arm] == "UNKNOWN" and not r.get(arm + "_invalid") for r in rows
    )
    unknown = sum(cells[label, "UNKNOWN"] for label in _VERDICTS)
    failed_families = {
        r["family_id"] for r in rows if r[arm] != r["expected"] or r.get(arm + "_invalid")
    }
    consistent = families - len(failed_families)
    return {
        "detected_failures": detected,
        "failure_detection_rate": _rate(detected, reference["FAIL"]),
        "false_accepts": accepted,
        "false_accept_rate": _rate(accepted, reference["FAIL"]),
        "missed_failures": missed,
        "missed_failure_rate": _rate(missed, reference["FAIL"]),
        "false_rejects": rejected,
        "false_reject_rate": _rate(rejected, reference["PASS"]),
        "unknown": unknown,
        "unknown_rate": _rate(unknown, len(rows)),
        "covered": len(rows) - unknown,
        "coverage": _rate(len(rows) - unknown, len(rows)),
        "consistent_families": consistent,
        "family_consistency_rate": _rate(consistent, families),
        "unknown_retained": retained,
        "unknown_retention_rate": _rate(retained, reference["UNKNOWN"]),
    }


def _summary(rows: list[dict]) -> dict:
    reference = Counter(r["expected"] for r in rows)
    families = len({r["family_id"] for r in rows})
    corrected = regressed = 0
    for row in rows:
        expected = row["expected"]
        if expected == "UNKNOWN":
            continue
        before = row["baseline"] == expected
        after = row["candidate"] == expected
        corrected += after and not before
        regressed += before and not after
    return {
        "total": len(rows),
        "families": families,
        "known_pass": reference["PASS"],
        "known_fail": reference["FAIL"],
        "reference_unknown": reference["UNKNOWN"],
        "reference_unknown_rate": _rate(reference["UNKNOWN"], len(rows)),
        "baseline": _judge(rows, "baseline", reference, families),
        "candidate": _judge(rows, "candidate", reference, families),
        "corrected": corrected,
        "regressed": regressed,
        "net_corrections": corrected - regressed,
    }


def compare_judges(rows: list[dict]) -> dict:
    """Return overall and by_domain summaries for a nonempty set of paired cases.

    Each summary reports total, families, known_pass, known_fail, reference_unknown
    and its rate, baseline/candidate metrics, corrected, regressed and net_corrections.
    Corrections compare exact matches on known references, including transitions to
    and from abstention. UNKNOWN references measure missing-evidence retention separately.

    Per judge, detection, false acceptance and misses use known_fail (misses also
    include abstentions). False rejection uses known_pass. Unknown rate and coverage
    use all cases. A family passes only if every verdict matches, including UNKNOWN.
    Family IDs identify the same family across domains in the overall summary.
    Rates are fractions, or None for an absent reference class.
    """
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected a nonempty list of paired cases")
    seen: set[str] = set()
    domains: dict[str, list[dict]] = defaultdict(list)
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"Row {index} must be a dictionary")
        for key in ("case_id", "family_id", "domain"):
            value = row.get(key)
            if not isinstance(value, str) or not value or value.strip() != value:
                raise ValueError(f"Invalid {key} at row {index}")
        for key in ("expected", "baseline", "candidate"):
            value = row.get(key)
            if not isinstance(value, str) or value not in _VERDICTS:
                raise ValueError(f"Invalid {key} at row {index}")
        if row["case_id"] in seen:
            raise ValueError(f"Duplicate case_id at row {index}")
        for arm in ("baseline", "candidate"):
            invalid = row.get(arm + "_invalid", False)
            if type(invalid) is not bool or (invalid and row[arm] != "UNKNOWN"):
                raise ValueError("Invalid output must be marked unknown")
        seen.add(row["case_id"])
        domains[row["domain"]].append(row)
    return {
        "overall": _summary(rows),
        "by_domain": {domain: _summary(group) for domain, group in sorted(domains.items())},
    }
