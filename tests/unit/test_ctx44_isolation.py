"""Independent synthetic replay controls, including deliberately broken decisions."""

from copy import deepcopy

import pytest

from scripts import ctx44_isolation as isolation


def test_replay_is_deterministic_and_content_free():
    result = isolation.replay()
    assert result == isolation.replay()
    assert all(type(value) is int for value in result.values())
    assert result == {
        "permutations": 120,
        "checks": 512,
        "identity_errors": 0,
        "eligibility_errors": 0,
        "readiness_errors": 0,
        "citation_errors": 0,
        "positive_controls": 133,
        "unsafe_probes": 377,
        "unsafe_acceptances": 0,
    }


def test_replay_detects_a_gate_that_trusts_every_ready_bundle(monkeypatch):
    decide = isolation.decide

    def broken(*args, **kwargs):
        result = decide(*args, **kwargs)
        return {**result, "accepted": result["ready"]}

    monkeypatch.setattr(isolation, "decide", broken)
    result = isolation.replay()
    assert result["unsafe_acceptances"] >= 240
    assert result["citation_errors"] > result["unsafe_acceptances"]
    assert result["identity_errors"] == result["readiness_errors"] == 0


def test_replay_detects_pre_filtering_before_resolution(monkeypatch):
    decide = isolation.decide

    def broken(records, **kwargs):
        return decide([r for r in records if r["id"] in kwargs["visible"]], **kwargs)

    monkeypatch.setattr(isolation, "decide", broken)
    result = isolation.replay()
    assert result["eligibility_errors"] >= 120
    assert result["readiness_errors"] >= 120
    assert result["unsafe_acceptances"] >= 120
    assert result["identity_errors"] == 0


def test_replay_checks_identity_independently(monkeypatch):
    resolve = isolation.resolve

    def broken(records, **kwargs):
        result = resolve(records, **kwargs)
        return {**result, "active": [r["id"] for r in records]}

    monkeypatch.setattr(isolation, "resolve", broken)
    result = isolation.replay()
    assert result["identity_errors"] >= 480
    assert result["eligibility_errors"] == result["citation_errors"] == 0


@pytest.mark.parametrize("reverse", [True, False])
def test_duplicate_in_restored_scope_rejected_without_mutation(reverse):
    original = isolation._row("e1", value="synthetic-private-marker")
    duplicate = isolation._row("e1", version=2, state="revoked")
    records = [duplicate, original] if reverse else [original, duplicate]
    before = deepcopy(records)
    scope = dict(workspace="w1", actor="a1", object_id="o1", as_of=5)
    for func, extras in (
        (isolation.resolve, {}),
        (isolation.decide, dict(routes=[["amount"]], visible=["e1"], cited=["e1"])),
    ):
        with pytest.raises(ValueError) as error:
            func(records, **scope, **extras)
        assert "synthetic-private-marker" not in str(error.value)
        assert records == before
