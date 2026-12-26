"""Read-only evidence sufficiency. Neither output flag authorizes an action."""

from .evidence_identity import resolve
from .evidence_requirements import _MAX_EVENTS, _name, assess


def _ids(values: list[str]) -> set[str]:
    if type(values) is not list or len(values) > _MAX_EVENTS:
        raise ValueError("Expected a bounded identifier list")
    for value in values:
        _name(value)
    unique = set(values)
    if len(unique) != len(values):
        raise ValueError("Duplicate identifier")
    return unique


def decide(
    records: list[dict],
    *,
    workspace: str,
    actor: str,
    object_id: str,
    as_of: int,
    routes: list[list[str]],
    visible: list[str],
    cited: list[str] | None = None,
) -> dict[str, bool | list[str]]:
    """Use caller-authenticated scope and visibility. Preserve active record order.

    Resolve the complete batch first so hiding a superseding record cannot
    revive an older version. Unknown and inaccessible IDs are indistinguishable.
    """
    allowed = _ids(visible)
    selected = set() if cited is None else _ids(cited)
    active = resolve(records, workspace=workspace, actor=actor, object_id=object_id, as_of=as_of)[
        "active"
    ]
    eligible = [event for event in active if event in allowed]
    # A2 guarantees uniqueness only within the requested scope.
    wanted = set(eligible)
    available = {
        row["id"]: [row["slot"]]
        for row in records
        if row["workspace"] == workspace
        and row["actor"] == actor
        and row["object_id"] == object_id
        and row["id"] in wanted
    }
    admissible = bool(selected) and selected <= wanted
    result = assess(routes, available, cited if admissible else [])
    return {
        "ready": result["complete"] is True,
        "eligible": eligible,
        "accepted": admissible and result["minimal"] is True,
    }
