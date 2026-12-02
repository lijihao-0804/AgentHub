import pytest

from apps.worker.tasks import evaluation as evaluation_tasks
from packages.core.config.settings import Settings
from packages.evaluation.driver_router import EvaluationDriverRouter
from packages.memory.store import SqlAlchemyMemoryStore
from packages.threads.context import SqlAlchemyThreadContextProvider


@pytest.mark.asyncio
async def test_evaluation_runtime_reads_memory_without_learning_from_its_outputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        evaluation_tasks, "production_retrieval_components", lambda _settings: object()
    )
    monkeypatch.setattr(
        evaluation_tasks, "LangGraphCheckpointAdapter", lambda _database_url: object()
    )
    settings = Settings(environment="test", process_role="worker", _env_file=None)

    driver = await evaluation_tasks._build_driver(settings, factory=object())

    assert isinstance(driver, EvaluationDriverRouter)
    runtime_driver = driver.runtime_driver
    assert isinstance(runtime_driver.agent_run_service.memory_selector, SqlAlchemyMemoryStore)
    assert runtime_driver.agent_run_service.memory_writer is None
    # Evaluation executes the same published agent as production, and the interactive
    # driver opens every turn of a case on one thread. The runtime therefore needs a
    # thread-context provider or a multi-turn case loses the earlier turns and cannot
    # chain query_customer -> create_ticket. Threads are per case, so this cannot leak.
    provider = runtime_driver.agent_run_service.thread_context_provider
    assert isinstance(provider, SqlAlchemyThreadContextProvider)
    # The interactive driver shares that same composed service.
    assert driver.interactive_driver.scenarios.runtime is runtime_driver.agent_run_service
