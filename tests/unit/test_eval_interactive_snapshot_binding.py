"""Frozen experiment and persisted AgentRun snapshot projections must name the same data."""

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.evaluation.interactive_lifecycle import InteractiveLifecycle

matches = InteractiveLifecycle._agent_run_matches_frozen_variant


def _pair(mode="LATEST"):
    binding = {
        "binding_mode": mode,
        "knowledge_base_id": str(uuid4()),
        "snapshot_id": str(uuid4()),
        "snapshot_content_hash": "b" * 64,
    }
    variant = SimpleNamespace(
        workspace_id=uuid4(),
        agent_version_id=uuid4(),
        resolved_spec_hash="a" * 64,
        effective_knowledge_snapshots=[binding],
        effective_wiki_publications=[],
    )
    run = deepcopy(variant)
    snapshot = run.effective_knowledge_snapshots[0]
    snapshot.pop("binding_mode")
    snapshot["snapshot_hash"] = snapshot.pop("snapshot_content_hash")
    return run, variant


@pytest.mark.parametrize("mode", ["LATEST", "PINNED"])
def test_runtime_and_historical_formats(mode):
    run, variant = _pair(mode)
    before = deepcopy((run, variant))
    assert matches(run, variant)
    assert (run, variant) == before
    run.effective_knowledge_snapshots[0]["binding_mode"] = mode
    assert matches(run, variant)
    assert matches(deepcopy(variant), variant)
    run.effective_knowledge_snapshots = variant.effective_knowledge_snapshots = []
    assert matches(run, variant)


@pytest.mark.parametrize(
    "field,value",
    [
        ("snapshot_hash", "c" * 64),
        ("snapshot_hash", None),
        ("snapshot_hash", ""),
        ("snapshot_content_hash", "c" * 64),
        ("snapshot_content_hash", "b" * 64),
        ("knowledge_base_id", str(uuid4())),
        ("snapshot_id", str(uuid4())),
        ("binding_mode", "PINNED"),
        ("binding_mode", None),
        ("workspace_id", str(uuid4())),
    ],
)
def test_mismatched_or_ambiguous_projection(field, value):
    run, variant = _pair()
    run.effective_knowledge_snapshots[0][field] = value
    assert not matches(run, variant)


@pytest.mark.parametrize(
    "field,value",
    [
        ("workspace_id", uuid4()),
        ("agent_version_id", uuid4()),
        ("resolved_spec_hash", "e" * 64),
        ("effective_wiki_publications", [{}]),
        ("effective_knowledge_snapshots", []),
    ],
)
def test_full_projection_still_requires_same_scope(field, value):
    _, variant = _pair()
    run = deepcopy(variant)
    setattr(run, field, value)
    assert not matches(run, variant)


@pytest.mark.parametrize(
    "field,value",
    [
        ("binding_mode", "AUTO"),
        ("snapshot_content_hash", "B" * 64),
        ("snapshot_content_hash", "b" * 63),
        ("snapshot_content_hash", "x" * 64),
        ("snapshot_id", "not-a-uuid"),
        ("knowledge_base_id", None),
    ],
)
def test_identically_malformed_bindings_do_not_pass(field, value):
    _, variant = _pair()
    variant.effective_knowledge_snapshots[0][field] = value
    assert not matches(deepcopy(variant), variant)


def test_multiple_snapshots_require_one_to_one_ordered_match():
    run, variant = _pair()
    other_run, other_variant = _pair("PINNED")
    run.effective_knowledge_snapshots.extend(other_run.effective_knowledge_snapshots)
    variant.effective_knowledge_snapshots.extend(other_variant.effective_knowledge_snapshots)
    assert matches(run, variant)
    run.effective_knowledge_snapshots.reverse()
    assert not matches(run, variant)
    variant.effective_knowledge_snapshots *= 2
    assert not matches(deepcopy(variant), variant)


def test_another_snapshot_of_the_same_knowledge_base_is_not_a_second_binding():
    _, variant = _pair()
    (original,) = variant.effective_knowledge_snapshots
    variant.effective_knowledge_snapshots.append({**original, "snapshot_id": str(uuid4())})
    assert not matches(deepcopy(variant), variant)
