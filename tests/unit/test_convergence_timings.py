"""Offline timing checks. Never read the developer's history or run a command."""

import json
import os
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import dev
from scripts.devtools import report, runner


@pytest.fixture
def history(tmp_path, monkeypatch):
    for module in (report, runner):
        monkeypatch.setattr(module, "HISTORY", tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    "args", [["doctor"], ["test", "--scope", "docs"], ["evaluate", "--suite", "coach"], ["verify"]]
)
def test_cli_records_explicit_retry(args, history, monkeypatch):
    dispatch = Mock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(runner.subprocess, "run", dispatch)
    monkeypatch.setattr(dev, "TemporaryDirectory", lambda: nullcontext(history))
    monkeypatch.setattr(dev, "git_files", lambda *args: {"scripts/dev.py"})
    prior = "a12b" * 8
    assert dev.main([*args, "--retry-of", prior, "--dry-run"]) == 0
    dispatch.assert_not_called()
    assert not list(history.glob("*.json"))
    assert dev.main([*args, "--retry-of", prior]) == 0
    (path,) = history.glob("*.json")
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["task"] == args[0] and record["retry_of"] == prior
    assert record["invocation_id"] != prior
    assert dispatch.call_count == record["planned_steps"] > 0


@pytest.mark.parametrize("value", ["", "a" * 31, "a" * 33, "A" * 32, "g" * 32, "private-argv"])
def test_cli_rejects_invalid_retry_before_selection(value, history, monkeypatch, capsys):
    monkeypatch.setattr(dev, "changed_files", lambda *a, **kw: pytest.fail("unexpected selection"))
    monkeypatch.setattr(dev, "run", lambda *a, **kw: pytest.fail("unexpected dispatch"))
    with pytest.raises(SystemExit) as exc:
        dev.main(["test", "--changed", "--retry-of", value])
    assert exc.value.code == 2 and not list(history.iterdir())
    assert "private-argv" not in capsys.readouterr().err


def _run(start, seconds, code=0, **extra):
    return dict(
        task="test", started_at=start, duration_s=seconds, exit_code=code, steps=[], **extra
    )


def _save(history, name, record):
    path = history / f"{name}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def test_utc_union_and_overlapping_outcomes(history, capsys):
    runs = [
        _run("2026-01-01T08:00:00+08:00", 5),
        _run("2026-01-01T00:00:02Z", 5, 1),
        _run("2025-12-31T19:00:03-05:00", 1, 2),
        _run("2026-01-01T00:00:10Z", 0.125),
    ]
    for i, record in enumerate(runs):
        _save(history, i, record)
    assert report.active_seconds(runs) == 7.125
    report.show(4)
    output = capsys.readouterr().out
    assert "failed runs 2/4" in output
    assert "success active 5.12s" in output
    assert "failed active 5.00s" in output
    assert "Total time 11.12s" in output


def test_restore_and_deduplicate_before_limit(history, capsys):
    old = _run("2026-01-01T00:00:00Z", 1)
    old["task"] = "oldest"
    os.utime(_save(history, "restored", old), (2000000000, 2000000000))
    legacy = _run("2026-01-01T00:00:00Z", 5)
    legacy["task"] = "legacy"
    new = _run(
        "2026-01-01T00:00:00Z", 2, ended_at="2026-01-01T08:00:06+08:00", invocation_id="a" * 32
    )
    for i, record in enumerate((legacy, legacy, new, new)):
        _save(history, i, record)
    report.show(2)
    output = capsys.readouterr().out
    assert "oldest" not in output and output.index("legacy") < output.index("id=" + "a" * 32)
    assert "duplicate copies 2" in output and "failed runs 0/2" in output
    assert "id=unknown  retry_of=unknown  steps=0/unknown  cost_cny=unknown" in output


def test_conflicting_identity_and_invalid_history(history, capsys):
    record = _run("2026-01-01T00:00:00Z", 1, invocation_id="a" * 32)
    _save(history, "one", record)
    _save(history, "two", dict(record, exit_code=1))
    for i, seconds in enumerate((-1, True, None, float("inf"))):
        _save(history, i, dict(record, duration_s=seconds))
    (history / "partial.json").write_text("private-argv", encoding="utf-8")
    report.show(10)
    output = capsys.readouterr().out
    assert "invalid 5" in output and "conflicting IDs 1" in output
    assert "No completed" in output and "private-argv" not in output


def test_plan_retry_and_cost_provenance(history, monkeypatch, capsys):
    dispatch = Mock(side_effect=[OSError("private-argv"), SimpleNamespace(returncode=0)])
    monkeypatch.setattr(runner.subprocess, "run", dispatch)
    plan = [("first", ["private-argv"]), ("second", ["private-argv"])]
    assert runner.run("evaluate", plan, dry_run=True) == 0
    assert not list(history.iterdir())
    assert runner.run("evaluate", iter(plan)) == 127
    first = json.loads(next(history.glob("*.json")).read_text(encoding="utf-8"))
    assert first["planned_steps"] == 2 and len(first["steps"]) == 1
    assert first["steps"][0]["cost_source"] == "offline_policy"
    assert runner.run("evaluate", plan[:1], retry_of=first["invocation_id"]) == 0
    with pytest.raises(ValueError):
        runner.run("test", plan, retry_of="private-argv")
    assert dispatch.call_count == 2
    records = [json.loads(p.read_text(encoding="utf-8")) for p in history.glob("*.json")]
    assert len({r["invocation_id"] for r in records}) == 2
    assert "private-argv" not in json.dumps(records)
    report.show(2)
    out, err = capsys.readouterr()
    assert "private-argv" not in out + err
    assert "steps=1/2" in out and "retry_of=" + first["invocation_id"] in out
    assert out.count("cost_cny=0 (offline policy)  paid_cny=unknown") == 2
