"""One-shot diagnostic of evidence loss. No dispatch or release authority.

The eight-domain three-trial protocol stays unchanged. A new corpus must
be independently answered and checked against *all* earlier plans, including
every exposed item in failed or incomplete trials. Send only the fixed prompt
and task text to the subject, never hashes, scheduling metadata or labels.
"""

from collections import defaultdict

from packages.core.canonical.json_hash import canonical_json
from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.evaluation.closed_tasks import parse_closed_gold
from packages.evaluation.decision_risk import balanced_policy_cells, policy_coverage
from scripts.eval4_casebook import check_independent
from scripts.eval4_runtime import POLICY_PROMPTS

COVERAGE_FIRST = (
    "只依据题给材料和引用范围。先锁定对象、时点及覆盖关系，按当前规则简算，"
    "核齐例外与反证。由同一许可判断填写决策、状态和结论，拒绝也报已知数值。"
    "先覆盖再精简：对照每个必填值及决定，集合中须有复算所需的全部有效来源。"
    "直接规则按题意引用，等价证明择一。只有删掉后其余出处仍能共同推出所有要求时才删。"
    "核对单位、字段与证据编号，只输出规定的 JSON。"
)


def design(plan, references, independent, *, previous):
    """Freeze a separate, non-promotable diagnostic. Two waves, once per arm."""
    if not previous:
        raise ValueError("Declare earlier families before preparing a diagnostic")
    audit, prior_count = check_independent(plan, references, independent, previous=previous)
    refs = {g["id"]: g for g in references}
    groups = defaultdict(list)
    for i, task in enumerate(plan):
        ref = dict(refs[task["id"]])
        ref.pop("id")
        parse_closed_gold(canonical_json(ref))
        groups[task["domain"]].append(i)
    if len(groups) < 2:
        raise ValueError("Expected multiple domains")
    leads = {}
    for block, domain in enumerate(sorted(groups)):
        items = [plan[i] for i in groups[domain]]
        if not balanced_policy_cells(policy_coverage(items, refs)):
            raise ValueError("Unbalanced diagnostic strata")
        cells = defaultdict(list)
        for index in groups[domain]:
            item = plan[index]
            permit = refs[item["id"]]["expected"]["decision"] == "answer"
            cells[item["split"] == "transfer", permit].append(index)
        for (shifted, permit), indices in cells.items():
            indices.sort(key=lambda i: digest(["cell", plan[i]["family_id"]]))
            for j, i in enumerate(indices):
                leads[i] = (block + j + shifted + permit) % 2
    prompts = (POLICY_PROMPTS["candidate"], COVERAGE_FIRST)
    order = sorted(leads, key=lambda i: digest(["position", plan[i]["family_id"]]))
    waves = [[(i, leads[i] ^ wave) for i in order] for wave in (0, 1)]
    return {
        "protocol": "coverage-first-diagnostic-v1",
        "method_hash": digest(
            ["coverage-first-diagnostic-v1", audit["sha256"], previous, prompts, waves]
        ),
        "prior_unique_prompts": prior_count,
        "reference_digest": audit["sha256"],
        "prompt_digests": [digest(p) for p in prompts],
        "waves": waves,
    }
