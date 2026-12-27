"""The planner accepts a single catalog key. User data never changes the catalog."""

import re

import pytest

from packages.evaluation.intent import MODEL_INSTRUCTION, OBJECTIVES, model_suggestion
from scripts.intent_ablations import COMPACT_CATALOG, EVIDENCE_CONTRACT, SHORT_SITE


@pytest.mark.parametrize("candidate", [COMPACT_CATALOG, EVIDENCE_CONTRACT])
def test_compact_intent_catalog_is_complete_and_has_no_duplicate_targets(candidate):
    labels = re.findall(r"\b[A-Z][A-Z_]+\b", candidate)
    assert sorted(label for label in labels if label != "AI") == sorted([*OBJECTIVES, "CLARIFY"])
    assert len(candidate) <= 850
    assert candidate != MODEL_INSTRUCTION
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


def test_site_candidate_is_not_the_live_site_policy():
    from apps.api.coach_plan import INSTRUCTION

    assert SHORT_SITE != INSTRUCTION
    assert "source" in SHORT_SITE and "action" in SHORT_SITE
