"""Synthetic operator packets only. No provider, user database or platform writes."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

import pytest

from scripts import voice_holdout as h

BUILD = "b" * 40
CANDIDATE = dict(
    build=BUILD,
    version="74872d71-76bb-4c22-a0b6-638eeca66e19",
    spec="c" * 64,
    plan="d" * 64,
    evaluators={"review": "v2"},
)
Q = [dict(id="case1", question="模拟开关？", topic="synthetic", mode="answer")]
R = {"case1": dict(must=["模拟要点"], veto=[], source="https://example.org/test")}
RESULTS = {"case1": dict(verdict="uncertain", evidence="e" * 64)}


def write(root, q=Q, r=R):
    folder = root / "sealed"
    folder.mkdir(exist_ok=True)
    digests = {}
    for name, value in (("q", q), ("r", r)):
        raw = value if isinstance(value, bytes) else json.dumps(value).encode()
        (folder / f"{name}.json").write_bytes(raw)
        digests[name] = sha256(raw).hexdigest()
    return digests


@pytest.fixture(autouse=True)
def candidate_build(monkeypatch):
    monkeypatch.setattr(h.EnvironmentBuildIdentityProvider, "get_build_sha", lambda self: BUILD)
    monkeypatch.setattr(
        h.subprocess,
        "check_output",
        lambda cmd, **kw: BUILD.encode() if cmd[1] == "rev-parse" else b"",
    )


def test_durable_private_results(tmp_path, monkeypatch):
    key = h.seal(tmp_path, write(tmp_path), CANDIDATE)
    assert h.audit(tmp_path, key).keys() == {"sealed"}
    with pytest.raises(ValueError):
        h.record_results(tmp_path, key, RESULTS)
    assert h.expose(tmp_path, key) == [{"id": "case1", "question": "模拟开关？"}]
    for invalid in [
        {},
        {"other": RESULTS["case1"]},
        {"case1": {}},
        {"case1": dict(verdict="pass", evidence="bad")},
        {"case1": dict(verdict="unknown", evidence="e" * 64)},
    ]:
        with pytest.raises(ValueError):
            h.record_results(tmp_path, key, invalid)
    digest = h.record_results(tmp_path, key, RESULTS)
    with pytest.raises(ValueError):
        h.record_results(tmp_path, key, RESULTS)
    monkeypatch.undo()
    code = (
        "import sys; from scripts import voice_holdout as h; "
        "print(h.canonical_json_hash(h.audit(*sys.argv[1:])['results']))"
    )
    assert (
        subprocess.check_output(
            [sys.executable, "-B", "-c", code, str(tmp_path), key], text=True
        ).strip()
        == digest
    )
    events = h.audit(tmp_path, key)
    manifest = events["sealed"]["manifest"]
    assert manifest["candidate"] == CANDIDATE
    assert manifest["pricing"]["rates"] == h.profile.PRICES
    assert manifest["knowledge_hash"] == h.canonical_json_hash(manifest["knowledge"])
    assert events["exposed"]["exposure"] == 1
    for private in ("case1", "模拟", "example.org", "synthetic"):
        assert private not in h.canonical_json(events)


@pytest.mark.parametrize(
    "change",
    [
        {"build": "a" * 40},
        {"version": "latest"},
        {"spec": None},
        {"plan": " "},
        {"evaluators": {}},
        {"evaluators": {"review": "latest"}},
        {"split": "DEVELOPMENT"},
    ],
)
def test_invalid_candidates_do_not_consume(tmp_path, change):
    files = write(tmp_path)
    with pytest.raises(ValueError):
        h.seal(tmp_path, files, CANDIDATE | change)
    assert not (tmp_path / h._DB).exists()


@pytest.mark.parametrize("drift", ["profile", "price", "git", "tracked"])
def test_binding_rechecked_before_access(tmp_path, monkeypatch, drift):
    key = h.seal(tmp_path, write(tmp_path), CANDIDATE)
    if drift == "profile":
        monkeypatch.setattr(h.profile, "voice_profile_hash", lambda: "f" * 64)
    elif drift == "price":
        monkeypatch.setitem(h.profile.PRICES, "asr_second", "1")
    elif drift == "git":
        monkeypatch.setattr(h.subprocess, "check_output", lambda *a, **k: b"a" * 40)
    else:
        monkeypatch.setattr(h.subprocess, "check_output", lambda *a, **k: BUILD.encode())
    with pytest.raises(ValueError):
        h.expose(tmp_path, key)
    assert set(h.audit(tmp_path, key)) == {"sealed"}


@pytest.mark.parametrize(
    ("q", "r"),
    [
        ([], R),
        (Q + Q, R),
        (Q, {}),
        (Q, b'{"x":1,"x":2}'),
        (Q, {"case1": R["case1"] | {"source": "file:///local"}}),
        (Q, {"case1": R["case1"] | {"must": "not an array"}}),
        ([Q[0] | {"expected": "leak"}], R),
    ],
)
def test_bad_packet_spends_once_and_cannot_score(tmp_path, q, r):
    key = h.seal(tmp_path, write(tmp_path, q, r), CANDIDATE)
    with pytest.raises(ValueError):
        h.expose(tmp_path, key)
    assert set(h.audit(tmp_path, key)) == {"sealed", "exposed"}
    with pytest.raises(ValueError):
        h.record_results(tmp_path, key, RESULTS)
    with pytest.raises(ValueError):
        h.expose(tmp_path, key)


def test_crash_before_first_read(tmp_path, monkeypatch):
    key = h.seal(tmp_path, write(tmp_path), CANDIDATE)

    def crash(*_):
        assert "exposed" in h.audit(tmp_path, key)
        raise OSError

    monkeypatch.setattr(h, "_packet", crash)
    with pytest.raises(OSError):
        h.expose(tmp_path, key)
    with pytest.raises(ValueError):
        h.expose(tmp_path, key)


def test_changed_file_fails_closed(tmp_path):
    files = write(tmp_path)
    key = h.seal(tmp_path, files, CANDIDATE)
    write(tmp_path, r={"case1": R["case1"] | {"veto": ["changed"]}})
    with pytest.raises(ValueError):
        h.expose(tmp_path, key)
    assert "exposed" in h.audit(tmp_path, key)
    with pytest.raises(ValueError):
        h.seal(tmp_path, files, CANDIDATE | {"plan": "e" * 64})


def test_rewrapped_question_is_not_fresh(tmp_path):
    files = write(tmp_path)
    h.expose(tmp_path, h.seal(tmp_path, files, CANDIDATE))
    other = write(tmp_path, [Q[0] | {"id": "another"}], {"another": R["case1"]})
    for shared in ("q", "r"):
        with pytest.raises(ValueError):
            h.seal(tmp_path, other | {shared: files[shared]}, CANDIDATE)
    key = h.seal(tmp_path, other, CANDIDATE)
    with pytest.raises(ValueError):
        h.expose(tmp_path, key)
    assert set(h.audit(tmp_path, key)) == {"sealed", "exposed"}


def test_separate_packet_location_does_not_reset_exposure(tmp_path):
    source = tmp_path / "another-packet"
    source.mkdir()
    key = h.seal(tmp_path, write(source), CANDIDATE)
    assert h.expose(tmp_path, key, packet_root=source)[0]["id"] == "case1"
    assert not (source / h._DB).exists()
    with pytest.raises(ValueError):
        h.expose(tmp_path, key)
    with pytest.raises(ValueError):
        h.seal(tmp_path, write(tmp_path), {**CANDIDATE, "plan": "f" * 64})


def test_single_winner(tmp_path):
    def race(fn, *args):
        def attempt(_):
            try:
                return fn(tmp_path, *args)
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=4) as workers:
            (winner,) = filter(None, workers.map(attempt, range(4)))
        return winner

    key = race(h.seal, write(tmp_path), CANDIDATE)
    assert race(h.expose, key)
    assert race(h.record_results, key, RESULTS)


def test_checked_platform_handoff(tmp_path):
    from scripts.voice_platform_bind import _metadata

    identity = {"version_id": CANDIDATE["version"], "spec_hash": CANDIDATE["spec"]}
    key = h.seal(tmp_path, write(tmp_path), CANDIDATE)
    with pytest.raises(ValueError):
        _metadata(identity, key, [], BUILD, tmp_path)
    rows = h.expose(tmp_path, key)
    receipt = _metadata(identity, key, rows, BUILD, tmp_path)
    assert receipt["ledger_verified"]
    assert receipt["voice_evaluators"] == CANDIDATE["evaluators"]
    assert receipt["voice_pricing_hash"] == h.canonical_json_hash(receipt["voice_pricing"])
    for who, data, build in [
        (identity, [rows[0] | {"question": "changed"}], BUILD),
        (identity | {"spec_hash": "0" * 64}, rows, BUILD),
        (identity | {"version_id": "other"}, rows, BUILD),
        (identity, rows, "a" * 40),
    ]:
        with pytest.raises(ValueError):
            _metadata(who, key, data, build, tmp_path)
