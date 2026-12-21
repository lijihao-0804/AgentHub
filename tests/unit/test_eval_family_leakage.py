from copy import deepcopy
from typing import Any

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.datasets.families import validate_family_splits
from packages.evaluation.datasets.validation import dataset_content_hash, validate_dataset_items


def _cases() -> list[dict[str, Any]]:
    return [
        {
            "case_key": str(i),
            "ordinal": i,
            "category": "RETRIEVAL",
            "split": split,
            "input": {"query": query, "knowledge_base_id": str(i)},
            "expected": {"relevant_chunk_ids": [str(i)]},
            "tags": [],
            "source_provenance": {
                "source_kind": f"import-{i}",
                "source_id": str(i),
                "family_id": f"alias-{i}",
            },
        }
        for i, (split, query) in enumerate([("DEV", " Ａß\u00a0\tFee？"), ("HOLDOUT", "ass fee?")])
    ]


@pytest.mark.parametrize("splits", [("DEV", "TEST"), ("TEST", "HOLDOUT"), ("HOLDOUT", "DEV")])
def test_aliases_and_source_changes_do_not_hide_prompt(splits: tuple[str, str]) -> None:
    items = _cases()
    items[0]["split"], items[1]["split"] = splits
    with pytest.raises(AgentHubError, match="normalized prompt") as exc:
        validate_family_splits(items)
    assert (exc.value.code, exc.value.status_code) == ("EVALUATION_DATASET_INVALID", 422)


@pytest.mark.parametrize(
    "category,data,expected",
    [
        ("NO_ANSWER", {"question": "ass fee?"}, {"answer": "unknown"}),
        ("KNOWLEDGE_QA", {"question": "ass fee?"}, {"answer": "0", "citations": []}),
        ("FACT_VERIFICATION", {"claim": "ass fee?", "evidence": "other"}, {"label": True}),
        ("TOOL", {"request": "ass fee?"}, {"tool_identity": "fee", "arguments": {}}),
        ("MULTI_STEP", {"task": "ass fee?"}, {"steps": ["check"]}),
    ],
)
def test_category_change_does_not_hide_prompt(category: str, data: dict, expected: dict) -> None:
    items = _cases()
    items[1].update(category=category, input=data, expected=expected)
    with pytest.raises(AgentHubError, match="normalized prompt"):
        validate_dataset_items(items)


@pytest.mark.parametrize("legacy", [True, False])
def test_original_hash_for_legacy_or_same_split_variants(legacy: bool) -> None:
    items = _cases()
    if legacy:
        for item in items:
            del item["source_provenance"]["family_id"]
        items[0]["source_provenance"]["source_group_id"] = 1
    else:
        items[1]["split"] = "DEV"
        for item in items:
            item["source_provenance"]["source_group_id"] = " Ｇ "
    original = deepcopy(items)
    assert dataset_content_hash(items) == canonical_json_hash(
        {"schema_version": 1, "items": original}
    )
    assert items == original


@pytest.mark.parametrize("group", [None, False, 1, [], "\t　", "case group"])
def test_source_group_is_complete_and_disjoint_even_for_distinct_prompts(group: object) -> None:
    items = _cases()
    items[1]["input"]["query"] = "different"
    items[1]["source_provenance"]["source_group_id"] = "Ｃase　 Group"
    with pytest.raises(AgentHubError, match="source_group_id"):
        validate_dataset_items(items)
    items[0]["source_provenance"]["source_group_id"] = group
    with pytest.raises(AgentHubError, match="source_group_id|source group"):
        validate_dataset_items(items)
    items[0]["source_provenance"]["source_group_id"] = "other"
    assert validate_dataset_items(items) == items


def test_scenario_compares_all_turns() -> None:
    items = _cases()
    for item, followup in zip(items, ["Refund", "Cancel"], strict=True):
        item.update(
            category="MULTI_STEP",
            input={"task": "Hello", "scenario": {"user_turns": ["Hello", followup]}},
        )
    validate_family_splits(items)
    items[1]["input"]["scenario"]["user_turns"][1] = " ＲEFUND "
    with pytest.raises(AgentHubError, match="normalized prompt"):
        validate_family_splits(items)


@pytest.mark.parametrize("category", ["PREFIX_REGRESSION", "INTERACTIVE"])
def test_shared_opening_with_distinct_context(category: str) -> None:
    items = _cases()
    for i, item in enumerate(items):
        item["category"] = category
        item["input"] = (
            {
                "prefix_messages": [{"role": "user", "content": "Hello"}],
                "state_snapshot": {"step": i},
                "source_run_id": str(i),
            }
            if category == "PREFIX_REGRESSION"
            else {"task": "Hello", "environment_ref": "support", "simulator": {"customer": i}}
        )
    validate_family_splits(items)
    if category == "PREFIX_REGRESSION":
        items[1]["input"]["state_snapshot"]["step"] = 0
        items[1]["input"]["prefix_messages"][0]["content"] = " HELLO "
    else:
        items[1]["input"].update(task=" HELLO ", simulator={"customer": 0})
    with pytest.raises(AgentHubError, match="normalized prompt"):
        validate_family_splits(items)
