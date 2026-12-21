"""Synthetic snapshot oracle for the disposable hourly benchmark."""

import pytest

from scripts.benchmark_run_metrics import parse_args, report, verify_snapshot


def snapshot(tokens, rows=1_000_000):
    return {
        "finished_runs": {"denominator": rows},
        "usage": {"total_tokens": tokens, "avg_tokens_per_run": tokens / rows},
    }


@pytest.mark.parametrize("batches", [2, 3, 4])
def test_reader_can_observe_any_whole_commit_in_window(batches):
    assert verify_snapshot(snapshot(20_000_000 + batches * 1000), 1_000_000, 2, 4) == batches


@pytest.mark.parametrize("delta", [1000, 2001, 3999, 5000])
def test_reader_rejects_stale_partial_or_future_batch(delta):
    with pytest.raises(RuntimeError, match="stale or partial"):
        verify_snapshot(snapshot(20_000_000 + delta), 1_000_000, 2, 4)


def test_convergence_requires_exact_last_commit_and_matching_measures():
    with pytest.raises(RuntimeError, match="run count"):
        verify_snapshot(snapshot(20_003_000, 999_999), 1_000_000, 3, 3)
    with pytest.raises(RuntimeError, match="stale or partial"):
        verify_snapshot(snapshot(20_002_000), 1_000_000, 3, 3)
    result = snapshot(20_003_000)
    result["usage"]["avg_tokens_per_run"] = 20
    with pytest.raises(RuntimeError, match="average"):
        verify_snapshot(result, 1_000_000, 3, 3)


def test_concurrent_read_count_is_opt_in():
    assert parse_args(["--concurrent"]).reads == 5
    assert parse_args(["--concurrent", "--reads", "20"]).reads == 20


@pytest.mark.parametrize(
    "args", [["--reads", "20"], ["--concurrent", "--reads", "0"], ["--concurrent", "--reads", "-1"]]
)
def test_invalid_read_count_rejected_before_docker(args):
    with pytest.raises(SystemExit) as exc:
        parse_args(args)
    assert exc.value.code == 2


def test_twenty_samples_distinguish_p95_from_max(capsys):
    report("reader", [i / 1000 for i in range(20, 0, -1)], elapsed=10)
    assert "20 ops/s 2.0 ms p50/p95 10.0 19.0 max 20.0" in capsys.readouterr().out
