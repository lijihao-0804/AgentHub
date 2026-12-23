"""Synthetic 0055/0056 Run, using only explicit historical columns."""

import json
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json_hash


async def seed_migration_run(session: AsyncSession):
    ids = {
        name: uuid4()
        for name in (
            "user_id",
            "org_id",
            "workspace_id",
            "credential_id",
            "profile_id",
            "agent_id",
            "version_id",
            "run_id",
        )
    }
    spec = {
        "spec_schema_version": 1,
        "model": {
            "profile_id": str(ids["profile_id"]),
            "credential_ref": str(ids["credential_id"]),
            "provider": "fake",
            "model": "frozen-model-a",
            "temperature": 0.1,
            "max_tokens": 256,
            "timeout_seconds": 5,
            "capabilities": {"tool_calling": True, "max_context_tokens": 8192},
            "retry_policy": {"max_attempts": 2},
            "fallback_chain": [],
        },
        "prompt": {"system_prompt": "Use only published tools.", "prompt_version": 1},
        "retrieval": {"knowledge_binding_mode": "PINNED", "knowledge_snapshots": []},
        "tools": [],
        "runtime": {},
    }
    params = dict(
        ids,
        email=f"migration-{ids['user_id'].hex}@example.test",
        spec=json.dumps(spec),
        spec_hash=canonical_json_hash(spec),
    )
    for statement in (
        """INSERT INTO users (id, email, normalized_email, password_hash)
           VALUES (:user_id, :email, :email, 'not-used')""",
        """INSERT INTO organizations (id, name, created_by)
           VALUES (:org_id, 'Migration', :user_id)""",
        """INSERT INTO organization_memberships (organization_id, user_id, role)
           VALUES (:org_id, :user_id, 'OWNER')""",
        """INSERT INTO workspaces (id, organization_id, name)
           VALUES (:workspace_id, :org_id, 'Migration')""",
        """INSERT INTO provider_credentials (id, workspace_id, provider, name, secret)
           VALUES (:credential_id, :workspace_id, 'fake', 'migration', 'not-used')""",
        """INSERT INTO model_profiles (id, workspace_id, provider_credential_id, model,
               temperature, max_tokens, timeout_seconds, capabilities)
           VALUES (:profile_id, :workspace_id, :credential_id, 'frozen-model-a',
               0.1, 256, 5, '{"tool_calling": true}')""",
        """INSERT INTO agents (id, workspace_id, name, system_prompt, model_profile_id,
               prompt_version, knowledge_binding_mode, model_retry_policy,
               retrieval_config, runtime_config)
           VALUES (:agent_id, :workspace_id, 'migration', 'Use only published tools.',
               :profile_id, 1, 'PINNED', '{"max_attempts": 2}',
               '{"knowledge_binding_mode": "PINNED", "knowledge_snapshots": []}', '{}')""",
        """INSERT INTO agent_versions (id, workspace_id, agent_id, version_number,
               spec_schema_version, resolved_spec, resolved_spec_hash, created_by)
           VALUES (:version_id, :workspace_id, :agent_id, 1, 1, :spec, :spec_hash, :user_id)""",
    ):
        await session.execute(text(statement), params)
    result = await session.execute(
        text("""
            INSERT INTO agent_runs (id, workspace_id, agent_version_id, status,
                input_text, created_by)
            VALUES (:run_id, :workspace_id, :version_id, 'RUNNING',
                'Synthetic migration acceptance', :user_id)
            RETURNING id, workspace_id, agent_version_id, created_by
        """),
        params,
    )
    return result.one()
