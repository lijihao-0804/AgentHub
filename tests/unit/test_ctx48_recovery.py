"""Offline accounting checks using synthetic calls only."""

import sqlite3
from copy import deepcopy

import pytest
from scripts.ctx48_recovery import analyze

from scripts.eval4_gateway import EvaluationLedger, _request_hash

KEYS = [_request_hash(f"synthetic-{n}") for n in range(6)]


def _attempt(i=0, **changes):
    row = dict(request_hash=KEYS[i], status="SETTLED_ESTIMATE", input_tokens=15, output_tokens=8)
    return {**row, **changes}


def _receipt(i=0, **changes):
    return {"request_hash": KEYS[i], "passed": True, "limited": False, **changes}


def _reserved(**changes):
    row = _attempt(status="RESERVED_OR_UNKNOWN", input_tokens=None, output_tokens=None)
    return {**row, **changes}


def test_reopen_short_ledger_and_reconcile_in_any_order(tmp_path):
    # Simulate a process exit between reserve/settle and settle/receipt.
    with EvaluationLedger(tmp_path, short_context=True) as ledger:
        for n in range(1, 6):
            request = f"synthetic-{n}"
            ledger.reserve(request, input_bytes=75, max_tokens=160)
            if n != 1:
                ledger.settle(request, input_tokens=8032, output_tokens=160 if n == 3 else 1)

    db = sqlite3.connect((tmp_path / "eval4.sqlite3").as_uri() + "?mode=ro", uri=True)
    try:
        db.row_factory = sqlite3.Row
        attempts = [
            dict(row)
            for row in db.execute(
                "SELECT request_hash,status,input_tokens,output_tokens "
                "FROM attempts ORDER BY rowid DESC"
            )
        ]
    finally:
        db.close()
    receipts = [_receipt(4), _receipt(3, passed=False, limited=True), _receipt(5, passed=False)]
    args = (KEYS.copy(), attempts, receipts)
    original = deepcopy(args)
    expected = dict(
        planned=6,
        unreserved=1,
        reserved_or_unknown=1,
        settled_without_receipt=1,
        limited=1,
        passed=1,
        failed=1,
        complete=False,
        lower=1 / 6,
        upper=4 / 6,
    )
    assert analyze(*args) == expected
    assert args == original
    assert analyze(KEYS[::-1], attempts[::-1], receipts[::-1]) == expected
    with EvaluationLedger(tmp_path, short_context=True) as ledger:
        assert ledger.occupied() == 5


def test_known_failures_close_the_bounds():
    result = analyze(
        KEYS[:3],
        [_attempt(0), _attempt(1, output_tokens=160), _attempt(2)],
        [_receipt(2, passed=False), _receipt(0), _receipt(1, passed=False, limited=True)],
    )
    assert result["complete"] is True
    assert result["lower"] == result["upper"] == 1 / 3
    assert result["passed"] == result["limited"] == result["failed"] == 1


@pytest.mark.parametrize(
    "attempts,field",
    [
        ([], "unreserved"),
        ([_reserved()], "reserved_or_unknown"),
        ([_attempt()], "settled_without_receipt"),
    ],
)
def test_no_receipts_do_not_imply_dispatch_or_failure(attempts, field):
    result = analyze(KEYS[:1], attempts, [])
    assert result[field] == 1
    assert not result["complete"]
    assert (result["lower"], result["upper"]) == (0, 1)
    assert result["passed"] == result["failed"] == result["limited"] == 0


@pytest.mark.parametrize(
    "planned",
    [
        [],
        None,
        tuple(KEYS),
        KEYS[:1] * 2,
        [None],
        [True],
        [[]],
        ["a" * 63],
        ["b" * 65],
        ["C" * 64],
        ["f" * 64 + "\n"],
        ["g" * 64],
        ["０" * 64],
    ],
)
def test_invalid_plan(planned):
    with pytest.raises(ValueError):
        analyze(planned, [], [])


@pytest.mark.parametrize(
    "attempts,receipts",
    [
        ([_attempt(4)], []),
        ([_attempt(), _attempt()], []),
        ([_reserved(), _attempt()], []),
        ([_attempt(), _attempt(1)], [_receipt(), _receipt(passed=False)]),
        ([], [_receipt()]),
        ([_reserved()], [_receipt()]),
        ([_attempt()], [_receipt(1)]),
        ([_reserved(), _attempt(1)], [_receipt(0)]),
        ([_attempt()], [_receipt(4)]),
        ([_attempt()], [_receipt(limited=True)]),
        ([_attempt(status="SETTLED")], []),
        ([_attempt(status=None)], []),
        ([_reserved(input_tokens=1)], []),
        ([_reserved(output_tokens=0)], []),
        ([_reserved(output_tokens=False)], []),
        ([_attempt(request_hash=[])], []),
        ([_attempt()], [_receipt(request_hash=KEYS[0].upper())]),
        ([_attempt(text="private")], []),
        ([_attempt()], [_receipt(detail="private")]),
        ([{}], []),
        ([_attempt()], [None]),
        (None, []),
        ([], {}),
    ],
)
def test_reject_unlinked_or_malformed_rows_without_payload(attempts, receipts):
    with pytest.raises(ValueError, match="^Inconsistent evaluation accounting$"):
        analyze(KEYS[:2], attempts, receipts)


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens"])
@pytest.mark.parametrize("bad", [True, False, None, 0, -1, 1.0, "1", 10**40])
def test_strict_metering(field, bad):
    with pytest.raises(ValueError):
        analyze(KEYS[:1], [_attempt(**{field: bad})], [])


@pytest.mark.parametrize("change", [dict(input_tokens=8193), dict(output_tokens=161)])
def test_short_limits(change):
    with pytest.raises(ValueError):
        analyze(KEYS[:1], [_attempt(**change)], [])


@pytest.mark.parametrize(
    "options,cap,reserve",
    [
        ({}, 8032, 160),
        (dict(window=1536, reserve=160), 1376, 160),
        (dict(window=4096, reserve=160), 3936, 160),
        (dict(window=4096, reserve=64), 4032, 64),
    ],
)
def test_reserved_window_boundaries(options, cap, reserve):
    row = _attempt(input_tokens=cap, output_tokens=reserve)
    assert analyze(KEYS[:1], [row], [_receipt()], **options)["complete"]
    for bad in (
        _attempt(input_tokens=cap + 1, output_tokens=1),
        _attempt(input_tokens=1, output_tokens=reserve + 1),
    ):
        with pytest.raises(ValueError):
            analyze(KEYS[:1], [bad], [], **options)


@pytest.mark.parametrize(
    "options",
    [
        dict(window=True, reserve=1),
        dict(window=1536.0),
        dict(window="4096"),
        dict(window=None),
        dict(window=8193),
        dict(window=0),
        dict(window=160),
        dict(window=63, reserve=64),
        dict(reserve=0),
        dict(reserve=-1),
        dict(reserve=161),
        dict(reserve=True),
        dict(reserve=160.0),
        dict(reserve="160"),
        dict(reserve=None),
    ],
)
def test_invalid_limits_even_before_reservation(options):
    with pytest.raises(ValueError):
        analyze(KEYS[:1], [], [], **options)


def test_limits_are_keyword_only():
    with pytest.raises(TypeError):
        analyze(KEYS[:1], [], [], 1536, 160)


@pytest.mark.parametrize("field", ["passed", "limited"])
@pytest.mark.parametrize("bad", [None, 0, 1, "false", []])
def test_receipt_flags_are_boolean(field, bad):
    with pytest.raises(ValueError):
        analyze(KEYS[:1], [_attempt()], [_receipt(**{field: bad})])
