from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.datasets.service import EvaluationDatasetService
from packages.evaluation.datasets.validation import (
    dataset_content_hash,
    validate_dataset_item,
    validate_dataset_items,
)


def _case(i: int, kind: str = "manual", **metadata: Any) -> dict[str, Any]:
    return {
        "case_key": f"case-{i}",
        "ordinal": i,
        "split": "HOLDOUT" if i else "DEV",
        "category": "NO_ANSWER",
        "input": {"question": f"synthetic {i}"},
        "expected": {"answer": "unknown"},
        "tags": [],
        "source_provenance": {"source_kind": kind, "source_id": str(i), **metadata},
    }


def _context() -> SimpleNamespace:
    return SimpleNamespace(
        workspace_id=str(uuid4()), user_id=str(uuid4()), permissions={"evaluation_manage"}
    )


@pytest.mark.asyncio
async def test_run_default_and_explicit_holdout(monkeypatch: pytest.MonkeyPatch) -> None:
    service = EvaluationDatasetService()
    session = AsyncMock()
    args = dict(
        context=_context(),
        dataset_id=uuid4(),
        base_version_id=uuid4(),
        run_id=uuid4(),
        case_key="new",
        category="NO_ANSWER",
        expected={"answer": "unknown"},
        tags=[],
    )
    with pytest.raises(AgentHubError, match="DEV") as error:
        await service.create_version_from_run(session, **args, split="HOLDOUT")
    assert error.value.status_code == 422
    session.scalar.assert_not_called()
    run = SimpleNamespace(
        id=args["run_id"],
        input_text="example",
        agent_version_id=uuid4(),
        resolved_spec_hash="a" * 64,
        status="FAILED",
        failure_code="synthetic",
    )
    session.scalar.side_effect = [object(), run, SimpleNamespace(schema_version=1)]
    session.scalars.return_value = [SimpleNamespace(**_case(1))]
    create = AsyncMock()
    monkeypatch.setattr(service, "create_version", create)
    await service.create_version_from_run(session, **args)
    items = validate_dataset_items(create.await_args.kwargs["items"])
    assert [item["split"] for item in items] == ["HOLDOUT", "DEV"]
    assert items[-1]["source_provenance"]["source_id"] == str(run.id)


@pytest.mark.parametrize(
    "source",
    [
        {"kind": "agent_run"},
        {"kind": " ＡＧＥＮＴ-ＲＵＮ "},
        {"kind": "feedback"},
        {"feedback_id": "test"},
        {"observed_status": "FAILED"},
        {"source_run_id": "test"},
    ],
)
def test_known_source_rejected_but_historical_identity_unchanged(source: dict) -> None:
    item = _case(1, **source)
    assert dataset_content_hash([item], schema_version=2) == canonical_json_hash(
        {"schema_version": 2, "items": [item]}
    )
    with pytest.raises(AgentHubError, match="DEV"):
        validate_dataset_item(item)
    with pytest.raises(AgentHubError, match="DEV"):
        validate_dataset_items([_case(0), item])


def test_prefix_copy_cannot_drop_only_provenance() -> None:
    item = _case(1)
    item.update(
        category="PREFIX_REGRESSION",
        input={
            "prefix_messages": [{"role": "user", "content": "test"}],
            "source_run_id": "synthetic",
        },
        expected={"acceptable_actions": ["stop"]},
    )
    with pytest.raises(AgentHubError, match="DEV"):
        validate_dataset_items([item])


@pytest.mark.asyncio
@pytest.mark.parametrize("copy", ["id", "group", "prompt"])
async def test_relabelled_copy_in_batch_is_rejected_before_write(copy: str) -> None:
    observed = _case(0, "agent_run", source_group_id="group")
    other = _case(1)
    if copy == "id":
        other["source_provenance"]["source_id"] = "０"
    elif copy == "group":
        other["source_provenance"]["source_group_id"] = " ＧROUP "
    else:
        other.update(
            category="RETRIEVAL",
            input={"query": " Synthetic  0 "},
            expected={"relevant_chunk_ids": ["a"]},
        )
    session = AsyncMock()
    with pytest.raises(AgentHubError, match="HOLDOUT"):
        await EvaluationDatasetService().create_version(
            session, context=_context(), dataset_id=uuid4(), items=[other, observed]
        )
    session.scalar.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("item", "strict", "reason"),
    [
        (_case(1, "agent_run"), False, "DEV"),
        (_case(1), True, "family_id"),
        (_case(1, family_id="f"), True, "source_group_id"),
        (_case(1, family_id="f", source_group_id="g"), True, None),
        (_case(1), False, None),
    ],
)
async def test_publish_draft(item: dict, strict: bool, reason: str | None) -> None:
    session = AsyncMock()
    version = SimpleNamespace(
        status="DRAFT", schema_version=1, content_hash=dataset_content_hash([item])
    )
    session.scalar.return_value = version
    session.scalars.return_value = [SimpleNamespace(**item)]
    publish = EvaluationDatasetService().publish_version(
        session, context=_context(), dataset_id=uuid4(), version_id=uuid4(), strict=strict
    )
    if reason:
        with pytest.raises(AgentHubError, match=reason):
            await publish
        session.commit.assert_not_called()
        assert version.status == "DRAFT"
    else:
        assert (await publish).status == "PUBLISHED"
        session.commit.assert_awaited_once()
