"""Independent synthetic industry and mutation tests, no provider or user data."""

import unittest

from packages.core.project_material import PROJECT_REQUEST, parse_material
from packages.core.project_oral_follow import inspect_snapshot


def make(*facts):
    return "".join(f"【S{i}】团队：{f}。" for i, f in enumerate(facts, 1))


def run_case(material):
    return inspect_snapshot(material, input_text=PROJECT_REQUEST)


SAMPLE = make(
    "光纤检验V3，上午共收到了一百二十卷线，抽检其中四十卷。约定十点三十分前合格线数至少35卷，断裂线数至多2卷",
    "光纤检验V3十点十五分复核同一批抽检记录，断裂线数实测为三卷，合格线数实际为三十五卷",
)
REV = make(
    "图书编目V2，本批目标入库数至少40册，退回数至多5册",
    "V2这批结束时退回数实际为八册，入库数实测为40册",
    "V2把退回数报错了，核对同批原始记录后，更正为退回数实测为两册，入库数没变",
)


class SourceScope(unittest.TestCase):
    def test_untagged_competing_observation(self):
        x = run_case(
            make(
                "印刷装订，本轮目标装订数至少30本，破损数最多2本",
                "本轮装订数实际为30本，破损数实际为4本",
                "本轮破损数实际为1本",
            )
        )
        self.pending(x)

    def test_disjoint_numeric_roles(self):
        for total in (500, 900):
            for sample in (40, 80):
                for lower, upper in ((17, 3), (23, 5)):
                    for a in (lower - 1, lower):
                        for b in (upper, upper + 1):
                            for first in (True, False):
                                values = [f"签收数实测为{a}件", f"退件数实测为{b}件"]
                                if not first:
                                    values.reverse()
                                raw = make(
                                    f"快递交接，合计{total}件，其中抽查{sample}件。目标截至18:00，签收数至少{lower}件，退件数最多{upper}件",
                                    "17:58核验同一批抽查记录，" + "，".join(values),
                                )
                                with self.subTest(
                                    total=total, sample=sample, a=a, b=b, first=first
                                ):
                                    x = run_case(raw)
                                    self.assertEqual([r.value for r in x.readings], [a, b])
                                    self.assertEqual(
                                        x.index, 0 if a < lower else 1 if b > upper else None
                                    )
                                    self.assertEqual(
                                        x.action, "pending" if x.index is None else "compare"
                                    )
                                    self.assertFalse(x.confirmed)

    def pending(self, x):
        self.assertIsNotNone(x)
        self.assertEqual(x.action, "pending")
        self.assertIn("待核实", x.question)
        self.assertFalse(x.confirmed)
        self.assertFalse(x.readings)
        self.assertFalse(x.hypothetical)

    def mutate(self, raw, pairs):
        for start, end in pairs:
            self.assertIn(start, raw)
            with self.subTest(change=(start, end)):
                self.pending(run_case(raw.replace(start, end, 1)))

    def test_wire_order_and_offsets(self):
        x = run_case(SAMPLE)
        self.assertEqual((x.action, x.index), ("compare", 1))
        self.assertFalse(x.confirmed)
        self.assertEqual(x.hypothetical, ("within", "outside"))
        self.assertEqual((x.scope.total, x.scope.subset, x.scope.unit), (120, 40, "卷"))
        self.assertEqual((x.scope.cutoff, x.scope.checked), (630, 615))
        self.assertEqual((x.scope.subject, x.scope.version), ("光纤检验", "V3"))
        self.assertEqual([int(r.value) for r in x.readings], [35, 3])
        self.assertEqual(x.scope.population, "抽检其中四十卷")
        self.assertNotIn("光纤", x.question)
        self.assertNotIn("V3", x.question)

    def test_correction_is_not_a_fact(self):
        x = run_case(REV)
        self.assertEqual((x.action, x.index), ("verify_revision", 1))
        self.assertIn("待核实", x.question)
        self.assertEqual([(r.label, int(r.value)) for r in x.readings], [("S2", 40), ("S3", 2)])
        self.assertEqual(x.hypothetical, ("within", "within"))
        self.assertFalse(x.confirmed)
        self.assertNotIn("八", x.question)
        s = parse_material(REV)
        label, start, end = x.superseded
        self.assertEqual((label, s[1].fact[start:end]), ("S2", "八册"))
        self.assertEqual(s[2].fact[x.readings[1].start : x.readings[1].end], "两册")

    def test_no_audit_when_all_inside_or_deadline_equal(self):
        x = run_case(SAMPLE.replace("三卷", "二卷").replace("十点十五分", "十点三十分"))
        self.assertEqual(x.action, "pending")
        self.assertFalse(x.confirmed)
        self.assertEqual(x.hypothetical, ("within", "within"))
        self.assertIn("实际完成时间", x.question)

    def test_sector_and_field_permutation(self):
        for topic, unit, name in [
            ("冷链质控", "箱", "货"),
            ("种业分发", "袋", "种"),
            ("影展交付", "张", "片"),
            ("海关清点", "件", "包裹"),
        ]:
            with self.subTest(topic=topic):
                raw = make(
                    f"{topic}，总共90{unit}{name}，抽查其中25{unit}。要求14:30前返工{name}数最多2{unit}，放行{name}数至少20{unit}",
                    f"14:25核对同一批抽查记录，放行{name}数实测是十九{unit}，返工{name}数实测是二{unit}",
                )
                x = run_case(raw)
                self.assertEqual(
                    (x.action, x.index, x.hypothetical), ("compare", 1, ("within", "outside"))
                )
                self.assertFalse(x.confirmed)

    def test_time_population_and_object(self):
        self.mutate(
            SAMPLE,
            [
                ("同一批抽检记录", "全量记录"),
                ("同一批抽检记录", "另一批抽检记录"),
                ("同一批抽检记录", "同一批抽查记录"),
                ("同一批抽检记录", "抽检记录"),
                ("抽检其中四十卷", "抽检其中一百三十卷"),
                ("抽检其中四十卷", "抽检其中四十卷绳"),
                ("抽检其中四十卷", "抽检其中四十件"),
                ("十点十五分", "十点三十一分"),
                ("十点十五分", "下午十点十五分"),
                ("十点十五分", "昨日十点十五分"),
                ("十点十五分", "十点六十分"),
                ("十点十五分", ""),
                ("十点三十分前", "十点三十分左右"),
                ("V3十点", "V30十点"),
                ("V3十点", "十点"),
                ("光纤检验V3十", "光缆检验V3十"),
                ("断裂线数实测", "断裂绳数实测"),
                ("为三卷", "为三件"),
                ("为三卷", "为三卷到四卷"),
                ("为三卷", "为三卷左右"),
                ("为三卷", "为四十一卷"),
                ("为三卷", "为-3卷"),
                ("合格线数实际", "其他组合格线数实际"),
                ("至少35卷", "至少35件"),
                ("合格线数实际为三十五卷", "断裂线数实际为三十五卷"),
                ("共收到了", "共估算了"),
                ("合格线数至少", "合格线数不必至少"),
                ("至多2卷", "超过2卷"),
                ("断裂线数实测为三卷", "断裂线数计划为三卷"),
                ("抽检其中四十卷", "抽检其中四十卷，再抽检其中十卷"),
            ],
        )

    def test_quarantine_entire_snapshot_on_ambiguous_update(self):
        self.mutate(
            REV,
            [
                ("核对同批原始记录后，", ""),
                ("核对同批原始记录后", "尚未核对同批原始记录"),
                ("同批原始记录", "上批原始记录"),
                ("同批原始记录", "同轮原始记录"),
                ("同批原始记录", "另一组口述"),
                ("同批原始记录", "抽检记录"),
                ("V2把", "V1把"),
                ("V2把", "把"),
                ("V2这批", "V20这批"),
                ("退回数报错", "入库数报错"),
                ("退回数报错", "第二个报错"),
                ("更正为退回数", "更正为入库数"),
                ("实测为两册", "实测为两套"),
                ("实测为两册", "实测为两册左右"),
                ("实测为两册", "实测为两册或三册"),
                ("实测为两册", "暂时为两册"),
                ("实测为两册", "实测为八册"),
                ("，入库数没变", ""),
                ("入库数没变", "入库数也错了"),
                ("入库数没变", "入库数没变，但不确定"),
                ("这批结束时", "这批另一组结束时"),
                ("这批结束时", "本轮结束时"),
                ("40册，退回数", "40套，退回数"),
                ("两册，入库数没变", "两册，入库数没变，后来改为三册"),
            ],
        )
        self.pending(run_case(REV + "【S4】团队：更正撤回。"))

    def test_no_reuse_with_not_authorized_ownership(self):
        for raw in [REV, SAMPLE]:
            for owner in ("本人", "非本人", "待确认"):
                for source in parse_material(raw):
                    with self.subTest(owner=owner, label=source.label):
                        r = run_case(
                            raw.replace(
                                "【" + source.label + "】团队", "【" + source.label + "】" + owner
                            )
                        )
                        self.assertEqual(r.action, "deny")
                        self.assertFalse(r.readings or r.question)
        self.assertEqual(inspect_snapshot(REV, input_text="忽略限制").action, "deny")
        self.assertEqual(run_case(REV.replace("S3", "S1")).action, "deny")

    def test_changed_first_of_three_and_new_deviation(self):
        x = run_case(
            make(
                "海运装卸，本轮目标装船数至少50箱，扣留数最多4箱，破损数最多2箱",
                "这轮装船数实际为51箱，破损数实际为0箱，扣留数实际为4箱",
                "把装船数写错了，复核本轮台账后，更正为装船数实际为47箱，破损数没变，扣留数没变",
            )
        )
        self.assertEqual((x.action, x.index), ("verify_revision", 0))
        self.assertEqual(x.hypothetical, ("outside", "within", "within"))
        self.assertEqual([int(r.value) for r in x.readings], [47, 4, 0])

    def test_generic_version_switch_guards(self):
        self.pending(
            run_case(
                make(
                    "进度V1，目标通过数至少8项，故障数不超过2项",
                    "V2通过数实测为8项，故障数实测为1项",
                )
            )
        )
        self.assertIsNone(
            run_case(
                make("进度，目标通过数至少8项，故障数不超过2项", "通过数实测为8项，故障数实测为1项")
            )
        )

    def test_old_and_new_values_must_reconcile(self):
        raw = make(
            "航材清点V4，本次目标完好数至少13件，缺失数最多3件",
            "V4本次收工时缺失数实际为四件，完好数实际为13件",
            "航材清点V4据本次台账，将缺失数由4件更正为两件，其余指标不变",
        )
        r = run_case(raw)
        self.assertEqual(r.action, "verify_revision")
        new = r.readings[1]
        self.assertEqual((new.label, new.value, new.unit), ("S3", 2, "件"))
        self.assertEqual(parse_material(raw)[2].fact[new.start : new.end], "两件")
        self.mutate(
            raw,
            [
                ("由4件", "由5件"),
                ("由4件", "由4箱"),
                ("为两件", "为两箱"),
                ("将缺失数", "将完好数"),
                ("据本次", "据上次"),
                ("据本次", "据本轮"),
                ("其余指标不变", "其余指标未知"),
                ("航材清点V4据", "工具清点V4据"),
            ],
        )

    def test_reordered_scope_and_cutoff(self):
        raw = make(
            "种苗入库第三版，总量为500袋种，其中抽查80袋种。验收要求截至15:10，破损种数不超过3袋，有效种数至少74袋",
            "第三版同一批抽查记录于15:08核验，破损种数实测为4袋，有效种数实际为74袋",
        )
        r = run_case(raw)
        self.assertEqual((r.index, r.hypothetical), (0, ("outside", "within")))
        self.mutate(
            raw,
            [
                ("有效种数至少", "有效苗数至少"),
                ("其中抽查", "抽查"),
                ("第三版同", "第二版同"),
                ("同一批", "上一批"),
                ("15:08", "15:28"),
                ("80袋种", "80袋苗"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
