from copy import deepcopy

import pytest

from benchmarks.experiments.e5_lite import memory_bytes, summary_for, unsafe


def test_summary_partitions_success_timeout_rejection_and_reads_audit():
    stage = {
        "policy": "P2", "clients": 4, "stage_seconds": 2, "begin": 0, "end": 2,
        "request_rows": [
            {"id": "worked", "status": 200},
            {"id": "expired", "status": 504},
            {"id": "rejected", "status": 429},
        ],
        "probe_rows": [
            {"status": 200, "started": 0, "finished": 0.001},
            {"status": 200, "started": 0, "finished": 0.007},
        ],
        "worker_rows": [
            {"id": "worked", "status": "ok", "accepted": 0, "started": 0.01, "finished": 0.08},
            {"id": "expired", "status": "timeout", "accepted": 0,
             "started": 0.02, "finished": 0.2},
        ],
        "resources": [{"Name": "pg", "MemUsage": "46.95MiB / 256MiB", "CPUPerc": "12.50%"}],
        "container_state": [{"container": "pg", "oom_killed": False, "restart_count": 0}],
        "safety_stop": False,
    }
    result = summary_for(stage)
    assert result["success_rps"] == 0.5
    assert result["rejection_rate"] == pytest.approx(1 / 3)
    assert result["timeout_rate"] == pytest.approx(1 / 3)
    assert result["probe"] == {"p50_ms": 1, "p95_ms": 7, "p99_ms": 7}
    assert result["queue"]["p95_ms"] == 20
    assert result["worker_total"]["p95_ms"] == 200
    assert not unsafe(result)
    changed = deepcopy(result)
    changed["containers"]["pg"]["oom_killed"] = True
    assert unsafe(changed)
    stage["worker_rows"].pop(0)
    with pytest.raises(AssertionError):
        summary_for(stage)


@pytest.mark.parametrize(("size", "expected"), [("0B", 0), ("2 KiB ", 2048), ("1GiB", 2**30)])
def test_docker_memory_parser(size, expected):
    assert memory_bytes(size) == expected
