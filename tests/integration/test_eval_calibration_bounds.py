"""Synthetic blind reviews through the calibration router and migrated PostgreSQL."""

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from apps.api.routes.judge_calibration import (
    get_agent_run_workspace_context,
    get_db_session,
    router,
)
from packages.control_plane.rbac import EVALUATION_MANAGE
from packages.evaluation.calibration import reviews
from packages.evaluation.calibration.models import JudgeCalibrationRun
from packages.evaluation.calibration.reviews import report_hash
from packages.evaluation.scoring.service import EvaluationProfileService
from tests.integration import test_eval_calibration_service_v24 as fixtures

db_factory = fixtures.db_factory
migrated_database = fixtures.migrated_database
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not fixtures.TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]


@pytest.mark.parametrize(
    ("n", "errors", "upper", "status", "legacy"),
    [
        (0, 0, None, "REJECTED", False),
        (1, 0, 0.95, "CALIBRATED", False),
        (20, 1, 0.216106164206847, "CALIBRATED", False),
        (59, 0, 0.049507609888227, "CALIBRATED", False),
        (1, 0, None, "CALIBRATED", True),
    ],
)
async def test_blind_report_bounds(db_factory, monkeypatch, n, errors, upper, status, legacy):
    async with db_factory() as session:
        base = await fixtures._seed(session, label=f"bounds-{uuid4().hex}")
        ws, owner = base["workspace_id"], base["user"].id
        draft = await EvaluationProfileService(session).create_draft(
            workspace_id=ws,
            created_by=owner,
            name="synthetic",
            domain="synthetic",
            config={"scorers": [{"type": "SEMANTIC_JUDGE", "id": "judge", "role": "DIAGNOSTIC"}]},
        )
        profile_id = str(draft.profile_id)
        await session.commit()

    async def database():
        async with db_factory() as session:
            yield session

    ctx = SimpleNamespace(workspace_id=str(ws), user_id=str(owner), permissions={EVALUATION_MANAGE})
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db_session] = database
    app.dependency_overrides[get_agent_run_workspace_context] = lambda: ctx
    root = f"/api/v1/workspaces/{ws}/evaluation/calibration-"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

        async def post(path, payload):
            return (await client.post(path, json=payload)).raise_for_status().json()

        rubric = await post(
            root + "rubrics", {"name": "quality", "version": "v1", "dimensions": {"a": "b"}}
        )
        gold = {str(i): "REJECT" if i < n else "PASS" for i in range(max(2, 2 * n))}
        run = await post(
            root + "runs",
            {
                "profile_id": profile_id,
                "scorer_id": "judge",
                "model": "fake",
                "prompt_version": "p1",
                "language": "en",
                "rubric_version_id": rubric["id"],
                "samples": [
                    {
                        "key": k,
                        "prompt": k,
                        **({"family_id": "screen" if k == "dev" else "confirm"} if n == 20 else {}),
                        "answer": "fixture",
                        "split": "DEV" if k == "dev" else "HOLDOUT",
                        "prediction": "PASS" if k == "dev" or int(k) < errors else v,
                    }
                    for k, v in {**gold, "dev": "REJECT"}.items()
                ],
            },
        )
        url = root + "runs/" + run["id"]
        if n == 20:
            opaque = await post(
                root + "runs",
                {
                    "profile_id": profile_id,
                    "scorer_id": "judge",
                    "model": "fake",
                    "prompt_version": "p1",
                    "language": "en",
                    "rubric_version_id": rubric["id"],
                    "opaque_keys": True,
                    "samples": [
                        {
                            "key": f"expected-{v}-{k}",
                            "family_id": f"group-{k}",
                            "prompt": k,
                            "answer": "sample",
                            "split": "HOLDOUT",
                            "prediction": v,
                        }
                        for k, v in gold.items()
                    ],
                },
            )
            opaque_url = root + "runs/" + opaque["id"]
            masked = (await client.get(opaque_url)).raise_for_status().json()
            assert "expected-" not in str(masked)
            assert len({s["key"] for s in masked["samples"]}) == len(gold)
            assert all(len(s["key"]) == 32 for s in masked["samples"])
        extended = url + "/diagnostics?include_overlap=true"
        for _ in range(2):
            assert set((await client.get(extended)).raise_for_status().json()) == {
                "metrics",
                "drift",
            }
            ctx.user_id = str(uuid4())
            packet = (await client.get(url)).raise_for_status().json()
            assert all(
                not {"family_id", "split", "prediction"} & s.keys() for s in packet["samples"]
            )
            await post(url + "/reviews", {"labels": {**gold, "dev": "REJECT"}})
        ctx.user_id = str(uuid4())
        measure = reviews.measure

        def historical_measure(gold, predictions):
            data = measure(gold, predictions)
            data.pop("error_pass_diagnostics")
            return data

        with monkeypatch.context() as patch:
            if legacy:
                patch.setattr(reviews, "measure", historical_measure)
            result = await post(url + "/adjudicate", {"labels": {}})
        detail = (await client.get(url)).raise_for_status().json()
        assert detail["status"] == status
        assert detail["metrics"] == result["metrics"]
        if legacy:
            assert "error_pass_diagnostics" not in detail["metrics"]
        else:
            diag = detail["metrics"]["error_pass_diagnostics"]
            assert (diag["reject_count"], diag["error_pass_count"]) == (n, errors)
            assert diag["upper_95"] == pytest.approx(upper, abs=1e-12)
            assert diag["evidence"] == ("WITHIN_LIMIT_IF_IID" if n == 59 else "INSUFFICIENT_SAMPLE")
        if status == "CALIBRATED":
            await post(url + "/drift-checks", {"labels": gold})
            detail = (await client.get(url)).raise_for_status().json()
            assert detail["drift"]["metrics"]["error_pass_diagnostics"]["error_pass_count"] == 0
            assert detail["report_hash"] == result["report_hash"]
        aggregate = (await client.get(url + "/diagnostics")).raise_for_status().json()
        assert set(aggregate) == {"metrics", "drift"}
        enriched = (await client.get(extended)).raise_for_status().json()
        assert enriched.pop("review_advisory") == ("LOW_SUPPORT" if n else "LOW_AGREEMENT")
        overlap = enriched.pop("review_overlap")
        assert enriched == aggregate
        assert overlap["HOLDOUT"]["reviewer_a_vs_b"]["paired"] == len(gold)
        assert overlap["HOLDOUT"]["model_vs_gold"]["counts"]["PASS"]["REJECT"] == errors
        assert overlap["DEV"]["total"] == 1
        assert "fixture" not in str(overlap) and str(ctx.user_id) not in str(overlap)
        if n == 20:
            family = aggregate["metrics"]["family_error_pass_diagnostics"]
            assert (family["reject_count"], family["error_pass_count"]) == (1, 1)
            assert (
                aggregate["drift"]["metrics"]["family_error_pass_diagnostics"]["error_pass_count"]
                == 0
            )
            assert set(aggregate["drift"]) == {"metrics"}
        elif legacy:
            assert aggregate["metrics"] == {}
        async with db_factory() as session:
            row = await session.get(JudgeCalibrationRun, UUID(run["id"]))
            assert row.metrics == result["metrics"]
            assert report_hash(row) == row.report_hash == result["report_hash"]
