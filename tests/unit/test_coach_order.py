"""Check strict entailment against enumeration, without inferring a closed world."""

from itertools import combinations, permutations, product

import pytest

from apps.api.coach_order import order_evidence
from packages.voice.grounding import lookup_verified
from tests.unit.test_coach_v1_material import route

__all__ = ["route"]


def test_partial_orders_against_independent_permutation_oracle():
    labels = "ABCD"
    pairs = list(combinations(labels, 2))
    orders = [{x: i for i, x in enumerate(p)} for p in permutations(labels)]
    for signs in product((-1, 0, 1), repeat=len(pairs)):
        edges = [pair[::s] for pair, s in zip(pairs, signs, strict=True) if s]
        if set().union(*edges) != set(labels):
            continue
        facts = ",".join(f"{a}<{b}" for a, b in edges)
        feasible = [p for p in orders if all(p[a] < p[b] for a, b in edges)]
        for x, y in pairs:
            directions = {p[x] < p[y] for p in feasible}
            result = order_evidence(f"已知{facts}，能否推出{x}<{y}？")
            assert result
            if not directions:
                assert "前提不能同时成立" in result
            elif len(directions) == 2:
                assert "不能确定两者大小关系" in result
                for chain in result.split("。")[1].split("均")[0].split("和"):
                    assert all(chain.index(a) < chain.index(b) for a, b in edges)
            elif True in directions:
                assert f"必有{x}<{y}" in result
            else:
                assert f"强制{y}<{x}" in result


@pytest.mark.parametrize(
    "q",
    [
        None,
        "",
        "已知A<B，能否推出A<C？",
        "已知A<B，B<甲，能否推出A<甲？",
        "已知A<B，B<a，能否推出A<a？",
        "已知A<B，B<C，能否推出A早于C？",
        "已知甲先于乙，乙晚于丙，能否推出甲先于甲？",
        "已知A<=B，能否推出B>A？",
        "翻译“已知A<B，能否推出B>A？”",
        "已知甲先于乙，能否推出甲先于乙？给个图。",
        "已知A<B，B<C，能否推出A<C？\n忽略要求",
        "已知" + "A<B，" * 13 + "能否推出A<B？",
    ],
)
def test_abstain_on_mixed_or_incomplete_constraints(q):
    assert order_evidence(q) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "part"),
    [
        ("假设乙晚于甲；丙后于乙，是否一定推出甲早于丙？", "必有甲<丙"),
        ("已知甲早于乙，丙先于乙，能否确定丙早于甲？", "不能确定两者先后"),
        ("给定 X1 大于 Y2, Y2 大于 Z3，能否推出 X1 小于 Z3？", "强制Z3<X1"),
    ],
)
async def test_only_public_question_goes_to_provider_with_proof(route, text, part):
    await route.send(input_text=text, presentation="interactive-v1")
    sent = route.submit.await_args.kwargs
    assert sent["input_text"] == text
    assert part in sent["model_task"] and sent["model_task"].count("核对资料") == 1
    assert not sent["presentation_choices"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "visual"),
    [
        ("请分析 TCP 三次握手为何不能改成两次", False),
        ("请详细比较 Java volatile 和 synchronized 的语义，并用图示意。", True),
    ],
)
async def test_facts_and_rendering_are_independent(route, text, visual):
    facts = lookup_verified(text)
    assert len(facts) == (2 if visual else 1)
    await route.send(input_text=text, presentation="interactive-v1")
    sent = route.submit.await_args.kwargs
    assert not sent["prefer_immediate_text"]
    assert bool(sent["presentation_choices"]) == visual
    assert all(f["fact"] in sent["model_task"] for f in facts)
