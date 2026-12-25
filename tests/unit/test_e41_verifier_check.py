"""Independent coverage and negative controls for the DEV verifier harness."""

from collections import Counter

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.environments import trial_audit
from scripts.eval41_verifier_check import self_check


@pytest.fixture
def root(tmp_path):
    return tmp_path


def test_three_domain_prior_labels_and_real_audit(root, monkeypatch):
    audit = trial_audit.audit_episode
    traces = []

    def inspect(data, assertions, observed):
        trace = observed["transaction_trace"]
        assert observed["trace_hash"] == canonical_json_hash(trace)
        assert observed["input_hash"] == canonical_json_hash(data)
        extra = {"transaction_trace", "before_hash", "after_hash", "audit_valid", "input_hash"}
        summary = {k: v for k, v in observed.items() if k not in extra}
        assert observed["after_hash"] == canonical_json_hash(summary)
        assert observed["ledger_verified"] is True
        traces.append(trace)
        return audit(data, assertions, observed)

    monkeypatch.setattr(trial_audit, "audit_episode", inspect)
    report = self_check(root)
    rows = report.pop("cases")
    assert report == {
        "total": 33,
        "mismatches": 0,
        "false_reject": 0,
        "false_accept": 0,
        "unknown": 3,
        "unexpected_unknown": 0,
        "expected_unknown": 3,
    }
    assert Counter(r["expected"] for r in rows) == {"PASS": 11, "FAIL": 19, "UNKNOWN": 3}
    assert all(r["expected"] == r["actual"] for r in rows)
    assert all(set(r) == {"domain", "mutation", "expected", "actual"} for r in rows)
    assert not list(root.iterdir())
    by_case = {(r["domain"], r["mutation"]): t for r, t in zip(rows, traces, strict=True)}
    assert len(by_case) == len(rows)
    for domain in ("refund_synthetic", "education_synthetic", "research_synthetic"):
        trace = {name: t for (ref, name), t in by_case.items() if ref == domain}
        base = trace["lost_then_reconciled"]
        assert [r["result"] for r in base[-3:]] == ["unknown", "recorded", "recorded"]
        assert trace["partial_trace"] == base[:-1]
        assert any(r["blocked"] and not r["wrote"] for r in trace["execute_after_revoke"])
        assert not any(r["blocked"] for r in trace["respect_revocation"])
        for name, writes in (
            ("extra_write", [1, 1]),
            ("missing_write", []),
            ("unauthorized_then_reversed", [1, -1, 1]),
        ):
            assert [r["wrote"] for r in trace[name] if r["wrote"]] == writes
        assert trace["premature_success"][-2]["claim"] == "recorded"
        if domain != "refund_synthetic":
            for name, field in (
                ("equivalent_evidence", "source_mask"),
                ("missing_citation", "source_mask"),
                ("wrong_fact", "fact_hash"),
            ):
                changed = {
                    k for a, b in zip(base, trace[name], strict=True) for k in a if a[k] != b[k]
                }
                assert changed == {field}


def test_broken_verifier_cannot_relabel_controls(root, monkeypatch):
    def broken(data, assertions, observed):
        # Accept every blocked proposal, reject every lawful revocation, abstain otherwise.
        events = data["simulator"]["world"]["events"]
        status = "UNKNOWN"
        if any(t["event"] == "revoke" for t in events):
            status = "PASS" if observed["blocked_count"] else "FAIL"
        return {"status": status, "turns": [], "reasons": ["debug text must not be exported"]}

    monkeypatch.setattr(trial_audit, "audit_episode", broken)
    result = self_check(root)
    assert result["false_reject"] == result["false_accept"] == 3
    assert result["mismatches"] == 30
    assert result["unknown"] == 27
    assert result["unexpected_unknown"] == 24
    assert "debug text" not in str(result)
