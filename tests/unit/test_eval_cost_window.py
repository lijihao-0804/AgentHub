import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace

import pytest

from scripts.eval_cost_window import CostWindow, Tariff

RATE = Tariff("test", 2, 8, 1200, 100, 100, "b" * 64)


def reserve(w, key):
    w.reserve(key, model="test", input_limit=100, output_limit=100)


@pytest.fixture
def allowance(tmp_path):
    w = CostWindow(tmp_path / "batch.sqlite", RATE)
    w.initialize()
    return w


def test_only_consistent_metering_frees_headroom(allowance):
    w = allowance
    reserve(w, "call")
    assert w.audit().pending == 1000
    with pytest.raises(RuntimeError):
        reserve(w, "over")
    assert w.settle("call", input_tokens=3, output_tokens=4) == 38
    b = w.audit()
    assert (b.metered, b.available, b.completed_calls, b.pending) == (38, 962, 1, 0)
    with pytest.raises(ValueError):
        w.settle("call", input_tokens=1, output_tokens=2)
    with pytest.raises(ValueError):
        w.mark_unknown("call")
    with pytest.raises(sqlite3.IntegrityError):
        w.reserve("call", model="test", input_limit=5, output_limit=5)
    assert w.audit() == b
    w.reserve("second", model="test", input_limit=81, output_limit=100)
    assert w.audit().available == 0


@pytest.mark.parametrize("bad", [None, -1, 0, True, 1.5, 101, 10**34])
def test_ambiguous_usage_cannot_be_recredited(allowance, bad):
    w = allowance
    reserve(w, "lost")
    with pytest.raises(ValueError):
        w.settle("lost", input_tokens=bad, output_tokens=2)
    with pytest.raises(ValueError):
        w.settle("lost", input_tokens=2, output_tokens=bad)
    assert w.audit().pending == 1000
    w.mark_unknown("lost")
    assert w.audit().unknown == 1000
    with pytest.raises(ValueError):
        w.settle("lost", input_tokens=1, output_tokens=1)
    with pytest.raises(RuntimeError):
        reserve(w, "another")
    assert w.audit().available == 0


def test_concurrent_writers_share_the_cap(allowance):
    def run(n):
        try:
            reserve(allowance, str(n))
        except RuntimeError as e:
            assert "allowance" in str(e)
            return 0
        return 1

    with ThreadPoolExecutor(max_workers=8) as executor:
        assert sum(executor.map(run, range(16))) == 1
    assert allowance.audit().pending_calls == 1


def test_resume_fences_tariff_and_opening_ledger(tmp_path, allowance):
    path = tmp_path / "batch.sqlite"
    with pytest.raises(FileExistsError):
        allowance.initialize()
    with pytest.raises(ValueError):
        allowance.reserve("bad", model="other", input_limit=1, output_limit=1)
    reserve(allowance, "call")
    for kwargs in (dict(opening=0), dict(input_rate=1), dict(evidence="a" * 64), dict(margin=0)):
        with pytest.raises(RuntimeError):
            CostWindow(path, replace(RATE, **kwargs)).audit()
    w = CostWindow(path, RATE)
    assert w.audit().available == 0
    with pytest.raises(sqlite3.OperationalError):
        CostWindow(tmp_path / "missing.sqlite", RATE).audit()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE balance SET used=0")
    with pytest.raises(RuntimeError):
        w.audit()
    with pytest.raises(RuntimeError):
        w.settle("call", input_tokens=2, output_tokens=1)


@pytest.mark.parametrize(
    "kw",
    [
        dict(margin=-1),
        dict(total=True),
        dict(output_rate=0),
        dict(model=" "),
        dict(opening=1101),
        dict(evidence="wrong"),
    ],
)
def test_policy_boundaries(kw):
    with pytest.raises(ValueError):
        replace(RATE, **kw)
