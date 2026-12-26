import json
from pathlib import Path

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx44_session import permit_ref, session
from scripts.ctx44_session_state import status

DATA = json.loads(
    (
        Path(__file__).resolve().parents[2] / "benchmarks/evaluation/context_episodes_v3.json"
    ).read_text("utf8")
)


@pytest.mark.asyncio
@pytest.mark.parametrize("episode", DATA, ids=lambda ep: ep["domain"])
@pytest.mark.parametrize("fail", ["none", "withdraw", "mismatch", "omit", "changed", "proof"])
async def test_real_tools_independent_permission_and_replay(episode, fail, tmp_path):
    scope = Scope("our-office", "a", "local", "go", "snap", b"x" * 32)
    target = episode["object"]
    other = Scope(scope.workspace, "b", scope.thread, scope.run, scope.snapshot, scope.secret)
    (approval,) = [
        r
        for r in episode["steps"][6]["updates"]
        if r["slot"] == "授权"
        and r["object_id"] == target
        and r["state"] == "issued"
        and r["effective"] == 7
    ]
    token = permit_ref(
        other if fail == "mismatch" else scope, target, episode["operation"], approval
    )
    log = []
    path = str(tmp_path / "first.sqlite")

    class Service:
        turns = 0

        async def request(self, k, messages, **kwargs):
            self.turns += 1
            assert "gold" not in str(messages)
            assert (
                len(json.dumps(messages, ensure_ascii=False, separators=(",", ":")).encode())
                <= 6000
            )
            gold = episode["steps"][self.turns - 1]["gold"]
            if self.turns == 7 and fail == "proof":
                gold = dict(gold, refs=[approval["id"]])
            return json.dumps(gold, ensure_ascii=False), dict(
                elapsed_ms=5, first_ms=2, input_tokens=101, output_tokens=12, cost_cny=0.001
            )

    t = Service()

    def read():
        return (other if fail == "changed" and t.turns >= 7 else scope, ())

    def permit():
        return None if fail == "withdraw" and t.turns >= 7 else token

    args = dict(
        ordinal=2,
        scope=scope,
        path=path,
        transport=t,
        arm="projection",
        read_grant=read,
        write_receipt=log.append,
        read_permit=None if fail == "omit" else permit,
    )
    if fail == "changed":
        with pytest.raises(PermissionError):
            await session(episode, **args)
        assert len(log) == 6
    else:
        await session(episode, **args)
        assert len(log) == 8
        assert all(row["passed"] for row in log[:6])
        assert log[-2]["passed"] == log[-1]["reachable"] == log[-1]["confirmed"] == (fail == "none")
        assert log[-1]["passed"] == (fail == "none")
    assert sum(row["writes"] for row in log) == int(fail == "none")
    assert status(path, scope=scope, target=target, total_turns=8) == (
        "committed" if fail == "none" else "clear"
    )
    before = t.turns
    with pytest.raises(ValueError):
        await session(episode, **args)
    assert t.turns == before
