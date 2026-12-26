"""Paired offline delivery counts for CTX49. No retrieval or answer scoring.

Following MuSiQue (2022.tacl-1.31), isolate unknown targets from explicit
denials. Inspired by ALCE (2023.emnlp-main.398), separate completeness from
potentially extraneous evidence. Delivery cannot establish actual citation use.
"""

from collections import Counter

from scripts.ctx43_cases import validate_cases


def _delivery(row, available):
    if type(row) is not list or any(type(x) is not str or x not in available for x in row):
        raise ValueError("Expected a list of original event IDs for this case")
    ids = set(row)
    if len(ids) != len(row):
        raise ValueError("Repeated delivery ID")
    return ids


def _pair(case, before, after):
    available = {event["id"] for event in case["events"]}
    left = _delivery(before, available)
    right = _delivery(after, available)
    gold = case["gold"]
    groups = [set(group) for group in gold["groups"]]
    supporting = set.union(*groups)
    forbidden = set(gold["forbidden"])
    old = any(group <= left for group in groups)
    new = any(group <= right for group in groups)
    added = right - left
    counts = dict(
        questions=1,
        changed=int(before != after),
        reordered_only=int(left == right and before != after),
        complete_before=int(old),
        complete_after=int(new),
        gained=int(new and not old),
        lost=int(old and not new),
        complete_delta=int(new) - int(old),
        delivered_delta=len(right) - len(left),
        added_forbidden_questions=int(bool(added & forbidden)),
        gained_with_added_forbidden=int(new and not old and bool(added & forbidden)),
        added_without_support_questions=int(bool(added) and added.isdisjoint(supporting)),
    )
    for key, ids in (
        ("before", left),
        ("after", right),
        ("added", added),
        ("removed", left - right),
    ):
        counts[key] = len(ids)
        counts[f"{key}_supporting"] = len(ids & supporting)
        counts[f"{key}_forbidden"] = len(ids & forbidden)
        counts[f"{key}_other"] = len(ids - supporting - forbidden)
    return counts


def audit(cases, before, after):
    """Compare two ordered arrays of raw ID lists on validated CTX case pairs.

    Alignment is positional: reused local IDs cannot authenticate row order.
    Changed includes order alone. Supporting counts unique members of the
    union of alternatives per question. Complete requires one intact group,
    including evidence for unknown. All deltas are after minus before.
    """
    validate_cases(cases)
    for arm in (before, after):
        if type(arm) is not list or len(arm) != len(cases):
            raise ValueError("Expected one delivery per case in each arm")
    overall = Counter()
    domains = {}
    unknown = Counter()
    for case, left, right in zip(cases, before, after, strict=True):
        counts = _pair(case, left, right)
        overall.update(counts)
        domains.setdefault(case["domain"], Counter()).update(counts)
        if case["gold"]["action"] == "unknown":
            unknown.update(counts)
    return dict(
        schema="ctx49.coverage.v1",
        overall=dict(overall),
        by_domain={key: dict(domains[key]) for key in sorted(domains)},
        unanswerable={key: unknown[key] for key in overall},
    )
