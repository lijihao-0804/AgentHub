from unittest.mock import Mock
from uuid import uuid4

import pytest

from apps.worker.tasks import approval_notifications as tasks
from apps.worker.workspace_rls import _owner
from packages.core.config import settings as config


@pytest.mark.asyncio
async def test_hooks_are_bound_to_their_own_workspace(monkeypatch):
    first, second, unconfigured = uuid4(), uuid4(), uuid4()
    settings = config.Settings(
        _env_file=None,
        testing=False,
        approval_webhook_enabled=True,
        approval_webhooks={
            key: {"url": "https://example.org/webhook/" + str(key), "secret": "test-key" * 6}
            for key in (first, second)
        },
    )
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(tasks, "get_settings", lambda: settings)
    enqueue, deliver = Mock(), Mock()
    monkeypatch.setattr(tasks.notify_workspace_approvals, "apply_async", enqueue)
    monkeypatch.setattr(tasks, "_deliver", deliver)
    tasks.notify_pending_approvals()
    assert [c.kwargs for c in enqueue.call_args_list] == [
        {"args": (str(k),), "expires": 30} for k in (first, second)
    ]
    deliver.assert_not_called()
    tasks.notify_workspace_approvals(str(second))
    assert deliver.call_args.args[0].workspace_id == second
    tasks.notify_workspace_approvals(str(unconfigured))
    deliver.assert_called_once()
    for name, args in (
        ("notify_workspace_approvals", {"workspace_id": str(unconfigured)}),
        ("notify_pending_approvals", {}),
    ):
        with pytest.raises(RuntimeError):
            await _owner(None, "agenthub." + name, args)
    assert "test-key" not in repr(settings) and "approval_webhooks" not in settings.model_dump()
