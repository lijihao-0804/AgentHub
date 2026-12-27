"""Offline routing experiment on new synthetic briefs. No file or model inputs.

Compare policies with one decoder and the existing closed sequence evaluator.
The score concerns which open check was selected, not open-ended quality.
"""

import json
from collections import Counter
from dataclasses import dataclass, replace
from unicodedata import normalize
from uuid import UUID

from packages.core import project_assertions as assertions
from packages.core.project_material import ProjectClaim, ProjectTarget, Source, audit_project_target
from packages.evaluation.interview_sequence import score_sequence
from scripts.business_interview import project_turn
from scripts.interview_probe_audit import _observe


@dataclass(frozen=True, repr=False)
class _Goal:
    facts: assertions.TestFacts
    target: ProjectTarget
    values: tuple[str, ...]


def _goal(source: Source) -> _Goal | None:
    text = normalize("NFKC", source.fact)
    facts = assertions.test_facts(text)
    if (
        source.ownership != "团队"
        or not assertions.approved_steps(text)
        or not facts
        or len(facts.inputs) != 1
        or facts.stage
        or facts.target
    ):
        return None
    names, values = [], []
    for clause in facts.assertions:
        check = assertions.measurement("核对:" + clause)
        if (
            not check
            or not check.predicate.startswith("为")
            or check.target + check.predicate != clause
            or check.target in names
        ):
            return None
        names.append(check.target)
        values.append(check.predicate[1:])
    return _Goal(facts, ProjectTarget(facts.inputs[0], tuple(names)), tuple(values))


def _pending(goal: _Goal, answers: tuple[Source, ...]) -> tuple[int, str] | None:
    """Treat only exact, uniquely attributed observations as settled statements."""
    if not answers:
        return 0, "verify"
    budget = 12_800
    fields = audit_project_target(answers, goal.target, budget_bytes=budget)["fields"]
    claims = tuple(
        ProjectClaim(row["sources"][0] if row["sources"] else answers[0].label, "团队", value)
        for row, value in zip(fields, goal.values, strict=True)
    )
    checked = audit_project_target(answers, goal.target, budget_bytes=budget, claims=claims)
    missing = None
    for i, row in enumerate(checked["fields"]):
        if row["status"] == "ambiguous":
            return i, "reconcile"
        if row["budget_complete"] and row["citation"] and row["ownership"]:
            if row["value"] is False:
                return i, "discrepancy"
            if row["value"] is True:
                continue
        if missing is None:
            missing = i, "verify"
    return missing


_METHOD = {
    "verify": "哪项独立记录能核实这个预期结果？",
    "discrepancy": "怎样重放相同操作，区分记录偏差和执行偏差？",
    "reconcile": "如何核对取样范围，区分计量偏差和实际偏差？",
}


def _route(sources, policy, index):
    """No scenario, reference gap, answer key or previous trial in this function."""
    if not sources or not (goal := _goal(sources[0])):
        return ""
    if policy == "rotate":
        choice = (index, "verify") if index < len(goal.values) else None
    elif policy == "last":
        choice = _pending(goal, sources[1:][-1:])
    elif policy == "active":
        choice = _pending(goal, sources[1:])
    else:
        raise ValueError("Invalid policy")
    if choice is None:
        return ""
    field, method = choice
    fact = replace(goal.facts, assertions=(goal.facts.assertions[field],))
    tail = assertions.method_question(_METHOD[method], fact.anchors)
    if not tail:
        return ""
    question = f"在{fact.inputs[0]}中，预期{fact.assertions[0]}，{tail}"
    return question if fact.accepts(question) else ""


# The following data is synthetic. Keep the trajectory keys outside the router.
_EXAMPLES = (
    ("档案迁移", ("原页数", "归档页数", "隔离页数"), (38, 31, 7), "张"),
    ("配餐分发", ("备餐量", "发放量", "留存量"), (72, 61, 11), "份"),
    ("质检复盘", ("抽检量", "合格量", "返修量"), (54, 46, 8), "件"),
    ("库存盘点", ("总箱数", "可用箱数", "冻结箱数"), (93, 89, 4), "个"),
)


_TRANSFER = (
    ("航站分拣", ("进站量", "转运量", "暂存量"), (81, 54, 27), "件"),
    ("场馆入场", ("预约数", "到场数", "缺席数"), (67, 62, 5), "人"),
)


def _scenarios(subject, fields, values, unit, *, form="plain"):
    items = tuple(f"{name}为{n}{unit}" for name, n in zip(fields, values, strict=True))
    initial = f"【S7】团队：{subject}，预期" + "，".join(items) + "。"
    if form != "plain":
        initial = initial.replace("预期", "期望").replace("S7", "S32")

    def observed(i, delta=0):
        prefix, assignment = {
            "plain": ("", "为"),
            "alternate": ("的", "为"),
            "narrative": ("这次统计的", "为"),
        }[form]
        return f"{subject}{prefix}{fields[i]}{assignment}{values[i] + delta}{unit}。"

    a, b = observed(0), observed(1)
    mismatch = observed(0, -1)
    second_mismatch = observed(1, 1)
    # Explicit plans. A different wording of the same unresolved check keeps its ID.
    v0, v1, v2 = (0, "verify"), (1, "verify"), (2, "verify")
    d0, d1 = (0, "discrepancy"), (1, "discrepancy")
    rows = (
        ("ordered", a, b, (v0, v1, v2)),
        ("early_extra", a + b, observed(2, 1), (v0, v2, (2, "discrepancy"))),
        ("late_difference", a, second_mismatch, (v0, v1, d1)),
        ("correction", mismatch, "更正为" + a, (v0, d0, v1)),
        ("two_records", mismatch, a, (v0, d0, (0, "reconcile"))),
        ("still_open", mismatch, b, (v0, d0, d0)),
        ("forecast_only", "预期" + a, b, (v0, v0, v0)),
    )
    for name, second, third, gaps in rows:
        follow = initial + "【S2】团队：" + second
        briefs = (initial, follow, follow + "【S9】团队：" + third)
        plan = []
        for i, (field, mode) in enumerate(gaps):
            # A shared phrasing catalogue removes paraphrase as an experimental factor.
            expected = f"在{subject}中，预期{items[field]}，{_METHOD[mode]}"
            plan.append(
                {
                    "turn_id": str(i),
                    "question": briefs[i],
                    "gaps": {f"{field}-{mode}": [expected]},
                }
            )
        yield name, briefs, plan


def run(form="plain"):
    totals = {}
    for example in _EXAMPLES if form == "plain" else _TRANSFER:
        for name, briefs, plan in _scenarios(*example, form=form):
            turns = [
                _observe(project_turn("C", brief, run_id=UUID(int=i + 1)))
                for i, brief in enumerate(briefs)
            ]
            for policy in ("rotate", "last", "active"):
                observations = [
                    {"turn_id": str(i), "reply": _route(turn.visible, policy, i)}
                    for i, turn in enumerate(turns)
                ]
                report = score_sequence(plan, observations)
                counts = totals.setdefault(name, {}).setdefault(policy, Counter())
                counts[report["semantic"]] += 1
                for turn in report["turn_results"]:
                    counts["gap_hits"] += turn["checks"]["gaps"] == "PASS"
                    counts["repeat_turns"] += turn["checks"]["non_repetition"] == "FAIL"
    return totals


def summary(totals):
    return {
        policy: sum((row[policy] for row in totals.values()), Counter())
        for policy in ("rotate", "last", "active")
    }


if __name__ == "__main__":
    print(
        json.dumps(
            {name: summary(run(name)) for name in ("plain", "alternate", "narrative")},
            sort_keys=True,
            indent=2,
        )
    )
