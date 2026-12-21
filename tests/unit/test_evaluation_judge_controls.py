from collections import defaultdict

import pytest

from benchmarks.experiments.evaluation_judge_controls import ARMS, examples, summarize


def test_paired_controls_flip_call_order_without_changing_content():
    groups = defaultdict(list)
    for ex in examples():
        groups[ex.key[:3]].append(ex)
    assert len(groups) == 24 * 3 * len(ARMS)
    for (_, kind, _), group in groups.items():
        assert len(group) == 4
        assert len({(ex.query, ex.fact) for ex in group}) == 1
        assert [ex.key[-1] for ex in group] in ([0, 1, 1, 0], [1, 0, 0, 1])
        assert group[0].answer == group[-1].answer
        assert group[1].answer == group[-2].answer
        assert group[0].answer != group[1].answer
        if kind == "format":
            assert group[0].answer.translate(str.maketrans("[]()", "()[]")) == group[1].answer


def test_pair_summary_keeps_all_planned_positions_and_exact_tie_band():
    arm = ARMS[0]
    prefix = (0, "payment", arm)
    report = summarize(
        [
            ((*prefix, 0, 0), 0.8),
            ((*prefix, 0, 1), 0.75),
            ((*prefix, 1, 0), 0.1),
            ((*prefix, 1, 1), 0.9),
            ((1, "payment", arm, 0, 0), 0),
            ((1, "payment", arm, 0, 1), None),
        ]
    )
    assert report[f"{arm}/payment"] == {
        "planned_pairs": 48,
        "observed_pairs": 2,
        "missing_pairs": 46,
        "missing_answers": 91,
        "false_tie": 1,
        "reversed": 1,
        "correct": 0,
        "order_comparisons": 1,
        "order_changes": 1,
        "opposite_winners": 0,
    }
    assert report[f"{arm}/format"]["missing_answers"] == 96


@pytest.mark.parametrize("value", [True, 2, -0.1, float("nan"), "0.5"])
def test_reject_invalid_scores_and_duplicate_positions(value):
    first = next(examples()).key
    with pytest.raises(ValueError):
        summarize([(first, value)])
    with pytest.raises(ValueError):
        summarize([(first, None), (first, 1.0)])
    with pytest.raises(ValueError):
        summarize([((24, *first[1:]), 1)])


def test_transfer_plan_marks_substring_limits_and_independent_negative_controls():
    from benchmarks.experiments import evaluation_coverage_transfer as transfer
    from packages.evaluation.dual_control_simulator import evaluate_communication_requirements

    positions = list(transfer.examples())
    assert len({x.key for x in positions}) == len(positions) == 384
    assert not {x.query for x in examples()} & {x.query for x in positions}
    summary = transfer.summarize([])
    assert len(summary) == 8 and all(x["missing_pairs"] == 24 for x in summary.values())
    for x in positions:
        family, contrast, _, _, side = x.key
        step = transfer.REQUESTS[family][1]
        result = evaluate_communication_requirements([step], [x.answer])
        if not side:
            assert result["passed"]
        elif contrast == "negation":
            # The instruction is quoted and then explicitly rejected.
            assert result["passed"]
        elif contrast == "paraphrase":
            assert not result["passed"]
