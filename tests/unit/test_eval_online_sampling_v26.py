"""V2-6 unit: deterministic online sampling."""

from __future__ import annotations

from packages.evaluation.online import inclusion_bucket, is_included


def test_sampling_is_deterministic_and_thread_clustered() -> None:
    a = inclusion_bucket(salt="s", workspace_id="w", thread_id="t1")
    assert a == inclusion_bucket(salt="s", workspace_id="w", thread_id="t1")
    # Same thread -> same inclusion decision regardless of run.
    assert is_included(salt="s", workspace_id="w", thread_id="t1", rate_bps=0) is False
    assert is_included(salt="s", workspace_id="w", thread_id="t1", rate_bps=10000) is True


def test_rate_bounds() -> None:
    excluded = sum(
        1
        for i in range(200)
        if is_included(salt="s", workspace_id="w", thread_id=f"t{i}", rate_bps=0)
    )
    assert excluded == 0
    all_included = sum(
        1
        for i in range(50)
        if is_included(salt="s", workspace_id="w", thread_id=f"t{i}", rate_bps=10000)
    )
    assert all_included == 50
