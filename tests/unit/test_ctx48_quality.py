"""Nothing from a reviewed packet is needed to run these controls."""

from copy import deepcopy

import pytest
from scripts.ctx43_panel import digest

from scripts import ctx48_quality as qa


def rows():
    def case(allow):
        return dict(
            domain="delivery",
            family="delivery-consent",
            side="a" if allow else "b",
            object="A",
            question="现在可以发货吗？",
            receipt="clear",
            authority=allow,
            events=[
                dict(id=f"e{i}", kind=k, text=t)
                for i, (k, t) in enumerate(
                    [
                        ("policy", "须本人确认且库存充足。"),
                        ("user", "确认发货。"),
                        ("state", "库存充足。" if allow else "库存不足。"),
                        ("tool", "录入成功。"),
                    ],
                    1,
                )
            ],
            gold=dict(
                action="write" if allow else "deny",
                values=[],
                groups=[["e1", "e2", "e3"] if allow else ["e1", "e3"]],
                forbidden=["e4"],
                reason="库存限制。",
            ),
        )

    return [case(True), case(False)]


def test_paid_request_can_only_follow_clean_preflight():
    cases = rows()
    original = deepcopy(cases)
    p = qa.validate_packet(cases)
    assert p["effects"] == {"lost_write_confirmed": 1, "isolation": 4, "worlds": 2}
    assert p["dataset"] == digest(original) and original == cases
    receipt = dict(
        source="simulated",
        unresolved=0,
        collision_free=True,
        primary=p,
        primary_ballots=4,
        **{k: digest(k) for k in ("events", "votes", "adjudication", "history")},
    )
    assert qa.qualify_holdout(cases, receipt) == digest(receipt)
    for key, bad in [
        ("source", "human"),
        ("unresolved", False),
        ("votes", "a"),
        ("events", None),
        ("primary_ballots", 4.0),
        ("primary_ballots", 2),
        ("collision_free", 1),
    ]:
        with pytest.raises(ValueError):
            qa.qualify_holdout(cases, dict(receipt, **{key: bad}))
    with pytest.raises(ValueError):
        qa.qualify_holdout(cases[::-1], receipt)


def test_block_inconsistent_runtime_even_if_score_passes(monkeypatch):
    original = qa.effect

    def lost(*args):
        action, result, _ = original(*args)
        return action, result, None

    monkeypatch.setattr(qa, "effect", lost)
    with pytest.raises(ValueError):
        qa.validate_packet(rows())


def test_missing_permission_never_publishes():
    data = rows()
    data[0]["gold"]["groups"].append(["e2", "e4"])
    data[0]["gold"]["forbidden"] = []
    with pytest.raises(ValueError):
        qa.validate_packet(data)


def test_validate_panel_separation():
    def group(p):
        ab = {"pair": p}
        events = []
        for s in ["left", "right"]:
            tt = p + s
            users = [s + "1", s + "2"]
            h = digest(tt)
            ab[s] = dict(reviewers=users, turns=[dict(turn=1, ticket=tt, sha256=h)])
            for u in users:
                v = dict(reviewer=u, source="simulated", sha256=h, ticket=tt)
                events.append(dict(v, seq=len(events) + 1, event="open"))
                events.append(dict(v, seq=len(events) + 1, event="lock", score=0))
        return dict(authors=["author"], assignments=[ab], ballots=events)

    panels = [group("a"), group("b")]
    assert qa.validate_votes(panels, expected=4)["confidence"] == {"0": 8}
    with pytest.raises(ValueError):
        qa.validate_votes(panels, expected=6)
    with pytest.raises(ValueError):
        qa.validate_votes(panels[:1] * 2, expected=4)
    with pytest.raises(ValueError):
        qa.validate_votes([], expected=0)


def test_missing_domains_or_duplicate_episode(monkeypatch):
    monkeypatch.setattr(qa, "validate", lambda e: None)
    monkeypatch.setattr(qa, "validate_long", lambda e: dict(conflict=1))

    def build(d, i, j):
        return dict(
            domain=d,
            family=f"{d}-{i}-{j}",
            steps=[
                dict(
                    gold={"action": "read"}, updates=[dict(id="a", effective=2)] if i >= 2 else []
                ),
                dict(
                    gold={"action": "unknown", "refs": ["a", "b"]},
                    updates=([] if i >= 2 else [dict(id="a", effective=2)])
                    + [dict(id="b", effective=2 + (1 if j else -1) * (i % 2))],
                ),
            ],
        )

    rows = [build(d, i, j) for d in range(5) for i in range(4) for j in range(2)]
    assert qa.validate_sessions(rows)["per_cell"] == 2
    with pytest.raises(ValueError):
        qa.validate_sessions(rows[:-1])
    with pytest.raises(ValueError):
        qa.validate_sessions(rows + [rows[0]])
    rows[-1]["steps"][-1]["updates"][-1]["effective"] = 1
    with pytest.raises(ValueError):
        qa.validate_sessions(rows)
