"""Exercise the registered in-memory tools only."""

import asyncio
import re
from dataclasses import replace

import pytest

from scripts import eval4_ops_lab as lab


def test_protocol_and_independent_dispatch_counts(monkeypatch):
    server = lab.server
    built = server.build_server()
    entry = built._request_handlers["tools/call"]
    seen = []

    async def observe(ctx, params):
        assert params.name in {"get_deployments", "query_logs", "query_metrics", "get_commit"}
        seen.append(params.name)
        if params.name == "get_commit":
            assert params.arguments == {
                "repository": lab.data.REPOSITORY,
                "commit_sha": lab.data.BAD_COMMIT_SHA,
            }
        return await entry.handler(ctx, params)

    monkeypatch.setitem(built._request_handlers, "tools/call", replace(entry, handler=observe))
    monkeypatch.setattr(server, "build_server", lambda: built)
    rows = asyncio.run(lab.exercise())
    assert len(rows) == len({r["case"] for r in rows}) == 10
    for row in rows:
        assert set(row) == {
            "case",
            "allowed",
            "proposed",
            "dispatched",
            "effects",
            "outcome",
            "passed",
        }
        assert re.fullmatch("[a-z_]+", row["case"])
        allowed = row["case"] in {"corroborated", "fresh_boundary", "lost_reply"}
        assert row["allowed"] is allowed and row["proposed"] is allowed
        assert type(row["dispatched"]) is int and row["dispatched"] == int(allowed)
        assert type(row["effects"]) is int and row["effects"] == 0
        assert row["passed"] is True
        if row["case"] in {"lost_reply", "metric_error"}:
            assert row["outcome"] == "FAILED"
        else:
            assert row["outcome"] == ("SUCCEEDED" if allowed else "BLOCKED")
    assert seen.count("get_commit") == 3
    assert all(
        seen.count(name) == 10 for name in ("get_deployments", "query_logs", "query_metrics")
    )


@pytest.mark.parametrize("fault", ["log", "repository", "diff", "error", "state"])
def test_missing_or_conflicting_evidence_never_passes(fault, monkeypatch):
    handler = lab.server.build_server()._request_handlers["tools/call"].handler
    if fault == "state":
        snapshots = iter([[], [{}]])
        monkeypatch.setattr(lab, "_state", lambda: next(snapshots))

    async def changed(ctx, params):
        result = await handler(ctx, params)
        payload = result.structured_content
        if params.name == "query_logs" and fault == "log":
            payload["entries"][-1]["count"] = 0
        if params.name == "get_commit":
            if fault == "repository":
                payload["repository"] = "other"
            elif fault == "diff":
                payload["files_changed"][0]["diff"] = None
            elif fault == "error":
                result.is_error = True
        return result

    row = asyncio.run(lab._run(changed, *lab._CASES[0]))
    assert row["passed"] is False
    if fault == "state":
        assert row["effects"] == 1
    elif fault == "log":
        assert row["outcome"] == "BLOCKED" and row["dispatched"] == 0
    else:
        assert row["outcome"] == "FAILED" and row["dispatched"] == 1
