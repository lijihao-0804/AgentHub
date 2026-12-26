"""Resolve trusted metadata only. Callers authenticate the scope before resolution."""

_SCOPE = ("workspace", "actor", "object_id")
_LABELS = (*_SCOPE, "id", "slot")
_FIELDS = frozenset((*_LABELS, "version", "effective", "state", "value"))
_MAX_VALUE = 256  # Unicode code points


def _label(value: object) -> bool:
    return type(value) is str and bool(value) and value == value.strip()


def _valid(row: dict) -> bool:
    return (
        type(row) is dict
        and all(type(key) is str for key in row)
        and row.keys() == _FIELDS
        and all(_label(row[key]) for key in _LABELS)
        and type(row["version"]) is int
        and row["version"] > 0
        and type(row["effective"]) is int
        and row["effective"] >= 0
        and type(row["state"]) is str
        and row["state"] in ("issued", "draft", "revoked")
        and type(row["value"]) is str
        and 0 < len(row["value"]) <= _MAX_VALUE
        and not row["value"].isspace()
    )


def resolve(
    records: list[dict], *, workspace: str, actor: str, object_id: str, as_of: int
) -> dict[str, list[str]]:
    """Validate the batch and resolve each slot within one exact scope.

    IDs must be unique within the requested scope. Effective time gates eligibility
    only. Revocation at the winning version overrides any competing issued values.
    Values are opaque and compared verbatim. Malformed input raises ValueError
    without embedding any record details.
    """
    scope = (workspace, actor, object_id)
    if (
        type(records) is not list
        or not all(_label(part) for part in scope)
        or type(as_of) is not int
        or as_of < 0
    ):
        raise ValueError("Invalid evidence request")

    scoped_ids: dict[str, None] = {}
    winners: dict[str, list[dict]] = {}
    for row in records:
        if not _valid(row):
            raise ValueError("Invalid evidence record")
        if tuple(row[key] for key in _SCOPE) != scope:
            continue
        if row["id"] in scoped_ids:
            raise ValueError("Invalid evidence record")
        scoped_ids[row["id"]] = None
        if row["state"] == "draft" or row["effective"] > as_of:
            continue
        slot = row["slot"]
        group = winners.get(slot)
        if group is None or row["version"] > group[0]["version"]:
            winners[slot] = [row]
        elif row["version"] == group[0]["version"]:
            group.append(row)

    active: set[str] = set()
    conflicts, withdrawn = [], []
    for slot, group in winners.items():
        if any(row["state"] == "revoked" for row in group):
            withdrawn.append(slot)
        elif len({row["value"] for row in group}) > 1:
            conflicts.append(slot)
        else:
            active.update(row["id"] for row in group)
    return {
        "active": [key for key in scoped_ids if key in active],
        "conflicts": sorted(conflicts),
        "withdrawn": sorted(withdrawn),
    }
