from benchmarks.experiments.e4_rag_e2e.audit_e48_fixed_context import (
    REQUIRED_CONTEXT_KEYS,
    _walk_keys,
    context_status,
)


def test_rank_indices_and_recall_counts_do_not_recover_delivered_context():
    fields = _walk_keys({"ids": [1, 4], "visible_evidence_recall": 0.5})
    assert context_status(fields) == "BLOCKED_FIXED_CONTEXT_NOT_PERSISTED"


def test_input_shaped_fields_without_case_binding_are_insufficient():
    assert context_status(REQUIRED_CONTEXT_KEYS) == "BLOCKED_FIXED_CONTEXT_BINDING_UNVERIFIED"
