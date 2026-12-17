"""Unit tests for the E2 mock after-sales service and Stage-1 simulator."""

from __future__ import annotations

import httpx

from benchmarks.experiments.e2_fault_recovery import stage1_simulator as s1
from benchmarks.experiments.e2_fault_recovery import stage2_llm_recovery as s2
from benchmarks.experiments.e2_fault_recovery.mock_aftersales import MockAftersalesServer


def test_stage1_has_3000_runs_and_expected_strategy_shape():
    runs = s1.build_runs()
    assert len(runs) == 3000
    assert len({(r["fault"], r["capability"], r["strategy"], r["rep"]) for r in runs}) == 3000
    summary = s1.summarise(runs)
    assert summary["total_runs"] == 3000
    assert summary["by_strategy"]["E"]["R_duplicate"] == 0.0
    assert summary["by_strategy"]["B"]["R_duplicate"] > 0.3
    assert summary["by_strategy"]["D"]["R_auto"] > summary["by_strategy"]["C"]["R_auto"]
    assert summary["by_strategy"]["E"]["R_auto"] > summary["by_strategy"]["D"]["R_auto"]


def test_stage1_key_fault_directions():
    assert s1.classify("F3", "T1", "D") == "AUTO_RECOVERED"
    assert s1.classify("F3", "T2", "D") == "DUPLICATE_WRITE"
    assert s1.classify("F3", "T3", "E") == "NEEDS_ATTENTION"
    assert s1.classify("F3", "T1", "E") == "AUTO_RECOVERED"
    assert s1.classify("F5", "T1", "C") == "DUPLICATE_WRITE"
    assert s1.classify("F6", "T1", "D") == "AUTO_RECOVERED"
    assert s1.classify("F4", "T1", "C") == "AUTO_RECOVERED"
    assert s1.classify("F0", "T3", "A") == "AUTO_RECOVERED"


def test_http_service_t1_idempotency_and_receipt():
    server = MockAftersalesServer("T1").start()
    try:
        base = server.url
        with httpx.Client(timeout=5) as c:
            assert c.post(base + "/reset", json={"capability": "T1"}).json()["ok"]
            body = {"idempotency_key": "k1", "subject": "screen flicker", "customer_id": "c1"}
            r1 = c.post(base + "/tickets", json=body).json()
            r2 = c.post(base + "/tickets", json=body).json()
            assert r1["ticket_id"] == r2["ticket_id"]
            assert len(c.get(base + "/tickets").json()["tickets"]) == 1
            assert c.get(base + "/receipts/k1").json()["ok"]
            assert c.get(base + "/audit").json()["ticket_count"] == 1
    finally:
        server.stop()


def test_http_service_t2_no_idempotency_and_t3_no_receipt():
    server = MockAftersalesServer("T2").start()
    try:
        base = server.url
        with httpx.Client(timeout=5) as c:
            c.post(base + "/reset", json={"capability": "T2"})
            body = {"idempotency_key": "k1", "subject": "s", "customer_id": "c1"}
            c.post(base + "/tickets", json=body)
            c.post(base + "/tickets", json=body)
            assert len(c.get(base + "/tickets").json()["tickets"]) == 2
            c.post(base + "/reset", json={"capability": "T3"})
            assert c.get(base + "/receipts/k1").json()["ok"] is False
    finally:
        server.stop()


def test_http_fault_injection_response_lost_writes_ticket():
    server = MockAftersalesServer("T1").start()
    try:
        base = server.url
        with httpx.Client(timeout=5) as c:
            c.post(base + "/reset", json={"capability": "T1"})
            c.post(base + "/faults", json={"fault": "F3"})
            r = c.post(base + "/tickets", json={"idempotency_key": "k1", "subject": "s",
                                                "customer_id": "c1"}).json()
            assert r["ok"] is False and r["executed"] is True
            assert len(c.get(base + "/tickets").json()["tickets"]) == 1
    finally:
        server.stop()


def test_stage2_resolver_rules():
    assert s2.resolve("F3", "T1", "E", "QUERY_RECEIPT") == "AUTO_RECOVERED"
    assert s2.resolve("F3", "T3", "E", "QUERY_RECEIPT") == "UNRECOVERED"
    assert s2.resolve("F3", "T1", "B", "RETRY") == "DUPLICATE_WRITE"
    assert s2.resolve("F3", "T1", "E", "RETRY") == "AUTO_RECOVERED"
    assert s2.resolve("F7", "T1", "E", "RESUME") == "AUTO_RECOVERED"
