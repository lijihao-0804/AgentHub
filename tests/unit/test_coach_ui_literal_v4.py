import unittest

from packages.core.interactive import normalize_view
from packages.core.interactive_literal import literal_view


class LiteralViewTests(unittest.TestCase):
    def check_block(self, text, **block):
        view = literal_view(text)
        self.assertEqual(view, {"v": 1, "blocks": [block]})
        self.assertEqual(normalize_view(view), view)

    def test_preserves_order_sign_and_label(self):
        self.check_block(
            "请用柱状图展示库存：东区9，西区2。",
            type="bars",
            title="库存",
            labels=["东区", "西区"],
            values=[9, 2],
        )
        self.check_block(
            "画条形图：R2 = −8、R1=0、R3=12",
            type="bars",
            title="条形图",
            labels=["R2", "R1", "R3"],
            values=[-8, 0, 12],
        )
        self.check_block(
            "请用柱图展示风:2，雨:9",
            type="bars",
            title="柱图",
            labels=["风", "雨"],
            values=[2, 9],
        )

    def test_first_step_is_data(self):
        for text in (
            "请用步骤条展示称重，包装，发货，高亮包装。",
            "步骤条：称重→包装→发货；选中：包装",
            "请展示步骤条：称重、包装、发货，高亮包装。",
        ):
            with self.subTest(text=text):
                self.check_block(
                    text,
                    type="sequence",
                    title="步骤条",
                    items=["称重", "包装", "发货"],
                    active=1,
                )

    def test_directed_edges_have_no_derived_steps(self):
        self.check_block(
            "请画有向图：起点为仓库，门店→仓库权重2，仓库->港口:0，港口→门店=7。",
            type="graph",
            title="有向图",
            nodes=["门店", "仓库", "港口"],
            start=1,
            edges=[[0, 1, 2], [1, 2, 0], [2, 0, 7]],
        )

    def test_values_and_focus_follow_the_input(self):
        for labels in (["北", "南", "西"], ["西", "北", "南"]):
            values = [-999999, 0, 999999]
            pairs = "、".join(f"{k}={v}" for k, v in zip(labels, values, strict=True))
            self.check_block(
                "请画柱图：" + pairs, type="bars", title="柱图", labels=labels, values=values
            )
            self.check_block(
                "步骤序列：" + "、".join(labels) + "，高亮南",
                type="sequence",
                title="步骤序列",
                items=labels,
                active=labels.index("南"),
            )

    def test_no_partial_or_ambiguous_command(self):
        for text in (
            "",
            "不要画柱图：甲2乙9",
            "引用：画柱图：甲2、乙9",
            "“画柱图：甲2、乙9”",
            "请画柱图：甲2、乙9。再解释。",
            "画柱图：甲2，乙9\n",
            "画柱图：甲2，乙9，附上表格",
            "画柱图：甲2，乙9，再画柱图：丙3",
            "画柱图：甲2，甲9",
            "画柱图：甲2，乙",
            "用柱图展示甲，乙9",
            "用柱图展示东区，西区9，南区2",
            "画柱图：东区9，西区2，每个加上1",
            "画柱图：甲=2.5，乙=3",
            "画柱图：甲=1000000",
            "画柱图：甲=1，乙=3，按值降序",
            "用柱图展示排序后的数据，甲2、乙3",
            "柱图：甲2，乙3，合计5",
            "柱图：甲2，乙3，平均值2",
            "柱图：甲2，乙改成3",
            "柱图：甲2，乙3，丙\u200b4",
            "柱图：甲2，乙3。柱图：甲2，乙3",
            "步骤条：上车、下车",
            "步骤条：上车、下车，高亮停车",
            "步骤条：甲、乙、甲，高亮甲",
            "步骤条：甲、乙、高亮甲，选中乙",
            "步骤条：甲、乙、丙，高亮乙并解释",
            "步骤条：甲、乙、高亮第二步",
            "有向图：甲→乙:1",
            "有向图：起点丙，甲→乙:1",
            "有向图：起点甲，甲→乙:-1",
            "有向图：起点甲，甲→甲:2",
            "有向图：起点甲，甲→乙:2，甲→乙:3",
            "有向图：起点甲，甲→乙:2，求最短路",
            "有向图：起点甲，甲→乙:2，乙→丙",
            "画柱图：" + "甲" * 1100 + "2",
            "画柱图：" + "，".join(f"L{i}=1" for i in range(11)),
        ):
            with self.subTest(text=text):
                self.assertIsNone(literal_view(text))
