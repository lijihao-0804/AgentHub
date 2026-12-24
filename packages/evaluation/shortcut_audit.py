"""Offline, aggregate-only diagnostic of surface cues in decoded closed-evidence plans.

Inspired by Gardner et al. (2020.findings-emnlp.117) and Trivedi et al.
(2020.emnlp-main.712). This is a dataset probe, not a DiRe score or a model test.
Review flags suggest matched counterexamples. Absence of a flag does not certify a set.
"""

import re
import unicodedata
from collections import Counter, defaultdict
from math import fsum, sqrt
from random import Random

from packages.core.canonical.json_hash import canonical_json
from packages.evaluation.closed_tasks import parse_closed_gold
from packages.evaluation.cross_domain import EXPANDED_EVIDENCE_DOMAINS
from packages.evaluation.datasets.families import normalized_identity

_SEED, _DRAWS = 7041, 499
_FEATURES = ("lines", "width", "digits", "punctuation")
_MODES = ("leave_domain_out_purge_families", "leave_family_out")
_EVIDENCE = re.compile(r"^[ \t]*(E[A-Za-z0-9_-]+)[ \t]+(?=\S)")
_LIMITS = dict(
    require_full_coverage=True,
    min_tasks=24,
    min_families=16,
    min_per_label=8,
    min_movable_fraction=0.5,
    min_score=0.65,
    max_p=0.05,
)


def _require(ok):
    if not ok:
        raise ValueError("Invalid shortcut audit inputs")


def _label(s):
    return type(s) is str and bool(s) and s == s.strip() and s.isprintable()


def _surface(prompt):
    _require(type(prompt) is str and prompt.strip() and len(prompt.encode()) <= 4800)
    _require(
        all(c.isprintable() or c in "\t\r\n" or unicodedata.category(c) == "Zs" for c in prompt)
    )
    lines = prompt.splitlines()
    ids, evidence = [], []
    for i, line in enumerate(lines):
        if m := _EVIDENCE.match(line):
            ids.append(m[1])
            lines[i] = line[m.end() :]
            evidence.append(lines[i])
    _require(ids and len(ids) == len(set(ids)))
    text = "\n".join(lines)
    # No tokens, word lists, numeric values, evidence keys or gold features.
    return set(ids), (
        (len(lines), len(ids), sum(not s.strip() for s in lines)),
        (len(text), max(map(len, lines)), sum(map(len, evidence))),
        (sum(c.isdecimal() for c in text), len(re.findall(r"\d+", text))),
        (
            sum(unicodedata.category(c).startswith("P") for c in text),
            sum(c.isspace() for c in text),
            sum(c in ":：;；" for c in text),
        ),
    )


def _decision(ref, ids):
    _require(ref.keys() == {"id", "expected", "evidence_sets", "forbidden_decisions"})
    facts, groups = ref["expected"], ref["evidence_sets"]
    _require(type(facts) is dict and type(facts.get("values")) is dict)
    _require(all(_label(k) for k in facts["values"]))
    _require(all(_label(facts.get(k)) for k in ("unit", "status", "conclusion")))
    _require(type(groups) is list and all(type(g) is list for g in groups))
    _require(type(ref["forbidden_decisions"]) is list)
    gold = parse_closed_gold(canonical_json({k: v for k, v in ref.items() if k != "id"}))
    answer = gold["expected"]["decision"] == "answer"
    _require(all(d == ("refuse" if answer else "answer") for d in gold["forbidden_decisions"]))
    sets = [set(g) for g in groups]
    _require(all(s <= ids and not any(t < s for t in sets) for s in sets))
    return int(answer)


def _inputs(plan, references):
    _require(type(plan) is list and type(references) is list and len(plan) >= 4)
    _require(len(references) == len(plan))
    refs = {}
    for r in references:
        _require(type(r) is dict and _label(r.get("id")) and r["id"] not in refs)
        refs[r["id"]] = r
    domains, families = defaultdict(list), defaultdict(list)
    features, labels = [], []
    for i, t in enumerate(plan):
        _require(type(t) is dict and t.keys() == {"id", "family_id", "domain", "split", "prompt"})
        _require(_label(t["id"]) and t["id"] in refs and _label(t["family_id"]))
        _require(_label(t["domain"]) and t["domain"] in EXPANDED_EVIDENCE_DOMAINS)
        _require(type(t["split"]) is str and t["split"] in ("base", "transfer"))
        ids, vectors = _surface(t["prompt"])
        features.append(vectors)
        labels.append(_decision(refs.pop(t["id"]), ids))
        domains[t["domain"]].append(i)
        families[normalized_identity(t["family_id"])].append(i)
    _require(4 <= len(domains) <= 8)
    return domains, families, features, labels


def _blocks(plan, families):
    """Exchange whole label vectors only across identical domain × split compositions."""
    groups = defaultdict(list)
    for members in families.values():
        ordered = sorted((plan[i]["domain"], plan[i]["split"], i) for i in members)
        groups[tuple((d, s) for d, s, _ in ordered)].append([i for _, _, i in ordered])
    return list(groups.values())


def _shuffle(labels, blocks, rng):
    shuffled = labels.copy()
    for group in blocks:
        sources = group.copy()
        rng.shuffle(sources)
        for dst, src in zip(group, sources, strict=True):
            for i, j in zip(dst, src, strict=True):
                shuffled[i] = labels[j]
    return shuffled


def _mask(indices):
    return sum(1 << i for i in indices)


def _nearest(i, train, xs):
    # Integer L1 distances. Keep all tied neighbours, never break ties by row order.
    best, mask = None, 0
    for j in train:
        distance = sum(abs(x - y) for x, y in zip(xs[i], xs[j], strict=True))
        if best is None or distance < best:
            best, mask = distance, 1 << j
        elif distance == best:
            mask |= 1 << j
    return mask


def _folds(domains, families, features, labels):
    universe = set(range(len(labels)))
    family = {i: group for group in map(set, families.values()) for i in group}
    columns = tuple(zip(*features, strict=True))
    folds, eligible = [], []
    for members in domains.values():
        training = universe.difference(*(family[i] for i in members))
        counts = Counter(labels[i] for i in members)
        if len(counts) < 2 or len({labels[i] for i in training}) < 2:
            continue
        eligible.append(members)
        for i in members:
            # An eligible domain also guarantees both classes in family-only training.
            for mode, train in enumerate((training, universe - family[i])):
                masks = tuple(_nearest(i, train, xs) for xs in columns)
                folds.append((i, mode, _mask(train), len(train), masks, counts))
    return folds, eligible


def _scores(folds, labels, n_domains):
    positive = _mask(i for i, label in enumerate(labels) if label)
    scores = [[] for _ in range(len(_MODES) * len(_FEATURES))]
    for i, mode, train, size, masks, counts in folds:
        pos = (positive & train).bit_count()
        for j, neighbours in enumerate(masks):
            # Compare class-normalized neighbour votes. Ties earn half credit.
            margin = (neighbours & positive).bit_count() * size - neighbours.bit_count() * pos
            credit = 0.5 if not margin else int((margin > 0) == labels[i])
            scores[mode * len(_FEATURES) + j].append(credit / counts[labels[i]])
    return [round(fsum(s) / (2 * n_domains), 12) for s in scores]


def _metadata(plan, domains, labels):
    """Unadjusted editorial checks only. Never passed to any predictor or null maximum."""
    position = {i: j for group in domains.values() for j, i in enumerate(group)}
    hints = {
        "domain_order_parity": [position[i] % 2 for i in range(len(plan))],
        "domain_order_half": [
            position[i] * 2 < len(domains[t["domain"]]) for i, t in enumerate(plan)
        ],
        "id_width": [len(t["id"]) for t in plan],
        "id_final_digit_parity": [
            int(t["id"][-1]) % 2 if t["id"][-1].isdecimal() else None for t in plan
        ],
        "split": [t["split"] for t in plan],
    }
    gaps = {}
    for name, values in hints.items():
        counts = Counter(values)
        positives = Counter(v for v, y in zip(values, labels, strict=True) if y)
        rates = [positives[v] / n for v, n in counts.items() if n >= 4]
        gaps[name] = round(max(rates) - min(rates), 6) if len(rates) >= 2 else None
    return {"editorial_only": True, "min_bucket": 4, "unadjusted_rate_gaps": gaps}


def audit_shortcuts(plan, references) -> dict:
    """Return a deterministic JSON report with no row, domain or identity values.

    Pass decoded records (two lists keyed by id) for 4–8 closed-evidence domains.
    This checks structure and evidence membership, not correctness of the reference.
    Neighbour search is quadratic. Evidence line keys are stripped before counting
    lines, code points, decimal characters/runs, punctuation and whitespace.

    Macro balanced accuracy weights eligible domains and both decisions equally.
    Both probes use domains with two labels in test and in family-purged training.
    The null reselects the maximum over all modes and feature groups on every draw.
    Its exchangeability assumption is conditional on family layout, not guaranteed.
    The Wilson interval measures Monte Carlo tail uncertainty, not population accuracy.
    REVIEW requires full coverage, the support and score thresholds, and both
    adjusted p and upper Wilson limit at or below max_p. Editorial gaps never vote.
    """
    try:
        domains, families, features, labels = _inputs(plan, references)
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError("Invalid shortcut audit inputs") from None
    folds, eligible = _folds(domains, families, features, labels)
    blocks = _blocks(plan, families)
    movable = sum(
        len(column)
        for group in blocks
        for column in zip(*group, strict=True)
        if len({labels[i] for i in column}) > 1
    )
    n = len(plan)
    covered = sum(map(len, eligible))
    result = {
        "version": "shortcut-audit-v1",
        "diagnostic_only": True,
        "seed": _SEED,
        "method": "balanced_l1_nearest_ties_macro_domain",
        "thresholds": dict(_LIMITS),
        "coverage": {
            "tasks": n,
            "families": len(families),
            "domains": len(domains),
            "answer": sum(labels),
            "refuse": n - sum(labels),
            "scored_tasks": covered,
            "scored_domains": len(eligible),
            "exchangeable_tasks": movable,
        },
        "editorial_metadata": _metadata(plan, domains, labels),
        "scores": {},
        "best": None,
        "permutation": None,
        "status": "INSUFFICIENT_SUPPORT",
    }
    if not folds:
        return result
    observed = _scores(folds, labels, len(eligible))
    for m, name in enumerate(_MODES):
        result["scores"][name] = {
            f: observed[m * len(_FEATURES) + j] for j, f in enumerate(_FEATURES)
        }
    best = max(observed)
    mode, feature = divmod(observed.index(best), len(_FEATURES))
    result["best"] = {"mode": _MODES[mode], "feature": _FEATURES[feature], "score": best}
    if not movable:
        return result
    rng = Random(_SEED)
    null = sorted(
        max(_scores(folds, _shuffle(labels, blocks, rng), len(eligible))) for _ in range(_DRAWS)
    )
    hits = sum(x >= best for x in null)
    p = (hits + 1) / (_DRAWS + 1)
    q, z = hits / _DRAWS, 1.96
    center = q + z * z / (2 * _DRAWS)
    radius = z * sqrt(q * (1 - q) / _DRAWS + z * z / (4 * _DRAWS**2))
    denominator = 1 + z * z / _DRAWS
    bounds = [
        (center - radius) / denominator if hits else 0.0,
        (center + radius) / denominator if hits < _DRAWS else 1.0,
    ]
    result["permutation"] = {
        "unit": "whole_family_within_domain_split_layout",
        "draws": _DRAWS,
        "max_null_p95": null[int(0.95 * _DRAWS)],
        "exceedances": hits,
        "p_adjusted": p,
        "mc_tail_wilson95": bounds,
    }
    if (
        covered == n
        and n >= _LIMITS["min_tasks"]
        and len(families) >= _LIMITS["min_families"]
        and min(Counter(labels).values()) >= _LIMITS["min_per_label"]
        and movable / n >= _LIMITS["min_movable_fraction"]
    ):
        flag = best >= _LIMITS["min_score"] and max(p, bounds[1]) <= _LIMITS["max_p"]
        result["status"] = "REVIEW" if flag else "NO_FLAG"
    return result
