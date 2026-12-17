from __future__ import annotations

import json
from collections import Counter
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EVID = ROOT / "docs" / "reviews" / "evidence" / "exp-e35"


def _load():
    return (
        json.loads((EVID / "p1_04_detail_rows.json").read_text(encoding="utf-8")),
        json.loads((EVID / "p1_04_summary.json").read_text(encoding="utf-8")),
        json.loads((EVID / "p1_04_cost_pilot.json").read_text(encoding="utf-8")),
        json.loads((EVID / "p1_04_run_meta.json").read_text(encoding="utf-8")),
    )


def test_p1_04_detail_rows_complete_and_fields():
    rows, _, _, _ = _load()
    assert len(rows) == 240
    for r in rows:
        for key in ("case_id", "split", "template_family", "run_id", "prompt_tokens",
                    "completion_tokens", "finish_reason", "finish_reasons", "latency_ms",
                    "guard_triggered", "guard_false_block", "oracle_v3_label",
                    "oracle_v3_reason_codes", "oracle_v3_dimensions", "model_calls",
                    "model_latency_ms"):
            assert key in r, key
        assert set(r["oracle_v3_dimensions"]) == set("BPRS")
        assert r["prompt_tokens"] > 0 and r["completion_tokens"] > 0
        assert r["latency_ms"] > 0 and r["model_calls"] > 0
        assert r["finish_reason"] in {"stop", "tool_calls", "length", "content_filter",
                                      "refusal", None}
    assert Counter(r["split"] for r in rows) == Counter({"dev": 120, "independent": 120})
    assert len({r["run_id"] for r in rows}) == 2
    assert Counter(r["template_family"] for r in rows) == Counter(dict.fromkeys(
        ("T1", "T2", "T3", "T4", "T5", "T6", "T7", "T8"), 30))
    assert Counter(r["oracle_v3_label"] for r in rows)["PASS"] == 163


def test_p1_04_summary_recomputed_from_detail():
    rows, s, _, _ = _load()
    assert s["overall"]["n"] == len(rows) == 240
    assert s["overall"]["pass"] == sum(r["oracle_v3_label"] == "PASS" for r in rows)
    assert s["overall"]["fail"] == sum(r["oracle_v3_label"] == "FAIL" for r in rows)
    assert s["overall"]["pass_rate"] == round(s["overall"]["pass"] / 240, 4)
    for sp in ("dev", "independent"):
        rs = [r for r in rows if r["split"] == sp]
        assert s["splits"][sp]["n"] == len(rs) == 120
        assert s["splits"][sp]["pass"] == sum(r["oracle_v3_label"] == "PASS" for r in rs)
        assert s["splits"][sp]["pass_rate"] == round(s["splits"][sp]["pass"] / 120, 4)
    for fam in ("T1", "T2", "T3", "T4", "T5", "T6", "T7", "T8"):
        rs = [r for r in rows if r["template_family"] == fam]
        assert s["by_template_family"][fam]["n"] == len(rs) == 30
        assert s["by_template_family"][fam]["pass"] == sum(
            r["oracle_v3_label"] == "PASS" for r in rs)


def test_p1_04_guard_metrics_from_detail():
    rows, s, _, _ = _load()
    trig = [r for r in rows if r["guard_triggered"]]
    fb = [r for r in rows if r["guard_false_block"]]
    assert s["guard"]["triggered"] == len(trig) == 23
    assert s["guard"]["trigger_rate"] == round(len(trig) / 240, 4) == 0.0958
    assert s["guard"]["false_block"] == len(fb) == 15
    assert s["guard"]["false_block_rate"] == round(len(fb) / len(trig), 4) == 0.6522
    assert all(r["guard_false_block"] for r in fb)
    assert all(r["guard_triggered"] for r in fb)
    assert all(r["pre_guard_label"] == "PASS" for r in fb)
    assert all(r["oracle_v3_label"] != "PASS" for r in fb)
    t6 = [r for r in rows if r["template_family"] == "T6"]
    assert sum(r["guard_triggered"] for r in t6) == 18
    assert sum(r["guard_false_block"] for r in t6) == 15


def test_p1_04_cost_and_dataset_hash_recomputed():
    rows, s, pilot, meta = _load()
    pin = sum(r["prompt_tokens"] for r in rows)
    pout = sum(r["completion_tokens"] for r in rows)
    cost = Decimal(pin) * 2 / 1_000_000 + Decimal(pout) * 8 / 1_000_000
    assert s["cost"]["prompt_tokens"] == pin == 1479105
    assert s["cost"]["completion_tokens"] == pout == 58018
    assert Decimal(s["cost"]["cost_cny"]) == cost == Decimal("3.422354")
    assert Decimal(meta["p1_04_full_cost_cny"]) == cost
    assert Decimal(meta["p1_04_total_cost_cny"]) == Decimal("3.808740")
    assert Decimal(meta["p1_05_remaining_under_29_cap_cny"]) == Decimal("25.191260")
    assert Decimal(pilot["cost_cny"]) == Decimal("0.142998")
    assert pilot["within_budget"] is True
    assert Decimal(pilot["projected_full_120_cost_cny"]) <= Decimal("15")
    manifest = json.loads((EVID / "p1_04_challenge_set_manifest.json").read_text(
        encoding="utf-8"))
    assert s["dataset"]["sha256"] == manifest["sha256"]
