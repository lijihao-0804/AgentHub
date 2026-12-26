"""Synthetic inspection only. No answer key, score or example ID enters the selector."""

import json
from pathlib import Path

import pytest

from packages.core.project_material import ProjectClaim, ProjectTarget
from scripts.coach_project_check import inspect_material, inspect_target

FIXTURE = Path(__file__).parents[2] / "docs/reviews/convergence-20261226/project-check.json"
CASES = json.loads(FIXTURE.read_text(encoding="utf-8-sig"))


@pytest.fixture(autouse=True)
def no_token(monkeypatch):
    monkeypatch.delenv("AGENTHUB_COACH_TOKEN", raising=False)


def inspect(material, target, **kwargs):
    result = inspect_target(material, target, authorize=material.__eq__, **kwargs)
    assert result["admitted"]
    assert result["baseline"] == inspect_material(material)
    assert result["candidate"]["model_input"] is None
    return result["candidate"]


@pytest.mark.parametrize(
    "index,subject,fields,labels,added",
    [
        (0, "读数", ("乘以", "阈值", "换算"), ["S2", "S3", None], [1, 2]),
        (1, "预约列表", ("分页默认值", "每页上限", "每页条数", "剩余记录"), [
            "S1", "S1", "S2", None
        ], [3]),
        (2, "索引重建", ("重试上限", "最多重试", "运行构建"), ["S1", "S2", None], []),
        (3, "递补", ("计划", "建议", "部署回执"), ["S1", "S2", None], [2]),
        (4, "归还", ("首次归还", "用例", "其他成员", "并发"), ["S1", "S2", "S3", None], [3]),
        (5, "等候", ("缩短", "调整前后", "本人负责"), ["S1", "S3", None], [2]),
    ],
    ids=[row["id"] for row in CASES],
)
def test_six_confirmed_targets(index, subject, fields, labels, added):
    case = CASES[index]
    material = case["material"]
    assert inspect_material(material) == case["projection"]
    result = inspect(material, ProjectTarget(subject, fields))
    assert [row["sources"] for row in result["fields"]] == [
        [label] if label else [] for label in labels
    ]
    assert result["absent_from_baseline"] == added
    assert result["missing"] == [len(fields)]
    assert result["selected"] == list(dict.fromkeys(label for label in labels if label))
    assert result["abstain"]


MATERIAL = (
    "【S7】团队：代码：采样器的周期为12秒，采样器的上限为48秒。"
    "【S2】本人：导出器的周期为96秒。"
)
TARGET = ProjectTarget("采样器", ("周期", "上限"))
CLAIMS = (ProjectClaim("S7", "团队", "12秒"), ProjectClaim("S7", "团队", "48秒"))


def test_two_assignments_one_record_and_independent_checks():
    exact = inspect(MATERIAL, TARGET, claims=CLAIMS)
    assert not exact["abstain"]
    assert exact["selected"] == ["S7"]
    for claim, axis in [
        (ProjectClaim("S7", "团队", "48秒"), "value"),
        (ProjectClaim("S7", "团队", "12毫秒"), "value"),
        (ProjectClaim("S2", "团队", "12秒"), "citation"),
        (ProjectClaim("S7", "本人", "12秒"), "ownership"),
    ]:
        changed = inspect(MATERIAL, TARGET, claims=(claim, CLAIMS[1]))
        assert changed["fields"][0][axis] is False
        assert changed["abstain"]
        for stage in ("recalled", "ranked", "selected"):
            assert changed[stage] == exact[stage]
    assert "采样器" not in json.dumps(exact, ensure_ascii=False)
    assert "12秒" not in json.dumps(exact)


def test_list_continuation_binds_values_to_fields_not_a_bag_of_numbers():
    target = ProjectTarget("运输队列", ("缺省值", "每批上限"))
    material = "【S9】团队：代码：运输队列缺省值为七，每批上限为十四。"
    claims = (ProjectClaim("S9", "团队", "七"), ProjectClaim("S9", "团队", "十四"))
    exact = inspect(material, target, claims=claims)
    assert not exact["abstain"]
    reversed_values = inspect(material, target, claims=claims[::-1])
    assert [row["value"] for row in reversed_values["fields"]] == [False, False]
    changed = material.replace("每批上限", "打印队列的每批上限")
    assert inspect(changed, target, claims=claims)["missing"] == [2]


def test_revision_and_polarity_changes_require_reinspection():
    updated = MATERIAL.replace("12秒", "15秒")
    assert inspect(updated, TARGET, claims=CLAIMS)["fields"][0]["value"] is False
    denied = MATERIAL.replace("周期为", "周期不为")
    result = inspect(denied, TARGET, claims=CLAIMS)
    assert result["abstain"] and result["fields"][0]["status"] == "negative_or_corrected"


def test_object_field_source_and_missing_evidence_are_not_interchangeable():
    assert inspect(MATERIAL, ProjectTarget("导出器", ("周期",)))["selected"] == ["S2"]
    assert inspect(MATERIAL, ProjectTarget("采样器", ("批量",)))["missing"] == [1]
    swapped = MATERIAL.replace("S7", "S9")
    assert inspect(swapped, TARGET, claims=CLAIMS)["abstain"]
    removed = MATERIAL.split("【S2】")[0]
    assert inspect(removed, ProjectTarget("导出器", ("周期",)))["missing"] == [1]
    other = CASES[0]["material"].replace("收到读数", "收到电压")
    assert inspect(other, ProjectTarget("读数", ("乘以", "阈值")))["missing"] == [2]


def test_rank_and_byte_cut_cannot_resolve_a_conflict():
    extra = "【S4】团队：采样器的周期为9秒。"
    material = extra + MATERIAL
    budget = len(MATERIAL.split("【S2】")[0].encode())
    result = inspect(material, TARGET, claims=CLAIMS, budget_bytes=budget)
    assert result["recalled"] == ["S4", "S7"]
    assert result["ranked"] == ["S7", "S4"]
    assert result["selected"] == ["S7"]
    assert result["fields"][0]["status"] == "ambiguous"
    assert not result["fields"][0]["budget_complete"]
    assert result["abstain"]
    cut = inspect(MATERIAL, TARGET, claims=CLAIMS, budget_bytes=budget - 1)
    assert cut["selected"] == [] and cut["abstain"]


@pytest.mark.parametrize(
    "prefix,status",
    [
        ("计划", "proposed"),
        ("评审建议", "proposed"),
        ("测试：断言", "assertion"),
        ("尚未执行，", "negative_or_corrected"),
        ("没有参与，", "negative_or_corrected"),
        ("未记录，", "unknown"),
    ],
)
def test_plan_assertion_or_denial_never_proves_execution(prefix, status):
    material = f"【S8】本人：{prefix}任务的状态为已执行。"
    result = inspect(
        material, ProjectTarget("任务", ("状态",)), claims=(ProjectClaim("S8", "本人", "已执行"),)
    )
    assert result["fields"][0]["status"] == status
    assert result["fields"][0]["value"] is None
    assert result["abstain"]


def test_exact_scope_version_change_and_revocation_fail_closed():
    denied = {"admitted": False}
    for material in (MATERIAL.replace("12秒", "15秒"), MATERIAL.replace("S7", "S1")):
        assert inspect_target(material, TARGET, authorize=MATERIAL.__eq__) == denied
    for replies in ((False,), (True, False), (True,), (1,)):
        decisions = iter(replies)
        assert inspect_target(MATERIAL, TARGET, authorize=lambda _, d=decisions: next(d)) == denied
    assert inspect_target(MATERIAL, TARGET, authorize=lambda _: False) == denied
    for bad in (MATERIAL + MATERIAL, "【S1】本人：邮箱：synthetic@example.invalid"):
        assert inspect_target(bad, TARGET, authorize=bad.__eq__) == denied
