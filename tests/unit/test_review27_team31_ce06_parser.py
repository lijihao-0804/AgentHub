"""Numeric CE-06 exports and the actual resource-limited parser entry point."""

import json
from pathlib import Path

import pytest

from packages.agent_runtime.context_allocation import allocation_telemetry
from packages.knowledge import parser, parser_child
from packages.observability.safe import _safe_attributes
from scripts.calibrate_context_allocation import calibration_report
from tests.unit.test_ce06_context_allocation import policy


def test_calibration_preserves_redaction_and_rejects_ambiguous_limits():
    usage = policy().admit().usage
    original = allocation_telemetry(usage)
    safe = _safe_attributes({**original, "input": "private", "output": "private"})
    assert "private" not in json.dumps(safe) and "available_input" not in safe
    assert safe["window_capacity_tokens"] == usage.available_input
    legacy = dict(original)
    del legacy["window_capacity_tokens"]
    invalid = [
        dict(safe, window_capacity_tokens=value) for value in (False, True, 0, -1, 1.0, None, "123")
    ]
    invalid.append(dict(original, available_input=usage.available_input + 1))
    invalid.append({k: v for k, v in safe.items() if k != "window_capacity_tokens"})
    report = calibration_report(map(json.dumps, [legacy, original, safe, *invalid]))
    assert report["rejected_rows"] == len(invalid)
    (group,) = report["groups"]
    assert group["available_input"] == usage.available_input


@pytest.mark.parametrize("wrong_size", [False, True])
def test_real_child_module_from_unrelated_cwd(tmp_path, monkeypatch, wrong_size):
    # Preserve the actual interpreter, module, environment and resource ceilings.
    # Simulate an input length mismatch only in the negative case.
    monkeypatch.chdir(tmp_path)
    root = Path(parser_child.__file__).resolve().parents[2]
    launch = parser.subprocess.Popen
    content = b"synthetic text"

    def checked_launch(command, **kwargs):
        assert command[1:3] == ["-m", "packages.knowledge.parser_child"]
        assert Path(kwargs["cwd"]) == Path(kwargs["env"]["PYTHONPATH"]) == root
        assert command[-2:] == ["10", str(len(content))]
        if wrong_size:
            command = [*command[:-1], str(len(content) + 1)]
        return launch(command, **kwargs)

    monkeypatch.setattr(parser.subprocess, "Popen", checked_launch)
    instance = parser.ProcessDocumentParser(
        timeout_seconds=10, max_pdf_pages=2, max_parsed_chars=512
    )
    if wrong_size:
        with pytest.raises(parser.DocumentParseError, match="source size changed") as exc:
            instance._parse(content, "text/plain")
        assert exc.value.code == "PARSE_FAILED"
    else:
        assert instance._parse(content, "text/plain").blocks[0].text == content.decode()
