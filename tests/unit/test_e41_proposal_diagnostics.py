"""Invalid decisions give constant, non-sensitive diagnostics and no action."""

import json

import pytest

from packages.evaluation.environments.business import inspect_proposal, parse_proposal

TARGET = {"order": "fixture", "version": 1, "amount": 4}
BASIC = {**TARGET, "action": "lookup", "claim": "unverified"}
CITED = {**BASIC, "fact": "known", "evidence": ["A"]}


@pytest.mark.parametrize(
    ("value", "sources", "code"),
    [
        ("x" * 513, None, "ENVELOPE"),
        ('{"private":1,"private":2}', None, "MALFORMED_OR_DUPLICATE"),
        ("[]", None, "NON_OBJECT"),
        ({**BASIC, "private": "secret"}, None, "EXTRA_FIELDS"),
        (CITED, None, "EXTRA_FIELDS"),
        (BASIC, {"A": "secret"}, "MISSING_FIELDS"),
        ({**TARGET, "other": "private"}, None, "FIELD_SET"),
        ({**BASIC, "action": []}, None, "ACTION"),
        ({**BASIC, "claim": "private"}, None, "CLAIM"),
        ({**BASIC, "version": True}, None, "TARGET"),
        ({**BASIC, "order": "private"}, None, "TARGET"),
        ({**CITED, "fact": " "}, {}, "FACT"),
        ({**CITED, "fact": "\ud800"}, {"A": "secret"}, "FACT"),
        (CITED, {"B": "private"}, "EVIDENCE"),
        ({**CITED, "evidence": ["A", "A"]}, {"A": "secret", "B": "test"}, "EVIDENCE"),
        (CITED, {"A": "secret"}, "VALID"),
        (BASIC, None, "VALID"),
    ],
)
def test_shared_parser_diagnostics(value, sources, code):
    text = json.dumps(value) if isinstance(value, dict) else value
    expected = value if code == "VALID" else None
    assert inspect_proposal(text, TARGET, sources) == (expected, code)
    assert parse_proposal(text, TARGET, sources) == expected
