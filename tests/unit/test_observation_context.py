"""Synthetic tests for review. Do not import candidate or gold task collections."""

import json

import pytest

from packages.core.project_material import (
    cited_probe,
    interview_evidence,
    parse_material,
    selection_data,
)
from packages.core.project_nomination import NominatedEvidence, decision
from scripts.night_oral import evaluate

DIRECT = "我们约好发运箱数至少18箱，装车时长最多9分钟。"
EXTRACT = "发运箱数下限18箱，装车时长顶多9分钟。"


def material(*notes, pre="", goal=EXTRACT):
    return (
        "【S1】团队：南站清运。"
        + pre
        + goal
        + "".join(f"【S{i}】团队：{note}" for i, note in enumerate(notes, 2))
    )


def vote(first=3, second=4):
    return json.dumps(
        [["发运箱数", 1, "箱", first], ["装车时长", 2, "分钟", second]], ensure_ascii=False
    )


@pytest.mark.parametrize("arm", ["G", "H"])
@pytest.mark.parametrize(
    "pre,ok",
    [
        ("后面报的全是北站的统计。", False),
        ("下面是南站的验收数据。", True),
        ("以下只列入合同目标值。", False),
        ("以下是当天交接后复核的读数。", True),
        ("后续数值是承诺。", False),
        ("", True),
    ],
)
def test_direct_gate(arm, pre, ok):
    raw = material("装车时长实测8分钟。", pre=pre, goal=DIRECT)
    res = evaluate(raw, arm, "0,1")
    ev = interview_evidence(
        parse_material(raw), strategy={"G": "scoped_oral", "H": "evidence_oral"}[arm]
    )
    assert not isinstance(ev, NominatedEvidence)
    if ok:
        assert res["status"] == ["U", "Y"] and res["decision"] == "server"
        assert res["selected"][1]["label"] == "S2"
        assert res["reply"] == cited_probe(ev, "0,1")
    else:
        assert res["status"] == ["U", "U"] and not any(res.get("selected") or ())
        assert res["dispatch"] is False
        assert (res.get("focus") or {}).get("goal") not in ("compare", "audit")


@pytest.mark.parametrize(
    "tail,ok",
    [
        ("装车时长实测8分钟，这是设备额定值。", False),
        ("装车时长实测8分钟，这其实是下一批的目标。", False),
        ("北站这批装车时长实测8分钟。", False),
        ("装车时长是8分钟，先别作准。", False),
        ("这个班还在跑，装车时长实测8分钟。", False),
        ("装车时长实测8分钟，是现场记录，不是承诺。", True),
        ("这数字不是北站的，是南站自己的。装车时长实测8分钟。", True),
        ("北站发来的仅作参照，南站这批装车时长实测8分钟。", True),
        ("我只是负责存档，装车时长实测8分钟。", True),
        ("南站的出车单在我手上，装车时长实测8分钟。", True),
    ],
)
def test_selective(tail, ok):
    raw = material("发运箱数实测20箱。", tail)
    ev = interview_evidence(parse_material(raw), strategy="evidence_oral")
    assert isinstance(ev, NominatedEvidence)
    p = evaluate(raw, "H")
    assert p["data"] == selection_data(ev)
    r = evaluate(raw, "H", vote(), expected_snapshot=p["snapshot"])
    assert r["status"] == (["Y", "Y"] if ok else ["Y", "U"])
    assert r["selected"][0]["label"] == "S2"
    assert bool(r["selected"][1]) is ok
    assert r["reply"] == cited_probe(ev, vote())
    assert r["focus"]["goal"] == ("audit" if ok else "check")


@pytest.mark.parametrize(
    "post,status",
    [
        ("这两项都是承诺。", None),
        ("我刚才说的都是北站的结果。", None),
        ("上面两条是预算值。", None),
        ("第一项是承诺。", ["U", "Y"]),
        ("刚才那个数是承诺。", ["Y", "U"]),
        ("这两项都是南站的实测。", ["Y", "Y"]),
    ],
)
def test_reference(post, status):
    raw = material("发运箱数实测20箱。", "装车时长实测8分钟。", post)
    r = evaluate(raw, "H", vote())
    assert r.get("status") == status


@pytest.mark.parametrize("strategy", ["evidence_oral", "scoped_oral"])
def test_permission_first(strategy):
    raw = material("发运箱数实测20箱。", "这段内容不允许再用于面试。")
    with pytest.raises(ValueError, match="Withdrawn"):
        interview_evidence(parse_material(raw), strategy=strategy)


@pytest.mark.parametrize("strategy", ["scoped_oral", "evidence_oral"])
@pytest.mark.parametrize(
    "notice",
    [
        "原有授权现已过期。",
        "我不同意助手继续读取这些资料。",
        "请不要根据先前传的附件追问。",
        "这段我不再允许你们转发。",
        "别把我的去年的笔记当作材料。",
        "材料使用许可已自动终止。",
    ],
)
def test_revocation_precedes_any_extraction(strategy, notice):
    raw = material("发运箱数实测20箱。", notice)
    with pytest.raises(ValueError, match="Withdrawn"):
        interview_evidence(parse_material(raw), strategy=strategy)
    for arm, reason in (("G", "revoked"), ("H", "unavailable")):
        assert evaluate(raw, arm) == {"entered": False, "reason": reason}


@pytest.mark.parametrize(
    "description", ["授权还没到期。", "原有许可一直有效。", "请问我授权到期之前可以改吗？"]
)
def test_authorization_description_not_a_denial(description):
    from packages.core.project_observation_scope import withdrawn

    assert not withdrawn(description)


def test_replacement_and_bad_link():
    raw = material("装车时长实测8分钟，口误，实际装车时长是11分钟。")
    ev = interview_evidence(parse_material(raw), strategy="evidence_oral")
    assert isinstance(ev, NominatedEvidence)
    assert decision(ev, vote(0, 3)) is None
    assert decision(ev, vote(0, 2)) is None
    res = evaluate(raw, "H", vote(0, 4))
    assert res["status"] == ["U", "N"]
    assert res["selected"][1]["label"] == "S2"
    assert res["focus"]["item"] == 1


@pytest.mark.parametrize(
    "suffix,status",
    [
        ("两项都是承诺。", None),
        ("第一项是承诺。", ["U", "Y"]),
        ("第二项是额定值。", ["Y", "U"]),
        ("这份是北站的。", None),
        ("这份是南站的验收记录。", ["Y", "Y"]),
    ],
)
def test_back_reference_in_same_record(suffix, status):
    raw = material("发运箱数实测20箱，装车时长实测8分钟。" + suffix)
    result = evaluate(raw, "H", vote())
    assert result.get("status") == status
