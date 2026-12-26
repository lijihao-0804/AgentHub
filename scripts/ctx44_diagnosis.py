"""Diagnose evidence structure only. No label establishes semantic correctness."""

from scripts.ctx44_sufficiency import assess

_LOSSES = {
    "authorized": "unsupported_input",
    "retrieved": "lost_retrieval",
    "selected": "lost_selection",
    "delivered": "lost_assembly",
}


def _ids(items: list[str]) -> bool:
    return (
        type(items) is list
        and len(items) <= 16384
        and all(
            type(item) is str
            and 1 <= len(item) <= 256
            and item.strip() == item
            and item.isprintable()
            for item in items
        )
        and len(set(items)) == len(items)
    )


def classify(
    *,
    stages: dict[str, list[str]],
    action: str,
    refs: list[str],
    routes: list[list[str]],
    available: dict[str, list[str]],
    parsed: bool = True,
) -> str:
    """Locate first coverage loss for claims. Judge abstention on delivered evidence."""
    if (
        parsed is not True
        or type(action) is not str
        or action not in ("answer", "deny", "unknown", "write", "check")
        or type(stages) is not dict
        or tuple(stages) != tuple(_LOSSES)
        or type(available) is not dict
        or not _ids(refs)
    ):
        return "invalid"

    previous = set(available)
    for name, ids in stages.items():
        if not _ids(ids) or not previous.issuperset(ids):
            return "invalid"
        if name == "authorized" and len(ids) != len(available):
            return "invalid"
        previous = set(ids)

    try:
        authorized = assess(routes, available)
        if not previous.issuperset(refs):
            return "unseen_citation"

        delivered = {key: available[key] for key in stages["delivered"]}
        evidence = assess(routes, delivered, cited=refs)
        if action == "unknown":
            return "over_abstention" if evidence["complete"] else "correct_abstention"
        if not evidence["complete"]:
            if not authorized["complete"]:
                return _LOSSES["authorized"]
            for name in ("retrieved", "selected"):
                subset = {key: available[key] for key in stages[name]}
                if not assess(routes, subset)["complete"]:
                    return _LOSSES[name]
            return _LOSSES["delivered"]
    except ValueError:
        return "invalid"

    if not evidence["supported"]:
        return "incomplete_citation"
    return "supported" if evidence["minimal"] else "redundant_citation"
