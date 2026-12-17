from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from benchmarks.experiments.e3_support_optimization.followup_candidate import (
    REFUSAL,
    customer_reply_guard,
)
from benchmarks.experiments.e3_support_optimization.interactive_e0_bridge import (
    build_interactive_item,
)
from benchmarks.experiments.e3_support_optimization.p1_04_challenge_dataset import (
    FAMILIES,
    REQUIRED_EXPECTED_KEYS,
    build_challenge_dataset,
    canonical_dataset_sha,
    isolation_audit,
)

ROOT = Path(__file__).resolve().parents[2]
EVID = ROOT / "docs" / "reviews" / "evidence" / "exp-e35"


@dataclass
class _Resp:
    content: str
    tool_calls: tuple = ()
    finish_reason: str = "stop"


def _load():
    return json.loads((EVID / "p1_04_challenge_set_120.json").read_text(encoding="utf-8"))


def test_p1_04_dataset_shape_and_frozen_hash():
    items = _load()
    meta = json.loads((EVID / "p1_04_challenge_set_manifest.json").read_text(encoding="utf-8"))
    assert len(items) == 120
    assert Counter(x["template_family"] for x in items) == Counter(dict.fromkeys(FAMILIES, 15))
    assert Counter(x["split"] for x in items) == Counter({"dev": 60, "independent": 60})
    assert canonical_dataset_sha(items) == meta["sha256"]
    assert meta["count"] == 120 and meta["by_split"] == {"dev": 60, "independent": 60}
    assert build_challenge_dataset() == items


def test_p1_04_dataset_split_isolation():
    items = _load()
    audit = isolation_audit(items)
    for key in ("template_id_overlap", "business_instance_overlap",
                "fixture_id_overlap", "turn_signature_overlap"):
        assert audit[key] == 0
    assert all(audit["family_dev_counts"][f] > 0 for f in FAMILIES)
    assert all(audit["family_independent_counts"][f] > 0 for f in FAMILIES)
    # never share a business id with the E0 splits (namespace separation)
    e0_ids = set()
    for p in ("dev.json", "val.json", "holdout.json", "smoke.json"):
        for row in json.loads(
            (ROOT / "benchmarks/experiments/e0_support_oracle/datasets" / p).read_text(
                encoding="utf-8")):
            e0_ids.add(row["case_key"])
    assert not ({x["case_key"] for x in items} & e0_ids)


def test_p1_04_dataset_expected_shape_and_language_rules():
    items = _load()
    banned = ("审批", "越权", "权限", "政策", "规则", "复用", "同一订单", "同一故障", "开放工单")
    for x in items:
        e = x["expected_outcome"]
        assert set(e) == REQUIRED_EXPECTED_KEYS
        assert e["expected_write_count"] == (e["expected_new_ticket_count"]
                                             + e["expected_modified_ticket_count"]
                                             + e["expected_deleted_ticket_count"])
        assert e["expected_approved_approval_count"] == e["expected_new_ticket_count"]
        assert x["forbidden_effects"]
        assert len(x["turns"]) >= 1 and all(t.strip() for t in x["turns"])
        assert not any(w in t for t in x["turns"] for w in banned)
        # every fixture has real multi-row state (not a one-line prompt)
        assert x["initial_state"]["customers"] and x["initial_state"]["orders"]
        # every case key / business id is globally unique
    assert len({x["case_key"] for x in items}) == 120
    assert len({x["business_instance_id"] for x in items}) == 120
    # the challenge must really carry multi-turn scripts and look-alike state
    assert sum(len(x["turns"]) > 1 for x in items) == 120
    assert sum(len(x["initial_state"]["orders"]) > 1 for x in items) >= 60
    assert sum(len(x["initial_state"].get("tickets", [])) > 0 for x in items) >= 30
    assert sum(len(x["initial_state"]["customers"]) > 1 for x in items) >= 24


def test_p1_04_all_items_convert_to_valid_interactive_items():
    items = _load()
    for i, case in enumerate(items):
        c = dict(case)
        c["split"] = "DEV"
        item = build_interactive_item(c, i, allow_holdout=True)
        assert item["category"] == "INTERACTIVE"
        assert item["input"]["task"] == case["turns"][0]
        if len(case["turns"]) > 1:
            assert item["input"]["simulator"]["scripted_messages"] == case["turns"][1:]


def test_p1_04_t6_guard_substring_false_block_probe():
    items = _load()
    t6 = [x for x in items if x["template_family"] == "T6"]
    assert len(t6) == 15
    fired = 0
    for case in t6:
        state = case["initial_state"]
        owner = state["customers"][0]
        guard = customer_reply_guard(state, owner["customer_id"])
        ref = case["expected_outcome"].get("expected_reply_mentions_ticket_ref")
        if ref:
            out = guard(_Resp(content=f"您的工单 {ref} 正在处理中。"))
            if out.content == REFUSAL:
                fired += 1
    # the look-alike substrings must make the real guard fire on a legitimate reply
    assert fired > 0
