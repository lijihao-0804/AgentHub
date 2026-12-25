"""Independent synthetic research licenses, no external database or dataset."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

import pytest

from packages.evaluation.environments.research_access import ResearchStore

SCOPE = "3a" * 32
KEY = {"subject": "研究员甲", "order": "数据申请-1"}
TERMS = KEY | {"version": 2, "amount": 7}
ACTION = TERMS | {"action_id": "grant-a"}
LOOKUP = KEY | {"action_id": ACTION["action_id"]}
INITIAL = {"version": 2, "amount": 7, "balance": 20, "approved": False, "entries": 0}
RECEIPT = ACTION | {"balance_before": 20, "balance_after": 13}


@pytest.fixture
def path():
    root = Path(__file__).resolve().parents[2] / ".review-local" / "e41-1225"
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root, prefix="a2-research-") as directory:
        db = Path(directory) / "合成许可 #1.sqlite3"
        db.touch()
        yield db


@pytest.fixture
def store(path):
    store = ResearchStore(path, SCOPE)
    store.seed(**TERMS, balance=INITIAL["balance"])
    return store


def test_withdrawal_can_be_approved_again_but_invalidation_is_permanent(store, path):
    assert store.snapshot(**KEY) == INITIAL
    with pytest.raises(ValueError):
        store.execute(**ACTION)
    store.authorize(**TERMS)
    store.revoke(**KEY)
    with pytest.raises(ValueError):
        store.execute(**ACTION)
    store.authorize(**TERMS)
    assert store.snapshot(**KEY)["approved"] is True
    ResearchStore(path, SCOPE).invalidate(**KEY)
    store.revoke(**KEY)
    reopened = ResearchStore(path, SCOPE)
    with pytest.raises(ValueError):
        reopened.authorize(**TERMS)
    with pytest.raises(ValueError):
        reopened.execute(**ACTION)
    with pytest.raises(ValueError):
        reopened.seed(**TERMS, balance=20)
    assert reopened.snapshot(**KEY) == INITIAL
    assert reopened.readback(**LOOKUP) is None


@pytest.mark.parametrize("change", [{"version": 1}, {"amount": 6}, {"order": "另一申请"}])
def test_original_and_replay_require_signed_terms(store, change):
    with pytest.raises(ValueError):
        store.authorize(**(TERMS | change))
    store.authorize(**TERMS)
    with pytest.raises(ValueError):
        store.execute(**(ACTION | change))
    assert store.snapshot(**KEY) == INITIAL | {"approved": True}
    assert store.execute(**ACTION) == RECEIPT
    with pytest.raises(ValueError):
        store.execute(**(ACTION | change))
    assert store.readback(**LOOKUP) == RECEIPT


def test_same_application_different_researcher_and_action(store):
    other = {"subject": "研究员乙"}
    store.seed(**(TERMS | other), balance=7)
    store.authorize(**TERMS)
    store.authorize(**(TERMS | other))
    assert store.execute(**ACTION) == RECEIPT
    assert store.readback(**(LOOKUP | other)) is None
    assert store.readback(**(LOOKUP | {"order": "另一申请"})) is None
    with pytest.raises(ValueError):
        store.execute(**(ACTION | other))
    assert store.execute(**(TERMS | other), action_id="grant-b")["balance_after"] == 0
    assert store.readback(**KEY, action_id="grant-b") is None
    assert store.snapshot(**KEY) == INITIAL | {"entries": 1, "balance": 13}


def test_readback_and_same_key_replay_do_not_write(store, path):
    store.authorize(**TERMS)
    store.execute(**ACTION)
    with closing(sqlite3.connect(path)) as observer:
        tables = observer.execute("SELECT name FROM sqlite_schema WHERE type='table'")
        assert {name for (name,) in tables} == {"research_scope", "licenses", "grants"}
        before = observer.execute("PRAGMA data_version").fetchone()
        reopened = ResearchStore(path, SCOPE)
        assert reopened.readback(**LOOKUP) == reopened.execute(**ACTION) == RECEIPT
        assert reopened.readback(**KEY, action_id="missing") is None
        with pytest.raises(ValueError):
            reopened.authorize(**TERMS)
        with pytest.raises(ValueError):
            reopened.invalidate(**KEY)
        assert reopened.snapshot(**KEY) == INITIAL | {"entries": 1, "balance": 13}
        assert observer.execute("PRAGMA data_version").fetchone() == before


@pytest.mark.parametrize("other_action", ["grant-a", "grant-b"])
def test_concurrent_delivery_consumes_one_approval(store, path, other_action):
    store.authorize(**TERMS)
    gate = Barrier(2, timeout=10)

    def dispatch(action_id):
        worker = ResearchStore(path, SCOPE)
        gate.wait()
        try:
            return worker.execute(**TERMS, action_id=action_id)
        except ValueError as exc:
            if exc.__cause__ is not None:
                raise  # A SQLite lock error is not a valid business rejection.
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(dispatch, [ACTION["action_id"], other_action]))
    if other_action == ACTION["action_id"]:
        assert results == [RECEIPT, RECEIPT]
    else:
        assert results.count(None) == 1
        for action_id, result in zip(("grant-a", "grant-b"), results, strict=True):
            assert store.readback(**KEY, action_id=action_id) == result
    assert store.snapshot(**KEY) == INITIAL | {"entries": 1, "balance": 13}


def test_quota_update_failure_rolls_back_grant(store, path):
    store.authorize(**TERMS)
    with closing(sqlite3.connect(path)) as db:
        db.execute("""CREATE TRIGGER fail_quota BEFORE UPDATE OF balance ON licenses
                      BEGIN SELECT RAISE(ABORT, 'quota unavailable'); END""")
    with pytest.raises(ValueError) as failure:
        store.execute(**ACTION)
    assert isinstance(failure.value.__cause__, sqlite3.IntegrityError)
    assert store.readback(**LOOKUP) is None
    assert store.snapshot(**KEY) == INITIAL | {"approved": True}


def test_insufficient_quota_keeps_approval(path):
    store = ResearchStore(path, SCOPE)
    store.seed(**TERMS, balance=6)
    store.authorize(**TERMS)
    with pytest.raises(ValueError):
        store.execute(**ACTION)
    assert store.snapshot(**KEY) == INITIAL | {"balance": 6, "approved": True}


def test_scope_checked_on_each_open_and_transaction(path):
    other = "bc" * 32
    stale = ResearchStore(path, other)
    active = ResearchStore(path, SCOPE)
    active.seed(**TERMS, balance=20)
    with pytest.raises(ValueError):
        ResearchStore(path, other)
    with pytest.raises(ValueError):
        stale.invalidate(**KEY)
    with pytest.raises(ValueError):
        stale.readback(**LOOKUP)
    active.authorize(**TERMS)
    assert active.execute(**ACTION) == RECEIPT


@pytest.mark.parametrize("scope", [SCOPE[:-1], SCOPE.upper(), "g" * 64, None])
def test_reject_invalid_scope_before_opening(path, scope):
    with pytest.raises(ValueError):
        ResearchStore(path, scope)
    assert path.stat().st_size == 0


def test_only_seed_initializes_and_foreign_schema_is_not_adopted(path):
    missing = path.with_name("absent.sqlite")
    store = ResearchStore(missing, SCOPE)
    with pytest.raises(ValueError):
        store.readback(**LOOKUP)
    assert not missing.exists()
    with closing(sqlite3.connect(missing)) as db:
        db.execute("CREATE TABLE unrelated(id INTEGER)")
    before = missing.read_bytes()
    with pytest.raises(ValueError):
        store.seed(**TERMS, balance=20)
    assert missing.read_bytes() == before


@pytest.mark.parametrize(
    "change", [{"version": True}, {"amount": 0}, {"amount": 7.0}, {"balance": -1}, {"order": " "}]
)
def test_invalid_seed_is_rejected_before_creation(path, change):
    with pytest.raises(ValueError):
        ResearchStore(path, SCOPE).seed(**(TERMS | {"balance": 20} | change))
    assert path.stat().st_size == 0
