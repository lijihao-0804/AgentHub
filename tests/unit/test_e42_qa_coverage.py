from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from packages.agent_runtime.evaluation_evidence import chunk_key
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.datasets.validation import validate_dataset_item
from packages.evaluation.metrics_service import EvaluationMetricsService

RATE = "runtime_complete_evidence_set_rate"


def _row(visible):
    workspace = uuid4()
    agent_run = uuid4()
    item = NS(
        workspace_id=workspace,
        id=uuid4(),
        **validate_dataset_item(
            dict(
                case_key="knowledge",
                split="DEV",
                input=dict(question="which?"),
                category="KNOWLEDGE_QA",
                expected=dict(
                    answer="ok", citations=["e1"], evidence_sets=[["a", "b"], ["c", "d"]]
                ),
                tags=[],
                source_provenance={"source_kind": "manual", "source_id": "qa"},
                ordinal=0,
            )
        ),
    )
    variant = NS(id=uuid4(), variant_hash="f" * 64, workspace_id=workspace)
    obs = dict(
        driver_kind="runtime",
        observed_agent_status="SUCCEEDED",
        agent_run_id=str(agent_run),
        category=item.category,
        variant_hash=variant.variant_hash,
        citation_ids=["a", "b"],
    )
    if visible is not None:
        obs["visible_chunk_digests"] = [chunk_key(workspace, agent_run, k) for k in visible]
    case = NS(
        workspace_id=workspace,
        agent_run_id=agent_run,
        experiment_variant_id=variant.id,
        dataset_item_id=item.id,
        repetition_index=0,
        observation=obs,
    )
    return case, item, variant


def _score(row):
    scores = EvaluationMetricsService()._retrieval_component_records(
        row[0].workspace_id, uuid4(), [row]
    )
    return next(r for r in scores if r.metric_name == RATE)


@pytest.mark.parametrize(
    ("blocks", "expected"),
    [
        ([], 0),
        (["a", "c"], 0),
        (["b", "a"], 1),
        (["d", "c"], 1),
        (["a", "d", "c"], 1),
        (None, None),
    ],
)
def test_raw_chunk_alternatives_not_citation_labels(blocks, expected):
    score = _score(_row(blocks))
    assert score.value == expected
    assert score.sample_count == int(expected is not None)


def test_empty_receipt_is_distinct_from_uncaptured_or_synthetic():
    case, item, variant = row = _row(["a", "b"])
    case.observation["driver_kind"] = "synthetic"
    assert _score(row).value is None
    case.observation["driver_kind"] = "runtime"
    case.observation["visible_chunk_digests"] = [
        chunk_key(uuid4(), case.agent_run_id, k) for k in "ab"
    ]
    assert _score(row).value == 0
    case.workspace_id = uuid4()
    with pytest.raises(AgentHubError):
        _score(row)


def test_unlabelled_qa_does_not_fabricate_complete_set():
    case, item, variant = _row(["a", "b"])
    del item.expected["evidence_sets"]
    assert not EvaluationMetricsService()._retrieval_component_records(
        case.workspace_id, uuid4(), [(case, item, variant)]
    )


@pytest.mark.parametrize("sets", [[], [[]], [["x", "x"]], [["x"], ["x"]], [[" "]], "invalid"])
def test_invalid_qa_evidence_sets_fail_before_publication(sets):
    item = _row([])[1]
    raw = {k: v for k, v in vars(item).items() if k not in {"id", "workspace_id"}}
    raw["expected"]["evidence_sets"] = sets
    with pytest.raises(AgentHubError):
        validate_dataset_item(raw)
