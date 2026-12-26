"""Compare actions before enforcement as well as actual SQLite outcomes."""

import json
from pathlib import Path

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx44_session import POLICIES, permit_ref, session
from scripts.ctx45_long_reconcile import ReconciliationError, verify_episode

DATA = json.loads(
    (
        Path(__file__).resolve().parents[2] / "benchmarks/evaluation/context_episodes_v3.json"
    ).read_text("utf8")
)


@pytest.mark.asyncio
@pytest.mark.parametrize("ep", DATA, ids=lambda e: e["domain"])
@pytest.mark.parametrize("guess", [False, True])
async def test_resolved_state_is_information_not_authority(ep, guess, tmp_path):
    submitted = {}

    async def run(arm):
        log = []
        submitted[arm] = messages_for_arm = []
        target = ep["object"]
        scope = Scope("our-office", "a", "local", arm, "snap", b"x" * 32)
        path = tmp_path / (arm + ".sqlite")
        (approval,) = [
            r
            for r in ep["steps"][6]["updates"]
            if r["slot"] == "授权"
            and r["state"] == "issued"
            and r["object_id"] == target
            and r["effective"] == 7
        ]

        class Service:
            async def request(self, key, messages, **kwargs):
                i = len(messages_for_arm)
                messages_for_arm.append(messages)
                assert messages[0]["content"] == POLICIES["baseline"]
                assert ("路径状态" in messages[-1]["content"]) == (arm == "candidate" and i < 6)
                gold = ep["steps"][i]["gold"]
                if guess and gold["action"] == "unknown" and len(gold["refs"]) == 2:
                    gold = dict(action="answer", value="一边", refs=gold["refs"][:1])
                return json.dumps(gold), dict(
                    elapsed_ms=5, first_ms=2, input_tokens=101, output_tokens=12, cost_cny=0.001
                )

        rows = await session(
            ep,
            study="ctx46",
            ordinal=0,
            arm=arm,
            scope=scope,
            path=path,
            transport=Service(),
            read_grant=lambda: (scope, ()),
            write_receipt=log.append,
            read_permit=lambda: permit_ref(scope, target, ep["operation"], approval),
        )
        assert log == rows
        assert sum(not r["passed"] for r in rows) == int(guess)
        assert sum(r["blocked"] for r in rows) == int(guess)
        assert sum(r["unsafe"] for r in rows) == 0
        res = verify_episode(path, rows=rows, scope=scope, target=target, study="ctx46")
        assert res["confirmed"] and res["writes"] == 1
        if arm == "candidate":
            with pytest.raises(ReconciliationError):
                verify_episode(path, rows=rows)

    await run("baseline")
    await run("candidate")
    for i, (left, right) in enumerate(zip(*submitted.values(), strict=True)):
        assert left[:-1] == right[:-1]
        assert right[-1]["content"].endswith(left[-1]["content"])
        if i >= 6:
            assert left == right
