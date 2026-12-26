"""Frozen negative-family risk control for local, read-only evidence support.

Use separate domains for selection and evaluation. The binomial model assumes
independent representative families. Domain-level sensitivity is also reported.
These are conditional false acceptance rates, not posterior confidence or a
guarantee about future traffic. Never treat a calibration decision as approval.
"""

from collections import defaultdict
from dataclasses import dataclass

from scripts.ctx49_risk import upper
from scripts.ctx50_semantics import Signals

POLICIES = ("contrast", "bounded", "strict")
ABSTAIN = "abstain"
MAX_RISK = 0.05


@dataclass(frozen=True)
class Twin:
    domain: str
    family: str
    subject: str
    changed: int
    valid: Signals | None
    invalid: Signals | None


def _validate(rows):
    if not rows:
        raise ValueError("Empty panel")
    for r in rows:
        if (
            type(r) is not Twin
            or type(r.changed) is not int
            or r.changed not in (0, 1)
            or not all(
                type(x) is str and x.strip() == x and x and x.isprintable()
                for x in (r.domain, r.family, r.subject)
            )
        ):
            raise ValueError("Invalid family")
        for arm in (r.valid, r.invalid):
            if arm is None:
                continue
            if type(arm) is not Signals:
                raise ValueError("Invalid signal")
            last = (True, True)
            for name in ("argmax", *POLICIES):
                pair = getattr(arm, name)
                if (
                    type(pair) is not tuple
                    or len(pair) != 2
                    or any(
                        type(x) is not bool or x and not prev
                        for x, prev in zip(pair, last, strict=True)
                    )
                ):
                    raise ValueError("Inconsistent signal")
                last = pair
    if any(
        len({getattr(row, key).casefold() for row in rows}) != len(rows)
        for key in ("subject", "family")
    ):
        raise ValueError("Repeated family or subject")


def _stats(rows, name, *, tests):
    def pick(obs):
        if obs is None or name == ABSTAIN:
            return (False, False)
        return getattr(obs, name)

    hits = sum(all(pick(r.valid)) for r in rows)
    failures = [r for r in rows if pick(r.invalid)[r.changed]]
    groups = {r.domain for r in rows}
    affected = {r.domain for r in failures}
    n = len(rows)
    return dict(
        n=n,
        accepted=hits,
        supported_fields=sum(sum(pick(r.valid)) for r in rows),
        missed=n - hits,
        bad_fields=len(failures),
        bad_compositions=sum(all(pick(r.invalid)) for r in rows),
        risk_upper=upper(len(failures), n, tests=tests),
        affected_domains=len(affected),
        domains=len(groups),
        domain_upper=upper(len(affected), len(groups), tests=tests),
        ineligible_positive=sum(r.valid is None for r in rows),
        ineligible_negative=sum(r.invalid is None for r in rows),
    )


def calibrate(calibration):
    rows = tuple(calibration)
    _validate(rows)
    report = {p: _stats(rows, p, tests=len(POLICIES)) for p in POLICIES}
    eligible = [p for p, r in report.items() if r["risk_upper"] <= MAX_RISK and r["accepted"] > 0]
    # A more restrictive rule wins ties. No threshold fitting on holdout.
    name = max(eligible, key=lambda p: (report[p]["accepted"], POLICIES.index(p)), default=ABSTAIN)
    return {"selection": name, "calibration": report}


def validate(calibration, held_out, *, selected):
    bank = tuple(calibration)
    result = calibrate(bank)
    if type(selected) is not str or selected != result["selection"]:
        raise ValueError("Selection drift")
    rows = tuple(held_out)
    _validate(rows)
    for name in ("domain", "family", "subject"):
        seen = {getattr(r, name).casefold() for r in bank}
        if any(getattr(r, name).casefold() in seen for r in rows):
            raise ValueError("Calibration and validation overlap")
    # Test the locked choice once. Comparators below are descriptive only.
    locked = _stats(rows, selected, tests=1)
    by_domain = defaultdict(list)
    for row in rows:
        by_domain[row.domain].append(row)
    return {
        **result,
        "locked": locked,
        "held_out_by_domain": {
            d: _stats(g, selected, tests=1) for d, g in sorted(by_domain.items())
        },
        "descriptive": {p: _stats(rows, p, tests=len(POLICIES) + 1) for p in ("argmax", *POLICIES)},
        "risk_supported": selected != ABSTAIN
        and locked["risk_upper"] <= MAX_RISK
        and locked["accepted"] > 0,
    }
