"""Negative and positive controls for observation-level Sprint 5 recomputation."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest

from scripts.sprint5_recompute import OBS_PATH, RESULTS_PATH, verify_all


@pytest.fixture()
def archives():
    return (
        json.loads(RESULTS_PATH.read_text(encoding="utf-8")),
        json.loads(OBS_PATH.read_text(encoding="utf-8")),
    )


def test_real_archives_recompute_cleanly(archives):
    data, obs = archives
    out = verify_all(data, obs)
    assert out["status"] == "PASS"


def test_tampered_denominator_is_rejected(archives):
    data, obs = archives
    bad_data = deepcopy(data)
    bad_data["latency_and_m1"]["public_https_sse_60"]["first_attempt_ok"] += 1
    with pytest.raises(ValueError, match="first_attempt_ok"):
        verify_all(bad_data, obs)


def test_flipped_verdict_is_rejected(archives):
    data, obs = archives
    bad_obs = deepcopy(obs)
    bad_obs["judge_holdout_48"][0]["cand_preds"][1] = "PASS"
    with pytest.raises(ValueError, match="candidate_exact|cand f2p"):
        verify_all(data, bad_obs)


def test_deleted_cluster_is_rejected(archives):
    data, obs = archives
    bad_obs = deepcopy(obs)
    bad_obs["oral_interview_60"].pop()
    with pytest.raises(ValueError, match="oral 60"):
        verify_all(data, bad_obs)


def test_duplicate_record_id_is_rejected(archives):
    data, obs = archives
    bad_obs = deepcopy(obs)
    bad_obs["public_rag_main_240"][1]["id"] = bad_obs["public_rag_main_240"][0]["id"]
    with pytest.raises(ValueError, match="rag main 240"):
        verify_all(data, bad_obs)
