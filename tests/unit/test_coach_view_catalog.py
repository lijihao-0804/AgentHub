"""Compatibility contract for public, immutable references in the teaching client."""

import pytest
from pydantic import ValidationError

from packages.agent_templates.teaching import (
    CATALOG_HASH,
    KIND_BY_PROBLEM,
    PROBLEM_BY_KIND,
    TeachingView,
    catalog,
    public_example,
)
from packages.core.canonical.json_hash import canonical_json_hash


def test_catalog_has_one_unambiguous_public_example_per_topic():
    rows = catalog()
    assert len(rows) == len(PROBLEM_BY_KIND) == len(KIND_BY_PROBLEM) == 10
    assert {row["problem_id"] for row in rows} == {1, 3, 20, 70, 94, 146, 206, 207, 283, 704}
    for row in rows:
        example = TeachingView.model_validate(row)
        assert KIND_BY_PROBLEM[example.problem_id] == example.kind
        assert public_example(example.kind) == example
        assert TeachingView.model_validate_json(example.model_dump_json()) == example
    rows[0]["kind"] = "local-edit"
    assert canonical_json_hash(catalog()) == CATALOG_HASH


@pytest.mark.parametrize(
    "field,value",
    [
        ("kind", "custom"),
        ("problem_id", 704),
        ("example_id", "binary_search-v1"),
        ("v", 2),
        ("v", True),
        ("v", 1.0),
        ("problem_id", "146"),
        ("example_id", "lru_cache-v2"),
        ("action", "confirm"),
        ("href", "https://example.invalid/"),
        ("learner", "other"),
        ("data", {"progress": 1}),
        ("html", "<i>sample</i>"),
        ("code", "sample"),
    ],
)
def test_mixed_references_and_private_or_executable_fields_are_rejected(field, value):
    view = public_example("lru_cache")
    with pytest.raises(ValidationError):
        TeachingView.model_validate({**view.model_dump(), field: value})


def test_revalidation_rejects_untrusted_model_copy():
    view = public_example("code_trace")
    with pytest.raises(ValidationError):
        TeachingView.model_validate(view.model_copy(update={"problem_id": True}))
