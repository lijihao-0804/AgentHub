"""Read-only option-set diagnostics on synthetic, untyped project briefs.

No provider, rubric, private inputs or stored trials. Compare both legal choices
after actual budget admission and reconstruction. Never export the input text.
"""

import json
from dataclasses import dataclass
from uuid import UUID

from packages.core.project_evidence import comparison
from packages.core.project_material import Source, parse_material, selection_data
from packages.core.repository_evidence import source_kind
from scripts.business_interview import TrialTurn, project_turn
from scripts.ctx43_budget import estimate


@dataclass(frozen=True, repr=False)
class _Observation:
    visible: tuple[Source, ...]
    options: tuple[str, str]
    estimated: int

    @property
    def priority(self):
        pair = comparison(*self.visible) if len(self.visible) == 2 else None
        return pair.priority if pair else None


def _observe(turn: TrialTurn) -> _Observation:
    evidence = turn.evidence
    if evidence.text_check() is not None:
        raise ValueError("Requires an ordinary fact projection")
    # Parse what survived admission, not the original brief. The model does not
    # see the labels. Restore them locally, in order, after checking the payload.
    message = turn.messages[-1]
    opening, body = message["content"].split("\n<UNTRUSTED_TURN_MATERIAL_", 1)
    tag, payload = body.split(">\n", 1)
    payload, ending = payload.rsplit("\n</UNTRUSTED_TURN_MATERIAL_", 1)
    if message["role"] != "user" or ending != tag + ">" or payload != selection_data(evidence):
        raise ValueError("Projection changed")
    data = json.loads(payload)
    visible = tuple(
        Source(source.label, item["ownership"], item["fact"])
        for source, item in zip(
            evidence.sources, data if isinstance(data, list) else [data], strict=True
        )
    )
    prefix = "".join(f"【{s.label}】" for s in visible)
    options = tuple(turn.finish(key).removeprefix(prefix) for key in ("A", "B"))
    if f"\nA {options[0]}\nB {options[1]}\n" not in opening:
        raise ValueError("Prompt and rendered options disagree")
    return _Observation(visible, options, estimate(turn.messages))


def _projections(brief: str):
    if any(source_kind(s) for s in parse_material(brief)):
        raise ValueError("Typed repository evidence has a separate contract")
    run_id = UUID(int=1)
    current = project_turn("B", brief, run_id=run_id)
    progressive = project_turn("C", brief, run_id=run_id)
    observed = {"current": _observe(current), "progressive": _observe(progressive)}
    # Counterfactual: run the unchanged current selector on only C's active pair.
    # Reject a different subset, order, ownership or fact rather than silently
    # comparing a change of input with a change of question.
    sources = progressive.evidence.sources
    if len(sources) == 2 and comparison(*sources):
        focused = "".join(f"【{s.label}】{s.ownership}：{s.fact}" for s in sources)
        replay = project_turn("B", focused, run_id=run_id)
        if replay.evidence.sources == sources and replay.evidence.text_check() is None:
            candidate = _observe(replay)
            if candidate.visible == observed["progressive"].visible:
                observed["focused_current"] = candidate
    return observed


def audit_pair(left: str, right: str) -> dict:
    """Return structural diagnostics only. No inferred semantic pass/fail labels."""
    a, b = _projections(left), _projections(right)
    result = {}
    for name in ("current", "progressive", "focused_current"):
        if name not in a or name not in b:
            result[name] = None
            continue
        x, y = a[name], b[name]
        result[name] = {
            "labels": [[s.label for s in side.visible] for side in (x, y)],
            "priority": [x.priority, y.priority],
            "estimated": [x.estimated, y.estimated],
            "same_data": [(s.ownership, s.fact) for s in x.visible]
            == [(s.ownership, s.fact) for s in y.visible],
            "same_menu": x.options == y.options,
            "shared_options": len(set(x.options) & set(y.options)),
        }
    return result


if __name__ == "__main__":
    first = "【S8】团队：缓存回填已启用。缓存回填平均耗时为15毫秒。"
    extra = "【S3】团队：缓存回填{}启用。缓存回填平均耗时为23毫秒。"
    print(json.dumps(audit_pair(first + extra.format("已"), first + extra.format("未")), indent=2))
