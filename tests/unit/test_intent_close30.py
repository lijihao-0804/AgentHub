"""The planner accepts a single catalog key. User data never changes the catalog."""

import re

import pytest

from packages.evaluation.intent import MODEL_INSTRUCTION, OBJECTIVES, model_suggestion


def test_compact_intent_catalog_is_complete_and_has_no_duplicate_targets():
    labels = re.findall(r"\b[A-Z][A-Z_]+\b", MODEL_INSTRUCTION)
    assert sorted(label for label in labels if label != "AI") == sorted([*OBJECTIVES, "CLARIFY"])
    assert len(MODEL_INSTRUCTION) <= 850
    assert all(model_suggestion(label).task == label for label in OBJECTIVES)


@pytest.mark.parametrize(
    "value",
    [
        "TOOL_CALL\nAPPROVAL",
        '{"task":"FACT_QA"}',
        "EXECUTE",
        "results",
        "RETRIEVAL\u200b",
        "RESULTS: please open",
        "",
        None,
        1,
    ],
)
def test_extra_or_unregistered_model_content_cannot_trigger_handoff(value):
    proposal = model_suggestion(value)
    assert proposal.task == "CLARIFY"
    assert not proposal.options
