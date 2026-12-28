"""Cross-record attribution for independently named measurements."""

import unittest
from decimal import Decimal

from packages.core import project_oral_revision as proposal
from packages.core.project_binding import Position

FIELDS = ("封装耗时", "破损率")
A = "封装耗时41秒"
B = "破损率6%"
C = "封装耗时52秒"


def scenario(notes, excluded, screened=()):
    refs = []
    original = set()
    for i, note in enumerate(notes):
        for text, j in [("41秒", 0), ("52秒", 0), ("6%", 1)]:
            if text in note:
                at = note.index(text)
                refs.append(
                    Position(
                        i,
                        at,
                        at + len(text),
                        tuple(Decimal(1) if k == j else None for k in range(2)),
                    )
                )
                if text not in screened:
                    original.add((i, at, j))
    expected = {k for k in original if not any(notes[k[0]].startswith(t, k[1]) for t in excluded)}
    got = proposal.retire(notes, FIELDS, iter(refs), frozenset(original))
    assert got == expected, (notes, got, expected)
    assert type(got) is frozenset and got <= original
    assert proposal.retire(notes, FIELDS, refs, got) == got
    if excluded:
        assert proposal.touches(notes)


class Scoped(unittest.TestCase):
    def test_cross_turn(self):
        for note in [
            "刚才这笔源自压力演练的记录",
            "上一条属于参照方案",
            "这笔仅覆盖东仓",
            "方才报的这一项是按工单量外推得到的数值",
            "这笔来自测试组的仿真环境",
        ]:
            with self.subTest(note=note):
                scenario((A, note, B), ["41秒"])

    def test_named_after_second(self):
        scenario((A, B, "补充说明：前面报的封装耗时是对标版本的结果"), ["41秒"])
        scenario((A + "，" + B, "更正：破损率仅限西厂"), ["6%"])

    def test_unknown_or_ambiguous(self):
        for note in [
            "下一项来自参照组",
            "这笔来自对照组吗？",
            "这笔并非仿真结果",
            "原料净重仅覆盖北仓",
            "该笔不是估算值",
            "这条供演习使用",
            "破损率来自对照组",
        ]:
            with self.subTest(note=note):
                scenario((A, note, B), [])

    def test_generic_after_multiple_readings(self):
        scenario((A + "，" + B, "上一条来自参照组"), [])
        scenario((A + "，" + B, "上一条来自参照组"), [], ["41秒"])

    def test_direct_denial(self):
        scenario((A, B, "上面那笔封装耗时不代表整体结果"), ["41秒"])
        scenario((A, "这条并非本队的", B), ["41秒"])
        scenario((A, "这条不是参照组的", B), [])
        scenario((A, "这条并非本队的？", B), [])

    def test_matching_owner(self):
        scenario((A, "这笔属于柳树班，我组是柳树班", B), [])
        scenario((A, "这笔属于柳树班，我组是云松班", B), ["41秒"])

    def test_does_not_skip_screened(self):
        scenario((A, C, "这笔属于比较组", B), [], ["52秒"])
        scenario((A, C, "封装耗时来自参照组", B), [], ["52秒"])

    def test_latest_not_earlier(self):
        scenario((A, C, "刚才的封装耗时仅限西厂", B), ["52秒"])

    def test_no_forward_or_detached(self):
        scenario(("这笔是推算结果", A, B), [])
        scenario((A, "开始聊包装材料", "上一条是基准方案的记录", B), [])

    def test_colliding_label(self):
        scenario((A, "保温封装耗时来自对照组", B), [])

    def test_preserve_existing_revision(self):
        scenario((A, "封装耗时修订为3公斤", B), ["41秒"])

    def test_preserve_confirmations(self):
        for note in [
            "这笔来自本队实测",
            "仅统计全部站点",
            "这是本轮正式结果",
            "刚才这条是模拟结束后的正式实测",
            "演练安排另行通知",
        ]:
            with self.subTest(note=note):
                scenario((A, note, B), [])
