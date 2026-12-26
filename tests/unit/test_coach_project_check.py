"""Offline contract for the post-signature project checker."""

import io
import json
import os
import subprocess
import sys
from pathlib import Path

from scripts import coach_project_check as checker

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "coach_project_check.py"
VISIT = (
    "【S1】本人：访客预约项目，我负责入场时间的边界测试，未参与通行逻辑开发。"
    "【S2】团队：代码：访客预约的通行逻辑在当前时间大于等于预约开始时间时允许入场。"
    "【S3】团队：测试：访客预约测试断言提前一秒被拒绝，恰好到预约开始时间时允许入场。"
)
VISIT_RESULT = {"admitted": True, "sources": ["S1", "S2", "S3"], "fallback": "assertion"}
SINGLE = "【S8】本人：负责纸张装订抽检。"
SINGLE_RESULT = {"admitted": True, "sources": ["S8"], "fallback": "focus"}
INVALID = {"admitted": False, "sources": [], "fallback": "invalid"}


def run_checker(payload: bytes, *args: str) -> list[dict]:
    # Do not inherit credentials, provider settings or a caller's PYTHONPATH.
    env = {"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {}
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), *args],
        env=env,
        input=payload,
        capture_output=True,
        timeout=20,
        check=True,
    )
    assert result.stderr == b""
    return [json.loads(line) for line in result.stdout.splitlines()]


def test_single_utf8_document_preserves_all_three_visitor_sources():
    assert run_checker((VISIT + "\r\n").encode("utf-8-sig")) == [VISIT_RESULT]


def test_lines_reject_invalid_or_private_input_and_resume_without_echo():
    # The tail of an oversized line looks valid but must not become a new record.
    bad_lines = [
        "未编号的材料".encode(),
        "【S1】本人：邮箱：synthetic@example.invalid".encode(),
        "【S2】团队：学员编号：SyntheticOnly".encode(),
        SINGLE.ljust(3201, "纸").encode(),
        b"x" * 32770 + VISIT.encode(),
        b"bad-utf8-\xff",
    ]
    lines = [VISIT.encode(), SINGLE.ljust(3200, "纸").encode()]
    expected = [VISIT_RESULT, SINGLE_RESULT]
    for bad in bad_lines:
        lines.extend([bad, SINGLE.encode()])
        expected.extend([INVALID, SINGLE_RESULT])
    assert run_checker(b"\r\n".join(lines), "--lines") == expected


def test_unexpected_projection_error_is_private_and_isolated(monkeypatch, capsys):
    original_task = checker.selection_task

    def fail_on_visitor(evidence):
        if evidence.primary.label == "S1":
            raise RuntimeError(VISIT)
        return original_task(evidence)

    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(checker, "selection_task", fail_on_visitor)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--lines"])
    stream = io.BytesIO(f"{VISIT}\n{SINGLE}\n".encode())
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(stream, encoding="utf-8"))
    assert checker.main() == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert [json.loads(line) for line in captured.out.splitlines()] == [INVALID, SINGLE_RESULT]
