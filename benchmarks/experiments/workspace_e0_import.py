"""Import the frozen E0 DEV support dataset into both configured workspaces.

Targets: the two workspaces that own working model credentials — ``NJU Research
Workspace`` (aliyun-deepseek credential, same key as .env) and the user's
``Research`` workspace (deepseek credential; contains the Customer Support Agent).
Creates an EvaluationDataset + PUBLISHED DEV version (60 INTERACTIVE items) in each.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from sqlalchemy import text

from packages.control_plane.rbac import resolve_permissions
from packages.core.database import create_database
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.evaluation.service import EvaluationDatasetService

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "docs" / "reviews" / "evidence" / "exp-workspace-e0-import.json"
E0_DEV = ROOT / "benchmarks" / "experiments" / "e0_support_oracle" / "datasets" / "dev.json"
DATASET_NAME = "E0 Support Oracle — DEV (60) [exp-e0]"

TARGETS = [
    {
        "workspace_id": "d474f52e-6db7-4666-a88e-ca768238db9f",
        "org_id": "2c5caf28-dafe-4aec-8275-870e9f155cc4",
        "user_id": "f1552c8e-98d3-4941-92bd-b0aad960da62",
        "org_role": "OWNER",
        "workspace_role": "OWNER",
    },
    {
        "workspace_id": "d14d783d-fc2c-4bef-9a9f-dcccaec28667",
        "org_id": "b73ad7ec-63a8-474a-99b3-239b3223a9c1",
        "user_id": "ac28a79a-7d1c-40fb-94e4-9167a9c464b2",
        "org_role": "MEMBER",
        "workspace_role": "DEVELOPER",
    },
]


def _env() -> dict[str, str]:
    out = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip("'").strip('"')
    return out


def _to_interactive(e0: dict[str, Any], ordinal: int) -> dict[str, Any]:
    eo = e0["expected_outcome"]
    before = len(e0["initial_state"].get("tickets", []))
    expected_count = before + int(eo.get("expected_new_ticket_count", 0))
    assertions: dict[str, Any] = {
        "ticket_count": expected_count,
        "min_turns": max(1, len(e0["turns"])),
    }
    if eo.get("expected_new_ticket_count"):
        assertions["ticket_status"] = "OPEN"
    return {
        "case_key": e0["case_key"],
        "split": "DEV",
        "category": "INTERACTIVE",
        "input": {
            "task": "\n".join(e0["turns"]),
            "environment_ref": "support_customer",
            "simulator": {
                "private_facts": {},
                "triggers": {},
                "fallback": "我没有更多信息，请按已提供的信息继续。",
                "max_turns": max(3, len(e0["turns"])) + 1,
            },
            "seed": 64000 + ordinal,
            "max_turns": max(3, len(e0["turns"])) + 1,
        },
        "expected": {"assertions": assertions},
        "tags": ["e0-support-oracle", f"scenario:{e0['scenario_id']}"],
        "source_provenance": {"source_kind": "e0_support_oracle", "source_id": e0["case_key"]},
        "ordinal": ordinal,
    }


def _context(target: dict[str, str]) -> WorkspaceExecutionContext:
    perms = resolve_permissions(target["org_role"], target["workspace_role"])
    return WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(
                request_id="exp-e0-workspace-import",
                trace_id="exp-e0-workspace-import",
                user_id=target["user_id"],
            ),
            organization_id=target["org_id"],
            org_role=target["org_role"],
        ),
        workspace_id=target["workspace_id"],
        workspace_role=target["workspace_role"],
        permissions=perms,
    )


async def _import_one(factory, target: dict[str, str]) -> dict[str, Any]:
    context = _context(target)
    service = EvaluationDatasetService()
    async with factory() as session:
        existing = (
            await session.execute(
                text("select id from evaluation_datasets where workspace_id=:w and name=:n"),
                {"w": target["workspace_id"], "n": DATASET_NAME},
            )
        ).first()
    if existing:
        dataset_id = str(existing[0])
        created = False
    else:
        async with factory() as session:
            dataset = await service.create_dataset(
                session, context=context, name=DATASET_NAME,
                description="E0 210-question support oracle — DEV 60 (frozen e0-support-oracle-v1)",
            )
            dataset_id = str(dataset.id)
        created = True
    async with factory() as session:
        versions = (
            await session.execute(
                text(
                    "select id, version_number, status, content_hash "
                    "from evaluation_dataset_versions where dataset_id=:d "
                    "order by version_number desc"
                ),
                {"d": dataset_id},
            )
        ).all()
    if versions:
        version_id, version_number, status, content_hash = (
            str(versions[0][0]),
            versions[0][1],
            versions[0][2],
            versions[0][3],
        )
    else:
        items = json.loads(E0_DEV.read_text(encoding="utf-8"))
        conv = [_to_interactive(it, i) for i, it in enumerate(items)]
        async with factory() as session:
            v = await service.create_version(
                session, context=context, dataset_id=dataset_id, items=conv
            )
            await service.publish_version(
                session, context=context, dataset_id=dataset_id, version_id=v.id
            )
        version_id, version_number, status, content_hash = (
            str(v.id),
            v.version_number,
            "PUBLISHED",
            v.content_hash,
        )
    return {
        "workspace_id": target["workspace_id"],
        "dataset_name": DATASET_NAME,
        "dataset_id": dataset_id,
        "created": created,
        "version_id": version_id,
        "version_number": version_number,
        "status": status,
        "content_hash": content_hash,
    }


async def main() -> dict[str, Any]:
    env = _env()
    engine, factory = create_database(env["AGENTHUB_DATABASE_URL"])
    try:
        results = [await _import_one(factory, t) for t in TARGETS]
    finally:
        await engine.dispose()
    payload = {"targets": results}
    EVIDENCE.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main()), ensure_ascii=False, indent=2))
