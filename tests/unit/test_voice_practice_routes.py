"""Public, synthetic Mandarin dialogues for the opt-in practice planner.

The interviewer lines are delivered fixtures, not expected model completions.
Only the real planner and its state transitions decide the next turn.
"""

import pytest

from packages.voice import practice


def _state(style, material="", role="后端开发"):
    return practice.PracticeState(practice.Brief(role, material, style))


def _question(state, text, mode):
    step = practice.plan(state, text)
    assert step.mode == mode
    assert step.finished is False
    assert step.focus in {"scope", "principle", "decision", "evidence", "risk"}
    return step


def _started_project():
    state = _state("mixed", "负责温室灌溉记录的异常标注。")
    text = "先从我的项目经历开始追问。"
    step = _question(state, text, "project")
    return practice.advance(state, text, "标注规则里哪一部分是你定的？", step)


@pytest.mark.parametrize(
    ("role", "material", "reply"),
    [
        (
            "录音助理",
            "参与广播剧的对白修复。",
            "降噪是录音师做的，我只负责按场次核对漏字。",
        ),
        (
            "地质编录员",
            "参与矿区岩芯归档。",
            "刚才说反了，钻探队负责取样，我负责给岩芯箱编号。",
        ),
        (
            "珐琅工艺员",
            "参与首饰试烧。",
            "配色不是我做的，我把每炉的温度曲线和釉面裂纹对应起来。",
        ),
    ],
    ids=["radio-drama", "drill-cores", "enamelling"],
)
def test_correcting_who_did_the_work_is_still_a_project_reply(role, material, reply):
    state = _state("project", material, role)
    text = "开始面试。"
    first = _question(state, text, "project")
    assert first.focus == "scope"
    state = practice.advance(state, text, "你本人具体承担了什么工作？", first)
    _question(state, reply, "project")


@pytest.mark.parametrize(
    ("prompt", "question", "reply"),
    [
        (
            "先考我一道网络八股，别给答案。",
            "域名解析缓存有什么用？",
            "缓存能省去重复查询，但记录过期前可能还指向旧地址。",
        ),
        (
            "请问我一道数据库原理题。",
            "为什么建索引可能影响写入？",
            "因为插入行的时候还要维护索引。",
        ),
    ],
    ids=["dns", "index"],
)
def test_fundamentals_remain_questions_after_a_candidate_response(prompt, question, reply):
    state = _state("fundamentals", "参与温室灌溉记录的异常标注。")
    first = _question(state, prompt, "interview")
    assert first.focus == "principle"
    state = practice.advance(state, prompt, question, first)
    _question(state, reply, "interview")


def test_mixed_panel_respects_explicit_fundamentals_before_asking_about_the_brief():
    state = _state("mixed", "负责温室灌溉记录的异常标注。")
    first = _question(state, "先考我一道数据库八股。", "interview")
    assert first.focus == "principle"


def test_explicit_change_of_subject_overrides_a_pending_project_question():
    state = _started_project()
    text = "先不聊项目了，改问我一道操作系统八股。"
    step = _question(state, text, "interview")
    state = practice.advance(state, text, "进程间为什么需要通信机制？", step)
    _question(state, "回到我的温室项目，接着追问标注规则。", "project")


@pytest.mark.parametrize(
    "text",
    [
        "我反问一句，排查日志就一定能定位坏探头吗？",
        "你是问我怎么核对日志，还是问怎么替换失效的探头？",
        "请问，核对这些日志是指看原始值吗？",
        "我没听懂，能不能解释一下什么是基准值？",
    ],
    ids=["counterquestion", "scope-check", "clarify", "explain"],
)
def test_counterquestion_does_not_count_as_a_completed_practical_action(text):
    state = _started_project()
    step = practice.plan(state, text)
    assert step.finished is False
    assert step.focus != "summary"
    # A short clarification can itself be followed by an interview question.
    spoken = "仅凭日志未必能确定。你会选择哪种对照？"
    state = practice.advance(state, text, spoken, step)
    assert state.evidence == 0
    assert step.mode == "answer" or step.action == "clarify"


@pytest.mark.parametrize(
    ("reply", "count"),
    [
        ("我负责工单分配，为了避免重复派单，我按设备编号和时间窗口合并告警。", 1),
        ("我按照渠道编号分组记录。", 1),
        ("我当时按货架位置拆分清单。", 1),
        ("我按订单号去重。", 1),
        ("我负责合并告警。", 0),
        ("假如是我，我按部门分配任务。", 0),
        ("我按计划合并告警。", 0),
        ("大家按设备编号合并告警。", 0),
        ("我按站点编码分组可以吗？", 0),
        ("我按合同要求让供应商合并账单。", 0),
        ("我按站点编号分配，口误，是同事分配的。", 0),
        ("我并没有按照订单号去重。", 0),
        ("我按设备号还是日期分组呢？", 0),
    ],
)
def test_attributed_method_moves_to_decision_only_on_personal_action(reply, count):
    state = _started_project()
    step = practice.plan(state, reply)
    next_state = practice.advance(state, reply, "你做决定时有什么约束？", step)
    assert practice.report(next_state)["evidence"] == count
    if count:
        assert step.focus == "decision"


@pytest.mark.parametrize(
    ("reply", "count"),
    [
        ("同事抽检了三十份记录，我不负责这块。", 0),
        ("不是我做的，是师傅复核了三十份日志，我没有参与。", 0),
        ("我没有核对过任何阀门日志。", 0),
        ("如果有机会，我想试着抽查十份操作记录。", 0),
        ("我实际核对了三份日志，发现了两项遗漏。", 1),
        ("阀门不是我修的，我抽查了十份维修记录。", 1),
    ],
    ids=["colleague", "denied-role", "negated", "hypothetical", "two-clues", "partial-role"],
)
def test_attribute_evidence_to_the_candidate_once_per_actual_reply(reply, count):
    state = _started_project()
    step = practice.plan(state, reply)
    new_state = practice.advance(state, reply, "记录缺失时你如何处理？", step)
    assert new_state.evidence == count
    assert new_state.round == 2


@pytest.mark.parametrize(
    "text",
    [
        "先不要结束面试并复盘，继续追问我的项目。",
        "我在演示里念了一遍“结束面试并复盘”，请继续追问我的项目。",
        "故障复盘是同事写的，我负责核对阀门日志。",
    ],
    ids=["negation", "quoted-control", "incident-review"],
)
def test_mentioning_a_review_does_not_end_the_session(text):
    step = _question(_started_project(), text, "project")
    assert step.use_material


def test_explicit_review_finishes_early():
    state = _started_project()
    text = "结束面试并复盘"
    step = practice.plan(state, text)
    assert step.finished is True
    assert step.focus == "summary"
    assert step.mode == "answer"
    reviewed = practice.advance(state, text, "暂时缺少实例，下次可以讲一次实际处理。", step)
    assert reviewed.finished and reviewed.round == 1 and reviewed.evidence == 0


def test_same_words_in_interleaved_panels_keep_their_own_interviewer():
    field = _state("project", "协助维护天文台的观测排班。", "观测助理")
    theory = _state("fundamentals")
    text = "开始面试。"
    opening = _question(field, text, "project")
    other = _question(theory, text, "interview")
    field = practice.advance(field, text, "你参与了排班中的哪一步？", opening)
    theory = practice.advance(theory, text, "读写锁适用于什么场景？", other)
    _question(field, "请继续提问。", "project")
    _question(theory, "请继续提问。", "interview")


def test_only_delivered_questions_count_towards_the_twelve_question_limit():
    state = _state("fundamentals")
    topics = (
        "索引",
        "行锁",
        "事务",
        "视图",
        "外键",
        "唯一约束",
        "分区",
        "分表",
        "预编译",
        "连接池",
        "主从复制",
        "执行计划",
    )
    for delivered, topic in enumerate(topics):
        text = f"请考我一道关于{topic}的八股题。"
        step = _question(state, text, "interview")
        # A speculative plan, e.g. before cancelled playback, cannot count.
        assert state.round == delivered
        state = practice.advance(state, text, f"{topic}解决了什么问题？", step)
    text = "我用执行计划对比了两种索引的扫描行数。"
    review = practice.plan(state, text)
    assert review.finished is True
    assert review.focus == "summary"
    assert review.mode == "answer"
    final = practice.advance(state, text, "能用扫描行数做对照，建议补充样本量。", review)
    assert final.round == 12 and final.finished
    assert final.evidence == 1
