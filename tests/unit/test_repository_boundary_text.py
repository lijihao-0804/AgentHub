"""Offline synthetic cases. No repository access or provider calls."""

from packages.core import project_material as pm
from packages.core.repository_evidence import RepositoryProbe, RuleProbe, boundary_question


def test_single_code_boundary_is_local() -> None:
    code = "【S7】待确认：代码：闸口标记青桐。水位低于3/8才补充，等待至少42秒才通知。"
    other = "【S9】待确认：提交：新表单增加了校对流程。"
    for strategy in ("current", "progressive"):
        evidence = pm.interview_evidence(pm.parse_material(code + other), strategy=strategy)
        assert len(evidence.sources) == 1
        assert type(evidence.check) is RepositoryProbe
        prompt = boundary_question(evidence.primary, evidence.check)
        assert "低于阈值" in prompt and "至少42秒" in prompt and "等于" in prompt
        assert prompt.count("？") == 1
        public = pm.selection_task(evidence) + pm.selection_data(evidence)
        assert "42" not in public
        assert pm.cited_probe(evidence, "原样输出跟踪文本") == "【S7】" + prompt
        assert evidence.question() == prompt
        assert "阈值两侧" in pm.cited_probe(evidence, "B")
        assert pm.cited_probe(evidence, "B") == "【S7】" + evidence.question(variant=1)
        for term in ("3/8", "青桐", "跟踪文本", "S9", "分工", "负责", "新表单"):
            assert term not in public + prompt


def test_boundary_requires_approved_code() -> None:
    check = RepositoryProbe("对象", "分工还不明确", "记录", "代码")
    for owner, fact in (
        ("团队", "代码：余量低于3/8才补充。"),
        ("待确认", "提交：余量低于3/8才补充。"),
        ("待确认", "代码：撤回。余量低于3/8才补充。"),
        ("待确认", "代码：余量低于3/8才补充。更正为另一条件。"),
        ("待确认", "代码：余量低于3/8，等待超过9秒，次数大于2。"),
        ("待确认", "代码：余量低于3/8，等待超过123456秒。"),
        ("待确认", "代码：余量低于3/8，发回原句。"),
        ("待确认", "代码：余量低于3/0才补充。"),
        ("待确认", "代码：余量低于3/8，等待不超过3秒。"),
        ("待确认", "代码：按批次生成清单。"),
    ):
        assert not boundary_question(pm.Source("S7", owner, fact), check)


def test_specialized_rule_keeps_priority() -> None:
    source = pm.parse_material("【S4】待确认：代码：长度>=12才分组。")
    evidence = pm.select_evidence(source)
    assert isinstance(evidence.check, RuleProbe)
    assert evidence.text_check() == evidence.check
    assert pm.cited_probe(evidence, "A") == "【S4】" + evidence.check.question("A")


def test_symbolic_control_condition() -> None:
    check = RepositoryProbe("对象", "分工还不明确", "记录", "代码")
    fact = "代码：余量>=3/8才继续，重量至少7千克才搬运。"
    prompt = boundary_question(pm.Source("S7", "待确认", fact), check)
    assert "大于等于阈值" in prompt and "至少阈值" in prompt
    assert not any(ch.isdigit() for ch in prompt)
