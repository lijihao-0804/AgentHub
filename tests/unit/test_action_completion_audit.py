"""Only synthetic files. Verify both the process boundary and the scorer handoff."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from packages.evaluation.statistics import action_completion
from scripts import action_completion_audit as cli

ROOT = Path(__file__).resolve().parents[2]
ERROR = "ACTION_COMPLETION_AUDIT_FAILED\n"


def _batch():
    slots = [
        dict(
            workspace_id="private_workspace",
            variant_id="private_variant",
            subject_id="private_subject",
            session_id="private_session",
            case_key="private_case",
            repetition_index=i,
            ticket_id=f"private_ticket_{i}",
        )
        for i in range(2)
    ]
    plan = [
        dict(
            **slot,
            expected_route="private_route",
            expected_action="private_edit",
            target_state="private_target",
            require_preview=True,
            require_approval=True,
        )
        for slot in slots
    ]
    row = dict(
        **slots[0],
        route="private_route",
        preview_action="private_edit",
        decision_status="APPROVED",
        execution_status="SUCCEEDED",
        executed_actions=["private_edit"],
        observed_state="private_target",
        revoked=False,
        user_interactions=2,
        elapsed_ms=35,
    )
    return {"planned_trials": plan, "rows": [row], "repetitions": 2}


def _rejected(args, capsys):
    assert cli.main(args) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ERROR


def test_direct_script_outputs_only_the_existing_summary(tmp_path):
    source = tmp_path / "private path 合成.json"
    batch = _batch()
    data = json.dumps(batch).encode("utf-8-sig")
    source.write_bytes(data)
    result = subprocess.run(
        [sys.executable, "-B", str(ROOT / "scripts/action_completion_audit.py"), str(source)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0 and result.stderr == ""
    assert len(result.stdout.splitlines()) == 1 and "private" not in result.stdout
    summary = json.loads(result.stdout)
    assert summary == action_completion.summarize_action_completion(**batch)
    assert summary["strict_success_rate"] == 0.5 and summary["missing_trials"] == 1
    assert source.read_bytes() == data


def test_module_rejects_duplicate_nested_key_without_trace_or_path(tmp_path):
    source = tmp_path / "private.json"
    raw = json.dumps(_batch()).replace(
        '"elapsed_ms": 35', r'"elapsed_ms": 999, "elapsed_\u006ds": 35'
    )
    source.write_text(raw, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-B", "-m", "scripts.action_completion_audit", str(source)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (result.returncode, result.stdout, result.stderr) == (2, "", ERROR)


def test_documented_preview_is_not_completion(tmp_path, capsys):
    doc = (ROOT / "docs/reviews/close30/completion.md").read_text(encoding="utf-8")
    source = tmp_path / "action.json"
    source.write_text(doc.split("```json\n", 1)[1].split("```", 1)[0], encoding="utf-8")
    assert cli.main([str(source)]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert captured.err == "" and report["preview_rate"] == 1
    assert report["strict_success_rate"] == report["goal_reached_rate"] == 0


@pytest.mark.parametrize("args", [[], ["--help"], ["-"], ["private", "other"], ["not-here.json"]])
def test_bad_arguments_are_redacted(args, capsys):
    _rejected(args, capsys)


@pytest.mark.parametrize("name", ["https://example.invalid/private", "//server/share/a", r"\\s\a"])
def test_reject_remote_names_before_stat(name, monkeypatch, capsys):
    def unexpected(*args):
        pytest.fail("remote path was inspected")

    monkeypatch.setattr(Path, "lstat", unexpected)
    _rejected([name], capsys)


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\xff",
        b'{"private":',
        b"null",
        b"[]",
        b"{}",
        b"[" * 5000 + b"]" * 5000,
        b'{"repetitions":2,' + json.dumps(_batch()).encode()[1:],
        json.dumps(_batch()).encode() + b"{}",
        *[
            json.dumps(_batch()).encode().replace(b'"elapsed_ms": 35', b'"elapsed_ms": ' + n)
            for n in (b"NaN", b"-Infinity", b"Infinity", b"1e9999", b"35.0")
        ],
    ],
    ids=lambda raw: f"bytes-{len(raw)}",
)
def test_invalid_json_or_number(raw, tmp_path, capsys):
    source = tmp_path / "private.json"
    source.write_bytes(raw)
    _rejected([str(source)], capsys)


@pytest.mark.parametrize(
    "change",
    [
        lambda b: b.update(raw_text="private"),
        lambda b: b.pop("rows"),
        lambda b: b.update(repetitions=True),
        lambda b: b.update(rows={}),
        lambda b: b["planned_trials"][0].update(extra="private"),
        lambda b: b["rows"][0].update(extra="private"),
        lambda b: b["rows"][0].update(subject_id="another"),
        lambda b: b["rows"][0].update(ticket_id="private_ticket_1"),
        lambda b: b["rows"].append(b["rows"][0]),
    ],
)
def test_schema_and_binding_errors_never_echo_input(change, tmp_path, capsys):
    batch = _batch()
    change(batch)
    source = tmp_path / "private.json"
    source.write_text(json.dumps(batch), encoding="utf-8")
    _rejected([str(source)], capsys)


def test_regular_file_size_limit_includes_whitespace(tmp_path, capsys):
    _rejected([str(tmp_path)], capsys)
    source = tmp_path / "private.json"
    exact = json.dumps(_batch()).encode().ljust(cli.MAX_BYTES, b" ")
    source.write_bytes(exact)
    assert cli.main([str(source)]) == 0
    captured = capsys.readouterr()
    assert not captured.err and json.loads(captured.out)["planned_trials"] == 2
    source.write_bytes(exact + b" ")
    _rejected([str(source)], capsys)


def test_scorer_exception_is_redacted(tmp_path, monkeypatch, capsys):
    source = tmp_path / "private.json"
    source.write_text(json.dumps(_batch()), encoding="utf-8")

    def failed(**kwargs):
        raise RuntimeError(str(source), kwargs)

    monkeypatch.setattr(action_completion, "summarize_action_completion", failed)
    _rejected([str(source)], capsys)
