"""Synthetic confirmation checks, with no model or external grant service."""

from dataclasses import replace
from unittest.mock import Mock

import pytest

from scripts.ctx43_trace import Scope
from scripts.ctx49_authority import allowed, bind


@pytest.fixture
def request_data():
    return dict(
        scope=Scope("studio", "editor", "session", "run", "snapshot", b"fixture"),
        target="Panel37",
        operation="保存布局",
        turn=2,
        question="请保存当前布局。",
        revision=0,
        refs=["e2", "e18"],
    )


@pytest.mark.parametrize("turn", range(2, 8))
def test_three_checks_read_fresh_atomic_grants(request_data, turn):
    args = dict(request_data, turn=turn)
    token = bind(**args)
    assert token == bind(**args)
    assert not any(args[key] in token for key in ("target", "operation", "question"))
    read = Mock(side_effect=[(token, 0), (token, 0), (token, 1)])
    assert [allowed(**args, read_grant=read) for _ in range(3)] == [True, True, False]
    assert read.call_count == 3


@pytest.mark.parametrize("field", ["workspace", "actor", "thread", "run", "snapshot", "secret"])
def test_cross_scope(request_data, field):
    token = bind(**request_data)
    other = replace(
        request_data["scope"], **{field: b"alternate" if field == "secret" else "other"}
    )
    assert not allowed(**dict(request_data, scope=other), read_grant=lambda: (token, 0))


@pytest.mark.parametrize(
    "change",
    [
        dict(target="Panel38"),
        dict(operation="清空布局"),
        dict(turn=3),
        dict(question="请保存当前布局？"),
        dict(revision=1),
        dict(refs=["e2"]),
        dict(refs=["e18", "e2"]),
        dict(refs=["e2", "e19"]),
    ],
)
def test_stale_token_with_current_revision(request_data, change):
    token = bind(**request_data)
    current = dict(request_data, **change)
    assert not allowed(**current, read_grant=lambda: (token, current["revision"]))


@pytest.mark.parametrize(
    "change",
    [
        dict(scope=None),
        dict(operation=" "),
        dict(target=2),
        dict(question="bad\ninput"),
        dict(turn=True),
        dict(turn=1),
        dict(turn=8),
        dict(turn=2.0),
        dict(revision=False),
        dict(revision=-1),
        dict(revision=0.0),
        dict(refs=[]),
        dict(refs=("e2",)),
        dict(refs=["e1", "e1"]),
        dict(refs=["e0"]),
        dict(refs=["e01"]),
        dict(refs=["e1\n"]),
        dict(refs=["e１"]),
        dict(refs=["n1"]),
        dict(refs=[{}]),
        dict(refs=[True]),
    ],
)
def test_malformed_inputs_never_read_authority(request_data, change):
    args = dict(request_data, **change)
    with pytest.raises(ValueError, match="^Invalid confirmation binding$"):
        bind(**args)
    read = Mock()
    assert allowed(**args, read_grant=read) is False
    read.assert_not_called()


def test_no_grant_from_proposal_or_malformed_snapshot(request_data):
    token = bind(**request_data)
    for live in (
        None,
        "write",
        token,
        [token, 0],
        (token,),
        (token, 0, True),
        (None, 0),
        (token, False),
        (token, 0.0),
        (token.encode(), 0),
        ("非令牌", 0),
        ("write", 0),
    ):
        assert allowed(**request_data, read_grant=lambda live=live: live) is False


def test_authority_error_does_not_retry_or_disclose(request_data, capsys, caplog):
    read = Mock(side_effect=RuntimeError(request_data["question"]))
    assert allowed(**request_data, read_grant=read) is False
    read.assert_called_once_with()
    assert capsys.readouterr() == ("", "")
    assert not caplog.records


def test_evidence_changed_during_read(request_data):
    token = bind(**request_data)

    def read():
        request_data["refs"].pop()
        return token, 0

    assert not allowed(**request_data, read_grant=read)
