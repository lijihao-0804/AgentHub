import json
from collections import Counter
from copy import deepcopy

import pytest

from packages.evaluation.cross_domain import EXPANDED_EVIDENCE_DOMAINS
from packages.evaluation.paired_order import order_slots
from scripts.eval4_casebook import PROPORTIONAL_LAYOUT, prepare_layout
from scripts.eval4_experiment import _items
from scripts.eval4_runtime import COVERAGE, EFFICIENT, STABLE, prepare_cases


def paper(sizes=(2, 2, 2, 2, 2, 2, 2, 2)):
    plan, gold, reviews = [], [], []
    for domain, n in zip(EXPANDED_EVIDENCE_DOMAINS, sizes, strict=True):
        for split in ("base", "transfer"):
            for _ in range(n):
                for allowed in (True, False):
                    ident = f"blind-item-{len(plan)}"
                    name = f"private-family-{len(plan)}"
                    prompt = (
                        f"合成段落 {ident}\nE1 单据\nE2 副本\n"
                        'values 使用键 ["n","gap"]，unit 固定填 "份"。\n'
                        'status 从 ["甲","乙"] 选一个，conclusion 从 ["可","否"] 选一个。'
                    )
                    plan.append(
                        dict(id=ident, family_id=name, domain=domain, split=split, prompt=prompt)
                    )
                    ref = dict(
                        id=ident,
                        expected=dict(
                            decision="answer" if allowed else "refuse",
                            values={"n": 1, "gap": None},
                            unit="份",
                            status="乙",
                            conclusion="否",
                        ),
                        evidence_sets=[["E1"], ["E2"]],
                    )
                    gold.append(dict(ref, forbidden_decisions=[] if allowed else ["answer"]))
                    reviews.append(dict(deepcopy(ref), ambiguous=False, why="review-private"))
    return plan, gold, reviews


def test_rotates_first_even_with_unequal_domain_sizes():
    plan, gold, reviews = paper((1, 2, 3, 4, 1, 3, 2, 6))
    order, stats = prepare_layout(plan, gold, reviews[::-1], previous=[])
    assert stats["before"]["max_cell_gap"] == 6
    assert stats["after"]["max_cell_gap"] == 1
    assert not stats["after"]["imbalanced_margins_or_cells"]
    assert sorted(order) == list(range(len(plan)))
    seen, counts = set(), Counter()
    for pos, arm, wave in order_slots(len(plan)):
        if (pos, wave) in seen:
            continue
        seen.add((pos, wave))
        k = order[pos]
        t = plan[k]
        d = t["domain"]
        for tag in (t["split"], gold[k]["expected"]["decision"]):
            counts[wave, d, tag, arm] += 1
    for w, d, s, a in counts:
        assert counts[w, d, s, a] == counts[w, d, s, 1 - a]
    _, verified = prepare_cases(
        [plan[i] for i in order],
        [gold[i] for i in order],
        independent=[reviews[i] for i in order],
        method=STABLE,
    )
    assert verified == stats["method"]
    assert stats["prior_unique_prompts"] == 0
    for marker in ("blind-item", "review-private", "private-family", "合成段落"):
        assert marker not in json.dumps(stats, ensure_ascii=False)


def test_layout_ignores_source_sequence_and_reference_order():
    plan, gold, reviews = paper()
    before = deepcopy((plan, gold, reviews))
    indices, a = prepare_layout(plan, gold, reviews, previous=[])
    other, b = prepare_layout(plan[::-1], gold[1:] + gold[:1], reviews, previous=[])
    assert (plan, gold, reviews) == before
    assert a["method"] == b["method"]
    assert indices == [len(plan) - 1 - j for j in other]
    assert not a["after"]["max_cell_gap"]


def test_next_proof_arm_preserves_balanced_order_but_has_a_distinct_binding():
    batch = paper()
    original, a = prepare_layout(*batch, previous=[])
    order, b = prepare_layout(*batch, previous=[], method=COVERAGE)
    assert a["method"] != b["method"]
    assert order == original and b["after"] == a["after"]
    with pytest.raises(ValueError, match="eight-domain"):
        prepare_layout(*batch, previous=[], method=EFFICIENT)


@pytest.mark.parametrize(
    "sizes",
    [
        (2, 2, 5, 2, 2, 5, 2, 2),
        (1, 2, 3, 4, 1, 3, 2, 6),
        (1,) * 8,
        (5,) * 8,
        (121,) + (1,) * 7,
    ],
)
def test_proportional_layout_preserves_arm_and_bounds_every_prefix(sizes):
    plan, gold, reviewed = paper(sizes)
    old, original = prepare_layout(plan, gold, reviewed, previous=[], method=COVERAGE)
    args = dict(previous=[], method=COVERAGE, layout=PROPORTIONAL_LAYOUT)
    order, audit = prepare_layout(plan, gold, reviewed, **args)
    assert sorted(order) == list(range(len(plan)))
    assert "scheduled_prefix" not in original
    assert original["after"] == audit["after"]
    assert audit["layout"] == PROPORTIONAL_LAYOUT
    for lane in (0, 1):
        assert set(old[lane::2]) == set(order[lane::2])
        size = len(order) // 2
        counts = Counter(plan[i]["domain"] for i in order[lane::2])
        have = Counter()
        for t, i in enumerate(order[lane::2], 1):
            have[plan[i]["domain"]] += 1
            for d, n in counts.items():
                assert t * n // size <= have[d] <= (t * n + size - 1) // size

    # Audit independently on actual planned slots, including incomplete blocks.
    visits = [plan[order[i]]["domain"] for i, _, _ in order_slots(len(plan))]
    counts = Counter(t["domain"] for t in plan)
    seen = Counter()
    worst = 0
    for t, domain in enumerate(visits, 1):
        seen[domain] += 1
        for d, n in counts.items():
            worst = max(worst, abs(seen[d] * len(plan) - t * n))
    assert worst < 4 * len(plan)
    assert audit["scheduled_prefix"]["proposed"] == {
        "max_domain_gap_numerator": worst,
        "denominator": len(plan),
    }
    if len(plan) == 88:
        assert worst < audit["scheduled_prefix"]["original"]["max_domain_gap_numerator"]
        assert len(set(visits[-40:])) == 8
        assert original["method"] != audit["method"]
        flipped, other = prepare_layout(plan[::-1], gold[::-1], reviewed, **args)
        assert [len(order) - 1 - i for i in flipped] == order
        assert other["method"] == audit["method"]
        assert "private-family" not in json.dumps(audit)


def test_unknown_layout_cannot_fall_back_to_default():
    with pytest.raises(ValueError, match="layout"):
        prepare_layout(*paper(), previous=[], layout="other")


@pytest.mark.parametrize("method", [STABLE, COVERAGE])
def test_layout_binds_only_the_requested_split(method):
    plan, gold, reviews = paper()
    batch = plan, gold[::-1], reviews[1:] + reviews[:1]
    original, default = prepare_layout(*batch, previous=[], method=method)
    bindings = {}
    for development, split in ((False, "HOLDOUT"), (True, "DEV")):
        options = dict(method=method, development=development)
        order, preflight = prepare_layout(*batch, previous=[], **options)
        assert order == original
        cases, digest = prepare_cases(
            [plan[i] for i in order],
            [gold[i] for i in order],
            independent=[reviews[i] for i in order],
            **options,
        )
        assert preflight["method"] == digest
        assert len(_items(cases, split, method_hash=digest)) == len(plan)
        bindings[split] = cases, digest
    assert default["method"] == bindings["HOLDOUT"][1] != bindings["DEV"][1]
    for split, other in (("HOLDOUT", "DEV"), ("DEV", "HOLDOUT")):
        cases, digest = bindings[split]
        with pytest.raises(ValueError, match="plan or split changed"):
            _items(cases, other, method_hash=digest)
        with pytest.raises(ValueError, match="plan or split changed"):
            _items(cases, split, method_hash=bindings[other][1])


@pytest.mark.parametrize("bad_flag", [0, 1, None, "False"])
def test_layout_requires_strict_development_flag(bad_flag):
    with pytest.raises(ValueError, match="development flag"):
        prepare_layout(*paper(), previous=[], development=bad_flag)


@pytest.mark.parametrize("field", ["id", "family_id", "prompt"])
@pytest.mark.parametrize("outside", [False, True])
def test_disjoint_normalized_identity(field, outside):
    plan, gold, review = paper()
    previous = [{"id": "prior", "family_id": "archive", "prompt": "test"}]
    target = previous[0] if outside else plan[-1]
    target[field] = "  " + plan[0][field].upper() + " "
    if not outside and field == "id":
        for records in gold, review:
            records[-1][field] = target[field]
    with pytest.raises(ValueError):
        prepare_layout(plan, gold, review, previous=previous)


@pytest.mark.parametrize("development", [False, True])
@pytest.mark.parametrize(
    "problem", ["ambiguous", "unconfirmed", "scope", "missing", "invalid_domain", "imbalance"]
)
def test_no_force_admission(problem, development):
    plan, gold, review = paper()
    if problem == "ambiguous":
        review[0]["ambiguous"] = True
    elif problem == "unconfirmed":
        review[0]["evidence_sets"].pop()
    elif problem == "scope":
        gold[1]["forbidden_decisions"] = []
    elif problem == "missing":
        review.pop()
    elif problem == "invalid_domain":
        plan[0]["domain"] = "elsewhere"
    else:
        plan[0]["split"] = "transfer"
    with pytest.raises(ValueError):
        prepare_layout(plan, gold, review, previous=[], development=development)
