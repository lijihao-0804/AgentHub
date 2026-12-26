"""Read-only comparison of structured claims against delivered, cited evidence."""

from .evidence_gate import decide


def shadow(
    records: list[dict],
    *,
    workspace: str,
    actor: str,
    object_id: str,
    as_of: int,
    routes: list[list[str]],
    visible: list[str],
    cited: list[str],
    claims: dict[str, str],
) -> dict[str, bool]:
    """Check a complete trusted batch without returning source data or granting rights.

    The caller supplies authenticated scope, routes and actual delivery. A route
    describes every slot to be bound. Values are opaque, including whitespace
    and units. Refusal is this check's decision, not an observed model action.
    """
    # decide resolves identity and version before visibility, then assesses
    # inclusion-minimal coverage over all alternative routes.
    try:
        gate = decide(
            records,
            workspace=workspace,
            actor=actor,
            object_id=object_id,
            as_of=as_of,
            routes=routes,
            visible=visible,
            cited=cited,
        )
    except ValueError:
        return {
            "ready": False,
            "admissible": False,
            "minimal": False,
            "values_match": False,
            "all_bound": False,
            "refused": True,
        }

    selected = set(cited or ())
    admissible = bool(selected) and selected.issubset(gate["eligible"])
    ready = gate["ready"] is True
    minimal = gate["accepted"] is True
    values_match = False
    if (
        admissible
        and type(claims) is dict
        and all(type(slot) is str and type(value) is str for slot, value in claims.items())
    ):
        # IDs are unique only inside the requested scope. Equal-version copies
        # can agree on a value while still being redundant as citations.
        facts = {
            row["slot"]: row["value"]
            for row in records
            if row["workspace"] == workspace
            and row["actor"] == actor
            and row["object_id"] == object_id
            and row["id"] in selected
        }
        values_match = facts == claims
    all_bound = ready and admissible and minimal and values_match
    return {
        "ready": ready,
        "admissible": admissible,
        "minimal": minimal,
        "values_match": values_match,
        "all_bound": all_bound,
        "refused": not all_bound,
    }
