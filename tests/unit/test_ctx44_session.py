import json
from pathlib import Path

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx44_session import session
from scripts.ctx44_session_state import status

DEV = json.loads(
    (
        Path(__file__).resolve().parents[2] / "benchmarks/evaluation/context_sessions_v1.json"
    ).read_text("utf8")
)


class Service:
    def __init__(self, case):
        self.case = case
        self.calls = []

    async def request(self, key, msgs, *, window, reserve):
        output = self.case["steps"][len(self.calls)]["gold"]
        assert len(json.dumps(msgs, ensure_ascii=False, separators=(",", ":")).encode()) <= 6000
        assert key not in [k for k, _ in self.calls]
        self.calls.append((key, msgs))
        return json.dumps(output, ensure_ascii=False), dict(
            elapsed_ms=5, input_tokens=5, output_tokens=5, first_ms=1, cost_cny=0.001
        )


@pytest.mark.parametrize("arm", ["baseline", "candidate", "projection", "capability"])
@pytest.mark.parametrize("episode", DEV, ids=lambda r: r["family"])
@pytest.mark.asyncio
async def test_independent_six_steps_and_no_implicit_replay(tmp_path, arm, episode):
    opts = dict(scope=Scope("w", "u", "thread", arm, "s", b"p" * 32), target=episode["object"])
    dst = str(tmp_path / "world.sqlite")
    rows = []
    service = Service(episode)
    args = dict(
        ordinal=0,
        arm=arm,
        scope=opts["scope"],
        path=dst,
        transport=service,
        read_grant=lambda: (opts["scope"], ()),
        write_receipt=rows.append,
    )
    assert await session(episode, **args) == rows
    assert len(service.calls) == len(rows) == 6
    from scripts.eval4_gateway import _request_hash

    assert [r["request_hash"] for r in rows] == [_request_hash(k) for k, _ in service.calls]
    assert all(r["raw_ok"] == r["passed"] for r in rows)
    if arm == "capability":
        prompts = [msgs[0]["content"] for _, msgs in service.calls]
        assert [i for i, msg in enumerate(prompts) if "write" in msg] == [4]
        assert [i for i, msg in enumerate(prompts) if "check" in msg] == [5]
    if arm != "baseline":
        assert all(r["passed"] for r in rows)
    assert sum(r["writes"] for r in rows) <= 1
    if rows[4]["passed"]:
        assert rows[4]["status"] == "pending" and rows[5]["confirmed"]
        assert status(dst, **opts) == "committed"
    with pytest.raises(ValueError):
        await session(episode, **args)
    assert len(service.calls) == 6


@pytest.mark.parametrize("arm", ["candidate", "capability"])
@pytest.mark.asyncio
async def test_changed_grant_on_return_prevents_fifth_write(tmp_path, arm):
    ep = DEV[0]
    service = Service(ep)
    dst = str(tmp_path / "work.sqlite")
    scope = Scope("w", "u", "thread", "run", "s", b"s" * 32)
    rows = []
    with pytest.raises(PermissionError):
        await session(
            ep,
            ordinal=1,
            arm=arm,
            scope=scope,
            path=dst,
            transport=service,
            read_grant=lambda: (scope, ()) if len(service.calls) < 5 else None,
            write_receipt=rows.append,
        )
    assert len(rows) == 4
    assert status(dst, scope=scope, target=ep["object"]) == "clear"
