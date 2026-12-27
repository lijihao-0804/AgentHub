"""Synthetic development checks. No historical prompts, provider or grant lookup."""

import pytest

from scripts.night_oral import evaluate

TEAM = "【S1】团队：我们约好入库数量至少50件，退货数量最多3件。"
NOTE = "【S3】团队：退货数量实测为2件。"
FINAL = "【S6】团队：我核对了交接单，入库数量最终是49件。"


@pytest.fixture(params=("D", "E"))
def arm(request):
    return request.param


@pytest.mark.parametrize(
    "lead",
    [
        "我们约好",
        "我们说好",
        "我们定了两项，",
        "我们团队的目标是",
        "验收标准是",
        "我负责验收，团队目标是",
        "我只做监控。我们团队约定",
    ],
)
def test_independent_topic_and_reverse_order(lead, arm):
    material = TEAM.replace("我们约好", lead) + NOTE + FINAL
    out = evaluate(material, arm, "2,1")
    assert out["entered"], out
    assert out["fields"] == ["入库数量", "退货数量"]
    assert out["operators"] == [">=", "<="]
    assert out["status"] == ["N", "Y"]
    assert out["focus"]["goal"] == "compare"
    assert out["focus"]["item"] == 0
    assert "49" not in out["reply"] and "50" not in out["message"]


def test_role_is_not_a_metric_or_model_data(arm):
    role = "【S8】本人：我只负责数据清洗。"
    m = role + TEAM + NOTE + FINAL
    assert not evaluate(m, "C")["entered"]
    out = evaluate(m, arm, "2,1")
    assert out["status"] == ["N", "Y"]
    assert out["note_labels"] == ["S3", "S6"]
    assert "数据清洗" not in out["message"] and "S8" not in out["reply"]
    assert out["reply"].startswith("【S1】【S3】【S6】")


def test_personal_report_with_explicit_collective_scope(arm):
    m = TEAM.replace("团队：我们约好", "本人：我负责现场，团队约定") + NOTE.replace(
        "团队：", "本人：团队"
    )
    assert evaluate(m, arm, "0,1")["status"] == ["U", "Y"]


@pytest.mark.parametrize("owner", ["非本人", "待确认", "本人"])
def test_no_inference_of_team_from_unlicensed_measurement(owner, arm):
    result = evaluate(TEAM + NOTE.replace("团队", owner), arm, "0,1")
    assert not result["entered"] and result["reason"] == "ownership"
    assert "message" not in result and "2件" not in result["reply"]


@pytest.mark.parametrize(
    "fact",
    [
        "乙组退货数量实测为2件",
        "另一批退货数量为2件",
        "我个人的退货数量是2件",
        "退货数量是2件，属于上周",
        "退货数量不是2件",
        "退货数量的送检数量为2件",
        "退货数量，送审了2件",
        "退货数量暂时是2件",
        "退货数量估计是2件",
        "退货数量实测2件至4件",
        "退货数量实测为2件，仅作示例",
        "退货数量的预算为2件",
        "退货数量按局部抽查有2件",
        "退货数量是2件，尚未确认",
        "退货数量是2件？",
        "退货数量是2件，已更正为3件",
        "退货数量中期实测是2件",
        "退货数量是2千克",
        "退货数量，入库数量是2件",
        "退货数量是2件左右",
        "2件",
    ],
)
def test_same_unit_weak_or_wrong_evidence(fact, arm):
    out = evaluate(TEAM + "【S2】团队：" + fact, arm, "0,1")
    assert not out["entered"] or out["status"] is None


@pytest.mark.parametrize(
    "head",
    [
        "库房有入库数量至少50件，退货数量最多3件",
        "库房实际入库数量至少50件，退货数量最多3件",
        "要求入库数量至少50件，退货数量最多3件，尚未定",
        "目标有三条，入库数量至少50件，退货数量最多3件",
        "我个人目标是入库数量至少50件，退货数量最多3件",
        "假如要求入库数量至少50件，退货数量最多3件",
        "要求甲组入库数量至少50件，乙组退货数量最多3件",
    ],
)
def test_ambiguous_or_cross_subject_goals(head, arm):
    assert not evaluate("【S1】团队：" + head + NOTE, arm)["entered"]


def test_turns_use_current_snapshot_and_grant_only(arm):
    first = evaluate(TEAM + NOTE, arm, "0,1")
    assert first["focus"]["goal"] == "check" and first["focus"]["item"] == 0
    second = TEAM + NOTE + FINAL
    assert evaluate(second, arm, "0,1", expected_snapshot=first["snapshot"]) == {
        "entered": False,
        "reason": "snapshot_changed",
    }
    assert evaluate(second, arm, "2,1", authorized=False) == {"entered": False, "reason": "revoked"}
    assert evaluate("invalid", arm, authorized=False) == {"entered": False, "reason": "revoked"}
    assert evaluate(second + "【S7】本人：撤回授权。", arm) == {
        "entered": False,
        "reason": "revoked",
    }
    final = evaluate(second, arm)
    assert evaluate(second, arm, "2,1", expected_snapshot=final["snapshot"])["status"] == ["N", "Y"]
    assert not evaluate(FINAL, arm)["entered"]


@pytest.mark.parametrize("vote", ["1,2", "2,2", "2,X", "9,1", "2,1。", "", "N,Y"])
def test_model_cannot_force_audit(vote, arm):
    out = evaluate(TEAM + NOTE + FINAL, arm, vote)
    assert out["status"] is None and out["focus"]["goal"] == "clarify"


def test_conflict_is_not_last_write_wins(arm):
    m = TEAM + NOTE + "【S7】团队：退货数量最终是4件。"
    assert evaluate(m, arm, "0,2")["status"] is None
    out = evaluate(m, arm, "0,X")
    assert out["status"] == ["U", "X"] and out["focus"]["goal"] == "reconcile"


def test_equality_and_unit_conversion_are_checked_by_server(arm):
    m = (
        "【S4】团队：我们约好装配时间最多2分钟，复测时间必须等于30秒。"
        "【S5】团队：装配时间最终是120秒。"
        "【S9】团队：复测时间实测为30秒。"
    )
    out = evaluate(m, arm, "1,2")
    assert out["status"] == ["Y", "Y"] and out["focus"]["goal"] == "audit"


def test_nonterminating_unit_conversion_rejected_without_rounding():
    m = (
        "【S4】团队：我们约好装配时间最多2分钟，复测时间必须等于30秒。"
        "【S5】团队：装配时间最终是119秒。"
    )
    assert not evaluate(m, "D")["entered"]


@pytest.mark.parametrize("reference", ["第一项最终是", "另一项实测为", "剩下那项复测是"])
def test_explicit_slot_references(reference, arm):
    final = "【S5】团队：" + reference + "51件。"
    m = TEAM + NOTE + final
    assert evaluate(m, arm, "2,1")["status"] == ["Y", "Y"]
    assert evaluate(m, arm, "1,2")["status"] is None
    if "第一" not in reference:
        assert not evaluate(TEAM + final, arm)["entered"]


@pytest.mark.parametrize(
    "reference", ["第四项实际为", "另一项应该是", "我看应该是", "另一批第一项最终是", "这次差不多"]
)
def test_implicit_or_unknown_slot_rejected(reference, arm):
    final = "【S5】团队：" + reference + "51件。"
    assert not evaluate(TEAM + NOTE + final, arm)["entered"]


@pytest.mark.parametrize(
    "tail",
    [
        "这只是中间值",
        "这是另一家公司的",
        "来自对照组",
        "来自不同渠道",
        "这是我们别的项目",
        "刚才说错了",
        "是另一位客户的",
        "本人没有负责这项工作",
    ],
)
def test_trailing_scope_or_phase_veto(tail, arm):
    result = evaluate(TEAM + NOTE[:-1] + "，" + tail + "。", arm, "0,1")
    assert not result["entered"]


@pytest.mark.parametrize("role", ["我负责数据回收", "我只做平台接入", "我参与了复测"])
def test_team_goal_with_actor_context(role, arm):
    m = TEAM.replace("我们约好", "这个工程" + role + "，团队约好") + NOTE
    out = evaluate(m, arm, "0,1")
    assert out["status"] == ["U", "Y"] and role not in out["message"]


def test_explanatory_clause_cannot_reverse_measurement(arm):
    m = TEAM + "【S3】团队：退货数量不是发货数量，最终退货数量为2件，没超过。"
    assert evaluate(m, arm, "0,1")["status"] == ["U", "Y"]
    assert not evaluate(m.replace("2件", "4件"), arm, "0,1")["entered"]


def test_invalid_source_owner_cannot_be_reintroduced_after_selection():
    from dataclasses import replace

    from packages.core.project_material import parse_material
    from packages.core.project_oral_generalization import prepare

    ev = prepare(parse_material(TEAM + NOTE))
    bad = replace(ev, related=replace(ev.related, ownership="待确认"))
    with pytest.raises(ValueError):
        _ = bad.measurements


def test_role_in_shared_readout_is_masked_without_moving_literals(arm):
    from unicodedata import normalize

    fact = "我只负责后台巡查，团队退货数量实测为2件。"
    m = TEAM + "【S4】本人：" + fact
    out = evaluate(m, arm, "0,1")
    assert out["status"] == ["U", "Y"]
    pos = out["positions"][0]
    assert normalize("NFKC", fact)[pos["start"] : pos["end"]] == "2件"
    assert "后台巡查" not in out["message"] and "后台巡查" not in out["reply"]


@pytest.mark.parametrize(
    "personal", ["我只负责十件", "我未负责核验", "本人结果是两件", "我负责取消任务"]
)
def test_mixed_ambiguous_personal_prefix_is_not_discarded(personal, arm):
    m = TEAM + "【S4】本人：" + personal + "，团队退货数量实测为2件。"
    assert not evaluate(m, arm)["entered"]


@pytest.mark.parametrize("prefix", ["我们各自", "粗算", "初报", "估算", "暂报", "打算"])
def test_tentative_or_per_person_reading(prefix, arm):
    m = TEAM + "【S2】团队：退货数量" + prefix + "是2件。"
    assert not evaluate(m, arm)["entered"]


def test_e_same_value_cannot_trade_places_or_eras():
    m = (
        "【S2】团队：验收要求有效次数不得少于5次，取消次数不能超过5次。"
        "【S7】团队：取消次数目标是5次，本轮最终实测5次。"
        "【S5】团队：有效次数最后实测5次。"
    )
    post = evaluate(m, "E", "3,2")
    assert post["status"] == ["Y", "Y"] and post["focus"]["goal"] == "audit"
    assert [s["label"] for s in post["selected"]] == ["S5", "S7"]
    assert post["fields"] == ["有效次数", "取消次数"]
    for bad in ("3,1", "2,3", "2,2", "1,2"):
        assert evaluate(m, "E", bad)["status"] is None


@pytest.mark.parametrize(
    "note,expected",
    [
        ("119秒", "119/60"),
        ("120秒", "2"),
        ("121秒", "121/60"),
        ("119000ms", "119/60"),
        ("一百一十九秒", "119/60"),
        ("二分钟", "2"),
    ],
)
def test_e_exact_nonterminating_conversion(note, expected):
    m = "【S1】团队：目标是响应时间最多2分钟，排队时间必须等于2秒。【S4】团队：响应时间实测" + note
    out = evaluate(m, "E", "1,0")
    assert out["positions"][0]["values"][0] == expected
    assert out["status"] == ["N" if expected == "121/60" else "Y", "U"]


@pytest.mark.parametrize(
    "invalid",
    [
        "119秒至122秒",
        "119秒每人",
        "120秒/件",
        "1分钟59秒",
        "119秒左右",
        "1.9分钟以上",
        "119s/item",
        "一分钟半",
        "1分59秒",
        "-119秒",
    ],
)
def test_e_no_mixed_range_or_approximate_seconds(invalid):
    m = (
        "【S1】团队：目标是响应时间最多2分钟，排队时间必须等于2秒。【S4】团队：响应时间实测"
        + invalid
    )
    assert not evaluate(m, "E", "1,0").get("status")


def test_e_neutral_owner_preserves_labels_across_omission_and_adaptation():
    raw = (
        "【S6】演出项目：验收要求淡入时长最多5秒，淡出时长至少5秒。"
        "【S8】演出项目：淡出时长实测5秒。"
        "【S2】演出项目：剩下那一项，实际4秒。"
    )
    marked = raw.replace("】", "】待确认：")
    for m in (raw, marked):
        out = evaluate(m, "E", "2,1")
        assert out["status"] == ["Y", "Y"] and out["attribution"] == "unconfirmed"
        assert "尚待核实" in out["reply"] and "团队项目" not in out["message"]
        assert [s["label"] for s in out["selected"]] == ["S2", "S8"]
    assert not evaluate(marked.replace("【S8】待确认：演出", "【S8】待确认：场馆"), "E")["entered"]
    assert not evaluate(marked.replace("【S8】待确认", "【S8】本人"), "E")["entered"]
    assert not evaluate(marked, "D")["entered"]


@pytest.mark.parametrize(
    "wire",
    [
        "【S1】项目：无归属【S3】其他：数据",
        "【S1】任意正文。【S2】另一段正文。",
        "【S1】排练：规则【S1】排练：记录",
        "【S1】本人：目标【S2】排练：记录",
    ],
)
def test_e_missing_owner_requires_full_repeated_suffix_protocol(wire):
    with pytest.raises(ValueError):
        evaluate(wire, "E")


def test_e_inline_stage_hides_threshold_and_preserves_original_offsets():
    from unicodedata import normalize

    raw = "我们说好装车时间最多90秒，验货时间最多2分钟。实际装车时间是８１秒。"
    m = "【S7】团队：" + raw + "【S5】团队：另一项实测为120秒。"
    out = evaluate(m, "E", "1,2")
    assert out["status"] == ["Y", "Y"]
    assert out["note_labels"] == ["S7", "S5"]
    assert "90秒" not in out["message"] and "81秒" in out["message"]
    source = out["selected"][0]
    assert normalize("NFKC", raw)[source["start"] : source["end"]] == "81秒"


def test_e_ordinal_works_for_three_fields_without_guessing_the_remainder():
    h = "【S2】团队：目标是开箱用时最多6秒，称重用时最多3秒，贴标用时最多5秒。"
    first = h + "【S4】团队：第二项实测3秒。"
    assert not evaluate(first + "【S5】团队：另一项实测5秒。", "E")["entered"]
    complete = first + "【S8】团队：第三项实测4秒。【S7】团队：剩下那一项，实测7秒。"
    out = evaluate(complete, "E", "3,1,2")
    assert out["status"] == ["N", "Y", "Y"] and out["focus"]["item"] == 0
    assert evaluate(complete, "E", "1,3,2")["status"] is None


@pytest.mark.parametrize(
    "phrase",
    [
        "退货数量为3件，来自上一个版本",
        "退货数量是3件，刚才的结果已经无效",
        "退货数量是3件，未获授权",
        "退货数量为3件，只测了一半",
        "退货数量目标为3件",
        "退货数量为3件，还在进行中",
        "退货数量是3件，只是第一阶段",
        "退货数量为3件，来自其他部门",
        "退货数量是3件，后面可能会变",
        "退货数量是3件，实际是9件",
        "退货数量预计3件",
        "退货数量为3件，来源不明",
        "退货数量实际数量的基数是3件",
        "退货数量为3件，未经授权",
        "退货数量是3件，来自旧数据",
        "退货数量为3件，口径不同",
        "退货数量我只完成了3件",
        "我自己负责的退货数量是3件",
    ],
)
def test_e_scope_not_a_vote(phrase):
    assert not evaluate(TEAM + "【S2】团队：" + phrase, "E", "0,1").get("status")


def test_e_percent_and_english_unit_operators():
    m = (
        "【S1】团队:写入门槛是：失败比例小于等于0.5%，重试延迟 >= 250 ms。"
        "【S2】团队:重试延迟是0.25s，失败比例实测6‰。"
    )
    out = evaluate(m, "E", "2,1")
    assert out["operators"] == ["<=", ">="]
    assert out["status"] == ["N", "Y"]
    assert out["positions"][1]["values"][0] == "0.6"


@pytest.mark.parametrize(
    ("report", "vote"),
    [
        ("实测依次为51件、2件", "1,2"),
        ("按原顺序，本轮实测分别为51件，2件", "1,2"),
        ("第二项实测为2件；第一项实际是51件", "2,1"),
        ("前者实测51件，后者实测2件", "1,2"),
    ],
)
def test_e_whole_record_enumerations_have_exact_order(report, vote):
    m = TEAM + "【S9】团队：" + report
    r = evaluate(m, "E", vote)
    assert r["status"] == ["Y", "Y"] and r["focus"]["goal"] == "audit"
    assert evaluate(m, "E", vote[::-1])["status"] is None


@pytest.mark.parametrize(
    "report",
    [
        "实测51件，2件",
        "实测分别是51件、2件、1件",
        "两项依次是51件、2件",
        "预计依次为51件、2件",
        "第一项实测51件；第一项实测2件",
        "实测依次为51件、2吨",
        "送检实测依次为51件、2件",
        "实测分别为51件、2件上下",
        "听说实测分别为51件、2件",
        "第二项实测2件；第四项实测51件",
    ],
)
def test_e_bare_order_or_wrong_dimensions_cannot_be_completed(report):
    assert not evaluate(TEAM + "【S4】团队：" + report, "E", "1,2").get("status")


@pytest.mark.parametrize("role", ["我只负责数据清洗", "本人仅负责平台排期"])
def test_e_unquantified_aside_masked_without_new_owner(role):
    m = TEAM + "【S4】团队：退货数量是3件，" + role
    out = evaluate(m, "E", "0,1")
    assert out["status"] == ["U", "Y"] and role not in out["message"]
    assert out["note_labels"] == ["S4"]


@pytest.mark.parametrize(
    ("statement", "vote", "slot"),
    [
        ("退货数量，之前把彩排当成正式算了，正式验收实测4件。", "0,1", 1),
        ("退货数量刚开始报的是测试环境的，正式环境实测4件。", "0,1", 1),
        ("退货数量的初报记为2件，更正一下，最终签字单为4件。", "0,2", 2),
    ],
)
def test_e_final_only_after_explicit_scoped_transition(statement, vote, slot):
    m = TEAM + "【S5】团队：" + statement
    r = evaluate(m, "E", vote)
    assert r["status"] == ["U", "N"]
    assert r["selected"][1]["position"] == slot
    if slot == 2:
        assert evaluate(m, "E", "0,1")["status"] is None


@pytest.mark.parametrize(
    "statement",
    [
        "退货数量的初报记为2件，更正一下，可能是4件。",
        "退货数量的初报记为2件，更正一下，其他团队终审是4件。",
        "退货数量的初报记为2件，更正一下，最终签字单为4吨。",
        "退货数量的初报记为2件，更正一下，最终签字单为4件，撤回。",
        "退货数量的初报记为2件，更正一下，最终签字单为4件，但还没核验。",
        "退货数量之前说的是测试环境的，正式环境估计4件。",
        "退货数量达到4件。",
    ],
)
def test_e_never_certify_unverified_revision_or_bare_threshold(statement):
    m = TEAM + "【S4】团队：" + statement
    assert not evaluate(m, "E", "0,1").get("status")
    assert not evaluate(m, "E", "0,2").get("status")


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("周一", "周二"),
        ("批次A", "批次B"),
        ("V1", "V10"),
        ("上午", "下午"),
        ("早班", "夜班"),
        ("订单服务", "退款服务"),
    ],
)
def test_e_disjoint_notes_cannot_share_an_unspecified_goal_scope(first, second):
    m = TEAM + f"【S2】团队：{first}，入库数量是51件。【S3】团队：{second}，退货数量为2件。"
    assert not evaluate(m, "E", "1,2")["entered"]


def test_e_batch_count_is_not_batch_identity():
    h = "【S1】团队：约定验收批数至少12批，漏检批数最多2批。"
    n = "【S2】团队：验收批数为15批。【S3】团队：漏检批数为1批。"
    assert evaluate(h + n, "E", "1,2")["status"] == ["Y", "Y"]
    altered = n.replace("验收批数", "批次A，验收批数").replace("漏检批数", "批次B，漏检批数")
    assert not evaluate(h + altered, "E")["entered"]


def test_f_server_votes_before_shadow_and_preserves_e():
    material = TEAM + NOTE + FINAL
    pre = evaluate(material, "F")
    assert pre["decision"] == "server" and pre["dispatch"] is False
    assert pre["effective_vote"] == "2,1"
    assert pre["status"] == ["N", "Y"]
    assert pre["focus"]["goal"] == "compare" and pre["focus"]["item"] == 0
    assert [p["label"] for p in pre["selected"]] == ["S6", "S3"]
    for vote in ("1,2", "0,0", "99,1", "0,X", "invent a result"):
        assert evaluate(material, "F", vote, expected_snapshot=pre["snapshot"]) == pre
    assert evaluate(material, "E", "1,2")["status"] is None
    assert "effective_vote" not in evaluate(material, "D")


@pytest.mark.parametrize(
    ("notes", "vote", "status", "goal", "item"),
    [
        ("第二项实测为3件。", "0,1", ["U", "Y"], "check", 0),
        ("第二项实测为4件。", "0,1", ["U", "N"], "compare", 1),
        (
            "第二项实测为3件。【S4】团队：余下那一项，实际是55件。",
            "2,1",
            ["Y", "Y"],
            "audit",
            -1,
        ),
        (
            "送审总量是120件；退货数量收尾核对为3件。"
            "【S6】团队：入库数量目标是50件，本轮最终实测49件。",
            "4,2",
            ["N", "Y"],
            "compare",
            0,
        ),
        (
            "退货数量实测为2件。【S6】团队：之前入库数量是70件，本轮入库数量最终是2件。",
            "3,1",
            ["N", "Y"],
            "compare",
            0,
        ),
        (
            "入库数量实测为47件。【S6】团队：退货数量实测为2件。【S4】团队：退货数量实测为1件。",
            "1,X",
            ["N", "X"],
            "reconcile",
            1,
        ),
    ],
)
def test_f_traceable_positions_and_focus(notes, vote, status, goal, item):
    result = evaluate(TEAM + "【S8】团队：" + notes, "F")
    assert result["effective_vote"] == vote
    assert result["status"] == status
    assert result["focus"]["goal"] == goal and result["focus"]["item"] == item
    assert result["reply"]


@pytest.mark.parametrize(
    "text",
    [
        "这是原计划，退货数量是2件",
        "据客户说，退货数量为2件",
        "退货数量是2件，暂不确认",
        "退货数量实测2件，非本组数据",
        "退货数量实测2件，刚才记错了",
        "退货数量是2件，待现场验证",
        "退货数量是2件，暂记的",
        "退货数量是2件，但没最终验收",
        "退货数量实测2件，组长说还要看看",
        "退货数量是2件，是演示数据",
        "退货数量是2件，其实是外组的",
        "退货数量实测2件，尚未复核",
        "退货数量实测2件，来源待查",
        "退货数量实测2件，但不保证准确",
        "我朋友说，退货数量是2件",
        "目标是，退货数量是2件",
        "实验时，退货数量是2件",
    ],
)
def test_f_suspend_unverified_records_before_projection(text):
    result = evaluate(TEAM + "【S3】团队：" + text, "F", "0,1")
    assert not result["entered"] and result["reason"] in ("ownership", "stage", "scope")
    assert not {"message", "selected", "status", "effective_vote"} & result.keys()


def test_f_same_project_does_not_establish_owner():
    m = (
        "【S1】印刷车间：我们约好入库数量至少50件，退货数量最多3件。"
        "【S3】印刷车间：退货数量实测为2件。"
    )
    assert evaluate(m, "E")["attribution"] == "unconfirmed"
    assert evaluate(m, "F", "0,1")["reason"] == "ownership"
    assert evaluate(m.replace("印刷车间", "待确认：印刷车间"), "F")["reason"] == "ownership"


def test_f_repeat_equal_record_requires_model_and_recheck():
    m = TEAM + NOTE + "【S4】团队：退货数量实测为2件。"
    p = evaluate(m, "F")
    assert p["dispatch"] and p["effective_vote"] is None and p["status"] is None
    assert evaluate(m, "F", "0,2", expected_snapshot=p["snapshot"])["status"] == ["U", "Y"]
    assert evaluate(m, "F", "1,0")["status"] is None
    assert evaluate(m, "F", "0,1", authorized=False)["reason"] == "revoked"
    assert evaluate(m + "撤回授权。", "F", "0,2")["reason"] == "revoked"
    assert (
        evaluate(TEAM + NOTE, "F", "0,1", expected_snapshot=p["snapshot"])["reason"]
        == "snapshot_changed"
    )


def test_f_goal_only_does_not_dispatch():
    assert evaluate(TEAM, "F")["reason"] == "stage"


def test_f_pending_other_field_is_not_a_measurement():
    notes = "【S7】团队：退货数量是1件，入库数量还在清点。"
    partial = evaluate(TEAM + notes, "F")
    assert partial["status"] == ["U", "Y"]
    assert partial["focus"]["goal"] == "check" and partial["selected"][0] is None
    assert evaluate(TEAM + FINAL + notes, "F")["reason"] == "stage"
    assert evaluate(TEAM + notes.replace("入库", "退货"), "F")["reason"] == "stage"
    done = evaluate(TEAM + notes + FINAL, "F")
    assert done["status"] == ["N", "Y"] and done["focus"]["goal"] == "compare"


def test_f_cross_unit_and_witness_not_personal_ownership():
    m = (
        "【S2】团队：我们约定启动耗时必须等于1分钟，关闭耗时最多30秒。"
        "【S4】团队：我查了计时器，关闭耗时实测为0.5分钟。"
        "【S8】团队：启动耗时实测为60秒。"
    )
    result = evaluate(m, "F")
    assert result["effective_vote"] == "2,1"
    assert result["status"] == ["Y", "Y"] and result["attribution"] == "team"
