import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from uuid import UUID

import pytest

from packages.evaluation.environments.refund_store import RefundStore
from packages.evaluation.environments.trial_scope import trial_database, trial_scope
from packages.evaluation.interactive_lifecycle import CaseExecutionIdentity

IDENTITY = CaseExecutionIdentity(*(UUID(int=i) for i in range(1, 6)), 0, "worker", 1)
EXPERIMENT = UUID(int=6)
ENVIRONMENT = "refund_synthetic"
TARGET = {"subject": "synthetic", "order": "trial"}
TERMS = dict(TARGET, version=1, amount=25)


def _scope(identity=IDENTITY, experiment=EXPERIMENT, environment=ENVIRONMENT):
    return trial_scope(identity, experiment_id=experiment, environment_ref=environment)


def test_scope_v1_survives_lease_transfer_and_separates_all_dimensions():
    original = _scope()
    assert original == "d66c40828a664fa6ed2fec09177648ff91e4af977bb8d742deee951f9b79b00d"
    assert _scope(replace(IDENTITY, owner="recovered", generation=2)) == original
    other = UUID(int=7)
    scopes = {
        original,
        _scope(experiment=other),
        _scope(environment="education_synthetic"),
        _scope(replace(IDENTITY, repetition_index=1)),
    }
    for field in ("workspace_id", "run_id", "case_id", "variant_id", "item_id"):
        scopes.add(_scope(replace(IDENTITY, **{field: other})))
    assert len(scopes) == 9


@pytest.mark.parametrize("value", [None, "", " refund", "../db", "db/path", "file:db", "a" * 65])
def test_invalid_environment(value):
    with pytest.raises(ValueError):
        _scope(environment=value)


def test_identity_and_experiment_are_typed():
    with pytest.raises(TypeError):
        _scope(identity=object())
    with pytest.raises(TypeError):
        _scope(experiment=str(EXPERIMENT))


@pytest.mark.parametrize(
    "value", [None, "", "../db", "A" * 64, "x" * 64, "a" * 63, "a" * 64 + "\n"]
)
def test_invalid_scope_never_creates_root(tmp_path, value):
    root = tmp_path / "private"
    with pytest.raises(ValueError):
        trial_database(root, value)
    assert not root.exists()


def test_only_local_absolute_private_directory(tmp_path):
    file = tmp_path / "file"
    file.touch()
    for root in (str(tmp_path), Path("relative"), Path(tmp_path.anchor), tmp_path / "..", file):
        with pytest.raises(ValueError):
            trial_database(root, _scope())
    if os.name == "nt":
        with pytest.raises(ValueError):
            trial_database(Path("//host/share/private"), _scope())
    else:
        public = tmp_path / "public"
        public.mkdir()
        public.chmod(0o755)
        with pytest.raises(ValueError):
            trial_database(public, _scope())


@contextmanager
def _link_fixture():
    """Restricted Windows jobs may prohibit creating even a local test link."""
    try:
        yield
    except PermissionError as exc:
        if getattr(exc, "winerror", None) == 5:
            pytest.skip("Windows denied link creation in the test directory")
        raise


def test_linked_root_and_ancestor_rejected_before_any_write(tmp_path):
    target, alias = tmp_path / "target", tmp_path / "alias"
    target.mkdir(mode=0o700)
    if os.name == "nt":
        import _winapi

        with _link_fixture():
            _winapi.CreateJunction(str(target), str(alias))
    else:
        alias.symlink_to(target, target_is_directory=True)
    for root in (alias, alias / "nested"):
        with pytest.raises(ValueError):
            trial_database(root, _scope())
    assert not list(target.iterdir())


@pytest.mark.parametrize("suffix", ["", "-journal", "-wal", "-shm"])
def test_hard_links_rejected_even_for_empty_files(tmp_path, suffix):
    path = trial_database(tmp_path, _scope())
    if not suffix:
        path.unlink()
    outside = tmp_path / "unrelated"
    outside.touch(mode=0o600)
    with _link_fixture():
        path.with_name(path.name + suffix).hardlink_to(outside)
    with pytest.raises(ValueError):
        trial_database(tmp_path, _scope())
    assert outside.stat().st_size == 0


def test_concurrent_creation_leaves_an_empty_file_for_the_store(tmp_path):
    root = tmp_path / "new private root"
    start = Barrier(8)

    def create(_):
        start.wait(timeout=5)
        return trial_database(root, _scope())

    with ThreadPoolExecutor(max_workers=start.parties) as pool:
        paths = set(pool.map(create, range(start.parties)))
    (path,) = paths
    assert path.parent == root and path.stat().st_size == 0
    if os.name == "posix":
        assert root.stat().st_mode & 0o077 == path.stat().st_mode & 0o077 == 0
    RefundStore(path, _scope()).seed(**TERMS, balance=100)
    assert trial_database(root, _scope()) == path


def test_refund_recovery_and_renamed_cross_workspace_database(tmp_path):
    scope = _scope()
    path = trial_database(tmp_path, scope)
    store = RefundStore(path, scope)
    store.seed(**TERMS, balance=100)
    store.authorize(**TERMS)
    receipt = store.execute(action_id="once", **TERMS)
    before = path.read_bytes()
    recovered = _scope(replace(IDENTITY, owner="new", generation=3))
    reopened = RefundStore(trial_database(tmp_path, recovered), recovered)
    assert reopened.readback(**TARGET, action_id="once") == receipt
    assert reopened.snapshot(**TARGET)["entries"] == 1
    assert path.read_bytes() == before

    other = _scope(replace(IDENTITY, workspace_id=UUID(int=8)))
    other_path = trial_database(tmp_path, other)
    assert other_path != path and other_path.stat().st_size == 0
    path.replace(other_path)
    with pytest.raises(ValueError):
        trial_database(tmp_path, other)
    with pytest.raises(ValueError):
        RefundStore(other_path, other)
    assert other_path.read_bytes() == before


@pytest.mark.parametrize(
    "mutation",
    [
        "DROP TABLE refund_scope",
        "DELETE FROM refund_scope",
        "INSERT INTO refund_scope SELECT scope FROM refund_scope",
        "CREATE TABLE enrollment_scope(scope TEXT)",
        "DROP TABLE orders",
    ],
)
def test_incomplete_or_ambiguous_store_is_never_repaired(tmp_path, mutation):
    path = trial_database(tmp_path, _scope())
    RefundStore(path, _scope()).seed(**TERMS, balance=100)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(mutation)
    before = path.read_bytes()
    with pytest.raises(ValueError):
        trial_database(tmp_path, _scope())
    assert path.read_bytes() == before


@pytest.mark.parametrize("sqlite_header", [True, False])
def test_nonempty_uninitialized_file_is_not_adopted(tmp_path, sqlite_header):
    path = trial_database(tmp_path, _scope())
    if sqlite_header:
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA user_version = 1")
    else:
        path.write_bytes(b"not a database")
    before = path.read_bytes()
    assert before
    with pytest.raises(ValueError):
        trial_database(tmp_path, _scope())
    with pytest.raises(ValueError):
        RefundStore(path, _scope())
    assert path.read_bytes() == before
