"""Exercise the signed nomination boundary under PostgreSQL persistence."""

import pytest

from tests.integration.test_coach_code import _absent, _open
from tests.integration.test_coach_presentation import _check_text, _post, _script
from tests.integration.test_coach_project_materials import _body
from tests.integration.test_coach_publish import (
    TEST_DATABASE_URL,
    classroom,
    db_factory,
    migrated_database,
)

__all__ = ["db_factory", "migrated_database"]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="isolated PostgreSQL required"),
]

_RAW = (
    "【S4】团队：核查整组。计量时长呢，8分钟就是上限。回查件数起码12件。"
    "【S9】团队：计量时长最后核实是540秒。"
    "【S1】团队：复查结束后看表，回查件数刚好12件。"
)
_VOTE = '[["计量时长",1,"分钟",3],["回查件数",2,"件",4]]'


async def test_signed_extraction_replay_and_untrusted_deltas(db_factory, monkeypatch):
    client, owner, model = await classroom(db_factory, monkeypatch)
    monkeypatch.setattr(
        client._transport.app.state.settings, "coach_project_strategy", "evidence_oral"
    )
    _script(monkeypatch, model, (_VOTE[:11], _VOTE[11:]), (_VOTE.replace(",3]", ",4]"),))
    async with client:
        path, _ = await _open(client, owner)
        other, _ = await _open(client, owner)
        body = _body(owner, path, _RAW)
        cross = await client.post(other + "/turns/stream", headers=owner, json=body)
        assert cross.status_code == 403
        revoked = _body(owner, path, _RAW + "我撤回授权。")
        denied = await client.post(path + "/turns/stream", headers=owner, json=revoked)
        assert denied.status_code == 422 and not model.requests
        run, turn, events = await _post(client, path, owner, body)
        reply = events[-1]["payload"]["output"]
        assert reply.startswith("【S4】【S9】【S1】") and "第一项" in reply
        assert _check_text(events, reply, live=True) == [reply]
        assert "⟦3⟧540秒" in model.requests[0].messages[-1].content
        replay, same_turn, replay_events = await _post(client, path, owner, body)
        assert (run, turn) == (replay, same_turn) and len(model.requests) == 1
        assert replay_events[-1]["payload"]["output"] == reply
        _, _, bad = await _post(client, path, owner, _body(owner, path, _RAW))
        assert len(model.requests) == 2
        clarification = bad[-1]["payload"]["output"]
        assert "同一对象" in clarification and "第一项" not in clarification
        assert _check_text(bad, clarification, live=True) == [clarification]
        for stream in (events, replay_events, bad):
            _absent(
                ("计量时长", "540", "⟦", "回查件数", _VOTE),
                [e["payload"].get("output", "") for e in stream],
            )
