import json
from unittest.mock import patch

import pytest
from scripts.ctx45_shape import explain

from scripts import ctx43_score


@pytest.mark.parametrize(
    "reply, expected",
    [
        (b"{}", "not_text"),
        ("  " + chr(96) * 3 + "json\n{}", "fenced"),
        ("~~~json\n{}", "fenced"),
        ("private-sentinel", "invalid_json"),
        ("{} trailing", "invalid_json"),
        ("[" * 5000, "invalid_json"),
        ("{'action':1}", "quote_error"),
        ("{action:1}", "quote_error"),
        ('{"value":“x”}', "quote_error"),
        ('{"value":"x}', "quote_error"),
        (r'{"a":0,"\u0061":1}', "duplicate_key"),
        ('{"x":{"a":0,"a":1}}', "duplicate_key"),
        ("[]", "root_type"),
        ('{"action":"answer","value":"x"}', "fields"),
    ],
)
def test_envelope(reply, expected):
    assert explain(reply) == expected


@pytest.mark.parametrize(
    "changes, expected",
    [
        ({}, "valid"),
        (dict(value='  "42"  '), "valid"),
        (dict(extra=None), "fields"),
        (dict(action=[]), "action_type"),
        (dict(action="ANSWER"), "action_enum"),
        (dict(value=0), "numeric_value"),
        (dict(value=-0.5), "numeric_value"),
        (dict(value=float("inf")), "value_type"),
        (dict(value=True), "value_type"),
        (dict(value=None), "value_type"),
        (dict(value=1, action="deny"), "value_type"),
        (dict(value=""), "empty_answer"),
        (dict(value="   "), "empty_answer"),
        (dict(refs="e1"), "refs_type"),
        (dict(refs=[], value=1), "empty_refs"),
        (dict(refs=[1]), "ref_type"),
        (dict(refs=["e01"]), "ref_format"),
        (dict(refs=["e0"]), "ref_format"),
        (dict(refs=["e1\n"]), "ref_format"),
        (dict(refs=["e1", "e1"]), "duplicate_ref"),
        *[
            (dict(value="x" + c), "hidden_value")
            for c in "\n\u200b\u00a0\ufe0f\u2800\ud800\U000e0100"
        ],
        *[
            (dict(action=a, value=v), "nonempty_value" if v else "valid")
            for a in ("deny", "unknown", "check", "write")
            for v in ("", " ")
        ],
    ],
)
def test_shape(changes, expected):
    reply = json.dumps(dict(action="answer", value="42", refs=["e1"]) | changes)
    assert explain(reply) == expected
    assert (expected == "valid") == (ctx43_score._parse(reply) is not None)


def test_no_second_acceptance_path():
    reply = '{"action":"answer","value":"private-sentinel","refs":["e1"]}'
    with patch.object(ctx43_score, "_parse", return_value=None) as parse:
        assert explain(reply) == "other_invalid"
        parse.assert_called_once_with(reply)
