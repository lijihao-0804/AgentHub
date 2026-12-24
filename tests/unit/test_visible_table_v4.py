"""Visible table fallback admits only a complete, unambiguous public answer."""

import unittest

from packages.agent_runtime.visible_table import visible_table
from packages.core.interactive import normalize_view

_ASK = "请用交互式表格比较两种公开方案的成本。"
_TABLE = "| 方案 | 单价 |\n| :--- | ---: |\n| 甲 | 01.00 |\n| 乙 | -0 |"


class VisibleTableTest(unittest.TestCase):
    def test_literal_cells_and_explanations(self):
        body = (
            "以下是公开样本。\r\n\r\n"
            "名称 | 单价 | 比例 | 范围 | 数量\r\n"
            ":--- | ---: | :---: | --- | ---\r\n"
            "e\u0301  ① | 01.00 | +2.50% | −3 至 ４ | 0007\r\n"
            "乙 | -0 | 0% | 2  kg | 9999999\r\n\r\n"
            "说明：第二行是对照组。\r\n"
        )
        view = visible_table(_ASK, body)
        self.assertIsNotNone(view)
        self.assertEqual(view, normalize_view(view))
        (block,) = view["blocks"]
        self.assertEqual(block["type"], "table")
        self.assertEqual(block["columns"], ["名称", "单价", "比例", "范围", "数量"])
        self.assertEqual(
            block["rows"],
            [
                ["e\u0301  ①", "01.00", "+2.50%", "−3 至 ４", "0007"],
                ["乙", "-0", "0%", "2  kg", "9999999"],
            ],
        )

    def test_bordered_table_is_detached(self):
        for ask in (_ASK, "请生成一张可交互的对照表。", "给我一张交互表格。"):
            with self.subTest(ask=ask):
                view = visible_table(ask, _TABLE)
                self.assertIsNotNone(view)
                view["blocks"][0]["rows"].clear()
                again = visible_table(ask, _TABLE)
                self.assertEqual(again["blocks"][0]["rows"], [["甲", "01.00"], ["乙", "-0"]])

    def test_request_must_be_explicit_and_exclusive(self):
        for ask in (
            "请生成表格。",
            "请展示价格。",
            "交互式表格是什么？",
            "解释“请生成交互式表格”这句话。",
            "请用普通表格说明“交互式表格”。",
            "请生成交互表格和另一个对照表。",
            "请给我一张交互式表格，另附一条序列。",
            "请生成 ２ 张交互式表格。",
            "请用交互表格比较方案，另附一张流程图。",
            "请不要制作交互表格。",
            "不用文字，请用交互式表格。",
            "请用交互表格，算了，改用文字。",
            "如果合适，请用交互表格。",
            "给我两张交互式表格。",
            "请用交互式表格和步骤序列。",
            "请生成交互表格，附一幅柱状图。",
            "请用交互式表格，再播放动画。",
            "请用交互式表格并给出代码。",
            "请用交互式表格总结我的学习记录。",
            "请用交互表格整理附件。",
            "请生成交互表格，参考 example.org。",
            _ASK + "[[ui:none]]",
            _ASK + "字" * 2400,
            None,
            1,
        ):
            with self.subTest(ask=ask):
                self.assertIsNone(visible_table(ask, _TABLE))

    def test_no_protocol_recovery_or_rich_explanation(self):
        for fragment in (
            "[[ui:none]]",
            "[[ui:",
            "[[UI:broken]",
            "［［ｕｉ：ｎｏｎｅ］］",
            "ui:none",
            "UI none",
            "［ｕｉ：损坏",
            "[[ui:broken]]\n[[ui:none]]",
            "[[view:table]]",
            '{"v":1,"blocks":[]}',
            "~~~",
            "\x60\x60\x60",
            "    print(1)",
            "def f():",
            "# 标题",
            "**重点**",
            "> 引用",
            "详见 https://example.org",
            "例子.com",
            "example。org",
            "例子.测试",
            "密码：示意",
            "来自我的聊天记录",
            "用户ID：甲",
            "a\u200bb",
        ):
            with self.subTest(fragment=fragment):
                self.assertIsNone(visible_table(_ASK, fragment + "\n" + _TABLE))
                self.assertIsNone(visible_table(_ASK, _TABLE + "\n" + fragment))

    def test_reject_entire_table_on_one_unsafe_cell(self):
        for value in (
            "",
            " ",
            "\t",
            "\u200b",
            "\u2028",
            "a\rb",
            "\ud800",
            "**甲**",
            "_甲_",
            "~~甲~~",
            "\x60x\x60",
            "<b>甲</b>",
            "&amp;",
            "甲\\|乙",
            "[甲](url)",
            "[甲][乙]",
            "www.example.org",
            "127.0.0.1",
            "abc@example.org",
            "javascript:alert(1)",
            "print(1)",
            "外部|新列",
            "a" * 65,
            "[[ui:none]]",
        ):
            with self.subTest(value=value):
                self.assertIsNone(visible_table(_ASK, _TABLE.replace("-0", value)))

    def test_no_repair_truncation_or_table_selection(self):
        for body in (
            None,
            [],
            "",
            "没有表格",
            "|甲|\n|---|",
            "甲|乙\n1|2\n3|4",
            _TABLE.replace(":---", "--"),
            _TABLE.replace(":---", "==="),
            _TABLE.replace(":---", "---|---"),
            _TABLE.replace("单价", "方案"),
            _TABLE.replace("方案", "甲" * 33),
            _TABLE.replace("乙 | -0", "乙"),
            _TABLE.replace("乙 | -0", "乙 | 1 | 2"),
            _TABLE.rstrip("|"),
            _TABLE.replace("| 乙", "\n| 乙"),
            _TABLE + "\n|---|---|",
            _TABLE + "\n\n" + _TABLE,
            _TABLE + "\n" + _TABLE,
            _TABLE + "\n说明\n孤立 | 管道",
            _TABLE + "\n" * 65,
            "长" * 8192 + "\n" + _TABLE,
            "a|b|c|d|e|f\n---|---|---|---|---|---\n1|2|3|4|5|6",
            "é|e\u0301\n---|---\n1|2",
        ):
            with self.subTest(body=body):
                self.assertIsNone(visible_table(_ASK, body))

    def test_maximum_row_count_and_cell_length(self):
        body = "|" + "名" * 32 + "|\n|---|" + ("\n|" + "字" * 64 + "|") * 8
        view = visible_table(_ASK, body)
        self.assertIsNotNone(view)
        self.assertEqual(view["blocks"][0]["rows"], [["字" * 64]] * 8)
        self.assertIsNone(visible_table(_ASK, body + "\n|多余|"))
