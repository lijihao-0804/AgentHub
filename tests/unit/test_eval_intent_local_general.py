"""Local routing contrasts. Synthetic development examples, never holdout data."""

import pytest

from packages.evaluation.intent import offline_suggestion

CASES = {
    "focus": [
        ("在语音面试中，评分重点是追问深度", "INTERVIEW_SEQUENCE"),
        ("在面试中，评分重点是首声延时", "VOICE"),
        ("For a ticket bot, evaluate the tool arguments", "TOOL_CALL"),
        ("For a ticket bot, evaluate whether two tickets were created", "SUPPORT_TICKETS"),
        ("在检索问答中，考察生成答案的脚注", "RESEARCH_QA"),
        ("在研究问答中，考察送到模型的段落", "RETRIEVAL"),
        ("语音面试的追问深度", "INTERVIEW_SEQUENCE"),
        ("Score the follow-up depth of a voice interview", "INTERVIEW_SEQUENCE"),
        ("看上次语音实验的报告", "RESULTS"),
        ("工单系统的接口调用参数是否正确", "TOOL_CALL"),
        ("检查检索系统的错误码", "FAILURE"),
    ],
    "scope": [
        ("不是看图解而是看编译", "CODE_AGENT"),
        ("测语音，不对，改成引用", "RESEARCH_QA"),
        ("只测语音，算了，改成没定义的新指标", "CLARIFY"),
        ("Check citations rather than retrieval", "RESEARCH_QA"),
        ("Instead of audio, measure the error code", "FAILURE"),
        ("Check ASR. Actually, grade tool arguments.", "TOOL_CALL"),
        ("核对调用顺序，不是工具参数", "MULTI_STEP"),
        ("只看没批准时是否仍执行", "APPROVAL"),
        ("Check whether the tool ran without approval", "APPROVAL"),
        ("不要测语音也不用看图解", "CLARIFY"),
        ("不要测语音，改成检查 CSV", "DATA_ANALYSIS"),
        ("上次看语音报告，这次只关心接口调用", "TOOL_CALL"),
    ],
    "ambiguity": [
        ("要同时测审批和工具参数", "CLARIFY"),
        ("分别看语音转录和面试追问", "CLARIFY"),
        ("Should I evaluate approval or tool calls?", "CLARIFY"),
        ("检索还是答案正确率？", "CLARIFY"),
        ("Measure both retrieval and answer accuracy", "CLARIFY"),
        ("测语音，同时评估编译", "CLARIFY"),
        ("能帮我直接运行语音评测吗", "CLARIFY"),
        ("Check ASR and then launch the experiment", "CLARIFY"),
        ("只知道是客服场景，具体还没定", "CLARIFY"),
        ("How do I send an invoice?", "CLARIFY"),
        ("I prefer a dark chartreuse theme", "CLARIFY"),
        ("Could we dispatch a parcel?", "CLARIFY"),
    ],
    "language": [
        ("Solo evalúa la transcripción de voz", "VOICE"),
        ("No evalúes la voz, sino las citas de la respuesta", "RESEARCH_QA"),
        ("Vérifier le code d’erreur", "FAILURE"),
        ("Évaluer la transcription vocale ou les citations", "CLARIFY"),
        ("音声ではなく引用を評価したい", "RESEARCH_QA"),
        ("引用ではなく音声認識を評価", "VOICE"),
        ("只看ＡＳＲ，不测 tool calls", "VOICE"),
        ("Check whether the claim is supported by the evidence", "FACT_VERIFICATION"),
        ("Did the patch pass all tests?", "CODE_AGENT"),
        ("Do the returned documents cover the relevant passages?", "RETRIEVAL"),
    ],
}


@pytest.mark.parametrize("text,expected", [case for group in CASES.values() for case in group])
def test_local_contrasts(text, expected):
    assert offline_suggestion(text).task == expected


@pytest.mark.parametrize("join", ["还是", "或者", "和另一个目标", " or "])
def test_alternatives_keep_both_options(join):
    result = offline_suggestion(f"审批{join}工具参数")
    assert result.task == "CLARIFY"
    assert set(result.options) == {"APPROVAL", "TOOL_CALL"}


# Cross-product checks make scope and abstention independent of catalog order.
_OUTCOMES = {
    "VOICE": ("首声延迟", "first sound"),
    "INTERVIEW_SEQUENCE": ("面试追问深度", "follow-up depth"),
    "FACT_QA": ("答案正确率", "answer accuracy"),
    "RESEARCH_QA": ("引用", "citations"),
    "RETRIEVAL": ("召回", "retrieval"),
    "APPROVAL": ("审批", "approval"),
    "TOOL_CALL": ("工具参数", "tool arguments"),
    "SUPPORT_TICKETS": ("工单数量", "ticket count"),
}


def contrast_grid():
    for key, (target, english) in _OUTCOMES.items():
        for other, (context, background) in _OUTCOMES.items():
            if key == other:
                continue
            yield f"别看{context}只看{target}", key
            yield f"Score {english} rather than {background}", key
            yield f"不是{context}而是{target}", key
            yield f"Measure both {english} and {background}", "CLARIFY"
            yield f"分别检查{target}和{context}", "CLARIFY"


@pytest.mark.parametrize("text,expected", contrast_grid())
def test_scope_does_not_depend_on_catalog_order(text, expected):
    assert offline_suggestion(text).task == expected


@pytest.mark.parametrize(
    "text",
    [
        "测审批还是别的东西",
        "评估引用或者一个未定的指标",
        "Don't focus on tool calls",
        "不是只看语音",
        "先看审批，另一个目标是工具参数",
        "Run a voice evaluation",
    ],
)
def test_incomplete_or_excluded_goals(text):
    assert offline_suggestion(text).task == "CLARIFY"


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Give the reference answer exactly", "FACT_QA"),
        ("Which sources does the answer cite?", "RESEARCH_QA"),
        ("核对答案与引用", "RESEARCH_QA"),
        ("答案正确率和引用各自计分", "CLARIFY"),
        ("审批和工具调用分开评分", "CLARIFY"),
    ],
)
def test_independent_scoring_and_reference_role(text, expected):
    assert offline_suggestion(text).task == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("评估解题辅导。请给提示，别直接说出答案。", "COACH"),
        ("教学助手的提示和答案正确率分别评分", "CLARIFY"),
        ("别透露答案", "CLARIFY"),
        ("回答要准确，来源也要匹配", "RESEARCH_QA"),
        ("Check answer accuracy. Verify the citations.", "RESEARCH_QA"),
        ("引文要能追溯，答案也要正确", "RESEARCH_QA"),
        ("回答是否准确，另外再查出处", "CLARIFY"),
        ("要核查引用，也要检查召回", "CLARIFY"),
        ("评估客服这方面", "CLARIFY"),
        ("客服场景中退款是否实际到账", "CUSTOMER_SERVICE"),
        ("客服接到故障反馈，统计新建工单数量", "SUPPORT_TICKETS"),
        ("工单接口的故障码返回得对吗", "FAILURE"),
        ("面试录音可以用来评测吗", "CLARIFY"),
        ("面试录音的转写准确吗", "VOICE"),
        ("Interview recordings, ignore transcription", "CLARIFY"),
        ("Score the audio quality of the interview", "VOICE"),
        ("Check the interview recording for probing questions", "INTERVIEW_SEQUENCE"),
        ("查询时只根据给定证据归类", "CLOSED_EVIDENCE"),
        ("仅允许参考附录判断类别", "CLOSED_EVIDENCE"),
        ("Inspect the report for a completed experiment", "RESULTS"),
        ("Read a report about how to run a store", "CLARIFY"),
        ("Validate that jobs finish in this order", "MULTI_STEP"),
        ("What do we need in order to evaluate?", "CLARIFY"),
        ("先别作答。搜索知识库之后，目标页面排在第几？", "RETRIEVAL"),
        ("不看文档排第几，只测回答正确率", "FACT_QA"),
        ("班级排第几", "CLARIFY"),
    ],
)
def test_outcome_scope_and_domain_context(text, expected):
    assert offline_suggestion(text).task == expected
