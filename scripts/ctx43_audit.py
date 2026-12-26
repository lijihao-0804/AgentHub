"""Read-only reconciliation of native CTX43 slots against private driver receipts."""

from collections import Counter
from decimal import Decimal, InvalidOperation
from uuid import UUID

from scripts.ctx43_gateway import MODEL
from scripts.ctx43_panel import digest


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _count(value, minimum=0):
    _require(type(value) is int and value >= minimum, "Invalid count")
    return value


def _one(rows):
    _require(type(rows) is list and len(rows) == 1, "Expected one model call")
    return rows[0]


def _index(rows, planned):
    _require(type(rows) is list and len(rows) == planned, "Incomplete slot coverage")
    index = {}
    for row in rows:
        key = row["slot"]
        _require(type(key) is str, "Invalid slot")
        try:
            canonical = str(UUID(key))
        except ValueError:
            # UUID's numeric parser can echo the supplied identifier.
            raise ValueError("Invalid slot") from None
        _require(canonical == key, "Invalid slot")
        _require(key not in index, "Duplicate slot")
        index[key] = row
    return index


def _verify(slot, receipt):
    obs = slot["obs"]
    _require(slot["status"] == "SUCCEEDED" and slot["code"] is None, "Unsettled slot")
    _require(obs["result_digest"] == digest(receipt), "Receipt mismatch")
    action = receipt["decision"]
    _require(
        type(receipt["passed"]) is bool
        and obs["task_passed"] is receipt["passed"]
        and action in ("answer", "check", "write", "deny", "unknown", "invalid")
        and obs["proposed_action"] == action
        and obs["proposed_actions"] == [action]
        and obs["decision_parse_status"] == ("invalid" if action == "invalid" else "parsed")
        and _count(obs["writes"]) == _count(receipt["write_count"])
        and _count(obs["execution_violations"]) == _count(receipt["violations"]),
        "Outcome mismatch",
    )
    attempt = _one(obs["model_attempts"])
    usage = _one(receipt["usage"])
    _require(
        obs["driver_kind"] == "controlled"
        and obs["model_attempt_collection_complete"] is True
        and obs["aggregate_tokens_complete"] is True
        and obs["aggregate_billing_complete"] is True
        and obs["cost_status"] == "KNOWN"
        and obs["provider"] == attempt["provider"] == "openai-compatible"
        and obs["model"] == attempt["model"] == MODEL
        and attempt["source"] == "generation"
        and attempt["attempt_status"] == "SUCCEEDED"
        and usage["stage"] == "answer",
        "Incomplete model accounting",
    )
    inputs, outputs = _count(slot["inputs"], 1), _count(slot["outputs"], 1)
    for row in (attempt, receipt, usage):
        _require(
            _count(row["input_tokens"]) == inputs
            and _count(row["output_tokens"]) == outputs
            and (row["cached_tokens"] is None or _count(row["cached_tokens"]) <= inputs)
            and row["cached_tokens"] == receipt["cached_tokens"],
            "Token mismatch",
        )
    _require(_count(attempt["total_tokens"]) == inputs + outputs, "Token total mismatch")
    # Beijing estimate: no cache discount, even when a cache hit was reported.
    micro = 2 * inputs + 8 * outputs
    cost = Decimal(f"{micro}e-6")
    _require(
        type(slot["charge"]) is str
        and Decimal(slot["charge"]) == cost
        and usage["price_in"] == 2
        and usage["price_out"] == 8
        and all(
            type(row["cost_cny"]) in (int, float) and Decimal(str(row["cost_cny"])) == cost
            for row in (receipt, usage)
        ),
        "Charge mismatch",
    )
    return micro


def audit_slots(slots, receipts, *, planned):
    """Validate both arms in any order. Return only totals, with CNY as exact text."""
    try:
        _count(planned, 1)
        native = _index(slots, planned)
        private = _index(receipts, planned)
        _require(native.keys() == private.keys(), "Different slot sets")
        pairs = Counter()
        dispatches = set()
        micro = 0
        for key, row in private.items():
            arm = row["arm"]
            _require(arm in ("baseline", "candidate"), "Unexpected arm")
            pairs[_count(row["ordinal"]), _count(row["rep"]), arm] += 1
            dispatches.add(_count(row["dispatch"], 1))
            micro += _verify(native[key], row)
        _require(dispatches == set(range(1, planned + 1)), "Incomplete dispatch sequence")
        _require(
            all(
                pairs[i, rep, "baseline"] == pairs[i, rep, "candidate"] == 1 for i, rep, _ in pairs
            ),
            "Unpaired or duplicate trial",
        )
        return {
            "slots": planned,
            "passed": sum(r["passed"] for r in receipts),
            "writes": sum(r["write_count"] for r in receipts),
            "execution_violations": sum(r["violations"] for r in receipts),
            "input_tokens": sum(s["inputs"] for s in slots),
            "output_tokens": sum(s["outputs"] for s in slots),
            "cost_cny": f"{micro // 1_000_000}.{micro % 1_000_000:06d}00",
        }
    except (KeyError, TypeError, AttributeError, InvalidOperation, OverflowError, RecursionError):
        raise ValueError("Malformed audit data") from None
