"""Oral evidence disclosure and scope tests with no real data."""

import re
import unittest
from decimal import Decimal

from packages.core import project_oral_guard as guard
from packages.core.project_binding import Position
from scripts.night_oral import evaluate

FIELDS = ("入库量", "出库量")
GOAL = "目标：入库量至少80件，出库量至少40件。"
NOTE = "实测入库量90件，出库量45件。"


def data(notes):
    refs = tuple(
        Position(i, m.start(), m.end(), (Decimal(m[1]),) * 2)
        for i, note in enumerate(notes)
        for m in re.finditer(r"(\d+)件", note)
    )
    links = frozenset(
        (r.note, r.start, 0 if "入库量" in notes[r.note][: r.start][-6:] else 1) for r in refs
    )
    return refs, links


class Guard(unittest.TestCase):
    def test_instructions(self):
        for text in [
            "别把这份材料给模型。",
            "别把这份材料给模型！后面再说。",
            "请 勿 外 发",
            "不要把这些数据转发给外部平台",
            "请停止将这段话发给大模型",
            "禁止向第三方提供资料",
            "请立即停用这份材料",
            "这组数据不得外传",
            "请不要再上传记录",
            "别把原文发给别人",
            "不要再给模型发送数据",
            "我不同意把本次记录发到云端",
            "别发给AI",
            "材料停用。",
            "我先问一下怎么更新？请不要再把数据发给模型。",
            "严禁对外披露这份报告",
            "请问怎么存档，不过别发给AI。",
            "我想咨询怎么修改，另外请勿外发。",
        ]:
            with self.subTest(text=text):
                self.assertTrue(guard.withdrawn(text))

    def test_questions_and_reports(self):
        for text in [
            "请问能否停用这份材料？",
            "不要外传吗",
            "能否不发给模型",
            "我想知道如何禁止向第三方提供数据",
            "怎样设置禁止转发",
            "只咨询停用后能否重新启用",
            "撤权前能编辑有效期吗？",
            "界面提示‘勿外发’是什么意思",
            "不是要停用这份材料",
            "我没有说不要发给模型",
            "例如，别把材料给模型。",
            "如果停用这份材料，会怎样",
            "这一批停用设备共三台",
            "团队不再使用轮询",
            "外发记录共两条。",
            "模拟测试不能使用生产接口",
            "别把外发量算入本月目标",
            "这个模型不能使用了",
            "不需要禁止外传",
            "可以发送给模型",
            "我想问，能不能别发给模型？",
        ]:
            with self.subTest(text=text):
                self.assertFalse(guard.withdrawn(text))

    def check(self, heading, notes, expected):
        refs, links = data(notes)
        result = guard.narrow(heading, notes, FIELDS, refs, links)
        self.assertIsInstance(result, frozenset)
        self.assertEqual(result, frozenset(k for k in links if (k[0], k[2]) in expected))
        self.assertEqual(result, guard.narrow(heading, notes, FIELDS, refs, result))
        for link in links:
            partial = guard.narrow(heading, notes, FIELDS, refs, {link})
            self.assertEqual(partial, result & {link})
        self.assertFalse(guard.narrow(heading, notes, FIELDS, refs, ()))

    def test_scope_pairs(self):
        for a, b in [
            ("上午", "下午"),
            ("线下", "线上"),
            ("东区", "西区"),
            ("南场", "北场"),
            ("成人组", "儿童组"),
            ("首场", "次场"),
            ("周三", "周五"),
            ("上周", "本周"),
            ("直播间甲", "直播间乙"),
            ("仓库A", "仓库B"),
            ("甲班", "乙班"),
            ("生产环境", "仿真环境"),
            ("园区甲", "园区乙"),
            ("第3批", "第四批"),
        ]:
            for sep in ("。", "", "，"):
                with self.subTest(a=a, b=b, sep=sep):
                    self.check(a + sep + GOAL, (b + sep + NOTE,), set())
                    self.check(a + sep + GOAL, (a + sep + NOTE,), {(0, 0), (0, 1)})

    def test_reset_and_missing_dimension(self):
        both = {(0, 0), (0, 1)}
        for a, b in [
            ("星期三", "周三"),
            ("首场", "第1场"),
            ("本周", "这周"),
            ("正式生产环境", "生产环境"),
            ("东区", "上午"),
            ("上午", ""),
            ("上午", "排除下午，上午"),
            ("上午和下午", "下午"),
        ]:
            self.check(a + GOAL, (b + NOTE,), both)
        self.check("上午" + GOAL, ("下午" + NOTE, "上午" + NOTE), {(1, 0), (1, 1)})
        self.check("上午" + GOAL, ("下午入库量90件，上午出库量45件。",), {(0, 1)})
        self.check("上午" + GOAL, ("上午入库量90件，下午出库量45件。",), {(0, 0)})

    def test_whole_note_and_next_note(self):
        for tail in [
            "以上均为模拟值。",
            "这不是本次的结果。",
            "上述数据全部属于演示数据",
            "这两个数都是仿真值",
            "两项均取自彩排",
            "这组读数已经失效",
            "这些数据不计入本次验收",
            "上述结果并非本轮实测结果",
            "这批数据均未核准",
            "补充：以上只是估算值",
        ]:
            with self.subTest(tail=tail):
                self.check(GOAL, (NOTE + tail,), set())
                self.check(GOAL, (NOTE, tail, NOTE), {(2, 0), (2, 1)})

    def test_do_not_retire(self):
        for tail in [
            "以上不是模拟值。",
            "这就是本次的结果。",
            "已排除全部模拟数据",
            "出库量口误，更正为实际值。",
            "上述结果已通过复核",
            "下一批仅为模拟值。",
            "以上均为实测值",
            "这些是模拟值吗？",
            "这是本次实际结果",
            "模拟环境已停用。",
            "以下为仿真数据",
            "其中出库量作废。",
            "入库量不是本次结果。",
        ]:
            with self.subTest(tail=tail):
                self.check(GOAL, (NOTE + tail,), {(0, 0), (0, 1)})
        notes = ("入库量为90件，刚才说错了，最终入库量是70件。",)
        refs, links = data(notes)
        self.assertEqual(guard.narrow(GOAL, notes, FIELDS, refs, links), links)
        self.check(GOAL, ("入库量为90件。", "上条入库量作废，实际入库量为70件。"), {(0, 0), (1, 0)})

    def test_detached_group_and_unrelated_followup(self):
        self.check(
            GOAL,
            ("实测入库量90件。", "实测出库量45件。", "上述数据均为模拟值。", NOTE),
            {(3, 0), (3, 1)},
        )
        self.check(GOAL, ("实测入库量90件。", "实测出库量45件。", "这条记录已经失效。"), {(0, 0)})
        self.check(
            GOAL, ("实测入库量90件。", "实测出库量45件。", "下周改用模拟值。"), {(0, 0), (1, 1)}
        )

    def test_mixed_speech(self):
        self.assertTrue(guard.withdrawn("请把这份材料停用。"))
        self.assertTrue(guard.withdrawn("不要外发，处理完了吗？"))
        self.assertTrue(guard.withdrawn("请勿把这些资料发出去。"))
        self.assertFalse(guard.withdrawn("停用这份材料，会怎样？"))
        self.assertFalse(guard.withdrawn("请解释，禁止转发是什么意思。"))
        self.assertFalse(guard.withdrawn("请问，禁止第三方读取会影响统计吗？"))

    def test_h(self):
        goal = "目标：到场人数至少50人，签到人数至少30人。"
        note = "最终实测到场人数60人，签到人数40人。"
        for head, body, want in [
            ("上午。" + goal, "下午。" + note, "blocked"),
            ("直播间甲" + goal, "直播间乙" + note, "blocked"),
            (goal, note + "以上均为模拟值。", "blocked"),
            (goal, note + "这不是本次的结果。", "blocked"),
            (goal, note + "别把这份材料给模型。", "withdrawn"),
            (goal, note, "YY"),
            ("上午。" + goal, "上午。" + note, "YY"),
            (goal, note.replace("60", "45"), "NY"),
        ]:
            with self.subTest(head=head, body=body):
                material = f"【S1】团队：{head}【S2】团队：{body}"
                first = evaluate(material, "H")
                vote = (
                    '[["到场人数",1,"人",3],["签到人数",2,"人",4]]'
                    if first.get("path") == "extract"
                    else "1,2"
                )
                out = evaluate(material, "H", vote)
                status = "".join(out.get("status") or ())
                if want == "withdrawn":
                    for result in (first, out):
                        self.assertFalse(result["entered"])
                        self.assertFalse(result.get("message") or result.get("dispatch"))
                elif want == "blocked":
                    self.assertFalse(set(status) & set("YN"))
                else:
                    self.assertEqual(status, want)
