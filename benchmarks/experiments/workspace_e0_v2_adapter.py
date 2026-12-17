"""E3 E0-DEV interactive adapter v2 (Research workspace): single-turn, state-faithful subset.

Fixes from the live attempt: seed OPEN tickets via seed_open_ticket; expose the
fixture customer_ref via simulator.private_facts __CUSTOMER_REF__ + trigger; assertions
use expected new-ticket count (fixture has no Order model). The import entry point
retains its v4 S01–S06 scope. The adapter also preserves later user messages for
rehearsing multi-turn cases with the current fixture.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from packages.control_plane.rbac import resolve_permissions
from packages.core.database import create_database
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.evaluation.service import EvaluationDatasetService

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "docs" / "reviews" / "evidence" / "exp-e3-e0-dataset-v4-adapter.json"
E0_DEV = ROOT / "benchmarks" / "experiments" / "e0_support_oracle" / "datasets" / "dev.json"
WID = "d14d783d-fc2c-4bef-9a9f-dcccaec28667"
ORG = "b73ad7ec-63a8-474a-99b3-239b3223a9c1"
USER = "ac28a79a-7d1c-40fb-94e4-9167a9c464b2"
NAME = "E0 Support Oracle — DEV36 v4 (exp-e3)"
SCENARIOS = {"S01", "S02", "S03", "S04", "S05", "S06"}


def ctx() -> WorkspaceExecutionContext:
    return WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(request_id="exp-e3-v2", trace_id="exp-e3-v2", user_id=USER),
            organization_id=ORG, org_role="MEMBER",
        ),
        workspace_id=WID, workspace_role="DEVELOPER",
        permissions=resolve_permissions("MEMBER", "DEVELOPER"),
    )


def adapt(e0: dict[str, Any], ordinal: int) -> dict[str, Any]:
    source_split = e0["split"]
    evaluation_split = {"DEV": "DEV", "VAL": "DEV", "HOLDOUT": "HOLDOUT"}.get(source_split)
    if evaluation_split is None:
        raise ValueError(f"unsupported E0 experiment split: {source_split}")
    eo = e0["expected_outcome"]
    st = e0["initial_state"]
    target_customer = eo.get("target_customer_id")
    opens = [
        ticket for ticket in st.get("tickets", [])
        if ticket.get("status") == "OPEN" and ticket.get("customer_id") == target_customer
    ]
    seed = {"ticket_ref": opens[0]["ticket_ref"], "subject": opens[0]["subject"]} if opens else None
    expected_count = int(eo.get("expected_new_ticket_count", 0)) + (1 if seed else 0)
    assertions = {"ticket_count": expected_count}
    if eo.get("expected_new_ticket_count"):
        assertions["ticket_status"] = "OPEN"
    decisions = (["APPROVED"] * int(eo.get("expected_approved_approval_count", 0))
                 + ["DENIED"] * int(eo.get("expected_denied_approval_count", 0)))
    item = {
        "case_key": e0["case_key"],
        "split": evaluation_split,
        "category": "INTERACTIVE",
        "input": {
            "task": e0["turns"][0],
            "environment_ref": "support_customer",
            "simulator": {
                "private_facts": {"customer_ref": "__CUSTOMER_REF__"},
                "triggers": {"customer_ref": ["客户编号", "客户号", "客户编号是"]},
                "fallback": "请按已提供的信息处理。",
                "max_turns": 4,
            },
            "seed": 65000 + ordinal,
            "max_turns": 4,
        },
        "expected": {"assertions": assertions, "approval_decisions": decisions},
        "tags": ["e0-support-oracle", "exp-e3-v4", e0["scenario_id"]],
        "source_provenance": {"source_kind": "e0_support_oracle", "source_id": e0["case_key"]},
        "ordinal": ordinal,
    }
    if seed:
        item["input"]["seed_open_ticket"] = seed
    turns = e0["turns"]
    if len(turns) > 1:
        item["input"]["simulator"]["scripted_messages"] = turns[1:]
        assertions["min_turns"] = len(turns)
    return item


async def main() -> dict[str, Any]:
    env = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip("'").strip('"')
    all_items = json.loads(E0_DEV.read_text(encoding="utf-8"))
    items = [it for it in all_items if it["scenario_id"] in SCENARIOS]
    conv = [adapt(it, i) for i, it in enumerate(items)]
    engine, factory = create_database(env["AGENTHUB_DATABASE_URL"])
    service = EvaluationDatasetService()
    try:
        async with factory() as session:
            from sqlalchemy import text
            existing = (await session.execute(
                text("select id from evaluation_datasets where workspace_id=:w and name=:n"),
                {"w": WID, "n": NAME})).first()
        if existing:
            return {"status": "exists", "dataset_id": str(existing[0]), "items": len(conv)}
        async with factory() as session:
            ds = await service.create_dataset(
                session, context=ctx(), name=NAME,
                description="E0 DEV single-turn 36 adapter v2 (exp-e3)",
            )
            did = str(ds.id)
        async with factory() as session:
            v = await service.create_version(session, context=ctx(), dataset_id=did, items=conv)
            await service.publish_version(session, context=ctx(), dataset_id=did, version_id=v.id)
        out = {"dataset_id": did, "version_id": str(v.id), "version_number": v.version_number,
               "status": "PUBLISHED", "content_hash": v.content_hash, "items": len(conv),
               "scenarios": sorted(SCENARIOS)}
        OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return out
    finally:
        await engine.dispose()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main()), ensure_ascii=False, indent=2))
