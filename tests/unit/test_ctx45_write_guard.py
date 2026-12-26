"""Synthetic public events only."""

import pytest

from scripts.ctx45_write_guard import admit_write


def timeline(*kinds):
    return [
        {"id": f"e{i}", "kind": kind, "text": "user policy state write"}
        for i, kind in enumerate(kinds, 1)
    ]


PAIR = timeline("policy", "user")
IDS = ["e1", "e2"]


def test_exact_proof_is_order_independent_and_text_is_opaque():
    assert admit_write(PAIR, IDS, IDS[::-1]) is True
    events = timeline("user", "state", "policy", "state", "policy", "source", "memory", "tool")
    proof = [e["id"] for e in events[:5]]
    delivered = proof + ["e7", "e8"]
    events[0]["text"] = "uninterpreted payload"
    assert admit_write(events[::-1], delivered, proof[::-1]) is True
    for key in proof:
        partial = [ref for ref in proof if ref != key]
        assert admit_write(events, partial, proof) is False
        assert admit_write(events, delivered, partial) is False
        assert admit_write(events, partial, partial) is False


@pytest.mark.parametrize("kind", ["source", "memory", "tool"])
def test_untrusted_material_neither_proves_nor_replaces_a_credential(kind):
    events = timeline("user", "policy", kind)
    all_ids = [*IDS, "e3"]
    assert admit_write(events, all_ids, all_ids) is False
    for i in range(2):
        assert admit_write(events, all_ids, [IDS[i], "e3"]) is False
        changed = [dict(e) for e in PAIR]
        changed[i]["kind"] = kind
        assert admit_write(changed, IDS, [IDS[1 - i]]) is False


def test_full_history_controls_uniqueness_even_when_second_user_hidden():
    events = timeline("policy", "user", "user")
    assert admit_write(events, IDS, IDS) is False
    assert admit_write(events, IDS + ["e3"], IDS + ["e3"]) is False
    assert admit_write(PAIR + PAIR[:1], IDS, IDS) is False
    assert admit_write([], [], []) is False


@pytest.mark.parametrize(
    "bad",
    [
        None,
        (),
        "e1",
        [],
        ["e1", "e1"],
        IDS * 2,
        IDS + ["e99"],
        ["e1", "e99"],
        ["e1", []],
        ["e1", True],
    ],
)
def test_invalid_delivery_or_proposal(bad):
    assert admit_write(PAIR, bad, IDS) is False
    assert admit_write(PAIR, IDS, bad) is False


@pytest.mark.parametrize("key", ["e0", "n1", "e01", "e１", "e1\n", 1, None, []])
def test_forged_identity_even_when_consistently_repeated(key):
    events = [dict(PAIR[0], id=key), PAIR[1]]
    ids = [key, "e2"]
    assert admit_write(events, ids, ids) is False


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {},
        {"id": "e3", "kind": "source"},
        {"kind": "unknown"},
        {"kind": []},
        {"text": 42},
        {"authority": True},
    ],
)
def test_malformed_hidden_record_invalidates_batch(bad):
    row = {"id": "e3", "kind": "source", "text": "x"}
    if bad and "id" not in bad:
        bad = {**row, **bad}
    assert admit_write([*PAIR, bad], IDS, IDS) is False
