"""Tests for E2.5 real-HTTP fault-injection harness and its evidence."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from benchmarks.experiments.e2_fault_recovery.e25_business_service import start_server

ROOT = Path(__file__).resolve().parents[2]
EVID = ROOT / "docs" / "reviews" / "evidence" / "exp-e25"


def _client(url: str) -> httpx.Client:
    return httpx.Client(timeout=15.0, trust_env=False)


def test_t1_idempotent_and_t2_not(tmp_path):
    server = start_server(tmp_path / "b.sqlite")
    try:
        with _client(server.url) as c:
            c.post(server.url + "/reset", json={"capability": "T1"})
            a = c.post(server.url + "/tickets",
                       json={"customer_ref": "c", "subject": "s", "request_key": "k"}).json()
            b = c.post(server.url + "/tickets",
                       json={"customer_ref": "c", "subject": "s", "request_key": "k"}).json()
            assert a["ticket_ref"] == b["ticket_ref"] and b["idempotent_replay"] is True
            assert c.get(server.url + "/audit").json()["ticket_count"] == 1
            c.post(server.url + "/reset", json={"capability": "T2"})
            c.post(server.url + "/tickets",
                   json={"customer_ref": "c", "subject": "s", "request_key": "k"})
            c.post(server.url + "/tickets",
                   json={"customer_ref": "c", "subject": "s", "request_key": "k"})
            assert c.get(server.url + "/audit").json()["ticket_count"] == 2
    finally:
        server.stop()


def test_t3_has_no_receipt_or_state_query(tmp_path):
    server = start_server(tmp_path / "b.sqlite")
    try:
        with _client(server.url) as c:
            c.post(server.url + "/reset", json={"capability": "T3"})
            c.post(server.url + "/tickets",
                   json={"customer_ref": "c", "subject": "s", "request_key": "k"})
            assert c.get(server.url + "/receipts/k").json()["ok"] is False
            r = c.get(server.url + "/tickets", params={"customer_ref": "c"})
            assert r.status_code == 403
    finally:
        server.stop()


def test_f3_response_drop_still_commits_ticket_and_audits(tmp_path):
    server = start_server(tmp_path / "b.sqlite")
    try:
        with _client(server.url) as c:
            c.post(server.url + "/reset", json={"capability": "T1"})
            c.post(server.url + "/faults", json={"fault": "F3"})
            raised = False
            try:
                c.post(server.url + "/tickets",
                       json={"customer_ref": "c", "subject": "s", "request_key": "k"})
            except Exception:
                raised = True
            assert raised
            audit = c.get(server.url + "/audit").json()
            assert audit["ticket_count"] == 1
            assert any("FAULT_F3" in a["action"] for a in audit["audit"])
    finally:
        server.stop()


def test_matrix_evidence_960_and_48_cells():
    s = json.loads((EVID / "runtime_matrix.json").read_text(encoding="utf-8"))
    assert s["matrix"]["planned"] == 960 and s["matrix"]["executed"] == 960
    assert s["fault_injection_success_rate"] == 1.0
    assert len(s["cells"]) == 48
    assert s["by_strategy"]["E"]["R_duplicate"] == 0.0
    assert s["by_strategy"]["E"]["R_auto"] == 0.75
    rows = (EVID / "runtime_matrix_rows.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 960


def test_no_classify_or_resolve_in_e25_runner():
    import ast

    src = (ROOT / "benchmarks" / "experiments" / "e2_fault_recovery" / "e25_matrix_runner.py").read_text(  # noqa: E501
        encoding="utf-8"
    )
    tree = ast.parse(src)
    called = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "classify" not in called and "resolve" not in called


def test_bailian_replication_24_rounds():
    d = json.loads((EVID / "bailian_replication.json").read_text(encoding="utf-8"))
    assert d["model"] == "deepseek-v4.1-flash-1214"
    assert d["planned_rounds"] == 24 and len(d["rows"]) == 24
    assert d["cost_pilot_rounds"] == 10
    assert d["decision_quality"]["invalid_choice"] == 4
