"""PostgreSQL discovery against synthetic, transaction-local evaluation material."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select

from packages.control_plane.models import Organization, User, Workspace
from packages.evaluation.datasets.validation import dataset_content_hash
from packages.evaluation.models import (
    EvaluationDataset,
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationExperimentHoldoutExposure,
)
from packages.evaluation.scoring.catalog import RECIPES
from packages.evaluation.scoring.intent_matches import match_development
from packages.evaluation.scoring.models import EvaluationProfile, EvaluationProfileVersion
from packages.evaluation.scoring.registry import legacy_profile_config_hash, profile_config_hash
from packages.evaluation.scoring.service import EvaluationProfileService
from tests.integration.test_m7a_evaluation_datasets import db_factory, migrated_database, pytestmark
from tests.integration.test_m7b_experiments import _item
from tests.unit.test_eval_scenario_execution_contract import _scripted_item

__all__ = ["db_factory", "migrated_database", "pytestmark"]

_PUBLISHED = datetime(2026, 1, 1, tzinfo=UTC)
_TOOL = _item("private-tool", split="DEV", ordinal=0, category="TOOL")
_CITED = _item("private-qa", split="DEV", ordinal=0, category="KNOWLEDGE_QA")
_PLAIN = {
    **_item("plain", split="DEV", ordinal=0, category="KNOWLEDGE_QA"),
    "expected": {"answer": "private-reference", "citations": []},
}


async def _dataset(session):
    email = f"{uuid4().hex}@example.test"
    actor = User(email=email, normalized_email=email, password_hash="unused")
    session.add(actor)
    await session.flush()
    org = Organization(name="fixture", created_by=actor.id)
    session.add(org)
    await session.flush()
    workspace = Workspace(organization_id=org.id, name="fixture")
    session.add(workspace)
    await session.flush()
    dataset = EvaluationDataset(workspace_id=workspace.id, name="sample", created_by=actor.id)
    session.add(dataset)
    await session.flush()
    return dataset


async def _version(session, dataset, number, *cases, published=True):
    # Include historical scripted contracts that new writes would now reject.
    items = [dict(case, ordinal=i) for i, case in enumerate(cases)]
    version = EvaluationDatasetVersion(
        workspace_id=dataset.workspace_id,
        dataset_id=dataset.id,
        version_number=number,
        schema_version=2,
        content_hash=dataset_content_hash(items, schema_version=2),
        status="PUBLISHED" if published else "DRAFT",
        published_at=_PUBLISHED if published else None,
        created_by=dataset.created_by,
    )
    session.add(version)
    await session.flush()
    session.add_all(
        EvaluationDatasetItem(
            workspace_id=dataset.workspace_id, dataset_version_id=version.id, **item
        )
        for item in items
    )
    await session.flush()
    return version


@pytest.mark.asyncio
async def test_only_complete_published_dev_splits_in_this_workspace(db_factory):
    async with db_factory() as session:
        dataset, other = await _dataset(session), await _dataset(session)
        ws = dataset.workspace_id
        await _version(session, other, 1, _TOOL)
        await _version(session, dataset, 1, dict(_TOOL, split="HOLDOUT"))
        await _version(session, dataset, 2, _TOOL, published=False)
        await _version(session, dataset, 3, _TOOL, _CITED)
        valid = await _version(session, dataset, 4, _TOOL, dict(_CITED, split="HOLDOUT"))
        # A caller may have unrelated pending changes. Discovery must never flush them.
        dataset.name = "unflushed"
        statements = []
        connection = await session.connection()

        @event.listens_for(connection.sync_connection, "before_cursor_execute")
        def record(conn, cursor, statement, *args):
            statements.append(statement)

        result = await match_development(session, ws, "TOOL_CALL")
        assert len(statements) == 2 and all(s.startswith("SELECT") for s in statements)
        assert result == {
            "datasets": [
                {"dataset_id": str(dataset.id), "id": str(valid.id), "name": "sample", "version": 4}
            ],
            "profiles": [],
            "datasets_more": False,
            "profiles_more": False,
        }
        assert dataset in session.dirty
        with session.no_autoflush:
            assert not await session.scalar(
                select(func.count())
                .select_from(EvaluationExperimentHoldoutExposure)
                .where(EvaluationExperimentHoldoutExposure.workspace_id == ws)
            )


@pytest.mark.asyncio
async def test_tickets_scripted_contracts_and_citations_do_not_fall_through(db_factory):
    async with db_factory() as session:
        dataset = await _dataset(session)
        ticket = _scripted_item()
        del ticket["expected"]["execution_contract"]
        generic = {
            **_TOOL,
            "category": "MULTI_STEP",
            "input": {"task": "lookup"},
            "expected": {"steps": ["query_customer"]},
        }
        await _version(session, dataset, 1, ticket)
        await _version(session, dataset, 2, generic)
        await _version(session, dataset, 3, ticket, generic)
        await _version(session, dataset, 4, _scripted_item())
        await _version(session, dataset, 5, _PLAIN)
        await _version(session, dataset, 6, _CITED)
        await _version(session, dataset, 7, _PLAIN, _CITED)
        for number, ids in enumerate((["x", "x"], [" "], ["x" * 257]), 8):
            bad = dict(_CITED, expected={"answer": "A", "citations": ids})
            await _version(session, dataset, number, bad)

        for key, expected in (
            ("SUPPORT_TICKETS", [1]),
            ("MULTI_STEP", [2]),
            ("FACT_QA", [5]),
            ("RESEARCH_QA", [6]),
            ("TOOL_CALL", []),
        ):
            result = await match_development(session, dataset.workspace_id, key)
            assert [row["version"] for row in result["datasets"]] == expected, key
            assert not result["datasets_more"]


@pytest.mark.asyncio
async def test_exact_frozen_profile_config_and_hash_before_limit(db_factory):
    async with db_factory() as session:
        dataset, other = await _dataset(session), await _dataset(session)
        ws = dataset.workspace_id
        config = next(recipe.config() for recipe in RECIPES if recipe.key == "TOOL_CALL")
        service = EvaluationProfileService(session)
        for parent in (other, dataset):
            draft = await service.create_draft(
                workspace_id=parent.workspace_id,
                created_by=parent.created_by,
                name="arbitrary",
                config=config,
            )
            await service.publish(workspace_id=parent.workspace_id, version_id=draft.id)
        for revision, changes in enumerate(
            (
                {"status": "DRAFT"},
                {"profile_hash": "0" * 64},
                {"profile_hash": legacy_profile_config_hash(config)},
                {"scorers": [dict(config["scorers"][0], implementation="different")]},
                {"scorers": [{"type": "TOOL_CONTRACT"}]},
                {"quality_threshold": 0.5},
                {"quality_weights": {"call": 1}},
                {"evidence_requirements": {"extra": True}},
                {"success_requirements": {"extra": True}},
                {"safety_requirements": {"extra": True}},
                {"aggregation": "OTHER"},
                {"missing_policy": "OTHER"},
            ),
            2,
        ):
            fields = {
                **config,
                "status": "PUBLISHED",
                "profile_hash": draft.profile_hash,
                **changes,
            }
            session.add(
                EvaluationProfileVersion(
                    workspace_id=ws,
                    profile_id=draft.profile_id,
                    created_by=dataset.created_by,
                    revision=revision,
                    published_at=datetime(2099, 1, 1, tzinfo=UTC),
                    **fields,
                )
            )
        await session.flush()
        result = await match_development(session, ws, "TOOL_CALL")
        assert result["profiles"] == [{"id": str(draft.id), "name": "arbitrary", "version": 1}]
        assert not result["profiles_more"]
        assert not (await match_development(session, ws, "SUPPORT_TICKETS"))["profiles"]


@pytest.mark.asyncio
async def test_stable_six_versions_with_bounded_lookahead(db_factory):
    async with db_factory() as session:
        dataset = await _dataset(session)
        ws = dataset.workspace_id
        profile = EvaluationProfile(workspace_id=ws, name="guide", created_by=dataset.created_by)
        session.add(profile)
        await session.flush()
        config = next(recipe.config() for recipe in RECIPES if recipe.key == "TOOL_CALL")
        for n in range(1, 9):
            await _version(session, dataset, n, _TOOL)
            session.add(
                EvaluationProfileVersion(
                    workspace_id=ws,
                    profile_id=profile.id,
                    created_by=dataset.created_by,
                    revision=n,
                    status="PUBLISHED",
                    published_at=_PUBLISHED,
                    profile_hash=profile_config_hash(config),
                    **config,
                )
            )
        # Enough newer mixed versions to fill an entire page if LIMIT comes first.
        for n in range(9, 17):
            await _version(session, dataset, n, _TOOL, _CITED)
        first = await match_development(session, ws, "TOOL_CALL")
        assert first == await match_development(session, ws, "TOOL_CALL")
        for field in ("datasets", "profiles"):
            assert [row["version"] for row in first[field]] == [8, 7, 6, 5, 4, 3]
            assert first[field + "_more"] is True
