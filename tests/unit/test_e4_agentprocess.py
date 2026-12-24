"""Local deterministic fixtures exercise structure, never the human data."""

import json
from copy import deepcopy

import pytest

from scripts import eval4_agentprocess as proc


def _record(sample=0, q=2):
    return {
        "total_index": 5 * q + sample,
        "query_index": q,
        "sample_index": sample,
        "question": "private question",
        "data_source": "fixture",
        "step_labels": {"10": 1, "2": -1},
        "final_label": 1,
        "messages": [
            {"role": "assistant" if i in (2, 10) else "user", "text": "private reply"}
            for i in range(11)
        ],
    }


def test_position_is_assistant_ordinal_not_dictionary_order():
    assert proc._outcome(_record()) == ((-1, 1), 1)


@pytest.mark.parametrize(
    "bad",
    [
        {"step_labels": {"02": 1, "10": 1}},
        {"step_labels": {"2": "1", "10": 1}},
        {"step_labels": {"2": 1, "10": True}},
        {"step_labels": {"2": 1}},
        {"step_labels": {"2": 1, "3": 1, "10": 1}},
        {"step_labels": {}},
        {"final_label": None},
        {"final_label": False},
        {"final_label": -2},
    ],
)
def test_unscored_or_malformed_messages_are_not_neutral(bad):
    with pytest.raises(ValueError):
        proc._outcome(dict(_record(), **bad))


def test_process_and_delivery_are_separate_and_final_zeros_stay_unknown():
    rows = [_record(i) for i in range(5)]
    for row, (first, last, outcome) in zip(
        rows, [(1, 1, -1), (-1, 1, 1), (0, 1, 1), (1, -1, 0), (1, -1, -1)], strict=True
    ):
        row.update(step_labels={"2": first, "10": last}, final_label=outcome)
    result = proc._summary(proc._families(rows, expected=1))
    assert result["trajectories"] == 5
    assert result["assistant_steps"] == dict(positive=6, negative=3, neutral=1)
    cross = result["process_by_delivery"]
    assert cross["all_positive"]["negative"] == 1
    assert cross["neutral_no_error"]["positive"] == 1
    assert cross["has_error"] == {"positive": 1, "negative": 1, "undetermined": 1}
    assert result["first_error_known_delivery"] == dict(
        has_error=2, first_step=1, before_last=1, before_last_positive_delivery=1
    )
    assert result["last_assistant_known_delivery"] == dict(
        positive=3, earlier_error=1, delivery_negative=1
    )
    assert result["families"] == dict(
        total=1,
        fully_judged=0,
        at_least_one_positive=1,
        all_five_positive=0,
        mixed_known_deliveries=1,
        any_error_then_positive=1,
    )
    assert "private" not in json.dumps(result)
    assert proc._summary(proc._families(rows[::-1], expected=1)) == result


def test_no_best_of_selection_or_silent_group_replacement():
    rows = [_record(i) for i in range(5)]
    for changes in (
        dict(question="diff"),
        dict(total_index=11),
        dict(sample_index=True),
        dict(sample_index=1),
        dict(data_source="other"),
    ):
        copies = deepcopy(rows)
        copies[0].update(changes)
        with pytest.raises(ValueError):
            proc._families(copies, expected=1)
    with pytest.raises(ValueError):
        proc._families(rows[:-1], expected=1)


def test_untrusted_files_fail_without_echo(tmp_path, capsys):
    name = next(iter(proc.FILES))
    (tmp_path / (name + ".jsonl")).write_text("do not echo")
    assert proc.main([str(tmp_path)]) == 2
    out = capsys.readouterr()
    assert not out.out and "do not echo" not in out.err
