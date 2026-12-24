"""Offline ScholarQA-CS2 overall preference agreement on the two assigned DEV slots.

Run: python -B -X utf8 scripts/eval4_scholar_agreement.py --source-dir LOCAL_ANNOTATION_DIR
Or:  python -B -X utf8 scripts/eval4_scholar_agreement.py --check-aggregate LOCAL_AGGREGATE_JSON

The latter audits a pinned, previously recorded local calculation. It cannot
recreate paired observations, assign folds, refit thresholds or resample rows.
Only aggregate numbers and provenance are printed. No file is written.

This analysis contains information from Allen Institute for AI (Ai2),
ai2-scholarqa-eval, offered under ODC-BY 1.0 for research/education.
Jena D. Hwang et al., Deep Research, Shallow Evaluation: A Case Study in
Meta-Evaluation for Long-Form QA Benchmarks (2026), §4 and Apps. A.2–A.3.
Links below are attribution only. This DEV diagnostic uses its own tie protocol.
No claim of adjudicated correctness, internal calibration or unseen test data.
"""

import argparse
import hashlib
import itertools
import json
import random
import sys
import unicodedata
from collections import Counter, defaultdict
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path, PureWindowsPath
from statistics import fmean

REV = "9aaab58c302569985825393926b55f93b7b5d4f3"
FILES = ("pairwise_dev_assigned_ann1.json", "pairwise_dev_assigned_ann2.json")
SHA = (
    "2064bb4a6f6e5b5562002c8d78d9dc77a4cc3d19dba9be922764c2e13be2fc31",
    "ebc09b94bd506d586acf3886c73dfdf75fe20140e14b5a56849dcf7388f0f165",
)

# Identifies the earlier two-implementation aggregate, never a replacement for the inputs.
REFERENCE_SHA256 = "e7908ae3ba2c36a61e9069275f37821298f0679fcdd217a105ada0f61cbad071"
CREDIT = {
    "database": "Allen Institute for AI (Ai2), ai2-scholarqa-eval, ScholarQA-CS2 assigned DEV",
    "revision": REV,
    "sources": [
        f"https://github.com/allenai/ai2-scholarqa-eval/blob/{REV}/"
        f"meta_evaluation/agreement_calculation/annotation/{name}"
        for name in FILES
    ],
    "paper": "Jena D. Hwang et al. (2026), https://arxiv.org/abs/2603.06942",
    "license": "ODC-BY 1.0 https://opendatacommons.org/licenses/by/1-0/",
    "use": "Local research and education. https://allenai.org/responsible-use",
    "interpretation": (
        "External overall preference only. No adjudication, factuality, evidence or refusal labels."
    ),
    "internal_calibration": False,
}
SEED = 721903
DRAWS = 10000
H, M = "preference_ranking_norm", "model_overall"
ZERO = Decimal(0)
ORDER = (1, 0, -1)  # left wins, tie, right wins


def cluster(q):
    s = " ".join(unicodedata.normalize("NFKC", q).casefold().split())
    return hashlib.sha256(s.encode("utf8")).digest()


def vector(v, reverse):
    if not isinstance(v, list) or len(v) != 2:
        return None
    if not all(type(x) in (int, float, Decimal) for x in v):
        return None
    nums = tuple(Decimal(str(x)) for x in v)
    if not all(x.is_finite() for x in nums):
        return None
    return nums[::-1] if reverse else nums


def sign(gap, threshold=ZERO):
    return 0 if abs(gap) <= threshold else (1 if gap > 0 else -1)


def index(rows):
    if not isinstance(rows, list):
        raise ValueError("expected a slot array")
    by_key = defaultdict(list)
    for r in rows:
        if type(r) is not dict:
            continue
        q, models = r.get("question"), r.get("models")
        if not (
            type(q) is str
            and q.strip()
            and type(models) is list
            and len(models) == 2
            and all(type(m) is str and m.strip() for m in models)
            and models[0] != models[1]
        ):
            continue
        rev = models[0] > models[1]
        by_key[(q, *sorted(models))].append((rev, vector(r.get(H), rev), vector(r.get(M), rev)))
    return len(rows), by_key


def paired(slots):
    (n1, a), (n2, b) = map(index, slots)
    audit = {
        "source_rows": [n1, n2],
        "bad_structure": [n1 - sum(map(len, a.values())), n2 - sum(map(len, b.values()))],
        "duplicate_keys": [sum(len(v) > 1 for v in u.values()) for u in (a, b)],
        "union_keys": len(a.keys() | b.keys()),
        "one_file_only": [len(a.keys() - b.keys()), len(b.keys() - a.keys())],
        "unique_matches": 0,
        "swapped_order": 0,
        "invalid_human_pair": 0,
        "invalid_machine_pair": 0,
        "machine_score_disagreements": 0,
        "machine_direction_disagreements": 0,
    }
    # Compare repeated scores within a single exact question, never across texts.
    # Missing machine evidence must not remove valid human-only comparisons.
    candidates = []
    seen = [defaultdict(set) for _ in range(3)]
    for key in sorted(a.keys() & b.keys()):
        if len(a[key]) != 1 or len(b[key]) != 1:
            continue
        q, left, right = key
        (ra, x, p), (rb, y, s) = a[key][0], b[key][0]
        audit["unique_matches"] += 1
        audit["swapped_order"] += ra != rb
        audit["invalid_human_pair"] += x is None or y is None
        audit["invalid_machine_pair"] += p is None or s is None
        if p is not None and s is not None and p != s:
            audit["machine_score_disagreements"] += 1
            audit["machine_direction_disagreements"] += sign(p[0] - p[1]) != sign(s[0] - s[1])
        if x is None or y is None:
            continue
        matched = p if p == s else None
        candidates.append((key, x, y, matched))
        for scores, v in zip(seen, (x, y, matched), strict=True):
            if v is not None:
                scores[q, left].add(v[0])
                scores[q, right].add(v[1])

    observed = Counter(key[0] for key in a.keys() | b.keys())
    clusters = {q: cluster(q) for q in observed}
    sizes = Counter(clusters.values())
    audit["exact_questions"] = len(observed)
    audit["normalized_questions"] = len(sizes)
    conflicts = [{k for k, values in slot.items() if len(values) > 1} for slot in seen]
    audit["within_question_inconsistent_human_systems"] = len(conflicts[0]) + len(conflicts[1])
    audit["within_question_inconsistent_machine_systems"] = len(conflicts[2])

    hh, common, triangles = defaultdict(list), defaultdict(list), defaultdict(set)
    bad_human = conflicts[0] | conflicts[1]
    for (q, left, right), x, y, p in candidates:
        if (q, left) in bad_human or (q, right) in bad_human:
            continue
        c = clusters[q]
        h1, h2 = sign(x[0] - x[1]), sign(y[0] - y[1])
        hh[c].append((h1, h2))
        if p is None or (q, left) in conflicts[2] or (q, right) in conflicts[2]:
            continue
        common[c].append((h1, h2, p[0] - p[1]))
        triangles[c].add((left, right))
    # A complete question has exactly three observed edges and three eligible
    # pairs on the same exact question. Do not manufacture it from variants.
    triples = {clusters[q] for q, n in observed.items() if n == 3}
    complete = {
        c
        for c, edges in triangles.items()
        if c in triples
        and sizes[c] == 1
        and len(edges) == 3
        and len(common[c]) == 3
        and len(set(itertools.chain.from_iterable(edges))) == 3
    }
    audit["human_pairs"] = sum(map(len, hh.values()))
    audit["common_pairs"] = sum(map(len, common.values()))
    audit["common_coverage"] = (
        audit["common_pairs"] / audit["union_keys"] if audit["union_keys"] else None
    )
    audit["complete_questions"] = len(complete)
    return audit, hh, common, complete


def pct(v):
    s = sorted(v)

    def interp(p):
        pos = p * (len(s) - 1)
        i = int(pos)
        return s[i] + (pos - i) * (s[i + 1] - s[i])

    return [interp(0.025), interp(0.975)]


def matrix(pairs):
    counts = Counter(pairs)
    return [[counts[i, j] for j in ORDER] for i in ORDER]


def totals(m):
    n = sum(map(sum, m))
    hits = sum(m[i][i] for i in range(3))
    opposite = m[0][2] + m[2][0]
    return {
        "matrix": m,
        "denominator": n,
        "strict_hits": hits,
        "micro": hits / n if n else None,
        "opposite": opposite,
        "tie_one_side": n - hits - opposite,
        "tie_both": m[1][1],
    }


def human_only(hh):
    data = totals(matrix(pair for v in hh.values() for pair in v))
    data["clusters"] = len(hh)
    data["macro"] = fmean(fmean(x == y for x, y in v) for v in hh.values()) if hh else None
    return data


def metric_sample(v, t):
    # Human-human, pooled human-machine, and machine tie frequency, per question.
    n = len(v)
    return (
        sum(x == y for x, y, _ in v) / n,
        sum(int(x == sign(g, t)) + int(y == sign(g, t)) for x, y, g in v) / (2 * n),
        sum(sign(g, t) == 0 for _, _, g in v) / n,
    )


def stats(d, cut):
    flat = [(x, y, sign(g, cut[k])) for k, v in d.items() for x, y, g in v]
    hh = totals(matrix((x, y) for x, y, _ in flat))
    hm = totals(matrix((h, z) for x, y, z in flat for h in (x, y)))
    points = [metric_sample(v, cut[k]) for k, v in d.items()]
    hh["macro"], hm["macro"], tie_rate = map(fmean, zip(*points, strict=True))
    # Exhaustive, mutually exclusive strata. Never assign a gold on a split vote.
    strong = [(x, z) for x, y, z in flat if x == y != 0]
    equal = [z for x, y, z in flat if x == y == 0]
    opposite = [z for x, y, z in flat if x * y == -1]
    one = [(x + y, z) for x, y, z in flat if (x == 0) != (y == 0)]
    flips = sum(x * z == -1 for x, z in strong)
    return {
        "clusters": len(d),
        "pairs": len(flat),
        "hh": hh,
        "hm": hm,
        "hm_minus_hh": hm["macro"] - hh["macro"],
        "machine_tie_macro": tie_rate,
        "questions_with_disagreement": sum(any(x != y for x, y, g in v) for v in d.values()),
        "questions_with_reversal": sum(
            any(x == y and x * sign(g, cut[k]) == -1 for x, y, g in v) for k, v in d.items()
        ),
        "human_consensus": totals(matrix((x, z) for x, y, z in flat if x == y)),
        "human_same_direction": {
            "n": len(strong),
            "agree": sum(x == z for x, z in strong),
            "reversed": flips,
            "machine_tied": sum(z == 0 for _, z in strong),
            "reversal_rate": flips / len(strong) if strong else None,
        },
        "human_both_tied": {"n": len(equal), "machine_tied": equal.count(0)},
        "human_opposite": {"n": len(opposite), "machine_tied": opposite.count(0)},
        "human_one_tied": {
            "n": len(one),
            "machine_tied": sum(z == 0 for _, z in one),
            "machine_aligned_direction": sum(x == z for x, z in one),
            "machine_opposite_direction": sum(x * z == -1 for x, z in one),
        },
    }


def intervals(d, cuts):
    # Same question indices per draw for all series and within-draw differences.
    points = []
    for k in sorted(d):
        a, b, _ = metric_sample(d[k], ZERO)
        _, f, _ = metric_sample(d[k], cuts[k])
        points.append((a, b, f))
    rng = random.Random(SEED)
    draws = [[] for _ in range(5)]
    for _ in range(DRAWS):
        sample = rng.choices(points, k=len(points))
        h, m, f = map(fmean, zip(*sample, strict=True))
        for s, x in zip(draws, (h, m, m - h, f, f - m), strict=True):
            s.append(x)
    fields = ("hh", "hm", "hm_minus_hh", "oof_hm", "oof_minus_zero")
    return dict(zip(fields, map(pct, draws), strict=True))


def fit(d):
    # Compare weighted rates with exact fractions. No tuning on evaluation labels.
    num = Fraction()
    masses = Counter({ZERO: Fraction()})
    for v in d.values():
        for x, y, g in v:
            num += Fraction(int(x == 0) + int(y == 0), 2 * len(v))
            masses[abs(g)] += Fraction(1, len(v))
    cumulative = Fraction()
    candidates = []
    for t in sorted(masses):
        cumulative += masses[t]
        candidates.append((abs(cumulative - num), t, cumulative))
    _, choice, pred = min(candidates)
    return choice, float(num / len(d)), float(pred / len(d))


def subset(d, keys):
    return {k: d[k] for k in sorted(keys)}


def summarize_scholar_agreement(ann1: list[dict], ann2: list[dict]) -> dict:
    """Pure aggregate for two slots. Only the CLI authenticates the source files.

    Each exact question and unordered pair must have one record on each side.
    Matrix rows/columns are left, tie, right. Macro means equal question weight.
    A missing population is null, and a single cluster cannot support cross-fitting.
    """
    with localcontext() as ctx:
        ctx.prec = 64
        return _calculate((ann1, ann2))


def _calculate(slots):
    audit, hh, d, complete = paired(slots)
    zero = dict.fromkeys(d, ZERO)
    result = {
        "scope": "external_dev_preference_diagnostic",
        "internal_calibration": False,
        "audit": audit,
        "all_human": human_only(hh),
        "primary": stats(d, zero) if d else None,
        "complete_triples": stats(subset(d, complete), zero) if complete else None,
        "folds": [],
        "oof": None,
        "oof_minus_zero": None,
        "fixed_prediction_bootstrap": None,
    }
    if len(d) < 2:
        return result
    # Split by question digest, never by pair, rating or system. Each prediction
    # uses only the threshold learned on the opposite half.
    partitions = [sorted(d)[i::2] for i in range(2)]
    folds = []
    cuts = {}
    for i, held in enumerate(partitions):
        tr = subset(d, partitions[1 - i])
        va = subset(d, held)
        t, h, m = fit(tr)
        cuts.update(dict.fromkeys(held, t))
        a = stats(va, zero)
        b = stats(va, cuts)
        folds.append(
            dict(
                train=len(tr),
                validation=len(va),
                threshold=str(t),
                train_human_tie=h,
                train_machine_tie=m,
                base_hm=a["hm"]["macro"],
                fold_hm=b["hm"]["macro"],
                fold_machine_tie=b["machine_tie_macro"],
                base_reversals=a["human_same_direction"]["reversed"],
                fold_reversals=b["human_same_direction"]["reversed"],
            )
        )

    result["folds"] = folds
    result["oof"] = stats(d, cuts)
    result["oof_minus_zero"] = result["oof"]["hm"]["macro"] - result["primary"]["hm"]["macro"]
    result["fixed_prediction_bootstrap"] = {
        "seed": SEED,
        "draws": DRAWS,
        "ci95": intervals(d, cuts),
    }
    return result


def _local_bytes(path: Path, limit: int) -> bytes:
    # Reject URIs and Windows network paths before querying the filesystem.
    drive = PureWindowsPath(path).drive
    if ":" in str(path)[len(drive) :] or drive.startswith("\\\\"):
        raise ValueError("local file required")
    for part in (*reversed(path.parents), path):
        if part.is_symlink() or part.is_junction():
            raise ValueError("no linked inputs")
    if not path.is_file():
        raise ValueError("missing local file")
    with path.open("rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("unexpected input length")
    return data


def _unique_object(fields):
    obj = dict(fields)
    if len(obj) != len(fields):
        raise ValueError("duplicate JSON member")
    return obj


def replay_directory(directory: Path) -> dict:
    """Only the two exact upstream files at REV are eligible for source replay."""
    slots = []
    for name, digest in zip(FILES, SHA, strict=True):
        data = _local_bytes(directory / name, 256968)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("unexpected input revision or slot")
        slots.append(json.loads(data, parse_float=Decimal, object_pairs_hook=_unique_object))
    return {
        "mode": "local_dev_rows",
        "recomputed_from_rows": True,
        "source": CREDIT,
        "input_sha256": SHA,
        "protocol": {
            "matrix_order": ["left", "tie", "right"],
            "hh": "Strict equality between two anonymous human slots. No majority from a split.",
            "hm": "Equal weight per human slot, then per pair within question, then per cluster.",
            "primary": "Zero threshold on both sides. Only exact decimal equality ties.",
            "reversals": "Opposite machine direction among same-direction human non-ties.",
            "oof": "Two alternating SHA-256 cluster halves. Fit only the opposite half. "
            "Match human tie rate with smallest gap threshold. Ties include the boundary.",
            "ci95": "Cluster bootstrap with paired draws, fixed reviewers and predictions.",
        },
        **summarize_scholar_agreement(*slots),
    }


def _checked_counts(section):
    # This identity is valid on the pinned population only: 3 complete pairs per question.
    n = section["pairs"]
    if n != 3 * section["clusters"]:
        raise ValueError("incomplete reference")
    counts = {}
    for key, size in (("hh", n), ("hm", 2 * n)):
        item = section[key]
        m = item["matrix"]
        diag = sum(m[i][i] for i in range(3))
        if (
            sum(map(sum, m)) != size
            or size != item["denominator"]
            or diag != item["strict_hits"]
            or diag / size != item["macro"]
            or item["macro"] != item["micro"]
            or diag + item["opposite"] + item["tie_one_side"] != size
            or m[0][2] + m[2][0] != item["opposite"]
            or m[1][1] != item["tie_both"]
        ):
            raise ValueError("matrix mismatch")
        counts[key] = {"strict_hits": diag, "denominator": size, "macro": diag / size}
    same = section["human_same_direction"]
    consensus = section["human_consensus"]["matrix"]
    if (
        same["n"] != sum(consensus[0]) + sum(consensus[2])
        or same["reversed"] != consensus[0][2] + consensus[2][0]
        or same["n"] + section["human_both_tied"]["n"] != counts["hh"]["strict_hits"]
        or sum(section["hm"]["matrix"][i][1] for i in range(3)) / (2 * n)
        != section["machine_tie_macro"]
    ):
        raise ValueError("consensus mismatch")
    counts["human_same_direction"] = same
    return counts


def check_aggregate(path: Path) -> dict:
    """Arithmetic-only verification of the previous local DEV report, no pseudo-rows."""
    data = _local_bytes(path, 65536)
    if hashlib.sha256(data).hexdigest() != REFERENCE_SHA256:
        raise ValueError("reference digest mismatch")
    ref = json.loads(data, object_pairs_hook=_unique_object)
    if (
        ref["provenance"]["revision"] != REV
        or tuple(ref["provenance"]["input_sha256"]) != SHA
        or ref["primary"] != ref["complete_triples"]
        or dict(ref["primary"]["hh"], clusters=ref["primary"]["clusters"]) != ref["all_human"]
    ):
        raise ValueError("reference provenance mismatch")
    base, oof = (_checked_counts(ref[k]) for k in ("primary", "oof"))
    for metric, counts in (("base_hm", base), ("fold_hm", oof)):
        hits = sum(round(f[metric] * f["validation"] * 6) for f in ref["folds"])
        if hits != counts["hm"]["strict_hits"]:
            raise ValueError("fold totals mismatch")
    return {
        "mode": "aggregate_arithmetic_only",
        "recomputed_from_rows": False,
        "source": CREDIT,
        "aggregate_sha256": REFERENCE_SHA256,
        "limitations": (
            "Previously computed counts only. No re-pairing, refitting, resampling "
            "or source authentication."
        ),
        "clusters": ref["primary"]["clusters"],
        "primary": base,
        "oof": oof,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Offline Ai2 ScholarQA-CS2 DEV external agreement only.",
        epilog="Use only locally authorized ODC-BY research data. "
        "No download, model calls or internal calibration.",
        allow_abbrev=False,
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--source-dir", type=Path, help="Local directory containing " + " and ".join(FILES)
    )
    group.add_argument(
        "--check-aggregate", type=Path, help="Verify a previous aggregate only, without refitting"
    )
    args = parser.parse_args(argv)
    try:
        report = (
            replay_directory(args.source_dir)
            if args.source_dir is not None
            else check_aggregate(args.check_aggregate)
        )
        output = json.dumps(report, sort_keys=True, ensure_ascii=True, allow_nan=False)
    except (OSError, ValueError, ArithmeticError, RecursionError):
        print(
            "Cannot verify local ScholarQA input. Check the files and pinned revision.",
            file=sys.stderr,
        )
        return 2
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
