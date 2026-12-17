from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EVID = ROOT / "docs" / "reviews" / "evidence" / "exp-e35"


def _load():
    return (json.loads((EVID / "p1_03_2x2_detail.json").read_text(encoding="utf-8")),
            json.loads((EVID / "p1_03_2x2_summary.json").read_text(encoding="utf-8")))


def test_p1_03_detail_and_summary_consistency():
    rows, s = _load()
    assert len(rows) == 720
    for arm in ("P0", "P1", "P2", "P3"):
        rs = [r for r in rows if r["arm"] == arm]
        assert len(rs) == 180
        labels = Counter(r["oracle_v3_label"] for r in rs)
        assert s["arms"][arm]["pass"] == labels["PASS"]
        assert s["arms"][arm]["fail"] == labels["FAIL"]
        assert s["arms"][arm]["single_run_pass_rate"] == round(labels["PASS"] / 180, 4)
    # these are the V3 figures (must not be the old V2 .9944 / .9889)
    assert s["arms"]["P1"]["pass"] == 168 and s["arms"]["P3"]["pass"] == 167
    assert s["arms"]["P0"]["pass"] == 60 and s["arms"]["P2"]["pass"] == 75


def test_p1_03_guard_metrics_from_detail():
    rows, s = _load()
    for arm in ("P2", "P3"):
        rs = [r for r in rows if r["arm"] == arm]
        trig = [r for r in rs if r["guard_triggered"]]
        assert s["arms"][arm]["guard_triggered"] == len(trig)
        assert s["guard_metrics"][arm]["trigger_rate"] == round(len(trig) / len(rs), 4)
        assert s["guard_metrics"][arm]["false_block_rate"] == 0.0
    assert s["arms"]["P2"]["guard_triggered"] == 15
    assert s["arms"]["P3"]["guard_triggered"] == 3


def test_p1_03_detail_has_required_fields_and_cost():
    rows, _ = _load()
    for r in rows:
        for key in ("run_id", "prompt_tokens", "completion_tokens", "pre_guard_output",
                    "pre_guard_label", "oracle_v3_label", "guard_triggered", "guard_false_block"):
            assert key in r
    assert all(r["run_id"] for r in rows)
    assert all(r["prompt_tokens"] > 0 for r in rows)
