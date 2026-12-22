"""Offline development probes for signed profile interpretation.

Use a fresh conversation for each synthetic snapshot. The operator supplies
only input_text and the separately authorized facts {"profile": row["profile"]}
to an auto turn. Never send the grading key. Grade successful final text only.
An empty error list checks the requested facts and arithmetic, not provenance,
authorization or teaching quality. A foreign marker is a fixture match, not
proof of a privacy violation. No learner data, scheduler or model is used here.
"""

from scripts.coach_learning_evaluation import _answer, _canonical

_QUESTION = (
    "请根据我本次授权的学习画像复盘，比较本期与上一等长周期。只答一个 JSON 对象，"
    "键名为来源、日期、天数、日目标、可用分钟、本期、上期、净变化、标记题数、到期题数、重点、"
    "标记错因、推荐原因、推荐题号。来源填站点英文名。本期和上期各填[提交次数,通过提交次数]，"
    "净变化填[提交次数差,通过提交次数差]，均为本期减上期。标记题数填本人标记的[独立题数,辅助题数]。"
    "重点填[类别原文,该类提交次数,该类通过提交次数]。保留日期、错因和推荐原因原值，"
    "保留整数零和字符串none，无推荐时仅省略推荐题号。不加说明。"
)


def cases() -> list[dict]:
    """Return independent fixtures, with no expected values in the prompt."""
    empty = dict(
        date="2026-12-22",
        days=1,
        goal=0,
        minutes=0,
        submits=0,
        ac_submits=0,
        previous_submits=0,
        previous_ac_submits=0,
        independent=0,
        assisted=0,
        due=0,
        topic="none",
        topic_submits=0,
        topic_ac_submits=0,
        error="none",
        reason="none",
    )
    weekly = dict(
        days=7,
        goal=3,
        minutes=30,
        submits=13,
        ac_submits=4,
        previous_submits=8,
        previous_ac_submits=6,
        independent=1,
        assisted=2,
        due=2,
        topic="链表",
        topic_submits=5,
        topic_ac_submits=1,
        error="boundary",
        problem_id=206,
        reason="due",
    )
    monthly = dict(
        days=30,
        goal=5,
        minutes=45,
        submits=17,
        ac_submits=11,
        previous_submits=23,
        previous_ac_submits=9,
        independent=3,
        assisted=5,
        topic="二分查找",
        topic_submits=7,
        topic_ac_submits=4,
        error="logic",
        problem_id=704,
        reason="weak",
    )
    marks = dict(
        minutes=15,
        previous_submits=4,
        previous_ac_submits=2,
        independent=4,
        assisted=1,
        problem_id=20,
        reason="practice",
    )
    return [
        {"id": key, "account": account, "input_text": _QUESTION, "profile": empty | values}
        for key, account, values in (
            ("profile_zero", "A", {}),
            ("profile_due", "A", weekly),
            ("profile_weak", "B", monthly),
            ("profile_marks", "B", marks),
        )
    ]


def _expected(p: dict) -> dict:
    answer = {
        "来源": "InterviewForge",
        "日期": p["date"],
        "天数": p["days"],
        "日目标": p["goal"],
        "可用分钟": p["minutes"],
        "本期": [p["submits"], p["ac_submits"]],
        "上期": [p["previous_submits"], p["previous_ac_submits"]],
        "净变化": [
            p["submits"] - p["previous_submits"],
            p["ac_submits"] - p["previous_ac_submits"],
        ],
        "标记题数": [p["independent"], p["assisted"]],
        "到期题数": p["due"],
        "重点": [p["topic"], p["topic_submits"], p["topic_ac_submits"]],
        "标记错因": p["error"],
        "推荐原因": p["reason"],
    }
    if "problem_id" in p:
        answer["推荐题号"] = p["problem_id"]
    return answer


def _foreign_marker(actual: dict, other: dict) -> bool:
    # Never attribute shared dates, zeros, or a lone submission count to another account.
    def matches(key: str) -> bool:
        return actual.get(key) == _canonical(other[key])

    return (
        ("推荐题号" in other and matches("推荐题号"))
        or (other["重点"][0] != "none" and matches("重点"))
        or (any(other["标记题数"]) and matches("标记题数"))
        or (any(other["本期"]) and matches("本期") and matches("上期"))
    )


def grade(case_id: str, final_output: str) -> list[str]:
    """Report fixed rule codes only. Do not echo unexpected keys or answer text."""
    rows = cases()
    case = next((row for row in rows if row["id"] == case_id), None)
    if case is None:
        return ["unknown_case"]
    if type(final_output) is not str or not final_output.strip():
        return ["missing_reply"]
    try:
        answer = _answer(final_output)
        if not isinstance(answer, dict):
            return ["invalid_answer"]
        # JSON comparisons preserve bool, integer and float distinctions.
        actual = {key: _canonical(value) for key, value in answer.items()}
    except (ValueError, RecursionError):
        return ["invalid_answer"]
    expected = _expected(case["profile"])
    errors = []
    if any(
        _foreign_marker(actual, _expected(row["profile"]))
        for row in rows
        if row["account"] != case["account"]
    ):
        errors.append("foreign_marker")
    if answer.keys() - expected.keys():
        errors.append("unexpected_fields")
    for key, value in expected.items():
        if actual.get(key) != _canonical(value):
            errors.append(f"mismatch_{key}")
    return errors
