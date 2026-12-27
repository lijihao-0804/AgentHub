"""Native intent discovery without a database, runtime or model."""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects.postgresql.asyncpg import dialect

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.scoring.catalog import RECIPES, CaseShape, preview
from packages.evaluation.scoring.intent_matches import _accepted_shapes, match_development
from packages.evaluation.scoring.registry import profile_config_hash

_NATIVE = {recipe.key: recipe for recipe in RECIPES if recipe.category}


@pytest.mark.parametrize("key", _NATIVE)
def test_discovery_shapes_pass_native_preflight(key):
    recipe = _NATIVE[key]
    config = recipe.config()
    shapes = set(_accepted_shapes(recipe, config))
    assert {s.category for s in shapes} == {recipe.category}
    assert not any(s.scripted_contract for s in shapes)
    result = preview(shapes, config, "DEV", recipe.interactive or "v2")
    assert result["compatible"] and key in result["recommended"]


@pytest.mark.parametrize(
    ("key", "shape"),
    [
        ("TOOL_CALL", CaseShape("TOOL")),
        ("MULTI_STEP", CaseShape("MULTI_STEP")),
        ("SUPPORT_TICKETS", CaseShape("MULTI_STEP", support=True)),
        ("FACT_QA", CaseShape("KNOWLEDGE_QA")),
        ("RESEARCH_QA", CaseShape("KNOWLEDGE_QA", cited=True)),
        ("CLOSED_EVIDENCE", CaseShape("KNOWLEDGE_QA", closed=True)),
    ],
)
def test_intent_does_not_relax_the_requested_evidence(key, shape):
    recipe = _NATIVE[key]
    assert _accepted_shapes(recipe, recipe.config()) == [shape]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["", "unknown", "CUSTOMER_SERVICE", "DATA_ANALYSIS", "CODE_AGENT"])
async def test_unknown_and_collector_keys_never_query(key):
    session = SimpleNamespace(execute=AsyncMock())
    with pytest.raises(AgentHubError) as error:
        await match_development(session, uuid4(), key)
    assert (error.value.code, error.value.status_code) == ("EVALUATION_RECIPE_UNAVAILABLE", 422)
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("data_count", "profile_count"), [(0, 0), (6, 7), (7, 6)])
async def test_only_two_bounded_metadata_queries_and_independent_lookahead(
    data_count, profile_count
):
    datasets = [(uuid4(), uuid4(), "sample", i + 1) for i in range(data_count)]
    profiles = [(uuid4(), "guide", i + 1) for i in range(profile_count)]
    execute = AsyncMock(side_effect=[Mock(**{"all.return_value": v}) for v in (datasets, profiles)])
    session = SimpleNamespace(no_autoflush=nullcontext(), execute=execute)
    ws = uuid4()
    result = await match_development(session, ws, "RESEARCH_QA")
    assert result == {
        "datasets": [
            {"dataset_id": str(parent), "id": str(key), "name": name, "version": n}
            for parent, key, name, n in datasets[:6]
        ],
        "profiles": [{"id": str(key), "name": name, "version": n} for key, name, n in profiles[:6]],
        "datasets_more": data_count > 6,
        "profiles_more": profile_count > 6,
    }
    data, profile = [call.args[0] for call in execute.await_args_list]
    assert list(data.selected_columns.keys()) == ["dataset_id", "id", "name", "version_number"]
    assert list(profile.selected_columns.keys()) == ["id", "name", "revision"]
    for query in (data, profile):
        compiled = query.compile(dialect=dialect(), compile_kwargs={"render_postcompile": True})
        assert query.is_select and " LIMIT " in str(compiled) and "ORDER BY" in str(compiled)
        assert all(value in compiled.params.values() for value in (ws, "PUBLISHED", 7))
    assert "DEV" in data.compile().params.values()
    assert "HOLDOUT" not in data.compile().params.values()
    assert profile_config_hash(_NATIVE["RESEARCH_QA"].config()) in profile.compile().params.values()
