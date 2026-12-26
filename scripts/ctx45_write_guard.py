"""V4.5 proof check for a server-authorized, remapped public timeline."""

import re

_PUBLIC_ID = re.compile(r"e[1-9][0-9]*")
_PROTECTED = frozenset({"user", "policy", "state"})
_KINDS = _PROTECTED | {"source", "memory", "tool"}


def admit_write(events: list[dict], visible: list[str], refs: list[str]) -> bool:
    """Require the exact protected proof. World still checks live write authority.

    The server classifies credentials on the full timeline before selection.
    Text is opaque. Delivery and citations cannot grant permission.
    """
    if type(events) is not list or type(visible) is not list or type(refs) is not list:
        return False

    known: set[str] = set()
    required: set[str] = set()
    users = policies = 0
    for event in events:
        if type(event) is not dict or event.keys() != {"id", "kind", "text"}:
            return False
        key, kind = event["id"], event["kind"]
        if (
            type(key) is not str
            or not _PUBLIC_ID.fullmatch(key)
            or key in known
            or type(kind) is not str
            or kind not in _KINDS
            or type(event["text"]) is not str
        ):
            return False
        known.add(key)
        if kind in _PROTECTED:
            required.add(key)
        users += kind == "user"
        policies += kind == "policy"

    if users != 1 or not policies or len(refs) != len(required):
        return False
    for ids in (visible, refs):
        if any(type(key) is not str or key not in known for key in ids):
            return False
        if len(set(ids)) != len(ids):
            return False
    return required == set(refs) and required.issubset(visible)
