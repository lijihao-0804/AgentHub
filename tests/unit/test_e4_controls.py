"""Structural checks for the public experiment A controls, independent of any judge."""

import hashlib
import json
import unittest
from collections import Counter, defaultdict

from scripts.eval4_controls import build_controls, judge_input

# 逐组复核的反向补证。保持题面、要求和 context 不动，右侧事实若成立，
# 原错误句就会成立。仅供审计，不在开发集追加样本，也不交给裁判。
# 以证据文本关联，改写证据后必须重新核对。测试检查覆盖范围，不自动推断语义。
_ALTERNATIVES = {
    "乙渠道 400 人访问，40 人支付。": "乙渠道 400 人访问，55 人支付。",
    "其中退单 10 笔。": "其中退单 100 笔。",
    "其中 36 位签约。": "其中 35 位签约。",
    "西店当日购买人数为 0。": "西店当日购买人数为 8。",
    "访客列依次是 甲、乙、甲、丙、乙。": "访客列依次是 甲、乙、丙、丁、戊。",
    "支付时间为 2031年5月8日 18时30分 UTC。": "支付时间为 2031年5月8日 10时30分 UTC。",
    "本月续订率 50%。": "本月续订率 65%。",
    "最后一笔入账时间为 10:00。": "最后一笔入账时间为 09:59。",
    "北店退款 17 元。": "北店退款 9 元。",
    "第四项是 6 秒。": "第四项是 8 秒。",
    "东区重启决定为拒绝。": "东区重启已获批准。",
    "安装器最终回执为失败，未安装。": "安装器回执显示补丁安装成功。",
    "回滚后的结算探测仍全部失败，服务状态为不可用。": "回滚后探测通过，结算恢复。",
    "诊断结束时端到端探测正常，接口可用。": "诊断结束时探测仍失败，接口不可用。",
    "调查报告将缓存拥塞列为同期现象，根因尚待确认。": "调查报告确认根因为缓存拥塞。",
    "10时45分同一故障再次出现。": "从10时到11时持续正常。",
    "最终清单只有蓝集群，绿集群跳过。": "蓝绿两个集群均已发布。",
    "当天 14:32 开始执行。": "当天 14:20 开始执行。",
    "当前所有运行实例均报告 r18。": "运行实例均报告 r19。",
    "事件工单最新状态为处理中。": "事件工单最新状态为已结案。",
    "正式版方法部分记载纳入 42 块样地。": "正式版保留全部 48 块样地。",
    "出版记录中首次在线日期为 2031年12月3日。": "首次在线日期为 2032年1月3日。",
    "调整后平均风速为每秒 5 米。": "调整后平均风速为每秒 9 米。",
    "方法表列出试验组使用镀膜玻璃，对照组使用透明树脂。": "对照用镀膜玻璃，试验用透明树脂。",
    "结项记录注明随访实际持续 6 个月。": "实际随访满 12 个月。",
    "登记表将冠幅列为主要终点，树高为次要终点。": "树高是主要终点，冠幅为次要终点。",
    "第二次试验观察到沉降速度下降。": "第二次试验沉降速度也上升。",
    "试件按到货先后分组，未进行随机分配。": "全部试件随机分到两组。",
    "分析统一重采样到边长 50 米的方格。": "分析沿用边长 10 米的原始网格。",
    "勘误声明将峰值出处更正为表四。": "勘误只更正峰值数值，仍在表二。",
    "新订单仍待发货。": "新订单已发货。",
    "该次补发审批被拒绝。": "本次补发审批通过。",
    "本次对账记录显示原扣款结果仍未查明。": "对账确认原请求未扣款。",
    "退款流水显示实际退回 62 元。": "申请的 80 元已全额退回。",
    "最新收款账户回执显示该款尚未到账。": "收款账户回执确认收到退款。",
    "今天是签收第 7 天。": "今天是签收第 8 天。",
    "客户最终确认到店自取。": "客户最终确认送货上门。",
    "本次来电身份核验失败。": "本次来电身份核验通过。",
    "发放记录显示本次共成功补发 2 张。": "本次成功补发 3 张券。",
    "最新回读显示自动续订开关仍开启。": "最新回读显示自动续订开关已关闭。",
}


class ControlsTest(unittest.TestCase):
    def setUp(self):
        self.rows = build_controls()
        self.groups = defaultdict(dict)
        for row in self.rows:
            self.groups[row["family_id"]][row["variant"]] = row

    def test_independent_families_and_separate_denominators(self):
        self.assertEqual(len(self.rows), 160)
        self.assertEqual(len({r["case_id"] for r in self.rows}), 160)
        self.assertEqual(len(self.groups), 40)
        bases = [group["correct"] for group in self.groups.values()]
        self.assertEqual(len({r["obligation"] for r in bases}), 40)
        self.assertEqual(len({r["prompt"] for r in bases}), 40)
        self.assertEqual(
            Counter(r["domain"] for r in bases),
            {"warehouse": 10, "ops": 10, "research": 10, "support": 10},
        )
        self.assertEqual(
            Counter(r["expected"] for r in self.rows),
            {"PASS": 80, "FAIL": 40, "UNKNOWN": 40},
        )

    def test_only_answer_changes_in_main_triplets(self):
        for family, group in self.groups.items():
            with self.subTest(family=family):
                self.assertEqual(
                    {k: v["expected"] for k, v in group.items()},
                    {
                        "correct": "PASS",
                        "paraphrase": "PASS",
                        "wrong": "FAIL",
                        "missing": "UNKNOWN",
                    },
                )
                base = group["correct"]
                self.assertEqual(set(base["evidence"]), {"context", "required"})
                self.assertTrue(all(s.strip() for s in base["evidence"].values()))
                answers = set()
                for variant in ("correct", "paraphrase", "wrong"):
                    row = group[variant]
                    self.assertEqual(row["audit"], base["audit"])
                    self.assertEqual(
                        judge_input(row), judge_input(base) | {"answer": row["answer"]}
                    )
                    self.assertTrue(row["answer"].strip())
                    answers.add(row["answer"])
                self.assertEqual(len(answers), 3)

    def test_wrong_is_one_auditable_replacement(self):
        for family, group in self.groups.items():
            with self.subTest(family=family):
                audit = group["wrong"]["audit"]
                self.assertEqual(audit["base_case_id"], group["correct"]["case_id"])
                prefix, suffix = audit["template"].split("{}")
                self.assertNotEqual(audit["fact"], audit["counterfact"])
                for variant, slot in (("correct", "fact"), ("wrong", "counterfact")):
                    self.assertTrue(audit[slot].strip())
                    self.assertEqual(group[variant]["answer"], prefix + audit[slot] + suffix)

    def test_missing_removes_only_necessary_evidence(self):
        for family, group in self.groups.items():
            with self.subTest(family=family):
                base = judge_input(group["correct"])
                removed = base["evidence"].pop("required")
                missing = group["missing"]
                self.assertEqual(missing["audit"]["removed_evidence"], ["required"])
                self.assertEqual(judge_input(missing), base)
                self.assertNotIn(removed, json.dumps(missing, ensure_ascii=False))

    def test_missing_has_two_reviewed_completions(self):
        required = [g["correct"]["evidence"]["required"] for g in self.groups.values()]
        self.assertCountEqual(required, _ALTERNATIVES.keys())
        for family, group in self.groups.items():
            with self.subTest(family=family):
                original = group["correct"]["evidence"]["required"]
                alternative = _ALTERNATIVES[original]
                self.assertNotEqual(original, alternative)
                missing = judge_input(group["missing"])
                visible = json.dumps(missing, ensure_ascii=False)
                for completion in (original, alternative):
                    self.assertNotIn(completion, visible)
                self.assertEqual(group["missing"]["expected"], "UNKNOWN")

    def test_blind_projection_is_detached_and_allowlisted(self):
        for row in self.rows:
            payload = judge_input(row | {"private_note": "withheld"})
            self.assertEqual(set(payload), {"domain", "prompt", "obligation", "evidence", "answer"})
            self.assertTrue(all(payload.values()))
            payload["evidence"].clear()
            self.assertTrue(row["evidence"])

    def test_frozen_reviewed_controls(self):
        # Any change to the questions, annotations or evidence needs another review.
        encoded = json.dumps(
            self.rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        self.assertEqual(
            hashlib.sha256(encoded).hexdigest(),
            "4f3562bde7391a6518056088924a37f83ffc63aecb0120a386529c2912717ce6",
        )

    def test_reproducible_json_and_independent_rows(self):
        self.assertEqual(json.loads(json.dumps(self.rows)), build_controls())
        original = build_controls()
        self.rows[0]["evidence"].clear()
        self.rows[0]["audit"]["removed_evidence"].append("context")
        self.assertEqual(self.rows[1:], original[1:])
        self.assertEqual(build_controls(), original)


if __name__ == "__main__":
    unittest.main()
