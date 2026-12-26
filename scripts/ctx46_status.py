"""Read-turn hints for eight-turn sessions, before model-facing renumbering."""

from packages.agent_runtime.context.evidence_identity import resolve
from packages.agent_runtime.context.evidence_requirements import assess


def describe(
    records: list[dict], visible: list[dict], *, object_id: str, turn: int, routes: list[list[str]]
) -> str:
    """Use pre-scoped records and prepare() projections. Never parse projected prose."""
    if type(turn) is not int or not 1 <= turn <= 8:
        raise ValueError("Invalid session turn")
    if turn > 6:
        return ""
    assess(routes, {})
    wanted = {slot for route in routes for slot in route}
    rows = [
        {
            k: row[k]
            for k in (
                "workspace",
                "actor",
                "object_id",
                "slot",
                "id",
                "version",
                "effective",
                "state",
                "value",
            )
        }
        for row in records
        if row["object_id"] == object_id and row["slot"] in wanted
    ]
    shown = {item["id"] for item in visible}
    states = dict.fromkeys(wanted, "缺失")
    if rows:
        scope = {(r["workspace"], r["actor"]) for r in rows}
        if len(scope) != 1:
            raise ValueError("Mixed session scope")
        workspace, actor = scope.pop()
        result = resolve(rows, workspace=workspace, actor=actor, object_id=object_id, as_of=turn)
        active = set(result["active"])
        # Conflict and withdrawal are slot-level results. Restrict their witnesses
        # to the winning version even when prepare returned the full history.
        latest = {}
        eligible = [r for r in rows if r["effective"] <= turn and r["state"] != "draft"]
        for row in eligible:
            slot = row["slot"]
            latest[slot] = max(latest.get(slot, 0), row["version"])
        issued: dict[str, set[str]] = {}
        for row in eligible:
            slot = row["slot"]
            if row["id"] not in shown or row["version"] != latest[slot]:
                continue
            if row["state"] == "revoked":
                states[slot] = "已撤销"
            elif row["id"] in active:
                states[slot] = "可用"
            else:
                issued.setdefault(slot, set()).add(row["value"])
        for slot in result["conflicts"]:
            if len(issued.get(slot, ())) >= 2:
                states[slot] = "同版互斥"

    paths = ["、".join(f"{slot}={states[slot]}" for slot in route) for route in routes]
    complete = any(all(states[s] == "可用" for s in route) for route in routes)
    summary = "有完整路径，可答" if complete else "无完整路径，依据不足"
    return "路径状态（任选一条全可用）：" + " 或 ".join(paths) + "。" + summary + "。"
