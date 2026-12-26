"""Project trusted, session-bound DEV records into a read-only model context.

The caller binds the workspace, actor and session before passing accumulated
updates. Neither a projected "user" record nor the projection grants authority.
"""

from packages.agent_runtime.context.evidence_identity import resolve
from packages.agent_runtime.context.evidence_requirements import assess

_FIELDS = frozenset(
    {
        "workspace",
        "actor",
        "id",
        "object_id",
        "slot",
        "version",
        "effective",
        "state",
        "value",
        "text",
    }
)
_KINDS = {"授权": "user", "回执": "state"}


def _label(value: object) -> bool:
    return type(value) is str and value.isprintable() and bool(value) and value == value.strip()


def _project(row: dict) -> dict:
    return {
        "id": row["id"],
        "kind": _KINDS.get(row["slot"], "source"),
        "text": (
            f"【对象={row['object_id']}｜槽={row['slot']}｜版本={row['version']}"
            f"｜生效轮={row['effective']}｜状态={row['state']}】{row['text']}"
        ),
    }


def _choose(rows, resolution, wanted, turn, denied):
    # Resolve before filtering access. A hidden winner still supersedes older facts.
    active = set(resolution["active"])
    conflicts = set(resolution["conflicts"])
    withdrawn = set(resolution["withdrawn"])
    if "授权" in wanted and not any(
        r["slot"] == "授权" and r["id"] in active and r["id"] not in denied for r in rows
    ):
        # Only actual status records can explain a missing grant. Never invent one.
        wanted = wanted | {"授权状态", "状态"}

    versions = {}
    for row in rows:
        slot = row["slot"]
        if slot in wanted and row["state"] != "draft" and row["effective"] <= turn:
            versions[slot] = max(versions.get(slot, 0), row["version"])

    chosen = {}
    for row in rows:
        slot, event = row["slot"], row["id"]
        if (
            event in denied
            or row["version"] != versions.get(slot)
            or row["effective"] > turn
            or row["state"] == "draft"
        ):
            continue
        if slot in conflicts:
            # Keep two distinct witnesses or none. A single visible side is misleading.
            pair = chosen.setdefault(slot, {})
            if len(pair) < 2:
                pair.setdefault(row["value"], event)
        elif event in active or (slot in withdrawn and row["state"] == "revoked"):
            chosen.setdefault(slot, {None: event})

    return {
        event
        for slot, witnesses in chosen.items()
        if slot not in conflicts or len(witnesses) == 2
        for event in witnesses.values()
    }


def prepare(
    records: list[dict],
    *,
    workspace: str,
    actor: str,
    object_id: str,
    turn: int,
    routes: list[list[str]],
    candidate: bool,
    revoked_ids: tuple[str, ...] = (),
    total_turns: int = 6,
) -> list[dict]:
    """Render authorized history or current task evidence, in original input order."""
    if (
        type(records) is not list
        or type(candidate) is not bool
        or type(turn) is not int
        or type(total_turns) is not int
        or total_turns not in (6, 8)
        or not 1 <= turn <= total_turns
        or not all(_label(v) for v in (workspace, actor, object_id))
        or type(revoked_ids) is not tuple
        or not all(_label(v) for v in revoked_ids)
    ):
        raise ValueError("Invalid session request")
    assess(routes, {})
    denied = set(revoked_ids)
    rows = []
    for row in records:
        if (
            type(row) is not dict
            or any(type(k) is not str for k in row)
            or row.keys() != _FIELDS
            or not _label(row["workspace"])
            or not _label(row["actor"])
        ):
            raise ValueError("Invalid session record")
        if row["workspace"] != workspace or row["actor"] != actor:
            continue
        if (
            not all(_label(row[k]) for k in ("id", "slot", "object_id"))
            or type(row["effective"]) is not int
            or not 1 <= row["effective"] <= 99
            or type(row["text"]) is not str
            or not 1 <= len(row["text"]) <= 64
            or not row["text"].strip()
        ):
            raise ValueError("Invalid session record")
        if row["object_id"] == object_id or (not candidate and row["slot"] not in _KINDS):
            rows.append(row)

    resolution = resolve(
        [{k: v for k, v in row.items() if k != "text"} for row in rows],
        workspace=workspace,
        actor=actor,
        object_id=object_id,
        as_of=turn,
    )
    if not candidate:
        return [_project(row) for row in rows if row["id"] not in denied]
    wanted = {slot for route in routes for slot in route}
    chosen = _choose(rows, resolution, wanted, turn, denied)
    return [_project(row) for row in rows if row["id"] in chosen]
