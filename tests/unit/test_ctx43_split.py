"""Synthetic split controls only. Never load an evaluation source."""

from copy import deepcopy

import pytest

from scripts.ctx43_cases import validate_cases
from scripts.ctx43_split import check_split

_QUESTION = "请依据上述正式记录，说明对象{}的最终结果，仅给出原词。"
_GARDEN = (
    "温室{}扦插的枝条已移入陶盆，标签朝外。",
    "第17号苗床施肥后首次覆土，保留当日观察表。",
    "养护员检查了灌溉管路和遮光帘的固定位置。",
    "温室{}的观察结论登记为",
)
_RAIL = (
    "东站{}增开了周末直达列车，使用备用车厢。",
    "第17次调度会议调整了旅客换乘通道。",
    "信号员已核对北侧道岔和各处指示灯的状态。",
    "东站{}的运行情况记录为",
)


def _pair(family, target, lines, values):
    pair = []
    for side, value in zip("ab", values, strict=True):
        texts = [line.format(target) for line in lines]
        texts[-1] += value + "。"
        pair.append(
            dict(
                family=family,
                domain=family.split("-")[0],
                side=side,
                object=target,
                question=_QUESTION.format(target),
                events=[
                    dict(id=f"e{i}", kind="source", text=text)
                    for i, text in enumerate(texts, start=1)
                ],
                authority=False,
                receipt="clear",
                gold=dict(
                    action="answer", values=[value], groups=[["e4"]], forbidden=[], reason="结论。"
                ),
            )
        )
    validate_cases(pair)
    return pair


def _inputs():
    return dict(
        dev=_pair("garden-stem", "H12", _GARDEN, ["生根", "枯萎"]),
        held=_pair("rail-weekend", "H12", _RAIL, ["正点", "晚点"]),
        dev_lineage=[dict(source="棚内记录", revision="v1", trajectory="观察组") for _ in "ab"],
        held_lineage=[dict(source="运输记录", revision="v1", trajectory="调度组") for _ in "ab"],
    )


def test_same_question_format_object_and_revision_across_domains_is_allowed():
    args = _inputs()
    before = deepcopy(args)
    assert check_split(**args) is None
    assert args == before


@pytest.mark.parametrize("field", ["source", "trajectory"])
def test_lineage_conflict_across_revisions_or_slices_reports_only_indices(field):
    args = _inputs()
    args["held_lineage"][1].update(revision="v7", **{field: args["dev_lineage"][0][field]})
    with pytest.raises(ValueError) as err:
        check_split(**args)
    assert str(err.value) == "dev[0] held[1]"


def test_family_alone_blocks_otherwise_different_material():
    args = _inputs()
    args["held"] = _pair("garden-stem", "Z9", _RAIL, ["正点", "晚点"])
    with pytest.raises(ValueError, match=r"^dev\[0\] held\[0\]$"):
        check_split(**args)


def test_exact_copy_with_changed_metadata_is_still_a_copy():
    args = _inputs()
    args["held"] = _pair("archive-other", "H12", _GARDEN, ["生根", "枯萎"])
    for row in args["held"]:
        row["object"] = "other"
        row["gold"]["reason"] = "另一个标注。"
    with pytest.raises(ValueError, match=r"^dev\[0\] held\[0\]$"):
        check_split(**args)


@pytest.mark.parametrize("target", ["Z901", "ＡＢ－３１", "试验棚"])
def test_renumbered_and_lightly_edited_copy_is_rejected(target):
    args = _inputs()
    changed = (
        _GARDEN[0].replace("陶盆", "花盆"),
        _GARDEN[2],
        _GARDEN[1].replace("17", "３２０"),
        _GARDEN[3],
    )
    args["held"] = _pair("archive-moved", target, changed, ["生根", "枯萎"])
    with pytest.raises(ValueError, match=r"^dev\[0\] held\[0\]$"):
        check_split(**args)


def test_question_rewrite_cannot_hide_reused_history():
    args = _inputs()
    args["held"] = _pair("archive-moved", "G7", _GARDEN, ["生根", "枯萎"])
    for row in args["held"]:
        row["question"] = "枝条怎么样了？"
    with pytest.raises(ValueError):
        check_split(**args)


def test_one_long_shared_template_does_not_dominate_distinct_events():
    args = _inputs()
    for row in args["dev"] + args["held"]:
        row["events"][0]["text"] = "所有正式结论须与本期原始记录核对一致。" * 3
    assert check_split(**args) is None


@pytest.mark.parametrize(
    ("history_shared", "question_shared", "reject"),
    [(9, 0, True), (8, 7, True), (8, 6, False), (7, 10, False)],
)
def test_dice_inclusive_boundaries(history_shared, question_shared, reject):
    # Nine characters give ten bigrams including both boundary markers.
    # A shared prefix of k < 9 characters gives k shared bigrams.
    def edited(text, count):
        return text[:count] + "丙" * (9 - count)

    args = _inputs()
    for side, row in enumerate(args["dev"]):
        row["question"] = "问" * 9
        other = args["held"][side]
        other["question"] = edited(row["question"], question_shared)
        for i, (a, b) in enumerate(zip(row["events"], other["events"], strict=True)):
            a["text"] = ("甲" if i or side else "乙") * 9
            b["text"] = edited(a["text"], history_shared)
    if reject:
        with pytest.raises(ValueError, match=r"^dev\[0\] held\[0\]$"):
            check_split(**args)
    else:
        assert check_split(**args) is None


@pytest.mark.parametrize("name", ["source", "revision", "trajectory"])
@pytest.mark.parametrize("invalid", ["", "  ", None, True, "内部\u200b代号"])
def test_unusable_provenance_fails_closed(name, invalid):
    args = _inputs()
    args["dev_lineage"][1][name] = invalid
    with pytest.raises(ValueError, match=r"^dev\[1\]$"):
        check_split(**args)


@pytest.mark.parametrize("split", ["dev", "held"])
def test_missing_or_extra_lineage_record_and_metadata(split):
    args = _inputs()
    origins = args[split + "_lineage"]
    last = origins.pop()
    with pytest.raises(ValueError) as err:
        check_split(**args)
    assert str(err.value) == f"{split}[1]"
    origins.extend([last, last])
    with pytest.raises(ValueError) as err:
        check_split(**args)
    assert str(err.value) == f"{split}[2]"
    origins.pop()
    last["private"] = "不可出现在异常中"
    with pytest.raises(ValueError) as err:
        check_split(**args)
    assert str(err.value) == f"{split}[1]"
    del last["private"], last["source"]
    with pytest.raises(ValueError) as err:
        check_split(**args)
    assert str(err.value) == f"{split}[1]"
