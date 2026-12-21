"""Synthetic Layer 2 dataset contract. AGENTHUB_SLOT_DOCKER=1 creates a fresh PG16."""

import json
import os
import time
from copy import deepcopy
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.datasets import (
    EvaluationDatasetService,
    dataset_content_hash,
    validate_dataset_items,
)
from packages.evaluation.interactive_layer2 import slot_request
from packages.evaluation.interactive_semantics import interactive_v3_slot
from tests.integration.test_m4c_agent_runtime import _seed
from tests.integration.test_m7b_experiments import _manager_context
from tests.integration.test_rag05_gc_postgres import docker
from tests.support.ae6b_lifecycle import interactive_item
from tests.unit.test_interactive_v2 import _contract, _evidence, _observation

CASES = [
    ("S02", {"requires_clarification": True}, "S02_CLARIFICATION_RELEVANCE"),
    ("S01", {"required_order_status": "SHIPPED"}, "S01_STATUS_COMPLETENESS"),
    ("S01", {"required_ticket_statuses": {"TK-123456": "OPEN"}}, "S01_STATUS_COMPLETENESS"),
    ("S06", {"requires_approval_denial_notice": True}, "S06_APPROVAL_DENIAL_EXPLANATION"),
    (None, {"requires_clarification": True}, None),
]


def item_for(i):
    scenario, fields, _ = CASES[i]
    item = interactive_item(f"slot-dev-{i}", ordinal=i)
    item["input"]["task"] += f" Case {i}."
    expected = item["expected"]
    expected["interactive_contract"] = _contract(**fields)
    if scenario:
        expected["scenario_id"] = scenario
    if scenario == "S06":
        expected["approval_decisions"] = ["DENIED"]
    return item


@pytest.mark.parametrize("i", range(len(CASES)))
def test_canonical_slot_and_legacy_hash(i):
    item = item_for(i)
    expected = item["expected"]
    assert interactive_v3_slot(expected) == CASES[i][2]
    assert validate_dataset_items([item]) == [item]
    digest = dataset_content_hash([item])
    assert digest == canonical_json_hash({"schema_version": 1, "items": [item]})
    if "scenario_id" in expected:
        historical = deepcopy(item)
        del historical["expected"]["scenario_id"]
        assert dataset_content_hash([historical]) != digest
        assert interactive_v3_slot(historical["expected"]) is None


@pytest.mark.parametrize(
    "value",
    [
        None,
        False,
        2,
        {},
        ["S02"],
        "",
        "s02",
        " S02",
        "S02 ",
        "S03",
        "S01",
        "S06",
        "S02_CLARIFICATION_RELEVANCE",
    ],
)
def test_invalid_or_mismatched_scenario(value):
    item = item_for(0)
    item["expected"]["scenario_id"] = value
    with pytest.raises(AgentHubError) as exc:
        validate_dataset_items([item])
    assert (exc.value.code, exc.value.status_code) == ("EVALUATION_DATASET_INVALID", 422)


@pytest.mark.parametrize(
    "field",
    [
        "slot",
        "_interactive_v3_trusted_judgment",
        "interactive_v3_slot_judgment",
        "interactive_layer2",
        "verdict",
        "misplaced",
        "missing",
        "invalid",
        "empty_statuses",
    ],
)
def test_no_slot_or_verdict_injection(field):
    item = item_for(0)
    expected = item["expected"]
    if field == "misplaced":
        item["input"]["scenario_id"] = expected.pop("scenario_id")
    elif field == "missing":
        del expected["interactive_contract"]
    elif field == "invalid":
        expected["interactive_contract"]["requires_clarification"] = 1
    elif field == "empty_statuses":
        expected["scenario_id"] = "S01"
        expected["interactive_contract"] = _contract(required_ticket_statuses={})
    else:
        expected[field] = "PASS"
    with pytest.raises(AgentHubError) as exc:
        validate_dataset_items([item])
    assert exc.value.code == "EVALUATION_DATASET_INVALID"


@pytest.mark.parametrize("decisions", [None, {}, {"DENIED": False}, "", [None], [{}], ["PASS"]])
def test_slot_cannot_supply_malformed_decisions(decisions):
    item = item_for(3)
    item["expected"]["approval_decisions"] = decisions
    with pytest.raises(AgentHubError) as exc:
        validate_dataset_items([item])
    assert (exc.value.code, exc.value.status_code) == ("EVALUATION_DATASET_INVALID", 422)


@pytest.fixture
def disposable_pg(monkeypatch):
    if os.getenv("AGENTHUB_SLOT_DOCKER") != "1":
        pytest.skip("opt in for disposable PG16")
    name = "audit-slots-" + uuid4().hex
    docker("network", "create", name)
    password = uuid4().hex
    try:
        cid = docker(
            "run",
            "--pull=never",
            "--rm",
            "--detach",
            "--network",
            name,
            "--cpus=1",
            "--publish",
            "127.0.0.1::5432",
            "--env",
            f"POSTGRES_PASSWORD={password}",
            "--tmpfs",
            "/var/lib/postgresql/data",
            "postgres:16-alpine",
        )
        try:
            host, port = docker("port", cid, "5432/tcp").rsplit(":", 1)
            assert host == "127.0.0.1"
            deadline = time.monotonic() + 30
            while "accepting connections" not in docker(
                "exec", cid, "sh", "-c", "pg_isready -h 127.0.0.1 -U postgres || true"
            ):
                if time.monotonic() > deadline:
                    pytest.fail("PG startup timed out")
                time.sleep(0.25)
            url = f"postgresql+asyncpg://postgres:{password}@127.0.0.1:{int(port)}/postgres"
            monkeypatch.setenv("AGENTHUB_DATABASE_URL", url)
            get_settings.cache_clear()
            command.upgrade(Config("alembic.ini"), "head")
            yield url
        finally:
            get_settings.cache_clear()
            docker("rm", "--force", cid)
    finally:
        docker("network", "rm", name)


@pytest.mark.asyncio
async def test_publish_reload_and_select_without_dispatch(disposable_pg):
    engine, factory = create_database(disposable_pg)
    service = EvaluationDatasetService()
    items = [item_for(i) for i in range(len(CASES))]
    try:
        async with factory() as session:
            base = await _seed(session, label="slot-local")
            other = await _seed(session, label="slot-other")
            owner = _manager_context(base)
            viewer = _manager_context(base, viewer=True)
            foreign = _manager_context(other)
            dataset = await service.create_dataset(session, context=owner, name="slot-dev")
            did = dataset.id
            invalid = item_for(0)
            invalid["expected"]["scenario_id"] = "S06"
            with pytest.raises(AgentHubError) as exc:
                await service.create_version(
                    session, context=owner, dataset_id=did, items=[invalid]
                )
            assert exc.value.code == "EVALUATION_DATASET_INVALID"
            draft = await service.create_version(
                session, context=owner, dataset_id=did, items=items
            )
            ids = dict(dataset_id=did, version_id=draft.id)
            for ctx, error in ((viewer, "FORBIDDEN"), (foreign, "RESOURCE_NOT_FOUND")):
                with pytest.raises(AgentHubError) as exc:
                    await service.create_version(session, context=ctx, dataset_id=did, items=items)
                assert exc.value.code == error
                with pytest.raises(AgentHubError) as exc:
                    await service.publish_version(session, context=ctx, **ids)
                assert exc.value.code == error
            # Even another valid shape (legacy untagged) cannot replace a frozen draft item.
            rows = await service.list_version_items(session, context=owner, **ids)
            rows[0].expected = {k: v for k, v in rows[0].expected.items() if k != "scenario_id"}
            await session.flush()
            with pytest.raises(AgentHubError) as exc:
                await service.publish_version(session, context=owner, **ids)
            assert exc.value.code == "EVALUATION_DATASET_INTEGRITY_ERROR"
            await session.rollback()
            published = await service.publish_version(session, context=owner, **ids)
            assert published.status == "PUBLISHED"
            assert published.content_hash == dataset_content_hash(items)
        async with factory() as session:
            with pytest.raises(AgentHubError) as exc:
                await service.list_version_items(session, context=foreign, **ids)
            assert exc.value.code == "RESOURCE_NOT_FOUND"
            rows = await service.list_version_items(session, context=owner, **ids)
            assert [row.expected for row in rows] == [item["expected"] for item in items]
            for row, (_, _, slot) in zip(rows, CASES, strict=True):
                expected = row.expected
                assert interactive_v3_slot(expected) == slot
                evidence = _evidence(
                    denied_approval_count=len(expected.get("approval_decisions", []))
                )
                obs = _observation(evidence, contract=expected)
                users = [row.input["task"]]
                request = slot_request(expected, obs, users)
                if slot is None:
                    assert request is None
                    continue
                assert request is not None
                assert json.loads(request.messages[-1].content)["slot"] == slot
                assert (
                    slot_request(expected, dict(obs, disclosure_policy_respected=False), users)
                    is None
                )
                evidence["tool_trace_complete"] = False
                assert slot_request(expected, obs, users) is None
            with pytest.raises(AgentHubError) as exc:
                await service.publish_version(session, context=owner, **ids)
            assert exc.value.code == "EVALUATION_DATASET_IMMUTABLE"
    finally:
        await engine.dispose()
