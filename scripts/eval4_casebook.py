"""Offline quality gate and balanced layout for paired STABLE casebooks.

Only for privately held synthetic material. Return indices and aggregate checks,
never prompts, decisions, evidence strings, reviewer notes or stable case IDs.
A passing audit does not grant an exposure or publish a dataset.
"""

from collections import Counter, defaultdict, deque

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.cross_domain import EXPANDED_EVIDENCE_DOMAINS
from packages.evaluation.datasets.families import normalized_identity
from packages.evaluation.decision_risk import balanced_policy_cells, policy_coverage
from packages.evaluation.paired_order import order_slots
from packages.evaluation.reference_audit import compare_references
from packages.evaluation.shortcut_audit import audit_shortcuts
from scripts.eval4_runtime import STABILITY_METHODS, STABLE, prepare_cases

_LAYOUT = "paired-cell-layout-v1"
PROPORTIONAL_LAYOUT = "paired-prefix-layout-v1"


def _rank(*parts):
    return canonical_json_hash([_LAYOUT, *parts])


def _cells(plan, refs):
    domains = defaultdict(list)
    for index, task in enumerate(plan):
        domains[task["domain"]].append(index)
    if set(domains) != set(EXPANDED_EVIDENCE_DOMAINS):
        raise ValueError("Missing expected domain")
    for domain in sorted(domains):
        indices = domains[domain]
        if not balanced_policy_cells(policy_coverage([plan[i] for i in indices], refs)):
            raise ValueError("Expected all split and policy cells in equal numbers")
        buckets = defaultdict(list)
        for i in indices:
            t = plan[i]
            scope = int("answer" in refs[t["id"]]["forbidden_decisions"])
            buckets[int(t["split"] == "transfer"), scope].append(i)
        yield domain, buckets


def _layout(plan, refs):
    # For each set of four tasks within a domain, put one task per
    # split x authorization cell into the block. Rotate the first arm on
    # alternate sets. Margins remain exactly balanced even for odd cells.
    tiles = []
    for domain, cells in _cells(plan, refs):
        offset = int(_rank("offset", domain), 16) % 2
        for group in cells.values():
            group.sort(key=lambda i: _rank("family", plan[i]["family_id"]))
        for round_no in range(len(cells[0, 0])):
            pair = [[], []]
            for (split, scope), group in sorted(cells.items()):
                side = (split + scope + offset + round_no) % 2
                pair[side].append(group[round_no])
            tiles.append((round_no, _rank("tile", domain, round_no), pair))
    tiles.sort()
    indices = []
    for start in range(0, len(tiles), 2):
        block = tiles[start : start + 2]
        sides = []
        for side in (0, 1):
            items = [i for _, _, pair in block for i in pair[side]]
            sides.append(sorted(items, key=lambda i: _rank("block", plan[i]["family_id"])))
        for even, odd in zip(*sides, strict=True):
            indices.extend((even, odd))
    return indices


def _proportional(plan, indices):
    """Reorder each first-arm lane while preserving its per-domain FIFO.

    At prefix t, a domain with n of N positions must have floor(t*n/N)
    or ceil(t*n/N) tasks. Dispatch eligible tasks by earliest deadline.
    Restrict the permutation to one parity so no task changes leading arm.
    """
    result = list(indices)
    for side in (0, 1):
        queues = defaultdict(deque)
        for i in indices[side::2]:
            queues[plan[i]["domain"]].append(i)
        counts = {d: len(q) for d, q in queues.items()}
        size = sum(counts.values())
        used = Counter()
        for t in range(1, size + 1):
            choices = (
                (
                    ((used[d] + 1) * size + n - 1) // n,
                    _rank(PROPORTIONAL_LAYOUT, side, t, d),
                    d,
                )
                for d, n in counts.items()
                if used[d] * size < t * n
            )
            _, _, domain = min(choices)
            result[side + 2 * (t - 1)] = queues[domain].popleft()
            used[domain] += 1
            if any(abs(used[d] * size - t * n) >= size for d, n in counts.items()):
                raise ValueError("Prefix quota violation")
    return result


def _scheduled_gap(plan):
    """Worst domain count discrepancy over *planned* dispatch prefixes."""
    counts = Counter(t["domain"] for t in plan)
    actual = Counter()
    total = len(plan)
    gap = 0
    for t, (i, _, _) in enumerate(order_slots(total), start=1):
        actual[plan[i]["domain"]] += 1
        for d, n in counts.items():
            gap = max(gap, abs(actual[d] * total - t * n))
    return {"max_domain_gap_numerator": gap, "denominator": total}


def _audit_order(plan, refs):
    # Check against actual planned visits, independently of layout code.
    slots = order_slots(len(plan))
    first = {}
    for i, arm, wave in slots:
        first.setdefault((wave, i), arm)
    if len(first) != 3 * len(plan):
        raise ValueError("Unexpected schedule")
    counts = Counter()
    for (wave, i), arm in first.items():
        t = plan[i]
        scope = refs[t["id"]]["expected"]["decision"]
        for split, choice in [(t["split"], scope), (t["split"], None), (None, scope)]:
            counts[wave, t["domain"], split, choice, arm] += 1
    one_sided = imbalanced = max_gap = 0
    for domain, groups in _cells(plan, refs):
        for wave in range(3):
            for split in ("base", "transfer", None):
                for scope in ("answer", "refuse", None):
                    if split is scope is None:
                        continue
                    a, b = (counts[wave, domain, split, scope, k] for k in (0, 1))
                    gap = abs(a - b)
                    full = split is not None and scope is not None
                    if full:
                        one_sided += min(a, b) == 0
                        max_gap = max(max_gap, gap)
                    imbalanced += gap > (len(groups[0, 0]) % 2 if full else 0)
    return {
        "one_sided_cell_waves": one_sided,
        "imbalanced_margins_or_cells": imbalanced,
        "max_cell_gap": max_gap,
    }


def _disjoint(plan, previous):
    if not isinstance(previous, list):
        raise ValueError("Prior plans must be explicit")
    indices = [set(), set(), set()]
    for is_new, rows in ((False, previous), (True, plan)):
        for t in rows:
            for field, seen in zip(("id", "family_id", "prompt"), indices, strict=True):
                if not isinstance(t, dict) or not isinstance(t.get(field), str):
                    raise ValueError("Incomplete prior identity")
                normalized = normalized_identity(t[field])
                if not normalized or (is_new and normalized in seen):
                    raise ValueError("Overlapping identity, family or normalized prompt")
                seen.add(normalized)
    return len(indices[2]) - len(plan)


def check_independent(plan, references, independent, *, previous):
    """Require disjoint case identities and complete, independently matched proofs."""
    if not isinstance(plan, list) or not 0 < len(plan) <= 512:
        raise ValueError("Invalid case count")
    audit = compare_references(plan, references, independent)
    if not audit["passed"]:
        raise ValueError("Unresolved reference review")
    prior_count = _disjoint(plan, previous)
    refs = {t["id"]: t for t in references}
    reviews = {t["id"]: t for t in independent}
    for k, ref in refs.items():
        if set(map(frozenset, ref["evidence_sets"])) != set(
            map(frozenset, reviews[k]["evidence_sets"])
        ):
            raise ValueError("Unconfirmed alternatives in scoring reference")
    return audit, prior_count


def prepare_layout(
    plan, references, independent, *, previous, method=STABLE, development=False, layout=_LAYOUT
):
    """Return a deterministic permutation, plus preflight for the actual new order.

    Use the same development flag and order for the plan, references and
    independent reviews in prepare_cases. Both splits require the full preflight.
    Explicitly report zero archival coverage. Exact
    disjointness alone does not exclude semantic overlap.
    """
    if type(development) is not bool:
        raise ValueError("Invalid development flag")
    if layout not in (_LAYOUT, PROPORTIONAL_LAYOUT):
        raise ValueError("Unknown eight-domain layout")
    if method not in STABILITY_METHODS:
        raise ValueError("Expected an eight-domain stability method")
    _, prior_count = check_independent(plan, references, independent, previous=previous)
    refs = {t["id"]: t for t in references}
    reviews = {t["id"]: t for t in independent}
    indices = _layout(plan, refs)
    prefix = {}
    if layout == PROPORTIONAL_LAYOUT:
        before = _scheduled_gap([plan[i] for i in indices])
        indices = _proportional(plan, indices)
        prefix["scheduled_prefix"] = {
            "original": before,
            "proposed": _scheduled_gap([plan[i] for i in indices]),
        }
    arranged = [plan[i] for i in indices]
    keys = [r["id"] for r in arranged]
    gold = [refs[k] for k in keys]
    reviewed = [reviews[k] for k in keys]
    _, method_hash = prepare_cases(
        arranged, gold, independent=reviewed, method=method, development=development
    )
    checks = _audit_order(arranged, refs)
    if checks["imbalanced_margins_or_cells"]:
        raise ValueError("Unbalanced leading arm")
    return indices, {
        "layout": layout,
        **prefix,
        "tasks": len(keys),
        "prior_unique_prompts": prior_count,
        "prior_digest": canonical_json_hash(previous),
        "before": _audit_order(plan, refs),
        "after": checks,
        "method": method_hash,
        "shortcut": audit_shortcuts(arranged, gold),
    }
