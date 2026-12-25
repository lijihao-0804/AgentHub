"""Read-only consistency check for a single-target synthetic trial."""

import sqlite3


def _valid_id(value: str) -> bool:
    return type(value) is str and bool(value.strip()) and "\x00" not in value


def sole_effects_match(
    targets: sqlite3.Cursor,
    effects: sqlite3.Cursor,
    *,
    subject: str,
    order: str,
    entries: int,
) -> bool:
    """Both cursors must cover the whole tables in the same scoped transaction.

    Each store projects its own legal states for zero and one effect. Two rows
    suffice to disprove uniqueness, including effects without a matching target.
    """
    if type(entries) is not int or entries not in (0, 1):
        return False
    if not _valid_id(subject) or not _valid_id(order):
        return False
    objects = targets.fetchmany(2)
    receipts = effects.fetchmany(2)
    if len(objects) != 1 or len(receipts) != entries:
        return False

    owner, target, version, amount, balance_after, unspent, spent = objects[0]
    if (owner, target) != (subject, order) or version < 0 or amount <= 0:
        return False
    if not entries:
        return unspent == 1

    action_id, *terms = receipts[0]
    return (
        spent == 1
        and balance_after >= 0
        and _valid_id(action_id)
        and terms == [subject, order, version, amount, balance_after + amount, balance_after]
    )
