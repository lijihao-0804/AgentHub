"""E3 validation adapter: E0 VAL (S01-S06, 24 items) to interactive dataset v4 format."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from sqlalchemy import text

from benchmarks.experiments.workspace_e0_v2_adapter import adapt, ctx
from packages.core.database import create_database
from packages.evaluation.service import EvaluationDatasetService

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "docs" / "reviews" / "evidence" / "exp-e3-e0-val24-adapter.json"
E0_VAL = ROOT / "benchmarks" / "experiments" / "e0_support_oracle" / "datasets" / "val.json"
WID = "d14d783d-fc2c-4bef-9a9f-dcccaec28667"
NAME = "E0 Support Oracle — VAL24 v4 (exp-e3)"
SCENARIOS = {"S01", "S02", "S03", "S04", "S05", "S06"}


async def main() -> dict[str, Any]:
    env = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip("'").strip('"')
    all_items = json.loads(E0_VAL.read_text(encoding="utf-8"))
    items = [it for it in all_items if it["scenario_id"] in SCENARIOS]
    conv = [adapt(it, i) for i, it in enumerate(items)]
    engine, factory = create_database(env["AGENTHUB_DATABASE_URL"])
    service = EvaluationDatasetService()
    try:
        async with factory() as session:
            existing = (await session.execute(
                text("select id from evaluation_datasets where workspace_id=:w and name=:n"),
                {"w": WID, "n": NAME})).first()
        if existing:
            return {"status": "exists", "dataset_id": str(existing[0]), "items": len(conv)}
        async with factory() as session:
            ds = await service.create_dataset(
                session, context=ctx(), name=NAME,
                description="E0 VAL single-turn 24 adapter v4 (exp-e3)")
            did = str(ds.id)
        async with factory() as session:
            v = await service.create_version(session, context=ctx(), dataset_id=did, items=conv)
            await service.publish_version(session, context=ctx(), dataset_id=did, version_id=v.id)
        out = {"dataset_id": did, "version_id": str(v.id), "version_number": v.version_number,
               "status": "PUBLISHED", "content_hash": v.content_hash, "items": len(conv)}
        OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return out
    finally:
        await engine.dispose()


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main()), ensure_ascii=False, indent=2))
