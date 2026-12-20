from benchmarks.experiments.e4_rag_e2e.export_wave7_6_7b_bis import resolve_attempts


def test_resolve_attempts_indexes_terminal_usage_by_logical_key() -> None:
    indexed = resolve_attempts(
        [
            {"event": "reserve", "logical_key": "k"},
            {
                "event": "settle",
                "logical_key": "k",
                "latency_ms": 12.5,
                "input_tokens": 10,
                "output_tokens": 4,
            },
        ]
    )
    assert indexed["k"]["latency_ms"] == 12.5
    assert indexed["k"]["input_tokens"] == 10
