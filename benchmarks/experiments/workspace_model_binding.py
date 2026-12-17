"""Resolve the previously configured workspace's model API and bind experiment calls to it.

The "NJU Research Workspace" (d474f52e-...) owns provider credential ``aliyun-deepseek``
(provider=openai-compatible, base_url=...aliyuncs.com/compatible-mode/v1) and model
profile ``deepseek-v4.1-flash-1017``.  Its decrypted secret equals the RAG API key used
by the E0-E4 pilots, so the experiment can use the workspace binding directly.

No secret is written to evidence; only a truncated SHA-256 fingerprint and a probe result.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from packages.core.config.settings import Settings
from packages.model_gateway.credentials import ProviderCredentialCipher

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "docs" / "reviews" / "evidence" / "exp-workspace-model-binding.json"
WORKSPACE_ID = "d474f52e-6db7-4666-a88e-ca768238db9f"
WORKSPACE_NAME = "NJU Research Workspace"
RESEARCH_WORKSPACE_ID = "d14d783d-fc2c-4bef-9a9f-dcccaec28667"


def _env_values() -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip("'").strip('"')
    return out


async def resolve_workspace_model(workspace_id: str = WORKSPACE_ID) -> dict[str, Any]:
    env = _env_values()
    engine = create_async_engine(env["AGENTHUB_DATABASE_URL"])
    try:
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "select m.id as model_profile_id, m.model, m.temperature, m.max_tokens, "
                        "m.timeout_seconds, m.capabilities, c.id as credential_id, c.provider, "
                        "c.name as credential_name, c.base_url, c.secret_ciphertext "
                        "from model_profiles m join provider_credentials c "
                        "on c.workspace_id=m.workspace_id and c.id=m.provider_credential_id "
                        "where m.workspace_id=:ws and m.enabled and c.enabled "
                        "order by m.created_at limit 1"
                    ),
                    {"ws": workspace_id},
                )
            ).mappings().first()
            ws = (
                await conn.execute(
                    text("select w.name, o.name as org_name from workspaces w "
                         "join organizations o on o.id=w.organization_id where w.id=:ws"),
                    {"ws": workspace_id},
                )
            ).mappings().first()
    finally:
        await engine.dispose()
    if row is None:
        raise RuntimeError("no enabled model profile in workspace")
    settings = Settings(
        environment=env.get("AGENTHUB_ENVIRONMENT", "local"),
        database_url=env["AGENTHUB_DATABASE_URL"],
        credential_master_key=env.get("AGENTHUB_CREDENTIAL_MASTER_KEY", ""),
    )
    secret = ProviderCredentialCipher.from_settings(settings).decrypt(row["secret_ciphertext"])
    base_url = row["base_url"] or (
        "https://api.deepseek.com" if row["provider"] == "deepseek" else None
    )
    return {
        "workspace_id": workspace_id,
        "workspace_name": ws["name"] if ws else None,
        "org_name": ws["org_name"] if ws else None,
        "model_profile_id": str(row["model_profile_id"]),
        "model": row["model"],
        "temperature": float(row["temperature"]),
        "max_tokens": int(row["max_tokens"]),
        "timeout_seconds": float(row["timeout_seconds"]),
        "capabilities": row["capabilities"],
        "credential_id": str(row["credential_id"]),
        "credential_provider": row["provider"],
        "credential_name": row["credential_name"],
        "base_url": base_url,
        "secret_sha256_12": hashlib.sha256(secret.encode()).hexdigest()[:12],
        "secret_len": len(secret),
        "_secret": secret,
    }


async def probe(binding: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient() as client:
        r = await client.post(
            binding["base_url"].rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {binding['_secret']}"},
            json={
                "model": binding["model"],
                "messages": [{"role": "user", "content": "只回复 OK"}],
                "temperature": 0,
                "enable_thinking": False,
                "max_tokens": 10,
            },
            timeout=30,
        )
    data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    return {
        "status_code": r.status_code,
        "ok": r.status_code == 200,
        "usage": data.get("usage"),
        "content_present": bool(data.get("choices")),
    }


async def main() -> dict[str, Any]:
    binding = await resolve_workspace_model()
    probe_result = await probe(binding)
    safe = {k: v for k, v in binding.items() if not k.startswith("_")}
    evidence = {"binding": safe, "probe": probe_result}
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return evidence


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main()), ensure_ascii=False, indent=2))
