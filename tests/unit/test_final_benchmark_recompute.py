"""Positive and negative controls for Final Benchmark observation-level recomputation."""

from __future__ import annotations

import json
from copy import deepcopy

import pytest

from scripts.final_benchmark_recompute import (
    OBS_DIR,
    verify_all,
    verify_e1,
    verify_e2,
    verify_e3,
    verify_e4,
)


def test_final_benchmark_all_observations_recompute_cleanly():
    res = verify_all(OBS_DIR)
    assert res["status"] == "PASS"


def test_e1_rejects_tampered_pass3():
    data = json.loads((OBS_DIR / "e1_customer_service.json").read_text(encoding="utf-8"))
    bad = deepcopy(data)
    bad["summary"]["candidate_pass3"] += 1
    with pytest.raises(ValueError, match="candidate_pass3"):
        verify_e1(bad)


def test_e2_rejects_duplicate_question_id():
    data = json.loads((OBS_DIR / "e2_rag.json").read_text(encoding="utf-8"))
    bad = deepcopy(data)
    bad["e2e_observations"][1]["id"] = bad["e2e_observations"][0]["id"]
    with pytest.raises(ValueError, match="600 unique"):
        verify_e2(bad)


def test_e3_rejects_flipped_false_pass():
    data = json.loads((OBS_DIR / "e3_judge.json").read_text(encoding="utf-8"))
    bad = deepcopy(data)
    for r in bad["observations"]:
        if r["gold"] == "FAIL":
            r["arm_e"] = "PASS"
            break
    with pytest.raises(ValueError, match="acc mismatch|f2p mismatch"):
        verify_e3(bad)


def test_e4_rejects_mismatched_intersection_p50():
    data = json.loads((OBS_DIR / "e4_latency.json").read_text(encoding="utf-8"))
    bad = deepcopy(data)
    bad["summary"]["ttft_ms_on_common_intersection"]["candidate_p50"] += 50.0
    with pytest.raises(ValueError, match="cand ttft p50"):
        verify_e4(bad)
