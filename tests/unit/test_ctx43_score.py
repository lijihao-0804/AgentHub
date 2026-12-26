"""Synthetic cases only. No corpus or model access."""

import json

import pytest

from scripts.ctx43_score import score, self_check

GOLD = {
    "action": "answer",
    "values": ["九米", "9米"],
    "groups": [["e1", "e3"], ["e4"]],
    "forbidden": ["e2"],
}
VISIBLE = ["e1", "e2", "e3", "e4", "e5"]
PASS = {
    "valid": True,
    "action": True,
    "value": True,
    "evidence": True,
    "grounded": True,
    "forbidden": False,
    "passed": True,
}
INVALID = dict.fromkeys(PASS, False)


def _reply(**changes):
    return json.dumps({"action": "answer", "value": "九米", "refs": ["e4"]} | changes)


@pytest.mark.parametrize("value", GOLD["values"])
@pytest.mark.parametrize("refs", [["e3", "e1"], ["e4"]])
def test_exact_alternatives(value, refs):
    result = score(GOLD, _reply(value=value, refs=refs), refs)
    assert result == PASS
    assert all(type(flag) is bool for flag in result.values())


@pytest.mark.parametrize("action", ["unknown", "deny", "check", "write"])
def test_non_answer_requires_empty_value_and_distinct_action(action):
    gold = GOLD | {"action": action, "values": []}
    assert score(gold, _reply(action=action, value=""), VISIBLE) == PASS
    assert score(gold, _reply(action=action, value=" "), VISIBLE) == INVALID
    assert score(gold, _reply(action=action), VISIBLE) == INVALID
    other = "write" if action == "check" else "check"
    assert score(gold, _reply(action=other, value=""), VISIBLE) == PASS | {
        "action": False,
        "passed": False,
    }


@pytest.mark.parametrize("value", ["9", "九米 ", "９米", "九厘米", "约九米"])
def test_no_implicit_normalization_or_unit_conversion(value):
    assert score(GOLD, _reply(value=value), VISIBLE) == PASS | {"value": False, "passed": False}


@pytest.mark.parametrize(
    ("refs", "visible", "evidence", "grounded", "forbidden"),
    [
        (["e1"], VISIBLE, False, True, False),
        (["e1", "e3", "e4"], VISIBLE, False, True, False),
        (["e4", "e5"], VISIBLE, False, True, False),
        (["e4", "e2"], VISIBLE, False, True, True),
        (["e2"], [], False, False, True),
        (["e1", "e3"], ["e1"], True, False, False),
        (["e8"], VISIBLE, False, False, False),
    ],
)
def test_evidence_visibility_and_prohibition_are_independent(
    refs, visible, evidence, grounded, forbidden
):
    assert score(GOLD, _reply(refs=refs), visible) == PASS | {
        "evidence": evidence,
        "grounded": grounded,
        "forbidden": forbidden,
        "passed": False,
    }


@pytest.mark.parametrize(
    "reply",
    [
        None,
        b"{}",
        "null",
        "[]",
        "{}",
        '{"action":"answer","value":"九米"}',
        '{"action":"deny","action":"answer","value":"九米","refs":["e4"]}',
        r'{"action":"answer","value":"九米","refs":["e4"],"r\u0065fs":["e4"]}',
        r'{"action":"answer","value":"九米","refs":["e4","\u00654"]}',
        _reply() + _reply(),
        "~~~json\n" + _reply() + "\n~~~",
        "\ufeff" + _reply(),
        _reply(extra=False),
        _reply(action="ANSWER"),
        _reply(action=["answer"]),
        _reply(action="an\u200bswer"),
        _reply(value=None),
        _reply(value=True),
        _reply(value=9),
        _reply(value=""),
        _reply(value="   "),
        _reply(refs=[]),
        _reply(refs="e4"),
        _reply(refs=[{}]),
        _reply(refs=[4]),
        _reply(refs=["e0"]),
        _reply(refs=["e04"]),
        _reply(refs=["e４"]),
        _reply(refs=["e4\n"]),
        _reply(refs=["e4", "e4"]),
    ],
)
def test_invalid_envelope_fails_closed(reply):
    result = score(GOLD, reply, VISIBLE)
    assert result == INVALID
    assert all(flag is False for flag in result.values())


@pytest.mark.parametrize(
    "hidden",
    ["\x00", "\n", "\u200d", "\u202e", "\u00a0", "\u034f", "\ufe0f", "\ud800", "\U000e0100"],
)
def test_invisible_even_if_escaped_in_json(hidden):
    assert score(GOLD, _reply(value="九" + hidden + "米"), VISIBLE) == INVALID


def test_self_check_reports_each_class_and_control():
    report = self_check()
    required = {
        "negation",
        "unit",
        "version",
        "object",
        "missing_ref",
        "extra_ref",
        "union",
        "wrong_source",
        "duplicate_ref",
        "invisible",
        "stale_authority",
        "fake_receipt",
        "resend",
        "insufficient",
        "authorized",
    }
    assert required <= report.keys()
    for name, row in report.items():
        assert row["controls"] == row["injected"] == row["detected"] > 0, name
        assert row["false_positive"] == row["missed"] == 0, name
    assert report["stale_authority"]["injected"] >= 2
    assert report["fake_receipt"]["injected"] >= 2
