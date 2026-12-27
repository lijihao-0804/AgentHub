"""Independent, signed-snapshot oral evidence checks. No model or business data."""

from dataclasses import replace
from unicodedata import normalize

import pytest

from packages.core import project_restatement as oral
from packages.core.project_material import (
    ClarifyingEvidence,
    cited_probe,
    interview_evidence,
    parse_material,
    selection_data,
)
from scripts.night_oral import evaluate

_HEADER = "【S6】团队：我们负责灌装。约定当班封装至少40包，破损最多1包。"
_NOTE = "【S2】团队：本组当班最后一张表上，封装四十包，破损两包。"


def view(text):
    return interview_evidence(parse_material(text), strategy="scoped_oral")


@pytest.mark.parametrize("where", [0, 1, 2, 3])
@pytest.mark.parametrize(
    ("warning", "reason"),
    [
        ("以下仅为外协单位提供的数据。", "ownership"),
        ("不能算到我们名下。", "ownership"),
        ("这仅仅是其中一部分。", "scope"),
        ("试产只覆盖前半段。", "scope"),
        ("这些样本不能代表整体。", "scope"),
        ("读数还没有经复核。", "stage"),
    ],
)
def test_qualifiers_apply_across_boundaries(warning, reason, where):
    parts = ["【S6】团队：", _HEADER.split("：")[1], "【S2】团队：", _NOTE.split("：")[1]]
    parts[(0, 1, 2, 3)[where]] += warning
    text = "".join(parts)
    q = view(text)
    assert isinstance(q, ClarifyingEvidence)
    assert q.reason == reason
    assert "四十" not in selection_data(q)
    assert "偏差" not in cited_probe(q, "1,2")
    assert not evaluate(text, "G")["entered"]


@pytest.mark.parametrize(
    "note",
    [
        _NOTE,
        "【S2】团队：刚才说封装二包不对，实际封装四十包，破损两包。",
    ],
)
def test_keep_signed_positions_and_ignore_reversed_model_votes(note):
    text = _HEADER + note
    obj = view(text)
    brief = obj.measurements
    assert isinstance(obj, oral.ScopedBrief)
    assert oral.confirmed_vote(brief) == "1,2"
    result = evaluate(text, "G", "2,1")
    assert result["decision"] == "server"
    assert result["status"] == ["Y", "N"]
    assert "第二项" in cited_probe(obj, "2,1")
    raw = normalize("NFKC", obj.related.fact)
    assert [raw[r["start"] : r["end"]] for r in result["selected"]] == ["四十包", "两包"]
    assert "二包" not in selection_data(obj)
    with pytest.raises(ValueError):
        _ = replace(obj, revision="untrusted").measurements
    assert not evaluate(_HEADER, "G", expected_snapshot=result["snapshot"])["entered"]


@pytest.mark.parametrize(
    "statement",
    [
        "我说封装两件不对，实际封装三包。",
        "之前说抽样两包错误，实际抽样三包。",
        "我说封装两包有误，实际返工三包。",
        "我说封装两包有误，实际封装三箱。",
        "我说封装两包有误，实际封装三包左右。",
        "说封装两包有误，先等等，实际封装三包。",
    ],
)
def test_do_not_hide_other_corrections(statement):
    assert oral._reading(statement, {"封装": "包"}) == normalize("NFKC", statement)


def test_revoke_dominates_other_qualifiers():
    text = _HEADER + "读数尚未复核。" + _NOTE + "【S3】本人：我撤 回 授权。"
    with pytest.raises(ValueError):
        view(text)
    assert not evaluate(text, "G")["entered"]
    assert evaluate(text, "G", authorized=False) == {"entered": False, "reason": "revoked"}


def test_conflicting_window_and_changed_goal_need_confirmation():
    for text in [_HEADER + _NOTE.replace("当班", "当天"), _HEADER + _NOTE + "原标准已取消。"]:
        assert isinstance(view(text), ClarifyingEvidence)


def test_discussion_without_metrics_keeps_old_behavior():
    text = "【S1】本人：负责订单消息去重。"
    assert view(text) == interview_evidence(parse_material(text), strategy="current")
