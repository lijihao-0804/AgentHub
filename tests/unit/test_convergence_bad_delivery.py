import pytest

from apps.worker.tasks import knowledge


@pytest.mark.parametrize("input_id", [None, {}, ["redact-me"], "redact-me", 0])
def test_malformed_message_is_dropped_before_opening_worker_resources(
    input_id, caplog, monkeypatch
):
    monkeypatch.setattr(knowledge, "get_settings", lambda: pytest.fail("worker started"))
    knowledge.process_knowledge_ingestion.run(input_id)
    assert "knowledge_ingestion_invalid_delivery" in caplog.text
    assert "redact-me" not in caplog.text
