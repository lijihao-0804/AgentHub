"""Read-only reconciliation of a frozen evaluation schedule and its dispatch ledger."""

import re
from collections.abc import Mapping, Sequence
from typing import TypedDict

_Row = Mapping[str, object]
_IDENTITY = {"plan_id", "database_id", "version", "slot", "execution_key", "request_hash"}
_LEDGER = _IDENTITY | {"state", "result_hash", "saved_hash"}
_STATES = ("UNSENT", "RESERVED", "DISPATCHED", "METERING_FAILED", "METERED")


class RecoveryPlan(TypedDict):
    by_slot: list[str]
    dispatchable: list[int]


def _identifier(value: object) -> bool:
    return type(value) is str and bool(value) and value == value.strip() and value.isprintable()


def _digest(value: object) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _index(rows: Sequence[_Row], binding: _Row, *, ledger: bool) -> dict[int, _Row]:
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes, bytearray)):
        raise ValueError("Expected a sequence of recovery rows")
    indexed: dict[int, _Row] = {}
    keys = set()
    for row in rows:
        if not isinstance(row, Mapping) or row.keys() - (_LEDGER if ledger else _IDENTITY):
            raise ValueError("Invalid recovery row")
        if any(type(row.get(k)) is not type(v) or row[k] != v for k, v in binding.items()):
            raise ValueError("Recovery binding mismatch")
        slot, key = row.get("slot"), row.get("execution_key")
        if (
            type(slot) is not int
            or slot < 0
            or slot in indexed
            or not _identifier(key)
            or key in keys
            or not _digest(row.get("request_hash"))
        ):
            raise ValueError("Invalid or duplicate recovery identity")
        indexed[slot] = row
        keys.add(key)
    return indexed


def _classify(row: _Row) -> str:
    state = row.get("state")
    expected, saved = row.get("result_hash"), row.get("saved_hash")
    if type(state) is not str or state not in _STATES:
        raise ValueError("Invalid dispatch state")
    if any(value is not None and not _digest(value) for value in (expected, saved)):
        raise ValueError("Invalid result digest")
    if state != "METERED":
        return state if expected is None and saved is None else "CONFLICT"
    if expected is None:
        return "CONFLICT"
    if saved is None:
        return "RESULT_MISSING"
    return "COMPLETE" if expected == saved else "CONFLICT"


def plan_recovery(
    plan: Sequence[_Row],
    ledger: Sequence[_Row],
    *,
    plan_id: str,
    database_id: str,
    version: int = 1,
) -> RecoveryPlan:
    """Index both snapshots by zero-based slot. COMPLETE means persisted, not passed.

    Authenticate the full plan and current ledger independently before calling.
    Pin plan_id and database_id outside the rows. Bind request_hash to the frozen
    request including its versions, and recompute saved_hash from the actual result.
    A stale UNSENT snapshot cannot be detected here. Atomically claim each returned
    slot against the live ledger before I/O and never reset a claim after timeout.

    Missing rows, reservations and dispatches all require reconciliation. Only an
    explicit UNSENT row is eligible. A digest conflict freezes the entire batch.
    """
    if not _identifier(plan_id) or not _identifier(database_id):
        raise ValueError("Invalid recovery binding")
    if type(version) is not int or version != 1:
        raise ValueError("Unsupported recovery version")
    binding = {"plan_id": plan_id, "database_id": database_id, "version": version}
    frozen = _index(plan, binding, ledger=False)
    if not frozen or frozen.keys() != set(range(len(frozen))):
        raise ValueError("Invalid frozen slot range")
    actual = _index(ledger, binding, ledger=True)
    by_slot = ["LEDGER_MISSING"] * len(frozen)
    for slot, row in actual.items():
        if slot not in frozen or any(row[k] != v for k, v in frozen[slot].items()):
            raise ValueError("Unplanned or mismatched dispatch")
        by_slot[slot] = _classify(row)
    dispatchable = (
        []
        if "CONFLICT" in by_slot
        else [slot for slot, state in enumerate(by_slot) if state == "UNSENT"]
    )
    return {"by_slot": by_slot, "dispatchable": dispatchable}
