"""Offline checks for the developer entry point, independent of the user's index."""

import json
import os
import subprocess
import sys

import pytest

from scripts import dev
from scripts.devtools import report, runner, test_plan

PROVIDER = "packages/model_gateway/adapters/openai_compatible/providers/deepseek.py"


@pytest.mark.parametrize(
    ("scope", "filename"),
    [
        ("coach", "test_presentation_body_recovery.py"),
        ("coach", "test_ui_negotiation_v5.py"),
        ("coach", "test_ui_column_literals_v5.py"),
        ("coach", "test_caption_scope.py"),
        ("coach", "test_interactive_intent_precision.py"),
        ("gateway", "test_litellm_stream_refusal.py"),
        ("gateway", "test_stream_accepted_latency.py"),
    ],
)
def test_stream_boundaries_in_local_scope(scope, filename):
    _, argv = next(iter(test_plan.plan({scope}, set())))
    assert "tests/unit/" + filename in argv


def test_provider_selection_and_overlap():
    scopes, direct = test_plan.select(
        {PROVIDER, "README.md", "tests/unit/test_native_request_g4.py"}
    )
    assert scopes == {"provider", "docs"}
    docs, unit, web = test_plan.plan(scopes, direct)
    assert docs[1] == [sys.executable, "-m", "scripts.convergence_docs", "README.md"]
    assert "README.md" not in unit[1]
    assert unit[1].count("tests/unit/test_native_request_g4.py") == 1
    assert "tests/unit/test_model_gateway_contract.py" in unit[1]
    assert "tests/unit/test_native_stream_g2.py" in unit[1]
    assert "tests/unit/test_coach_stream_runtime_v4.py" in unit[1]
    assert web[0] == "test_stream_timing"


@pytest.mark.parametrize(
    "other",
    [
        "packages/model_gateway/contracts.py",
        "migrations/versions/change.py",
        "packages/model_gateway/repositories.py",
        "apps/api/coach_auth.py",
        "apps/web/package.json",
        "tests/unit/test_missing_deleted.py",
        "unknown.py",
    ],
)
def test_risky_or_unknown_change_wins(other):
    assert test_plan.select({PROVIDER, other}) == ({"all"}, set())


def test_changed_collects_staged_unstaged_and_untracked(monkeypatch):
    def git(args, **kwargs):
        assert "-z" in args
        if "ls-files" in args:
            return b"untracked.py\0"
        assert "--no-renames" in args
        assert "--name-status" in args
        return b"A\0staged.py\0" if "--cached" in args else b"M\0some file.py\0"

    monkeypatch.setattr(subprocess, "check_output", git)
    assert test_plan.changed_files() == {"untracked.py", "some file.py", "staged.py"}


def test_dry_run_and_evaluation_do_not_dispatch(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(runner, "HISTORY", tmp_path)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected execution"))
    for suite in ("voice", "coach", "gateway"):
        assert dev.main(["evaluate", "--suite", suite, "--dry-run"]) == 0
        output = capsys.readouterr().out
        assert "pytest" in output and "holdout" not in output and "tests/unit/" in output
    with pytest.raises(SystemExit):
        dev.main(["evaluate", "--suite", "holdout"])
    assert not list(tmp_path.iterdir())


def test_exit_code_and_history_without_arguments(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(runner, "HISTORY", tmp_path)
    monkeypatch.setattr(report, "HISTORY", tmp_path)
    command = [sys.executable, "-c", "raise SystemExit(7)", "private-input"]
    assert runner.run("test", [("first", command), ("second", command)]) == 7
    raw = next(tmp_path.glob("*.json")).read_text(encoding="utf-8")
    assert "private-input" not in raw
    data = json.loads(raw)
    assert len(data["steps"]) == 1
    assert data["exit_code"] == data["steps"][0]["exit_code"] == 7
    assert dev.main(["report"]) == 0
    assert "failed runs 1/1" in capsys.readouterr().out


def test_latest_report_uses_completion_order(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(report, "HISTORY", tmp_path)
    for task, start, end in (("verify", 1, 8), ("quick", 3, 4)):
        path = tmp_path / f"{start}.json"
        path.write_text(
            json.dumps(
                {
                    "task": task,
                    "started_at": f"2026-01-01T00:00:0{start}+00:00",
                    "duration_s": end - start,
                    "exit_code": 0,
                    "steps": [],
                }
            ),
            encoding="utf-8",
        )
        os.utime(path, (1750000000 + end, 1750000000 + end))
    report.show(1)
    assert "verify" in capsys.readouterr().out


def test_parallel_runs_and_idle_gaps():
    runs = [
        {"started_at": f"2026-01-01T00:00:{start:02d}+00:00", "duration_s": duration}
        for start, duration in [(5, 4), (1, 6), (2, 2), (12, 1)]
    ]
    assert report.active_seconds(runs) == 9


def test_verify_includes_the_whole_local_suite(tmp_path, monkeypatch):
    monkeypatch.setattr(dev, "git_files", lambda *args: {"scripts/dev.py"})
    steps = list(dev.verify_steps(tmp_path))
    assert [s[0] for s in steps] == [
        "ruff:tracked",
        "architecture",
        "docs",
        "unit:all",
        *test_plan.WEB,
    ]
    assert steps[2][1] == [sys.executable, "-m", "scripts.convergence_docs"]
    assert steps[3][1][-1] == "tests/unit"
    assert (tmp_path / "ruff-files").read_text().strip() == "./scripts/dev.py"
