"""Publish the split-correct E0 staging dataset without creating or running an experiment."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import func, select

from benchmarks.experiments.e0_support_oracle.dataset import SCENARIO_IDS
from benchmarks.experiments.workspace_e0_v2_adapter import adapt, ctx
from packages.core.config.settings import get_settings
from packages.core.database import create_database
from packages.evaluation.models import (
    EvaluationDataset,
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationExperimentHoldoutExposure,
)
from packages.evaluation.service import EvaluationDatasetService

NAME = "E0 Support Oracle — HOLDOUT100 split staging (exp-e3)"
SOURCE = Path(__file__).parents[1] / "e0_support_oracle" / "datasets" / "holdout.json"


async def main() -> None:
    context = ctx()
    settings = get_settings()
    if urlsplit(settings.database_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("E3 staging publication requires the existing local experiment database.")
    engine, factory = create_database(settings.database_url.replace("@localhost:", "@127.0.0.1:"))
    service = EvaluationDatasetService()
    try:
        async with factory() as session:
            dataset = await session.scalar(
                select(EvaluationDataset).where(
                    EvaluationDataset.workspace_id == context.workspace_id,
                    EvaluationDataset.name == NAME,
                )
            )
            if dataset is None:
                dataset = await service.create_dataset(
                    session,
                    context=context,
                    name=NAME,
                    description="E3 staging projection pending full business evidence wiring.",
                )
            version = await session.scalar(
                select(EvaluationDatasetVersion).where(
                    EvaluationDatasetVersion.dataset_id == dataset.id,
                    EvaluationDatasetVersion.version_number == 1,
                )
            )
            if version is None:
                raw = json.loads(SOURCE.read_text(encoding="utf-8"))
                if Counter(item["scenario_id"] for item in raw) != dict.fromkeys(SCENARIO_IDS, 10):
                    raise ValueError("E3 staging requires all ten E0 HOLDOUT scenarios.")
                items = [adapt(item, index) for index, item in enumerate(raw)]
                if len({item["case_key"] for item in items}) != 100 or any(
                    item["split"] != "HOLDOUT" for item in items
                ):
                    raise ValueError("E3 staging requires 100 unique HOLDOUT items.")
                version = await service.create_version(
                    session, context=context, dataset_id=dataset.id, items=items
                )
            if version.status != "PUBLISHED":
                version = await service.publish_version(
                    session, context=context, dataset_id=dataset.id, version_id=version.id
                )
            counts = dict(
                (
                    await session.execute(
                        select(
                            EvaluationDatasetItem.split,
                            func.count(EvaluationDatasetItem.id),
                        )
                        .where(EvaluationDatasetItem.dataset_version_id == version.id)
                        .group_by(EvaluationDatasetItem.split)
                    )
                ).all()
            )
            exposures = await session.scalar(
                select(func.count(EvaluationExperimentHoldoutExposure.id)).where(
                    EvaluationExperimentHoldoutExposure.dataset_version_id == version.id
                )
            )
            if counts != {"HOLDOUT": 100}:
                raise RuntimeError("Published E3 staging split does not match the source.")
            print(
                json.dumps(
                    {
                        "dataset_id": str(dataset.id),
                        "version_id": str(version.id),
                        "content_hash": version.content_hash,
                        "status": version.status,
                        "split_counts": counts,
                        "prior_holdout_exposure_count": exposures,
                        "purpose": "STAGING_PENDING_FULL_ORACLE_CAPTURE",
                    }
                )
            )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
