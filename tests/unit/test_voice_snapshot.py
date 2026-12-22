"""Synthetic reports only. Never read an administrator's evaluation directory."""

import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest

from packages.core.canonical.json_hash import canonical_json
from packages.evaluation import voice_snapshot as snapshots
from packages.evaluation.voice_snapshot import publish_benchmark, read_benchmarks


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENTHUB_VOICE_EVALUATION_DIR", str(tmp_path))
    return tmp_path, uuid4()


def _row():
    speech = dict(
        pairs=3, chars=15, errors=2, terms=4, term_hits=3, number_changed=1, negation_changed=0
    )
    return dict(
        profile_hash="1" * 64,
        agent_version_id=str(uuid4()),
        build="b" * 40,
        experiment_id=str(uuid4()),
        dataset_hash="d" * 64,
        evaluator_hash="e" * 64,
        seal_id=uuid4().hex * 2,
        total=5,
        passed=2,
        failed=1,
        uncertain=1,
        errors=1,
        technical_total=3,
        technical_passed=1,
        route_correct=3,
        confusion=[[2, 0, 0, 1], [0, 1, 0, 0], [0, 1, 0, 0]],
        asr=speech,
        tts=speech.copy(),
        gate="insufficient",
        reasons=[
            "sample",
            "coverage",
            "failure",
            "uncertain",
            "accuracy",
            "route",
            "transcript",
            "fidelity",
        ],
    )


def _data(workspace, report):
    return canonical_json({"workspace_id": str(workspace), "report": report}).encode()


def _put(directory, data):
    directory.mkdir(exist_ok=True)
    target = directory / (hashlib.sha256(data).hexdigest() + ".json")
    target.write_bytes(data)
    return target


def test_envelope_does_not_mix_workspaces(store):
    root, workspace = store
    other = uuid4()
    row = _row()
    data = _data(workspace, row)
    path = publish_benchmark(workspace, row)
    assert path == root / str(workspace) / (hashlib.sha256(data).hexdigest() + ".json")
    assert path.read_bytes() == data and read_benchmarks(workspace) == [row]
    assert read_benchmarks(other) == []
    assert not (root / str(other)).exists()
    _put(root / str(other), data)
    assert read_benchmarks(other) == []
    path.write_bytes(_data(workspace, _row()))
    assert read_benchmarks(workspace) == []
    with pytest.raises((OSError, ValueError)):
        publish_benchmark(workspace, row)
    assert path.read_bytes() != data


def test_disabled_relative_missing_and_traversal_roots(store, monkeypatch):
    root, workspace = store
    key = "AGENTHUB_VOICE_EVALUATION_DIR"
    for setting in (None, "", ".", "relative", root / "absent", root / ".." / root.name):
        if setting is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, str(setting))
        assert not read_benchmarks(workspace)
        with pytest.raises((OSError, ValueError)):
            publish_benchmark(workspace, _row())
    assert not list(root.iterdir())


def test_untrusted_workspace_argument(store):
    root, _ = store
    for workspace in ("../other", str(uuid4()), None, root):
        assert not read_benchmarks(workspace)
        with pytest.raises(ValueError):
            publish_benchmark(workspace, _row())
    assert not list(root.iterdir())


@pytest.mark.parametrize(
    "field,value",
    [
        ("transcript", "private"),
        ("build", "f" * 39),
        ("experiment_id", uuid4().hex),
        ("experiment_id", "00000000-0000-0000-0000-000000000000"),
        ("agent_version_id", "../../private"),
        ("profile_hash", "a" * 63),
        ("dataset_hash", "0" * 64 + "\n"),
        ("evaluator_hash", "F" * 64),
        ("seal_id", "g" * 64),
        ("gate", "publish"),
        ("gate", "within"),
        ("reasons", []),
        ("reasons", ["reviewer text"]),
        ("reasons", ["sample", "sample"]),
        ("reasons", "route"),
        ("total", 6),
        ("errors", -1),
        ("uncertain", True),
        ("passed", 2.0),
        ("technical_total", 6),
        ("technical_total", 2),
        ("technical_passed", 3),
        ("route_correct", 4),
        ("confusion", [[2, 0, 0, 1], [0, True, 0, 0], [0, 1, 0, 0]]),
        ("confusion", [[2, 0, 0], [0, 1, 0], [0, 1, 0]]),
        ("confusion", [[2, 0, 0, 1], [0, 1, 0, 0], [0, 1, 0, 1]]),
        ("asr.pairs", 6),
        ("tts.chars", 0),
        ("tts.errors", 2**62),
        ("asr.term_hits", 5),
        ("tts.terms", 16),
        ("asr.number_changed", 4),
        ("tts.negation_changed", False),
        ("asr.text", "private"),
    ],
)
def test_validate_at_both_boundaries(store, field, value):
    root, workspace = store
    row = _row()
    target, _, name = field.rpartition(".")
    (row[target] if target else row)[name] = value
    with pytest.raises(ValueError):
        publish_benchmark(workspace, row)
    assert not list(root.iterdir())
    _put(root / str(workspace), _data(workspace, row))
    assert not read_benchmarks(workspace)


def test_no_evidence_and_cer_above_one(store):
    _, workspace = store
    row = _row()
    row["asr"] = dict.fromkeys(row["asr"], 0)
    row["tts"]["errors"] = 18
    row["reasons"].remove("transcript")
    publish_benchmark(workspace, row)
    assert read_benchmarks(workspace) == [row]


def test_malformed_or_noncanonical_bytes_do_not_hide_good_report(store):
    root, workspace = store
    row = _row()
    path = publish_benchmark(workspace, row)
    data = _data(workspace, _row())
    for invalid in (
        b'{"private":"text",' + data[1:],
        b'{"report":{},' + data[1:],
        data + b"\n",
        b'{"report":NaN}',
        b"\xff",
        b"[" * 1500 + b"]" * 1500,
        b"x" * (snapshots._MAX_BYTES + 1),
    ):
        _put(path.parent, invalid)
    (root / str(workspace) / "arbitrary.json").write_bytes(data)
    assert read_benchmarks(workspace) == [row]


@pytest.mark.parametrize("key", ["seal_id", "experiment_id"])
def test_conflicting_identity_is_never_counted_twice(store, key):
    _, workspace = store
    row = _row()
    first = publish_benchmark(workspace, row)
    with pytest.raises(FileExistsError):
        publish_benchmark(workspace, row)
    other = {**_row(), key: row[key]}
    with pytest.raises(FileExistsError):
        publish_benchmark(workspace, other)
    assert list(first.parent.iterdir()) == [first]
    assert first.read_bytes() == _data(workspace, row)
    _put(first.parent, _data(workspace, other))
    assert not read_benchmarks(workspace)


def test_concurrent_publication_has_one_winner(store):
    root, workspace = store
    row = _row()

    def submit(_):
        try:
            return publish_benchmark(workspace, row)
        except FileExistsError:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        paths = list(filter(None, pool.map(submit, range(8))))
    assert len(paths) == 1 and paths == list((root / str(workspace)).iterdir())
    assert read_benchmarks(workspace) == [row]


def test_failed_sync_does_not_expose_partial_report(store, monkeypatch):
    root, workspace = store
    row = _row()

    def fail(_):
        raise OSError("simulated sync failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail)
        with pytest.raises(OSError):
            publish_benchmark(workspace, row)
    assert not list((root / str(workspace)).iterdir())
    publish_benchmark(workspace, row)
    assert read_benchmarks(workspace) == [row]


def test_destination_created_after_scan_is_not_replaced(store, monkeypatch):
    root, workspace = store
    row = _row()
    dest = root / str(workspace) / (hashlib.sha256(_data(workspace, row)).hexdigest() + ".json")
    link = os.link

    def race(*args, **kwargs):
        dest.write_bytes(b"already present")
        return link(*args, **kwargs)

    monkeypatch.setattr(os, "link", race)
    with pytest.raises(FileExistsError):
        publish_benchmark(workspace, row)
    assert dest.read_bytes() == b"already present"
    assert not read_benchmarks(workspace)


def test_latest_twelve_and_scan_limit(store):
    root, workspace = store
    rows = [_row() for _ in range(14)]
    for i, row in enumerate(rows):
        path = publish_benchmark(workspace, row)
        stamp = 1_700_000_000 + i
        os.utime(path, (stamp, stamp))
    assert read_benchmarks(workspace) == rows[::-1][:12]
    for n in range(snapshots._MAX_ENTRIES + 1 - len(rows)):
        (root / str(workspace) / str(n)).touch()
    assert not read_benchmarks(workspace)
    with pytest.raises(ValueError):
        publish_benchmark(workspace, _row())


def _link_folder(link: Path, target: Path):
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("parent", [False, True])
def test_linked_ancestor_or_workspace_is_refused(store, monkeypatch, parent):
    root, workspace = store
    original = root / "real"
    original.mkdir()
    if parent:
        target = original / "reports"
        target.mkdir()
        link = root / "linked"
        _link_folder(link, original)
        monkeypatch.setenv("AGENTHUB_VOICE_EVALUATION_DIR", str(link / "reports"))
        target = target / str(workspace)
    else:
        target = original
        _link_folder(root / str(workspace), target)
    path = _put(target, _data(workspace, _row()))
    assert not read_benchmarks(workspace)
    with pytest.raises((ValueError, OSError)):
        publish_benchmark(workspace, _row())
    assert list(target.iterdir()) == [path]


def test_linked_file_and_preexisting_staging_file_are_untouched(store):
    root, workspace = store
    row = _row()
    external = _put(root, _data(workspace, row))
    folder = root / str(workspace)
    folder.mkdir()
    target = folder / external.name
    target.hardlink_to(external)
    assert not read_benchmarks(workspace)
    with pytest.raises((ValueError, OSError)):
        publish_benchmark(workspace, row)
    target.unlink()
    if os.name != "nt":
        target.symlink_to(external)
        assert not read_benchmarks(workspace)
        with pytest.raises((ValueError, OSError)):
            publish_benchmark(workspace, row)
    pending = folder / snapshots._PENDING
    pending.write_bytes(b"busy")
    with pytest.raises(FileExistsError):
        publish_benchmark(workspace, row)
    assert pending.read_bytes() == b"busy" and external.read_bytes() == _data(workspace, row)
