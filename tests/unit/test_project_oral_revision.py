"""Anchor retirement with synthetic signed readings."""

import unittest
from decimal import Decimal

from packages.core.project_binding import Position
from packages.core.project_oral_revision import retire, touches

FIELDS = ("泡发耗时", "净重", "完好率")


def check(notes, rows, expected):
    refs = []
    keys = []
    for line, literal, field in rows:
        start = notes[line].index(literal)
        keys.append((line, start, field))
        refs.append(
            Position(
                line,
                start,
                start + len(literal),
                tuple(Decimal(1) if j == field else None for j in range(len(FIELDS))),
            )
        )
    original = frozenset(keys)
    got = retire(notes, FIELDS, iter(refs), original)
    assert type(got) is frozenset
    assert got <= original
    assert got == frozenset(keys[i] for i in expected), (notes, got, expected)
    assert retire(notes, FIELDS, refs, got) == got


class Revision(unittest.TestCase):
    def test_gate(self):
        self.assertTrue(touches(("本组实测。", "修 订 为 ７ 克")))
        self.assertTrue(touches(("刚报错了。",)))
        self.assertFalse(touches(("本组净重是7克", "改造了设备")))
        self.assertFalse(touches(()))

    def test_wrong_dimension(self):
        for tail in ["修订为 7 克", "更 正 为7米", "刚报的这项修订为7克", "泡发耗时改成 8 升"]:
            with self.subTest(tail=tail):
                check(("实测泡发耗时9秒", tail, "完好率95%"), [(0, "9秒", 0), (2, "95%", 2)], {1})

    def test_no_reassignment(self):
        check(
            ("泡发耗时12秒，修订为3克", "净重4克"),
            [(0, "12秒", 0), (0, "3克", 1), (1, "4克", 1)],
            {2},
        )

    def test_spaces_and_offsets(self):
        check(
            ("实测 泡发耗时 12秒。泡 发耗时 修　订 为  0.3分钟，净重4克",),
            [(0, "12秒", 0), (0, "0.3分钟", 0), (0, "4克", 1)],
            {1, 2},
        )

    def test_named_across_field(self):
        check(
            ("泡发耗时12秒", "净重4克", "泡发耗时修正为20秒"),
            [(0, "12秒", 0), (1, "4克", 1), (2, "20秒", 0)],
            {1, 2},
        )

    def test_foreign_and_negated(self):
        for lead in [
            "对照组的泡发耗时",
            "别队泡发耗时",
            "样品泡发耗时",
            "泡发耗时未",
            "如果泡发耗时",
            "蓝队的泡发耗时",
            "暂不",
        ]:
            with self.subTest(lead=lead):
                check(("泡发耗时12秒", lead + "修订为19秒"), [(0, "12秒", 0), (1, "19秒", 0)], {0})

    def test_unrelated(self):
        check(("泡发耗时12秒，定价修订为7元。净重4克",), [(0, "12秒", 0), (0, "4克", 1)], {0, 1})

    def test_unknown_referent(self):
        check(
            ("泡发耗时12秒和净重7克", "这项修正为4克"),
            [(0, "12秒", 0), (0, "7克", 1), (1, "4克", 1)],
            {0, 1},
        )

    def test_unresolved_competitors(self):
        check(
            ("净重3克", "净重4克", "净重修订为5克"),
            [(0, "3克", 1), (1, "4克", 1), (2, "5克", 1)],
            {0, 1},
        )

    def test_only_supplied_evidence(self):
        check(("净重3克，净重修订为4克",), [(0, "3克", 1)], set())
        self.assertEqual(retire(("净重3克，修订为4克",), FIELDS, (), ()), frozenset())

    def test_cross_sentence(self):
        check(("净重3克。更正：净重为4克",), [(0, "3克", 1), (0, "4克", 1)], {1})
        check(("净重3克。刚才报错了。应为4克",), [(0, "3克", 1), (0, "4克", 1)], {1})
        check(("净重3克。净重有误。完好率95%",), [(0, "3克", 1), (0, "95%", 2)], {1})

    def test_repeated_revisions(self):
        check(
            ("净重3克。净重修订为4克。净重修订为5克",),
            [(0, "3克", 1), (0, "4克", 1), (0, "5克", 1)],
            {2},
        )

    def test_unknown_missing_previous(self):
        check(("重量和时间都记过", "这项修订为4克"), [(1, "4克", 1)], set())

    def test_revision_noun_and_different_subject(self):
        for tail in ["修订版已归档", "更正，定价为9元", "更正的是定价9元", "更正的是对照组净重8克"]:
            with self.subTest(tail=tail):
                check(("实测净重3克", tail), [(0, "3克", 1)], {0})

    def test_ambiguous_across_notes(self):
        check(
            ("泡发耗时12秒，净重7克", "修正为4克"),
            [(0, "12秒", 0), (0, "7克", 1), (1, "4克", 1)],
            {0, 1},
        )

    def test_name_contains_negative(self):
        notes = ("不良率7%", "不良率修订为5%")
        refs = (Position(0, 3, 5, (Decimal(7),)), Position(1, 6, 8, (Decimal(5),)))
        assert retire(notes, ("不良率",), refs, {(0, 3, 0), (1, 6, 0)}) == frozenset({(1, 6, 0)})

    def test_no_marker(self):
        check(("净重5克。完好率95%",), [(0, "5克", 1), (0, "95%", 2)], {0, 1})


if __name__ == "__main__":
    unittest.main()
