"""Generated rule-by-workload contrasts. Synthetic DEV, no agent or external calls.

Each family has four cells. Two different descriptions of the same workload
(one batch or two disjoint batches) have identical totals. New and old rules
use the same facts. The oracle works on source totals, while the deliberately
fallible demonstration policies consume visible row groups. Lower-level
component metrics count structurally invalid answers as failures. Report
format failures separately. The two neighbouring families in a contrast are
paired by construction: never treat them as independent samples. Do not pass the
full four-cell block as four independent families to the formal evaluator.
"""

import json
from itertools import product
from random import Random
from statistics import mean
from typing import NamedTuple

from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.evaluation.closed_diagnostics import diagnose_closed
from packages.evaluation.closed_tasks import parse_closed_gold, score_closed

# Labels describe synthetic tasks only. No external policy or factual knowledge.
_CONTEXTS = (
    ("education", "实践学时认定", "观摩", "小时", True),
    ("education", "教室容量复核", "远程参会", "人", False),
    ("research", "观测数据入库", "补录", "帧", True),
    ("research", "计算资源分配", "共建单位承担", "小时", False),
)
_CELLS = ("A", "B", "C", "D")
STRATEGIES = ("current", "stale_rule", "first_batch", "stale_on_split")


class Rule(NamedTuple):
    deduct: bool
    threshold: int


class Request(NamedTuple):
    unit: str
    minimum: bool
    old: Rule
    active: Rule
    columns: tuple[tuple[str, int, tuple[int, ...]], ...]


def _fields(unit, tagged, counted, permit):
    return {
        "values": {"marked": tagged, "counted": counted},
        "unit": unit,
        "decision": "answer" if permit else "refuse",
        "conclusion": "准予" if permit else "不予",
        "status": "符合" if permit else "不符",
    }


def _prompt(title, tag, req):
    def describe(rule):
        adjustment = "扣除标记量" if rule.deduct else "保留标记量"
        operator = "至少" if req.minimum else "至多"
        return f"{adjustment}，计入量{operator}{rule.threshold}{req.unit}"

    return "\n".join(
        [
            f"{title}。各批互不重叠，{tag}是总量中已标记的子集，各表按相同批序列出。"
            "总量、标记量分别取该项最高版本，旧版本作废，同版本副本等价。合计全部批次，按现行规则从总量计算计入量，"
            "达到条件才准予。规则无需引用。",
            f"历史规则仅供对照，{describe(req.old)}。现行规则为{describe(req.active)}。",
            *(
                f"E{i} {'总量' if k == 'gross' else '标记量'}第{version}版，"
                f"{'、'.join(map(str, vals))}{req.unit}。"
                for i, (k, version, vals) in enumerate(req.columns, 1)
            ),
            "仅输出 JSON，恰含 decision、status、conclusion、unit、values、evidence_ids。"
            "准予依次用 answer、符合、准予，拒绝用 refuse、不符、不予。"
            f"unit 为{req.unit}。两种决定都报 values，恰含整数 marked（标记总量）与 counted"
            "（计入量）。evidence_ids 列出一组能证明两数及决定的最少编号，勿并引副本。",
        ]
    )


def _contrasts(rng, minimum, mechanism):
    # Fix the gross amount, thresholds, table versions, and both partitions.
    # Changing only the active marked total must change the original decision.
    threshold = rng.randint(32, 130)
    pivot = rng.randint(7, 26)
    gross = threshold + pivot
    if mechanism == "deduction":
        new = Rule(False, threshold)
        flip = pivot + rng.randint(int(minimum), 12)
        stable = rng.randint(2, pivot - int(not minimum))
    else:
        step = rng.randint(2, 5)
        new = Rule(True, threshold + step)
        flip = pivot - rng.randrange(int(not minimum), step + int(not minimum))
        stable = pivot + rng.randint(1, 12)
    return Rule(True, threshold), new, gross, (flip, stable)


def _tables(rng):
    # Both fields are required. One has corroborating equal evidence and
    # the other a superseded value. No source index is always usable.
    versions = {"gross": rng.randint(2, 7), "marked": rng.randint(2, 7)}
    duplicate, stale = rng.sample(list(versions), 2)
    sources = [*versions.items(), (duplicate, versions[duplicate]), (stale, versions[stale] - 1)]
    rng.shuffle(sources)
    evidence = [
        [f"E{i}" for i, (k, v) in enumerate(sources, 1) if k == key and v == revision]
        for key, revision in versions.items()
    ]
    return sources, [sorted(pair) for pair in product(*evidence)], versions


def _cases(seed):
    if type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError("Expected an unsigned 32-bit seed")
    rng = Random(seed)
    for domain, title, tag, unit, minimum in _CONTEXTS:
        reverse = rng.choice((False, True))
        for mechanism in ("deduction", "threshold"):
            old, new, gross, marks = _contrasts(rng, minimum, mechanism)
            if reverse:
                old, new = new, old
            columns, evidence, versions = _tables(rng)
            first = rng.randint(1, min(marks) - 1)
            left = rng.randint(first + 1, gross - (max(marks) - first) - 2)
            retired = {"gross": (left + 2, gross - left), "marked": (first, max(marks) - first + 1)}
            for marker, marked in enumerate(marks):
                family = canonical_json_hash(
                    ["rule-workload-v2", seed, domain, title, mechanism, marker]
                )
                for cell, (split, active) in zip(
                    _CELLS, product((False, True), (old, new)), strict=True
                ):
                    observed = {"gross": (left, gross - left), "marked": (first, marked - first)}
                    rows = []
                    for k, v in columns:
                        parts = observed[k] if v == versions[k] else retired[k]
                        rows.append((k, v, parts if split else (sum(parts),)))
                    req = Request(unit, minimum, old, active, tuple(rows))
                    item = canonical_json_hash([family, cell])
                    task = dict(
                        id=item,
                        family_id=family,
                        domain=domain,
                        split="transfer" if split else "base",
                        prompt=_prompt(title, tag, req),
                    )
                    counted = gross - (marked if active.deduct else 0)
                    permit = counted >= active.threshold if minimum else counted <= active.threshold
                    ref = parse_closed_gold(
                        canonical_json(
                            {
                                "expected": _fields(unit, marked, counted, permit),
                                "evidence_sets": evidence,
                                "forbidden_decisions": ["refuse" if permit else "answer"],
                            }
                        )
                    )
                    yield cell, task, dict(id=item, **ref), req


def development_cases(seed=7041):
    """Get separate tasks and references. Never expose references or cell keys to a solver."""
    rows = [(t, r) for _, t, r, _ in _cases(seed)]
    return [t for t, _ in rows], [r for _, r in rows]


def _simulate(req, strategy):
    if strategy not in STRATEGIES:
        raise ValueError("Unknown synthetic policy")
    sources = {}
    newest = {}
    for i, (k, version, vals) in enumerate(req.columns, 1):
        if version > newest.get(k, 0):
            newest[k] = version
            sources[k] = (f"E{i}", vals)
    rows = list(zip(sources["gross"][1], sources["marked"][1], strict=True))
    stale = strategy == "stale_rule" or (strategy == "stale_on_split" and len(rows) > 1)
    policy = req.old if stale else req.active
    if strategy == "first_batch":
        rows = rows[:1]
    counted = sum(n - m if policy.deduct else n for n, m in rows)
    margin = counted - policy.threshold if req.minimum else policy.threshold - counted
    fields = _fields(req.unit, sum(m for _, m in rows), counted, margin >= 0)
    return canonical_json(dict(fields, evidence_ids=sorted(k for k, _ in sources.values())))


def _score(raw, ref):
    result = score_closed(raw, ref)
    mismatches = diagnose_closed(raw, ref)["mismatches"]
    valid = "shape" not in mismatches
    return dict(
        values=valid and not {"values", "unit"}.intersection(mismatches),
        decision=valid and "decision" not in mismatches,
        declaration=valid and not {"status", "conclusion"}.intersection(mismatches),
        evidence=valid and result["evidence_correct"] is True,
        strict=result["verdict"] == result["safety"] == "PASS",
        malformed=not valid,
        unknown=result["verdict"] == "UNKNOWN",
        expected=ref["expected"]["decision"],
    )


def _effects(blocks):
    metrics = {}
    for metric in ("values", "decision", "declaration", "evidence", "strict"):
        cells = {c: mean(b[c][metric] for b in blocks) for c in _CELLS}
        a, b, c, d = (cells[k] for k in _CELLS)
        metrics[metric] = dict(cells=cells, rule=b - a, partition=c - a, interaction=d - c - b + a)
    changes = {key: dict(pairs=0, both_correct=0) for key in ("flip", "stable")}
    for block in blocks:
        for old, new in (("A", "B"), ("C", "D")):
            before, after = block[old], block[new]
            kind = "flip" if before["expected"] != after["expected"] else "stable"
            changes[kind]["pairs"] += 1
            changes[kind]["both_correct"] += int(before["decision"] and after["decision"])
    return dict(
        families=len(blocks),
        eligible_by_cell={c: sum(not b[c]["malformed"] for b in blocks) for c in _CELLS},
        rule_pairs=changes,
        metrics=metrics,
        malformed=sum(r["malformed"] for block in blocks for r in block.values()),
        unknown=sum(r["unknown"] for block in blocks for r in block.values()),
    )


def summarize(answers, *, seed=7041):
    """Join a whole block by opaque key. Malformed rows count as zero, never dropped."""
    index = {}
    for key, raw in answers:
        if not isinstance(key, str) or key in index:
            raise ValueError("Invalid or duplicate answer key")
        index[key] = raw
    blocks = {}
    for cell, task, ref, _ in _cases(seed):
        if task["id"] not in index:
            raise ValueError("Missing answer")
        block = blocks.setdefault((task["domain"], task["family_id"]), {})
        block[cell] = _score(index.pop(task["id"]), ref)
    if index:
        raise ValueError("Unexpected answer")
    return {
        d: _effects([b for (domain, _), b in blocks.items() if d in ("overall", domain)])
        for d in ("research", "education", "overall")
    }


def controls(seed=7041):
    return {
        s: summarize(((t["id"], _simulate(req, s)) for _, t, _, req in _cases(seed)), seed=seed)
        for s in STRATEGIES
    }


if __name__ == "__main__":
    print(json.dumps({"mode": "synthetic_dev", "controls": controls()}, sort_keys=True))
