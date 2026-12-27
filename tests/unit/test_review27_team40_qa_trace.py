"""The citation QA length-stop flag is a boolean, never model content."""

import logging

import pytest

from packages.observability.safe import ProductionTraceSink, _safe_attributes


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [True, False, None, 1, 0, "private", {"answer": "private"}])
async def test_only_qa_failure_preserves_the_exact_boolean(caplog, value):
    attrs = {
        "output_limit_reached": value,
        "output_mode": "private",
        "raw_output": "private",
        "nested": {"output_limit_reached": value, "answer": "private"},
    }
    assert _safe_attributes(attrs) == {"nested": {}}
    sink = ProductionTraceSink()
    with caplog.at_level(logging.INFO, logger="agenthub.observability"):
        for name in ("knowledge.qa.output_failure", "knowledge.retrieve"):
            span = await sink.start_span(name, attrs)
            await span.end(attributes={"output_limit_reached": "private"}, status="error")
    qa, other = [record.trace_span for record in caplog.records if hasattr(record, "trace_span")]
    assert qa["span"] == "knowledge.qa.output_failure"
    assert "private" not in repr((qa, other))
    assert "output_limit_reached" not in other
    if type(value) is bool:
        assert qa["output_limit_reached"] is value
    else:
        assert "output_limit_reached" not in qa
