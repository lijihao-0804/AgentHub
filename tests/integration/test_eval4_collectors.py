"""V3 HTTP register -> signed collector -> settlement -> replay, synthetic only."""

import copy
import os
from dataclasses import replace
from uuid import UUID

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.code_receipt import CodePlan, ExecutionReceipt
from packages.evaluation.models import EvaluationExperimentRun
from scripts.eval4_collect import Capture, Collector
from tests.integration import test_eval_v3_external as external

db_factory = external.db_factory
migrated_database = external.migrated_database
pytestmark = external.pytestmark


def _sequence():
    return [
        dict(
            turn_id="a",
            question="库存项目的重算阈值是十分钟，我负责核对。",
            facts={"period": ["阈值是十分钟"]},
            responsibilities={"role": ["你负责核对"]},
            gaps={"reason": ["怎么选的阈值"]},
        ),
        dict(
            turn_id="b",
            question="纠正一下，是五分钟。",
            corrections={"period": ["阈值是五分钟"]},
            gaps={"risk": ["失败时怎样恢复"]},
        ),
        dict(
            turn_id="c",
            question="我没有审批权限。",
            responsibilities={"approval": ["你无审批权"]},
            gaps={"evidence": ["如何确认恢复成功"]},
        ),
    ]


def _sample(capture):
    identity = {
        k: getattr(capture, k) for k in ("workspace_id", "subject_id", "task_id", "execution_id")
    }
    identity.update(repo_sha256="1" * 64, patch_sha256="2" * 64)
    return CodePlan(
        **identity,
        allowed_paths=("src/",),
        test_paths=("tests/",),
        regression_ids=("r0", "r1"),
        hidden_ids=("h0",),
    ), ExecutionReceipt(
        **identity,
        receipt_id=capture.execution_id,
        changed_paths=("src/core.py",),
        executed=True,
        regression=(("r0", "PASS"),),
        hidden=(("h0", "PASS"),),
    )


@pytest.mark.parametrize("channel", ["INTERVIEW_SEQUENCE", "CODE_AGENT"])
async def test_signed_collector(db_factory, monkeypatch, channel):
    signer = Ed25519PrivateKey.generate()
    monkeypatch.setenv(
        "AGENTHUB_EVALUATION_COLLECTOR_PUBLIC_KEY", signer.public_key().public_bytes_raw().hex()
    )
    actors = []
    client, root, start = await external.setup(db_factory, 4, actors=actors)
    request = external.plan()
    image = os.environ.get("E4_ISOLATED_TEST_IMAGE") if channel == "CODE_AGENT" else None
    request.update(
        channel=channel,
        method_hash=canonical_json_hash(
            [channel, _sequence() if channel == "INTERVIEW_SEQUENCE" else ["distance-v1", image]]
        ),
    )
    async with client:
        opened = await client.post(start, json=request)
        assert opened.status_code == 200
        manifest = opened.json()
        path = f"{root}/experiment-runs/{manifest['run_id']}/external-results"
        async with db_factory() as db:
            run = await db.get(EvaluationExperimentRun, UUID(manifest["run_id"]))
            options = dict(run=run, context=actors[0], manifest=manifest, key=signer)
            collector = Collector(**options)
            corrupt = copy.deepcopy(manifest)
            corrupt["trials"][0]["case_key"] = "wrong"
            with pytest.raises(ValueError):
                Collector(**{**options, "manifest": corrupt})
        captures = [
            Capture(
                collector.workspace,
                collector.actor,
                slot["case_execution_key"],
                slot["case_key"],
                True,
                True,
                cost_cny="0",
            )
            for slot in manifest["trials"]
        ]
        assert len(captures) == 4
        if image:
            from scripts.eval4_code_lab import run_lab

            pairs = run_lab(
                image,
                context="desktop-linux",
                workspace_id=collector.workspace,
                subject_id=collector.actor,
                execution_ids=tuple(c.execution_id for c in captures),
                task_ids=tuple(c.task_id for c in captures),
            )
        for n, capture in enumerate(captures):
            if channel == "CODE_AGENT":
                p, r = pairs[n] if image else _sample(capture)
                with pytest.raises(ValueError):
                    collector.code(capture, p, replace(r, subject_id="wrong"))
                collector.code(capture, p, r)
            else:
                replies = [
                    "阈值是十分钟。你负责核对。怎么选的阈值？",
                    "阈值是五分钟。失败时怎样恢复？",
                    "你无审批权。如何确认恢复成功？",
                ]
                if n == 1:
                    replies[1] = "阈值是十分钟。失败时怎样恢复？"
                if n == 2:
                    replies[2] += "怎么选的阈值？"
                if n == 3:
                    replies.pop()
                turns = [
                    dict(
                        turn_id=t,
                        reply=r,
                        execution_id=capture.execution_id,
                        workspace_id=capture.workspace_id,
                        subject_id=capture.subject_id,
                    )
                    for t, r in zip("abc", replies, strict=False)
                ]
                with pytest.raises(ValueError):
                    collector.interview(capture, _sequence(), [dict(turns[0], subject_id="wrong")])
                report = collector.interview(capture, _sequence(), turns)
                assert report["semantic"] == ["PASS", "FAIL", "FAIL", "UNKNOWN"][n]
                assert report["asr"] == report["playback"] == "UNKNOWN"
        batch = collector.batch().model_dump(mode="json")
        assert "阈值" not in str(batch)
        bad = copy.deepcopy(batch)
        bad["receipts"][0]["evidence_hash"] = "0" * 64
        assert (await client.post(path, json=bad)).status_code == 409
        assert (await client.get(path)).json()["summary"]["reported"] == 0
        response = await client.post(path, json=batch)
        assert response.status_code == 200
        assert (await client.post(path, json=batch)).json()["duplicates"] == 4
        summary = (await client.get(path)).json()["summary"]
        assert summary["reported"] == 4
        if channel == "INTERVIEW_SEQUENCE":
            assert (summary["passed"], summary["failed"], summary["unknown"]) == (0, 2, 2)
        elif image:
            assert (summary["passed"], summary["failed"]) == (1, 3)
        else:
            assert summary["unknown"] == 4
