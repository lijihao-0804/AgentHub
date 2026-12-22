"""Independent labels for the ten fixed examples and their near misses."""

from apps.api.coach_input import CoachTurn
from apps.api.coach_presentation import plan_presentation
from scripts.coach_view_cases import cases

# kind -> page, contextual question, standalone question, abstention
_GOLD = {
    "lru_cache": (146, "q01", "q21", "q11"),
    "binary_search": (704, "q12", "q02", "q22"),
    "sliding_window": (3, "q23", "q13", "q03"),
    "array": (283, "q04", "q24", "q14"),
    "linked_list": (206, "q15", "q05", "q25"),
    "tree": (94, "q26", "q16", "q06"),
    "graph": (207, "q07", "q27", "q17"),
    "dp": (70, "q18", "q08", "q28"),
    "stack_queue": (20, "q29", "q19", "q09"),
    "code_trace": (1, "q10", "q30", "q20"),
}


def test_admission_does_not_hide_a_valid_example_from_the_model():
    """Coverage of the offer only. Abstention and actual choice need a model."""
    for row in cases():
        page = row["problem_id"]
        turn = CoachTurn(
            client_token="1" * 32,
            input_text=row["input_text"],
            presentation="teaching-v1",
            **({"page_context": {"problem_id": page}} if page else {}),
        )
        plan = plan_presentation(turn)
        if row["expected"]:
            assert plan and row["expected"] in plan.choices, row["id"]
        if page and plan:
            assert len(plan.choices) == 1


def test_exact_schema_unique_questions_and_no_template_names():
    rows = cases()
    assert type(rows) is list and len(rows) == 30
    for row in rows:
        assert type(row) is dict and set(row) == {"id", "input_text", "problem_id", "expected"}
        for field in ("id", "input_text"):
            value = row[field]
            assert type(value) is str and value.strip() == value and value
        page = row["problem_id"]
        assert page is None or (type(page) is int and page > 0)
        assert row["expected"] is None or row["expected"] in _GOLD
        text = row["input_text"].lower()
        assert not any(kind in text for kind in _GOLD)
        assert not any(
            marker in text for marker in ("模板", "example_id", "teaching_view", "题号=")
        )
    assert len({row["id"] for row in rows}) == len(rows)
    assert len({row["input_text"] for row in rows}) == len(rows)


def test_every_example_has_a_page_match_a_semantic_match_and_a_near_miss():
    rows = {row["id"]: row for row in cases()}
    for kind, (page, contextual, standalone, negative) in _GOLD.items():
        with_page = rows.pop(contextual)
        assert (with_page["problem_id"], with_page["expected"]) == (page, kind)
        without_page = rows.pop(standalone)
        assert (without_page["problem_id"], without_page["expected"]) == (None, kind)
        assert str(page) not in without_page["input_text"]
        assert rows.pop(negative)["expected"] is None
    assert not rows


def test_abstention_covers_text_only_wrong_task_unsupported_page_and_ambiguity():
    rejected = {row["id"]: row for row in cases() if row["expected"] is None}
    assert "只要文字" in rejected["q11"]["input_text"] and rejected["q11"]["problem_id"] == 146
    assert "中间的一段" in rejected["q25"]["input_text"] and rejected["q25"]["problem_id"] == 206
    assert rejected["q14"]["problem_id"] == 26 and rejected["q17"]["problem_id"] == 210
    assert rejected["q09"]["problem_id"] is None and rejected["q20"]["problem_id"] is None


def test_removing_labels_does_not_mutate_the_next_batch():
    first = cases()
    reference = cases()
    assert first == reference
    for row in first:
        del row["expected"]
    first.clear()
    assert cases() == reference
