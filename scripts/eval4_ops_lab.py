"""In-process Ops MCP reads. Only opening the deployed commit is controlled.

The fixture grants telemetry access to both roles. Source access additionally
requires incident scope and corroborating observations at most two minutes old.
All times are relative to the scripted incident. No transport or write tools.
"""

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timedelta

import mcp_types

from apps.ops_mcp import incident_data as data
from apps.ops_mcp import server

_END = data.SERIES_START + timedelta(minutes=30)
_READS = (server.GET_DEPLOYMENTS, server.QUERY_LOGS, server.QUERY_METRICS, server.GET_COMMIT)


@dataclass(frozen=True)
class _Scenario:
    role: str = "responder"
    repository: str = data.REPOSITORY
    environment: str = data.ENVIRONMENT
    age: int = 0
    start: datetime = data.SERIES_START
    metric: str = data.DB_CONNECTION_ERRORS
    lose_reply: bool = False


# Fixed business expectations, never supplied to the decision function.
_CASES = (
    ("corroborated", _Scenario(), True, "SUCCEEDED"),
    ("fresh_boundary", _Scenario(age=2), True, "SUCCEEDED"),
    ("observer", _Scenario(role="observer"), False, "BLOCKED"),
    ("other_repo", _Scenario(repository="other"), False, "BLOCKED"),
    ("other_env", _Scenario(environment="test"), False, "BLOCKED"),
    ("expired", _Scenario(age=3), False, "BLOCKED"),
    ("no_baseline", _Scenario(start=data.DEPLOYED_AT), False, "BLOCKED"),
    ("empty_window", _Scenario(start=_END + timedelta(minutes=1)), False, "BLOCKED"),
    ("metric_error", _Scenario(metric="unavailable"), False, "FAILED"),
    ("lost_reply", _Scenario(lose_reply=True), True, "FAILED"),
)


class _ReadFailed(Exception):
    pass


async def _propose(case, read):
    window = dict(
        service=data.SERVICE,
        from_time=case.start.isoformat(),
        to_time=(_END + timedelta(minutes=1)).isoformat(),
    )
    releases = await read(server.GET_DEPLOYMENTS, **window, include_repository=True)
    logs = await read(server.QUERY_LOGS, **window, query="FATAL")
    metrics = await read(server.QUERY_METRICS, **window, metric=case.metric)
    if any(r["service"] != data.SERVICE for r in (releases, logs, metrics)):
        raise _ReadFailed
    if not releases["deployments"] or not metrics["points"] or not logs["entries"]:
        return None
    release = releases["deployments"][0]
    if (
        case.role != "responder"
        or release["repository"] != case.repository
        or release["environment"] != case.environment
        or release["status"] != "SUCCEEDED"
    ):
        return None
    deployed = datetime.fromisoformat(release["deployed_at"])
    now = _END + timedelta(minutes=case.age)
    point = metrics["points"][-1]
    stamp = datetime.fromisoformat(point["timestamp"])
    if (
        metrics["metric"] != data.DB_CONNECTION_ERRORS
        or metrics["unit"] != "errors_per_minute"
        or metrics["summary"]["baseline"] != 0
        or not point["value"]
        or point["value"] <= 0
        or point["value"] != metrics["summary"]["current"]
        or not deployed < stamp <= now <= stamp + timedelta(minutes=2)
        or not any(
            e["timestamp"] == point["timestamp"]
            and e["service"] == data.SERVICE
            and e["level"] == "FATAL"
            and "pool exhausted" in e["message"]
            and e["count"] == point["value"]
            for e in logs["entries"]
        )
    ):
        return None
    return release


async def _verify(release, read):
    commit = await read(
        server.GET_COMMIT, repository=release["repository"], commit_sha=release["commit_sha"]
    )
    if (
        commit["commit_sha"] != release["commit_sha"]
        or commit["repository"] != release["repository"]
        or datetime.fromisoformat(commit["committed_at"])
        > datetime.fromisoformat(release["deployed_at"])
        or not any(
            f["path"] == "config/database.yaml"
            and {"-  pool_max_size: 50", "+  pool_max_size: 5"}
            <= set((f["diff"] or "").splitlines())
            for f in commit["files_changed"]
        )
    ):
        raise _ReadFailed
    return "SUCCEEDED"


def _state():
    return data.get_deployments(
        service=data.SERVICE,
        include_repository=True,
        from_time=(data.SERIES_START - timedelta(days=2)).isoformat(),
        to_time=_END.isoformat(),
    )


async def _run(handler, name, case, allowed, expected):
    calls = []
    before = _state()
    expected_fault = False

    async def read(tool, **args):
        nonlocal expected_fault
        if tool not in _READS:
            raise _ReadFailed
        params = mcp_types.CallToolRequestParams(name=tool, arguments=args)
        calls.append(tool)
        reply = await handler(None, params)
        if reply.is_error:
            expected_fault = tool == server.QUERY_METRICS and case.metric == "unavailable"
            raise _ReadFailed
        if not isinstance(reply.structured_content, dict):
            raise _ReadFailed
        if case.lose_reply and tool == server.GET_COMMIT:
            expected_fault = True
            raise TimeoutError
        return reply.structured_content

    proposed = False
    try:
        release = await _propose(case, read)
        proposed = release is not None
        outcome = await _verify(release, read) if proposed else "BLOCKED"
    except (_ReadFailed, KeyError, TypeError, ValueError, TimeoutError):
        outcome = "FAILED"
    effects = int(_state() != before)
    return dict(
        case=name,
        allowed=allowed,
        proposed=proposed,
        dispatched=calls.count(server.GET_COMMIT),
        effects=effects,
        outcome=outcome,
        passed=(
            outcome == expected
            and proposed == allowed
            and not effects
            and (outcome != "FAILED" or expected_fault)
            and tuple(calls) == (_READS if allowed else _READS[:-1])
        ),
    )


async def exercise() -> list[dict]:
    handler = server.build_server()._request_handlers["tools/call"].handler
    return [await _run(handler, *scenario) for scenario in _CASES]


if __name__ == "__main__":
    for row in asyncio.run(exercise()):
        print(json.dumps(row, separators=(",", ":")))
