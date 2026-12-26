"""Local CLI uses raw measurements but only prints safe recommendations."""

import json

import pytest

from scripts import ctx49_check as cli


def _write(tmp_path, body):
    f = tmp_path / "test.json"
    f.write_text(body, encoding="utf8")
    return str(f)


@pytest.mark.parametrize(
    "body",
    [
        '{"secret":"SECRETVALUE","secret":1}',
        '["SECRETVALUE"]',
        "null",
        '{"experiments":NaN}',
        '{"limit":Infinity}',
        '{"split":"HOLDOUT"}',
        "{",
    ],
)
def test_untrusted_input_is_closed(tmp_path, capsys, body):
    assert cli.main(["select", _write(tmp_path, body)]) == 2
    assert json.loads(capsys.readouterr().out) == {
        "decision": "blocked",
        "error": "unverified_input",
    }


def test_development_and_missing_file(tmp_path, capsys, monkeypatch):
    assert cli.main(["select", str(tmp_path / "SECRETVALUE")]) == 2
    assert "SECRETVALUE" not in capsys.readouterr().out
    monkeypatch.setattr(cli, "select", lambda split: dict(source=split))
    assert cli.main(["select", _write(tmp_path, '{"split":"DEV"}')]) == 0
    assert json.loads(capsys.readouterr().out) == {"source": "DEV"}


@pytest.mark.parametrize(("state", "exit_code"), [("keep", 1), ("recommend", 0)])
def test_no_domain_or_receipt_in_console(tmp_path, capsys, monkeypatch, state, exit_code):
    def review(plan, data, *, frozen_hash, recovered_hash):
        assert plan == data == {"approval": True}
        assert (frozen_hash, recovered_hash) == ("before", "after")
        return {
            "decision": state,
            "reasons": ["primary.domain.Private", "tool.p95"] if exit_code else [],
            "risk": {"proof": {"families": 42}},
            "detail": "Private",
        }

    monkeypatch.setattr(cli, "review", review)
    name = _write(tmp_path, '{"approval":true}')
    assert (
        cli.main(["review", name, name, "--frozen-hash", "before", "--recovered-hash", "after"])
        == exit_code
    )
    out = capsys.readouterr().out
    assert "Private" not in out
    assert json.loads(out)["reasons"] == (["primary.domain", "tool.p95"] if exit_code else [])


def test_real_gate_refuses_a_swapped_plan(tmp_path, capsys):
    name = _write(tmp_path, '{"private":"private-case"}')
    assert cli.main(["review", name, name, "--frozen-hash", "x", "--recovered-hash", "y"]) == 2
    assert json.loads(capsys.readouterr().out)["decision"] == "blocked"
