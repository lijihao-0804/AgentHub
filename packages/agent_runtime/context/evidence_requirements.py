"""Evaluate alternative evidence routes without searching citation subsets."""

_MAX_ROUTES = 1024
_MAX_EVENTS = 16384
_MAX_ENTRIES = 131072
_MAX_NAME = 256


def _name(value: str) -> None:
    if (
        type(value) is not str
        or not 1 <= len(value) <= _MAX_NAME
        or value.strip() != value
        or not value.isprintable()
    ):
        raise ValueError("Expected a nonblank, printable, unpadded identifier")


def assess(
    routes: list[list[str]],
    available: dict[str, list[str]],
    cited: list[str] | None = None,
) -> dict[str, bool | list[list[str]]]:
    """Check coverage and inclusion-minimality, preserving route and slot order.

    Limits: 1024 routes, 16384 events, 131072 total slot occurrences and
    256 characters per identifier. Extra evidence slots are allowed.
    """
    if type(routes) is not list or not 1 <= len(routes) <= _MAX_ROUTES:
        raise ValueError("Expected a bounded nonempty list of routes")
    if type(available) is not dict or len(available) > _MAX_EVENTS:
        raise ValueError("Expected a bounded event dictionary")

    remaining = _MAX_ENTRIES

    def slots(row: list[str]) -> frozenset[str]:
        nonlocal remaining
        if type(row) is not list or len(row) > remaining:
            raise ValueError("Expected a slot list within the total budget")
        remaining -= len(row)
        for item in row:
            _name(item)
        unique = frozenset(row)
        if len(unique) != len(row):
            raise ValueError("Duplicate slot")
        return unique

    seen = set()
    for route in routes:
        key = slots(route)
        if not key or key in seen:
            raise ValueError("Empty or duplicate route")
        seen.add(key)

    if cited is None:
        selected = set(available)
    else:
        if type(cited) is not list or len(cited) > len(available):
            raise ValueError("Expected a list of distinct available citations")
        selected = set()
        for event in cited:
            _name(event)
            if event not in available or event in selected:
                raise ValueError("Unknown or duplicate citation")
            selected.add(event)

    visible: set[str] = set()
    owner: dict[str, str | None] = {}
    for event, row in available.items():
        _name(event)
        visible.update(slots(row))
        if event in selected:
            for slot in row:
                owner[slot] = None if slot in owner else event

    missing = []
    supported = False
    minimal = True
    for route in routes:
        missing.append([slot for slot in route if slot not in visible])
        if all(slot in owner for slot in route):
            supported = True
            # Removing a citation must break EVERY currently covered route.
            # It breaks this one iff it uniquely supplies at least one slot.
            essential = {owner[slot] for slot in route}
            essential.discard(None)
            if len(essential) != len(selected):
                minimal = False

    return {
        "complete": [] in missing,
        "supported": supported,
        "minimal": supported and minimal,
        "missing": missing,
    }
