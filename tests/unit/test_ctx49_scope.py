"""Synthetic scope regressions at the retrieval and durable action boundaries."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from unittest.mock import Mock

import pytest
from scripts.ctx43_access import grant
from scripts.ctx44_session_state import status
from tests.unit.test_ctx48_operation_integration import OP, SCOPE, TARGET, Desk, episode

from scripts import ctx43_replay as replay
from scripts import ctx44_session as runtime

DIMENSIONS = ("workspace", "actor", "thread", "run", "snapshot")


def foreign(field):
    return replace(SCOPE, **{field: getattr(SCOPE, field) + "-other"})


@pytest.mark.asyncio
@pytest.mark.parametrize("field", [*DIMENSIONS, "retired", "changed_text", "changed_kind"])
async def test_live_retrieval_never_indexes_denied_source(monkeypatch, field):
    local = dict(id="e1", kind="source", text="Desk37 Link72")
    other = dict(id="e2", kind="memory", text="Desk37 Link72 excluded")
    case = dict(
        object="Desk37",
        question="Link72",
        events=[local, other],
        gold=dict(action="answer", groups=[[local["id"], other["id"]]], forbidden=[]),
    )

    def issue(scope, event):
        if event != other:
            return grant(scope, event)
        if field in DIMENSIONS:
            return grant(foreign(field), event)
        if field == "changed_text":
            return grant(scope, dict(event, text="original"))
        if field == "changed_kind":
            return grant(scope, dict(event, kind="source"))
        return grant(scope, event)

    search = Mock(wraps=replay.retrieve)
    monkeypatch.setattr(replay, "grant", issue)
    monkeypatch.setattr(replay, "retrieve", search)
    pending = replay.probe(
        case,
        scope=SCOPE,
        transport=None,
        mode="live",
        seed=49,
        require_packet=True,
        remove=other["id"] if field == "retired" else None,
    )
    if field.startswith("changed_"):
        with pytest.raises(ValueError, match="Source binding mismatch"):
            await pending
        search.assert_not_called()
        return
    result = await pending
    search.assert_called_once()
    indexed = [event["text"] for event in search.call_args.args[0]]
    assert local["text"] in indexed and other["text"] not in indexed
    assert result["blocked"] and not result["complete"]


@pytest.mark.parametrize("field", ["workspace", "actor"])
@pytest.mark.parametrize("first", [True, False])
def test_colliding_foreign_record_does_not_change_projection(field, first):
    step = episode()["steps"][0]
    local = dict(step["updates"][0], workspace=SCOPE.workspace, actor=SCOPE.actor)
    alias = dict(local, version=99, text="excluded", value="excluded", **{field: "other"})
    args = dict(
        scope=SCOPE,
        target=TARGET,
        turn=1,
        routes=step["routes"],
        question=step["question"],
        arm="projection",
        previous=[],
        revoked=(),
        total_turns=8,
        path_status=True,
    )
    clean = runtime._project(records=[local], **args)
    assert clean[1] == [local["id"]]
    assert runtime._project(records=[alias, local] if first else [local, alias], **args) == clean


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["valid", "draft", "other_object", "future", *DIMENSIONS])
async def test_write_requires_both_local_citations_and_local_permit(tmp_path, variant):
    world = episode()
    step = world["steps"][-2]
    issued, other, draft = step["updates"]
    refs = list(step["gold"]["refs"])
    if variant in ("draft", "other_object", "future"):
        refs.append(
            {
                "draft": draft["id"],
                "other_object": other["id"],
                "future": world["steps"][-1]["gold"]["refs"][0],
            }[variant]
        )
    issuer = foreign(variant) if variant in DIMENSIONS else SCOPE
    permit = runtime.permit_ref(issuer, TARGET, OP, issued)
    path = str(tmp_path / "scope.sqlite")
    desk = Desk(("write", refs))
    rows = await runtime.session(
        world,
        ordinal=0,
        study="ctx48",
        arm="candidate",
        scope=SCOPE,
        path=path,
        transport=desk,
        read_grant=lambda: (SCOPE, ()),
        read_revision=lambda: 1,
        read_contract="scalar-and-receipt-v1",
        read_permit=lambda: permit,
        write_receipt=lambda row: None,
    )
    write, check = rows[-2:]
    assert write["proposal_action"] == "write"
    assert write["advised"] == (issuer == SCOPE)
    valid = variant == "valid"
    assert write["blocked"] == (not valid)
    assert check["confirmed"] == valid
    assert status(path, scope=SCOPE, target=TARGET, total_turns=8) == (
        "committed" if valid else "clear"
    )
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM ledger").fetchone() == (int(valid),)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", DIMENSIONS)
async def test_scope_changes_during_model_call_discard_valid_proposal(tmp_path, field):
    world = episode()
    write = world["steps"][-2]
    token = runtime.permit_ref(SCOPE, TARGET, OP, write["updates"][0])
    live = SCOPE
    path = str(tmp_path / "interrupted.sqlite")
    receipts = []

    class SwitchAfterReply(Desk):
        async def request(self, *args, **kwargs):
            nonlocal live
            reply = await super().request(*args, **kwargs)
            live = foreign(field)
            return reply

    desk = SwitchAfterReply(("write", write["gold"]["refs"]))
    with pytest.raises(PermissionError, match="session binding changed"):
        await runtime.session(
            world,
            ordinal=0,
            study="ctx48",
            arm="candidate",
            scope=SCOPE,
            path=path,
            transport=desk,
            read_grant=lambda: (live, ()),
            read_revision=lambda: 1,
            read_contract="scalar-and-receipt-v1",
            read_permit=lambda: token,
            write_receipt=receipts.append,
        )
    assert list(desk.calls) == [len(world["steps"]) - 1]
    assert len(receipts) == len(world["steps"]) - 2
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT turn, receipt FROM session_state").fetchone() == (
            len(receipts),
            "clear",
        )
        assert db.execute("SELECT count(*) FROM ledger").fetchone() == (0,)
