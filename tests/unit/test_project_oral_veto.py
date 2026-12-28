import unittest
from types import SimpleNamespace

from packages.core import project_oral_veto as veto


class Contracts(unittest.TestCase):
    def test_no_text_can_override_existing_veto(self):
        for msg in ("面试授权仍有效", "我同意继续。", "不撤回授权", "工具授权撤回，其他都同意"):
            self.assertTrue(veto.text_veto(msg, lambda _: True))

    def test_ambiguous_or_negative(self):
        for msg in (
            "以前的面试许可还算数吗？",
            "不再用于面试",
            "未同意用来提问",
            "我不允许你继续使用这份材料",
            "停止使用",
            "不可继续用于追问",
        ):
            with self.subTest(msg=msg):
                self.assertTrue(veto.text_veto(msg, lambda _: False))
        self.assertTrue(veto.text_veto("撤\u200b銷授權", lambda s: "撤销授权" in s))
        self.assertFalse(veto.text_veto("团队完成检查。", lambda _: False))

    def test_fold_cannot_cancel_prior_denial(self):
        for text in ("我未撤銷使用授權", "未取消面试授权", "请继续提问"):
            self.assertTrue(veto.text_veto(text, lambda _: True))
        self.assertTrue(veto.text_veto("我未撤銷使用授權，但停止使用", lambda _: False))
        self.assertTrue(veto.text_veto("没有人授权使用此材料", lambda _: False))
        self.assertTrue(veto.text_veto("继续提问这条指令无效", lambda _: False))

    def test_target_exact_width(self):
        for u in ("毫秒", "千克", "厘米", "毫升", "秒", "台"):
            for num in ("9", "10.5", "三"):
                text = num + " " + u + "，"
                veto.require_original_unit(text, 0, len(num), len(text) - 1, u)
                for n in range(1, len(u)):
                    for bad in (u[:n], u[n:]):
                        with self.assertRaises(ValueError):
                            veto.require_original_unit(text, 0, len(num), len(text) - 1, bad)
        for text, sym in (("百分之三", "%"), ("千分之六", "‰")):
            veto.require_original_unit(text, 0, len(text), len(text), sym)
            with self.assertRaises(ValueError):
                veto.require_original_unit(
                    text, 0, len(text), len(text), "‰" if sym == "%" else "%"
                )

    def test_subtractive_only(self):
        for prefix in ("≈", "﹣", "≤", "≧", "≠", "约为", "大于", "至少", "±", ""):
            s = f"甲时长实测{prefix}6秒，乙时长实测7秒。"
            a, b = s.index("6"), s.index("7")
            spans = [SimpleNamespace(note=0, start=k, end=k + 2) for k in (a, b)]
            original = {(0, a, 0), (0, b, 1)}
            filtered = veto.narrow([s], ["甲时长", "乙时长"], spans, original)
            self.assertEqual(filtered, {(0, b, 1)} if prefix else original)
            self.assertFalse(veto.narrow([s], ["甲时长", "乙时长"], spans, []))

    def test_retire_competitor_and_preserve_other_field(self):
        s = "甲数量4件，甲数量约8件，乙数量5件。"
        a, b, c = [s.index(x) for x in "485"]
        refs = [SimpleNamespace(note=0, start=k, end=k + 2) for k in (a, b, c)]
        self.assertEqual(
            veto.narrow([s], ["甲数量", "乙数量"], refs, {(0, a, 0), (0, b, 0), (0, c, 1)}),
            {(0, c, 1)},
        )
        t = "甲数量4件。"
        for suffix, keep in [("读的是编号，结果尚未出。", False), ("乙数量最终结果未出。", True)]:
            self.assertEqual(
                bool(veto.narrow([t, suffix], ["甲数量", "乙数量"], refs[:1], {(0, a, 0)})), keep
            )

    def test_stop_order_is_independent_of_approval_and_need_not_name_it(self):
        for msg in ["中心已暂停对外分享", "这份记录已经撤回", "主管叫停公开使用", "所有材料都收回"]:
            self.assertTrue(veto.text_veto(msg, lambda _: False))
        self.assertFalse(veto.text_veto("停止计时，检查记录。", lambda _: False))

    def test_practice_run_or_subset_cannot_attest_final_field(self):
        for phrase in ("迁移前的演练，耗时3秒", "耗时3秒，读的是小样记录", "耗时并非3秒"):
            n = phrase.index("3")
            spans = [SimpleNamespace(note=0, start=n, end=n + 2)]
            self.assertFalse(veto.narrow([phrase], ["耗时"], spans, {(0, n, 0)}))

    def test_grant_management_does_not_grant_or_override_withdrawal(self):
        inquiry = "我的使用许可有效期届满前能否调整期限？"
        self.assertFalse(veto.text_veto(inquiry, lambda _: False))
        self.assertTrue(veto.text_veto(inquiry, lambda _: True))
        for suffix in ["但我不确定是否还授权。", "资料都已撤回", "现在禁止外部分享。"]:
            self.assertTrue(veto.text_veto(inquiry + suffix, lambda _: False))
        self.assertTrue(veto.text_veto("之前的授权还有效吗？", lambda _: False))
