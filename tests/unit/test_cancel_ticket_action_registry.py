from packages.tools.actions import ActionRegistry


class _Executor:
    pass


def test_cancel_ticket_executor_is_unregistered_by_default():
    registry = ActionRegistry(session_factory=object())
    assert registry.resolve("cancel_ticket") is None


def test_cancel_ticket_executor_requires_explicit_registry_argument():
    executor = _Executor()
    registry = ActionRegistry(session_factory=object(), cancel_ticket_executor=executor)
    assert registry.resolve("cancel_ticket") is executor
