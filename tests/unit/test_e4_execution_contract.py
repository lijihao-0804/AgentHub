"""Synthetic execution contracts at the dataset write and content-hash boundary."""

from copy import deepcopy

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.datasets.validation import (
    dataset_content_hash,
    validate_dataset_item,
    validate_dataset_items,
)

_VERSION = "execution-outcome-v1"
_REQUIREMENT = {"tool": "lookup", "arguments_hash": "a0" * 32}
_CATEGORIES = ("TOOL", "MULTI_STEP", "INTERACTIVE")


def _item(category="TOOL"):
    data, expected = {
        "TOOL": ({"request": "demo"}, {"tool_identity": "lookup", "arguments": {}}),
        "MULTI_STEP": ({"task": "demo"}, {"steps": ["lookup"]}),
        "INTERACTIVE": (
            {"task": "demo", "environment_ref": "support_customer", "simulator": {}},
            {"assertions": {}},
        ),
        "APPROVAL": ({"action": "demo"}, {"decision": "APPROVED"}),
        "KNOWLEDGE_QA": ({"question": "demo"}, {"answer": "ok", "citations": []}),
    }[category]
    return {
        "case_key": "x",
        "split": "DEV",
        "category": category,
        "input": data,
        "expected": expected,
        "tags": [],
        "source_provenance": {"source_kind": "synthetic", "source_id": "x"},
        "ordinal": 0,
    }


def _contract(**fields):
    return {"version": _VERSION, "required": [{**_REQUIREMENT, **fields}]}


def _reject(item):
    for operation, argument in (
        (validate_dataset_item, item),
        (validate_dataset_items, [item]),
        (dataset_content_hash, [item]),
    ):
        with pytest.raises(AgentHubError) as exc:
            operation(argument)
        assert (exc.value.code, exc.value.status_code) == ("EVALUATION_DATASET_INVALID", 422)


def test_historical_hash_without_contract():
    # Captured before the extension on 9e8eb92d8, schema_version=1.
    assert dataset_content_hash([_item()]) == (
        "c71a1b2b76f15898b84998bdf14685875628a273a3cc918670e443443a524ffb"
    )


@pytest.mark.parametrize("category", _CATEGORIES)
def test_preserves_order_multiplicity_and_original_schema(category):
    item = _item(category)
    assert validate_dataset_item(item) == item
    legacy = dataset_content_hash([item])
    contract = _contract(tool="x" * 128)
    item["expected"]["execution_contract"] = contract
    one = dataset_content_hash([item])
    assert one != legacy
    contract["required"].extend([_REQUIREMENT.copy() for _ in range(31)])
    if category == "INTERACTIVE":
        contract["required"][1]["turn_index"] = 0
        contract["required"][-1]["turn_index"] = 9
    before = deepcopy(item)
    assert validate_dataset_items([item]) == [before]
    many = dataset_content_hash([item])
    assert many != one and item == before
    contract["required"].reverse()
    assert dataset_content_hash([item]) != many
    contract["required"].append(_REQUIREMENT.copy())
    _reject(item)


@pytest.mark.parametrize("category", _CATEGORIES)
def test_present_null_and_missing_original_fields(category):
    item = _item(category)
    item["expected"]["execution_contract"] = None
    _reject(item)
    item["expected"] = {"execution_contract": _contract()}
    _reject(item)


@pytest.mark.parametrize("category", ["APPROVAL", "KNOWLEDGE_QA"])
def test_only_execution_categories(category):
    item = _item(category)
    assert validate_dataset_item(item) == item
    item["expected"]["execution_contract"] = _contract()
    _reject(item)


def test_only_at_expected_root():
    item = _item("MULTI_STEP")
    item["input"]["execution_contract"] = _contract()
    _reject(item)
    item = _item("MULTI_STEP")
    item["expected"]["trajectory"] = {"execution_contract": _contract()}
    _reject(item)
    item = _item("MULTI_STEP")
    item["expected"].update(
        trajectory={"required_tools": ["lookup"]}, execution_contract=_contract()
    )
    assert validate_dataset_item(item) == item


@pytest.mark.parametrize(
    "raw",
    [
        False,
        [],
        {},
        {"required": [_REQUIREMENT]},
        {"version": _VERSION},
        {**_contract(), "version": "execution-outcome-v2"},
        {**_contract(), "version": 1},
        {**_contract(), "extra": 1},
        {"version": _VERSION, "required": []},
        {"version": _VERSION, "required": None},
        {"version": _VERSION, "required": (_REQUIREMENT,)},
        {"version": _VERSION, "required": [None]},
        {"version": _VERSION, "required": [{"tool": "lookup"}]},
        {"version": _VERSION, "required": [{"arguments_hash": "a" * 64}]},
        _contract(extra="unexpected"),
        _contract(tool=""),
        _contract(tool="  "),
        _contract(tool="x" * 129),
        _contract(tool="look\nup"),
        _contract(tool="x\x00"),
        _contract(tool=1),
        _contract(arguments_hash=None),
        _contract(arguments_hash="a" * 63),
        _contract(arguments_hash="a" * 65),
        _contract(arguments_hash="A" * 64),
        _contract(arguments_hash="x" * 64),
        _contract(arguments_hash="a" * 64 + "\n"),
    ],
)
def test_contract_is_strict_before_freeze(raw):
    item = _item()
    item["expected"]["execution_contract"] = raw
    _reject(item)


@pytest.mark.parametrize("category", ["TOOL", "MULTI_STEP"])
def test_turn_is_exclusive_to_interactive(category):
    item = _item(category)
    item["expected"]["execution_contract"] = _contract(turn_index=0)
    _reject(item)


@pytest.mark.parametrize("turn", [None, False, True, -1, 10, 1.0, "1"])
def test_interactive_turn_is_strict(turn):
    item = _item("INTERACTIVE")
    item["expected"]["execution_contract"] = _contract(turn_index=turn)
    _reject(item)


def test_delegates_raw_without_echoing_validation_detail(monkeypatch):
    from packages.evaluation import execution_outcomes

    item = _item("INTERACTIVE")
    contract = _contract()
    item["expected"]["execution_contract"] = contract
    calls = []

    def reject(raw, *, category):
        calls.append((raw, category))
        raise ValueError("private validation detail")

    monkeypatch.setattr(execution_outcomes, "validate_contract", reject)
    with pytest.raises(AgentHubError) as exc:
        validate_dataset_item(item)
    assert calls == [(contract, "INTERACTIVE")] and calls[0][0] is contract
    assert exc.value.status_code == 422 and "private" not in exc.value.message
