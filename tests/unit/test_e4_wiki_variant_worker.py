from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.agent_runtime.models import AgentVersion
from packages.agent_runtime.publish import _resolved_spec
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.models import EvaluationExperimentVariant, PricingSnapshot
from packages.evaluation.reproducibility import pricing_snapshot_content_hash
from packages.evaluation.runner import ExperimentRunner
from tests.unit.test_agent_publish import _agent, _profile


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [None, "PINNED", "LATEST"])
async def test_worker_checks_frozen_wiki_against_independent_hash(mode):
    agent = _agent()
    profile = _profile(profile_id=agent.model_profile_id, workspace_id=agent.workspace_id)
    wiki = {
        "binding_mode": mode,
        "knowledge_base_id": str(uuid4()),
        "wiki_publication_id": str(uuid4()),
        "publication_hash": "a" * 64,
    }
    spec = _resolved_spec(
        agent=agent,
        model=((profile,), {profile.id: "deepseek"}),
        bindings=(),
        tools=(),
        wiki_binding={"schema_version": 1, **wiki} if mode else None,
    )
    version = AgentVersion(id=uuid4(), resolved_spec=spec)
    price = PricingSnapshot(
        id=uuid4(),
        provider="deepseek",
        model=profile.model,
        currency="USD",
        input_price_per_1m=Decimal("1"),
        output_price_per_1m=Decimal("2"),
        effective_at=datetime.now(UTC),
        name="e4",
        source_note="fixture",
    )
    price.content_hash = pricing_snapshot_content_hash(price)
    legacy = {
        "agent_version_id": str(version.id),
        "resolved_spec_hash": canonical_json_hash(spec),
        "effective_knowledge_snapshots": [],
        "pricing_snapshot_id": str(price.id),
        "pricing_snapshot_hash": price.content_hash,
        "variant_metadata": {},
    }
    payload = {**legacy, "effective_wiki_publications": [wiki]} if mode else legacy
    variant = EvaluationExperimentVariant(
        **{**legacy, "agent_version_id": version.id, "pricing_snapshot_id": price.id},
        effective_wiki_publications=[wiki] if mode else [],
        variant_hash=canonical_json_hash(payload),
    )
    runner = ExperimentRunner(AsyncMock())
    session = AsyncMock()
    session.scalar.side_effect = [version, price] * 2
    session.scalars.return_value = [price]
    await runner._validate_variant(session, agent.workspace_id, variant)
    assert session.scalar.await_count == 2
    variant.effective_wiki_publications = [
        {**wiki, "binding_mode": mode or "PINNED", "publication_hash": "b" * 64}
    ]
    with pytest.raises(AgentHubError) as caught:
        await runner._validate_variant(session, agent.workspace_id, variant)
    assert caught.value.code == "EXPERIMENT_REPRODUCIBILITY_VIOLATION"
