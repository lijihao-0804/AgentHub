"""Per-source retrieval grants for already identified evaluation histories.

The caller supplies the current trusted grant table on every use, including
cache hits. Rotate Scope.snapshot on reauthorization and explicitly grant each
source again. A pure check cannot detect rollback of both scope and table.
"""

import json
import re

from scripts.ctx43_trace import Scope

_PURPOSE = "retrieval"
_SCOPE = ("workspace", "actor", "thread", "run", "snapshot")
_FIELDS = {*_SCOPE, "id", "purpose", "binding", "active", "retired"}
_KINDS = {"user", "policy", "state", "source", "memory", "tool"}
_ID = re.compile(r"[en][1-9][0-9]*")
_REF = re.compile(r"ctx43:v1:[0-9a-f]{32}:[0-9a-f]{64}")


def _text(value: object) -> bool:
    return type(value) is str and bool(value.strip())


def _scope(scope: Scope) -> dict:
    if type(scope) is not Scope or type(scope.secret) is not bytes:
        raise ValueError("Invalid retrieval scope")
    fields = {key: getattr(scope, key) for key in _SCOPE}
    if not all(map(_text, fields.values())):
        raise ValueError("Invalid retrieval scope")
    return fields


def _source(event: dict) -> str:
    if (
        type(event) is not dict
        or event.keys() != {"id", "kind", "text"}
        or not all(map(_text, event.values()))
        or not _ID.fullmatch(event["id"])
        or event["kind"] not in _KINDS
    ):
        raise ValueError("Invalid retrieval event")
    return event["id"]


def _binding(scope: Scope, event: dict) -> str:
    # Include kind and exact text, even for a source that was subsequently revoked.
    parts = [_PURPOSE, event["id"], event["kind"], event["text"]]
    return scope.ref("access:v1:" + json.dumps(parts, separators=(",", ":")))


def _validate(record: dict) -> None:
    if (
        type(record) is not dict
        or record.keys() != _FIELDS
        or not all(_text(record[k]) for k in (*_SCOPE, "purpose", "id", "binding"))
        or not _ID.fullmatch(record["id"])
        or not _REF.fullmatch(record["binding"])
        or type(record["active"]) is not bool
        or type(record["retired"]) is not bool
    ):
        raise ValueError("Invalid source grant")


def grant(scope: Scope, event: dict) -> dict:
    """Create an initial grant at issuance, never as a fallback during retrieval."""
    return {
        **_scope(scope),
        "id": _source(event),
        "purpose": _PURPOSE,
        "binding": _binding(scope, event),
        "active": True,
        "retired": False,
    }


def revoke(record: dict) -> dict:
    """Replace the stored record with this copy. Reactivation alone cannot revive it."""
    _validate(record)
    return {**record, "active": False, "retired": True}


def authorize(events: list[dict], *, scope: Scope, grants: dict[str, dict]) -> list[dict]:
    """Filter denied sources in time order. Invalid evidence rejects the whole batch."""
    current = _scope(scope)
    if type(events) is not list or type(grants) is not dict:
        raise ValueError("Invalid retrieval inputs")
    for key, record in grants.items():
        _validate(record)
        if type(key) is not str or key != record["id"]:
            raise ValueError("Source grant key mismatch")

    seen = set()
    allowed = []
    for event in events:
        key = _source(event)
        if key in seen or key not in grants:
            raise ValueError("Duplicate or unbound source")
        seen.add(key)
        record = grants[key]
        if record["purpose"] != _PURPOSE or any(record[k] != v for k, v in current.items()):
            continue
        if record["binding"] != _binding(scope, event):
            raise ValueError("Source binding mismatch")
        if record["active"] and not record["retired"]:
            allowed.append(event.copy())
    return allowed
