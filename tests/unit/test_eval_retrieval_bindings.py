"""Retrieval evaluation must not silently use only the first knowledge binding."""

import pytest

from packages.evaluation.drivers import _retrieval_bindings


def _bindings():
    return [
        {"knowledge_base_id": "kb-papers", "snapshot_id": "snap-1"},
        {"knowledge_base_id": "kb-experiments", "snapshot_id": "snap-2"},
        {"knowledge_base_id": "kb-docs", "snapshot_id": "snap-3"},
    ]


def test_default_evaluates_all_bindings() -> None:
    chosen = _retrieval_bindings(_bindings(), {"query": "q"})
    assert [item["knowledge_base_id"] for item in chosen] == [
        "kb-papers",
        "kb-experiments",
        "kb-docs",
    ]


def test_explicit_binding_is_selected() -> None:
    chosen = _retrieval_bindings(_bindings(), {"query": "q", "knowledge_base_id": "kb-experiments"})
    assert [item["knowledge_base_id"] for item in chosen] == ["kb-experiments"]


def test_unknown_binding_is_rejected() -> None:
    with pytest.raises(RuntimeError) as exc:
        _retrieval_bindings(_bindings(), {"query": "q", "knowledge_base_id": "kb-missing"})
    assert str(exc.value) == "EVALUATION_RETRIEVAL_BINDING_NOT_FOUND"
