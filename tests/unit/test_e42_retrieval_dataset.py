import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.datasets.validation import validate_dataset_item
from packages.evaluation.metrics import EvaluatorRegistry


def _example(**labels):
    return dict(
        case_key="joined",
        ordinal=0,
        category="RETRIEVAL",
        split="DEV",
        input={"query": "q"},
        tags=[],
        source_provenance={"source_kind": "manual", "source_id": "synthetic"},
        expected={"relevant_chunk_ids": ["a", "b", "c"], **labels},
    )


def test_alternative_evidence_and_ownership_stay_outside_model_input():
    raw = _example(
        evidence_sets=[["a", "b"], ["c"]], relevant_chunk_ids_by_kb={"X": ["a", "b"], "Y": ["c"]}
    )
    assert validate_dataset_item(raw) == raw
    assert (
        EvaluatorRegistry().direction_for("runtime_complete_evidence_set_rate").value
        == "HIGHER_IS_BETTER"
    )
    raw["input"]["knowledge_base_id"] = "X"
    with pytest.raises(AgentHubError):
        validate_dataset_item(raw)


@pytest.mark.parametrize(
    "labels",
    [
        {"evidence_sets": [[], ["a"]]},
        {"evidence_sets": [["a", "x"]]},
        {"evidence_sets": [["a", "b"], ["b", "a"]]},
        {"evidence_sets": [["a", "a"]]},
        {"relevant_chunk_ids_by_kb": {"A": ["a", "b"], "B": ["a", "c"]}},
        {"relevant_chunk_ids_by_kb": {"A": ["a", "b"]}},
    ],
)
def test_inconsistent_or_unknown_labels_fail_before_run(labels):
    with pytest.raises(AgentHubError):
        validate_dataset_item(_example(**labels))
