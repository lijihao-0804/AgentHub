"""Two independent PostgreSQL writers, using synthetic rows and no provider calls."""

import asyncio

import pytest
from sqlalchemy import select

from packages.control_plane.models import AuditLog
from packages.control_plane.product_control_plane import ProductControlPlaneService
from packages.core.errors.exceptions import AgentHubError
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.model_gateway.provider_policy import validate_profile_policy
from tests.integration.test_m75b_control_plane_quality import create_base
from tests.integration.test_m75b_control_plane_quality import db_factory as db_factory
from tests.integration.test_m75b_control_plane_quality import migrated_database as migrated_database
from tests.integration.test_m75b_control_plane_quality import pytestmark as pytestmark


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["fallback", "route"])
async def test_profile_writers_validate_the_committed_winner(db_factory, change):
    service = ProductControlPlaneService()
    async with db_factory() as session:
        base = await create_base(session, f"team15-{change}")
        ctx = base["context"]
        first = base["profile"]
        cid = first.provider_credential_id
        second = await service.create_model_profile(
            session,
            ctx,
            {
                "provider_credential_id": cid,
                "model": "deepseek-flash",
                "temperature": 0,
                "max_tokens": 256,
                "timeout_seconds": 5,
                "capabilities": {},
                "enabled": True,
            },
        )
        a, b, workspace = first.id, second.id, first.workspace_id

    barrier = asyncio.Barrier(2)

    async def write(left):
        async with db_factory() as session:
            # Both sessions have a snapshot of the original configuration.
            before = await session.get(ModelProfile, b)
            assert before.fallback_profile_id is None and before.capabilities == {}
            await barrier.wait()
            try:
                if change == "fallback":
                    await service.patch_model_profile(
                        session, ctx, a if left else b, {"fallback_profile_id": b if left else a}
                    )
                elif left:
                    await service.patch_model_profile(
                        session,
                        ctx,
                        b,
                        {"capabilities": {"reasoning_mode": "low", "reasoning_modes": ["low"]}},
                    )
                else:
                    await service.patch_provider_credential(
                        session, ctx, cid, {"base_url": "https://proxy.invalid/v1"}
                    )
            except AgentHubError as exc:
                await session.rollback()
                return exc.code
            return "committed"

    async with asyncio.timeout(15):
        results = await asyncio.gather(write(True), write(False))
    conflict = "MODEL_PROFILE_FALLBACK_CYCLE" if change == "fallback" else "INVALID_MODEL_PROFILE"
    assert sorted(results) == sorted(["committed", conflict])
    async with db_factory() as session:
        first = await session.get(ModelProfile, a)
        second = await session.get(ModelProfile, b)
        if change == "fallback":
            assert (first.fallback_profile_id, second.fallback_profile_id) in {(b, None), (None, a)}
        else:
            credential = await session.get(ProviderCredential, cid)
            validate_profile_policy(second, credential)
            assert (credential.base_url is None) == bool(second.capabilities)
        updates = await session.scalars(
            select(AuditLog.action).where(
                AuditLog.workspace_id == workspace,
                AuditLog.action.in_(["model_profile.update", "provider_credential.update"]),
            )
        )
        assert len(list(updates)) == 1
