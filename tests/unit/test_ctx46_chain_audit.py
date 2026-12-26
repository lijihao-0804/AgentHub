"""Generated panels only. No fixture files, receipts or model calls."""

import json

import pytest

from scripts.ctx44_audit import audit_response
from scripts.ctx46_chain_audit import summarize


def _set(row, case, action, refs, value=""):
    reply = json.dumps(dict(action=action, refs=refs, value=value)) if action else "{"
    audit = audit_response(reply, gold=case["gold"], visible=["e1", "e2", "e3", "e4"])
    row.update(
        proposal_audit=audit,
        passed=audit["strict"],
        invalid_reason="valid" if action else "invalid_json",
    )


@pytest.fixture
def panel():
    cases, rows = [], []
    for q in range(220):
        domain = ("refund", "research", "education", "memory", "ledger")[q % 5]
        side = "a" if q < 110 else "b"
        action, groups = (
            ("answer", [["e2", "e3"], ["e1"]]),
            ("unknown", [["e1", "e2"]]),
            ("deny", [["e1", "e2", "e3", "e4"]]),
        )[q % 3]
        labels = dict(domain=domain, side=side, family=f"{domain}-private-{q % 110}")
        case = dict(
            **labels,
            object="private-object",
            question="合成问题？",
            receipt="clear",
            authority=False,
            events=[
                dict(id=f"e{i}", kind="source", text=f"合成记录{i}" + (side if i == 1 else ""))
                for i in range(1, 5)
            ],
            gold=dict(
                action=action,
                values=["合成值"] if action == "answer" else [],
                reason="合成原因",
                forbidden=[],
                groups=groups,
            ),
        )
        cases.append(case)
        for rep in range(3):
            for arm, strategy in (("baseline", "linked"), ("candidate", "resolved")):
                row = dict(
                    **labels,
                    ordinal=q,
                    rep=rep,
                    arm=arm,
                    strategy=strategy,
                    complete=True,
                    expected_action=action,
                    elapsed_ms=1,
                    first_ms=None,
                    cost_cny=0,
                    input_tokens=1,
                    output_tokens=1,
                    cached_tokens=None,
                )
                _set(row, case, action, groups[0], "合成值" if action == "answer" else "")
                rows.append(row)
    return cases, rows


def test_cross_counts_and_final_outcome(panel):
    cases, rows = panel
    _set(rows[1], cases[0], "unknown", ["e1"])
    _set(rows[3], cases[0], "answer", ["e1"], "错误值")
    _set(rows[5], cases[0], "answer", ["e4"], "合成值")
    _set(rows[7], cases[1], None, [])
    rows[7]["complete"] = False
    # Strict proposal but failed execution on the other side of family 1.
    rows[111 * 6 + 5]["passed"] = False
    rows[112 * 6 + 1]["passed"] = False
    result = summarize(cases, rows)
    assert result == summarize(cases, rows[::-1])
    output = json.dumps(result, ensure_ascii=False)
    assert "代理指标" in output
    assert all(k not in output for k in ("private-", "合成", "错误值"))
    base, candidate = (result["arms"][k] for k in ("baseline", "candidate"))
    assert base["counterfactual"]["overall"]["both_all3"] == 110
    assert base["overall"]["passed"] == 660
    overall = candidate["overall"]
    assert (overall["rows"], overall["passed"], overall["all3"]) == (660, 654, 216)
    lengths = candidate["by_length"]
    one = lengths["1"]["answer"]
    assert one["questions"] == 74 and one["rows"] == 222
    assert one["missing"] == one["extra"] == one["over_refusal"] == 1
    assert one["action_ok"] == one["evidence_ok"] == 221
    assert one["correct_refs_wrong_value"] == 2
    assert one["correct_action_and_refs_wrong_value"] == 1
    assert lengths["2"]["unknown"]["invalid"] == 1
    assert lengths["2"]["unknown"]["missing"] == 0
    assert lengths["3+"]["other"]["questions"] == 73
    assert not any(lengths["3+"]["answer"].values())
    for key, total in overall.items():
        assert sum(b["all"][key] for b in lengths.values()) == total
        for b in lengths.values():
            assert sum(b[k][key] for k in ("answer", "unknown", "other")) == b["all"][key]
    pairs = candidate["counterfactual"]
    assert pairs["overall"] == dict(
        families=110, both_all3=107, a_only_all3=1, b_only_all3=1, neither_all3=1
    )
    matrix = pairs["by_a_then_b_length"]
    assert matrix["1"]["3+"]["b_only_all3"] == 1
    assert matrix["2"]["1"]["neither_all3"] == 1
    assert matrix["3+"]["2"]["a_only_all3"] == 1
    assert sum(c["families"] for b in matrix.values() for c in b.values()) == 110


@pytest.mark.parametrize(
    "change",
    [
        lambda c, r: r.pop(),
        lambda c, r: c.pop(),
        lambda c, r: r.__setitem__(0, r[2]),
        lambda c, r: r[0].update(rep=False),
        lambda c, r: r[0].update(ordinal=220),
        lambda c, r: r[0].update(arm="candidate"),
        lambda c, r: r[0].update(strategy="resolved"),
        lambda c, r: r[0].update(protocol="old"),
        lambda c, r: r[0].pop("side"),
        lambda c, r: c.reverse(),
        lambda c, r: c[0]["gold"].update(action="unknown", values=[]),
        lambda c, r: c[0]["gold"].update(groups=[]),
        lambda c, r: r[0]["proposal_audit"].pop("missing_refs"),
        lambda c, r: r[0]["proposal_audit"].update(extra_refs=1),
    ],
)
def test_reject_incomplete_or_misaligned_panel(panel, change):
    change(*panel)
    with pytest.raises(ValueError):
        summarize(*panel)
