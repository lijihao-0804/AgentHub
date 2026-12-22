"""A view event references one authorized item, not a copy of a page."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from apps.api import coach_feedback
from packages.core.errors.exceptions import AgentHubError

pytestmark = pytest.mark.asyncio


@pytest.fixture
def source(monkeypatch):
    access = SimpleNamespace(context=object(), agent_id=uuid4())
    thread, rid = uuid4(), uuid4()
    view = {
        "v": 1,
        "blocks": [
            dict(type="table", title="另一个组件", columns=["名称"], rows=[["不要附上"]]),
            dict(type="bars", title="剩余", labels=["甲", "乙"], values=[17, 42]),
        ],
    }
    row = SimpleNamespace(
        id=rid,
        thread_id=thread,
        status="SUCCEEDED",
        tool_call_count=0,
        presentation_kind=None,
        final_output="不要重复发送正文",
        interactive_view=view,
    )
    fetch = AsyncMock(return_value=row)
    monkeypatch.setattr(coach_feedback, "require_coach_run", fetch)
    event = dict(run_id=str(rid), block=1, frame=0)
    return access, thread, row, event, fetch


async def test_shared_projection_uses_only_current_selected_item(source):
    access, thread, row, event, fetch = source
    text = await coach_feedback.selection_material(None, access, thread, event)
    fetch.assert_awaited_once_with(
        None,
        access.context,
        thread_id=thread,
        agent_id=access.agent_id,
        run_id=row.id,
        status_only=True,
    )
    assert json.loads(text)["selected_state"]["value"] == 17
    assert not any(
        s in text for s in ["乙", "42", "不要", str(thread), str(row.id), str(access.agent_id)]
    )


@pytest.mark.parametrize(
    ("field", "val"),
    [
        ("status", "FAILED"),
        ("tool_call_count", 1),
        ("presentation_kind", "array"),
        ("final_output", " "),
        ("interactive_view", None),
    ],
)
async def test_never_use_unavailable_card(source, field, val):
    access, thread, row, event, _ = source
    setattr(row, field, val)
    with pytest.raises(AgentHubError) as err:
        await coach_feedback.selection_material(None, access, thread, event)
    assert err.value.status_code == 422


@pytest.mark.parametrize(
    "cue",
    [
        "session_id=client-value",
        "request " + str(uuid4()),
        "Bearer credential-test",
        "pwd=protected",
    ],
)
async def test_shared_public_caption_must_not_include_identifiers(source, cue):
    access, thread, row, event, _ = source
    row.interactive_view["blocks"][1] = dict(type="animation", problem_id=146)
    event["cue"] = cue
    with pytest.raises(AgentHubError) as err:
        await coach_feedback.selection_material(None, access, thread, event)
    assert err.value.code == "COACH_PRIVATE_INPUT"
    assert cue not in str(err.value)
