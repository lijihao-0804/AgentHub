"""Offline synthetic editions. No public dataset or external service is needed."""

import hashlib
import json
import os
import socket
import stat
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import eval4_agentprocess as proc
from scripts import eval4_expertqa as qa
from scripts import eval4_public_bytes as public


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Public replay attempted network access")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)


@pytest.fixture(
    params=[
        (proc, "bfcl", "bfcl.jsonl", 40_000_000),
        (qa, "r2_compiled_anon.jsonl", "r2_compiled_anon.jsonl", 60_000_000),
    ]
)
def edition(request, tmp_path):
    reader, key, filename, limit = request.param
    return reader, key, tmp_path / filename, limit


def _pin(monkeypatch, reader, key, data):
    monkeypatch.setitem(reader.FILES, key, hashlib.sha256(data).hexdigest())


def test_exact_limit_and_one_byte_over(tmp_path):
    data = b'{"value":1}\r\n'
    path = tmp_path / "sample.jsonl"
    path.write_bytes(data)
    args = dict(sha256=hashlib.sha256(data).hexdigest(), mismatch="revision")
    assert public.read_public_bytes(tmp_path, path.name, limit=len(data), **args) == data
    with pytest.raises(ValueError, match="Invalid public input"):
        public.read_public_bytes(tmp_path, path.name, limit=len(data) - 1, **args)


@pytest.mark.parametrize("invalid", ["empty", "oversize", "directory", "missing", "symlink"])
def test_invalid_inputs_rejected_before_open(edition, invalid, monkeypatch, capsys):
    reader, key, path, limit = edition
    if invalid == "directory":
        path.mkdir()
    elif invalid == "empty":
        path.write_bytes(b"")
        _pin(monkeypatch, reader, key, b"")
    elif invalid == "oversize":
        with path.open("wb") as stream:
            stream.truncate(limit + 1)
    elif invalid == "symlink":
        target = path.with_suffix(".target")
        target.write_bytes(b"{}\n")
        try:
            path.symlink_to(target)
        except OSError:
            # Windows can deny symlink creation. Exercise the same lstat mode.
            if os.name != "nt":
                raise
            original = Path.lstat
            monkeypatch.setattr(
                Path,
                "lstat",
                lambda p: Mock(st_mode=stat.S_IFLNK) if p == path else original(p),
            )
    monkeypatch.setattr(public, "_open_local", lambda *_: pytest.fail("opened invalid input"))
    assert reader.main([str(path.parent)]) == 2
    output = capsys.readouterr()
    assert not output.out and str(path.parent) not in output.err


@pytest.mark.parametrize("when", ["before_open", "after_read"])
def test_replacement_rejected_even_with_identical_pinned_bytes(edition, monkeypatch, when):
    reader, key, path, _ = edition
    data = b'{"sample":"synthetic"}\n'
    _pin(monkeypatch, reader, key, data)
    path.write_bytes(data)
    replacement = path.with_suffix(".swap")
    replacement.write_bytes(data)
    before = path.stat()
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    if when == "before_open":
        opener = public._open_local

        def swap_open(name, flags):
            replacement.replace(path)
            return opener(name, flags)

        monkeypatch.setattr(public, "_open_local", swap_open)
    else:
        digest = hashlib.sha256

        def swap_digest(raw):
            replacement.replace(path)
            return digest(raw)

        monkeypatch.setattr(public.hashlib, "sha256", swap_digest)
    with pytest.raises(ValueError, match="Invalid public input"):
        reader._read(path.parent, key)
    assert not replacement.exists()


@pytest.mark.parametrize("changed", [b"", b"{}\n" * 100])
def test_size_change_after_descriptor_check(edition, monkeypatch, changed):
    reader, key, path, _ = edition
    path.write_bytes(b"{}\n")
    _pin(monkeypatch, reader, key, changed)
    original = os.fstat
    modified = False

    def resize(fd):
        nonlocal modified
        info = original(fd)
        if not modified:
            modified = True
            path.write_bytes(changed)
        return info

    with monkeypatch.context() as patch:
        patch.setattr(public.os, "fstat", resize)
        with pytest.raises(ValueError, match="Invalid public input"):
            reader._read(path.parent, key)
    assert modified and path.read_bytes() == changed


def test_name_and_revision_are_pinned_before_parsing(edition, monkeypatch):
    reader, key, path, _ = edition
    path.write_bytes(b"invalid-json")
    with pytest.raises(ValueError, match="Edition mismatch|Unexpected public revision"):
        reader._read(path.parent, key)
    monkeypatch.setattr(public, "_open_local", lambda *_: pytest.fail("opened unknown source"))
    for name in ("../other", "not-in-release.jsonl", "bfcl.jsonl.jsonl"):
        with pytest.raises((KeyError, ValueError)):
            reader._read(path.parent, name)


@pytest.mark.parametrize("data", [b'{"x":1,"x":2}', b"{", b"{}\n\n{}", b"\xff"])
def test_parsing_errors_stay_local(edition, data, monkeypatch):
    reader, key, path, _ = edition
    _pin(monkeypatch, reader, key, data)
    path.write_bytes(data)
    with pytest.raises(ValueError):
        reader._read(path.parent, key)


def test_reader_specific_decoding_and_limits(edition, monkeypatch):
    reader, key, path, limit = edition
    data = b'\xef\xbb\xbf{"x":1}\r\n'
    path.write_bytes(data)
    _pin(monkeypatch, reader, key, data)
    read = Mock(wraps=public.read_public_bytes)
    monkeypatch.setattr(reader, "read_public_bytes", read)
    if reader is proc:
        with pytest.raises(ValueError):
            reader._read(path.parent, key)
    else:
        assert reader._read(path.parent, key) == [{"x": 1}]
    assert read.call_args.kwargs["limit"] == limit
    assert read.call_args.args == (path.parent, path.name)


def test_valid_replay_and_cli_match_original_aggregation(tmp_path, monkeypatch, capsys):
    rows = [
        dict(
            total_index=i,
            query_index=i // 5,
            sample_index=i % 5,
            question="fixture",
            data_source="synthetic",
            messages=[{"role": "assistant"}],
            step_labels={"0": 1},
            final_label=1,
        )
        for i in range(250)
    ]
    data = b"".join(json.dumps(row).encode() + b"\r\n" for row in rows)
    for key in proc.FILES:
        _pin(monkeypatch, proc, key, data)
        (tmp_path / (key + ".jsonl")).write_bytes(data)
    assert proc.main([str(tmp_path)]) == 0
    report = json.loads(capsys.readouterr().out)
    groups = proc._families(rows)
    assert report["sources"] == {name: proc._summary(groups) for name in proc.FILES}
    assert report["overall"] == proc._summary(groups * len(proc.FILES))

    claim = dict(
        claim_string="statement",
        correctness="Definitely correct",
        worthiness="Yes",
        evidence=["https://example.invalid\n\noriginal"],
        support="Complete",
        autoais_label="Y",
    )
    answer = dict(answer_string="answer", annotator_id="test", claims=[claim])
    item = {"question": "fixture", "answers": {"gpt4": answer}}
    data = json.dumps(item).encode() + b"\n"
    for key in qa.FILES:
        _pin(monkeypatch, qa, key, data)
        (tmp_path / key).write_bytes(data)
    assert qa.main([str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "method": "expertqa-support-v1",
        "revision": qa.REVISION,
        "internal_calibration": False,
        **qa._audit([item], [item]),
    }
