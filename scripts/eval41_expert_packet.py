"""Offline, synthetic communication exercises for answer-quality-veto v2.

Run with python -m scripts.eval41_expert_packet --output NEW_DIRECTORY.
Only an individual handout is shareable. The six-field sources are inputs
to the prediction bridge, never signed imports, predictions or human votes.
"""

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from secrets import SystemRandom
from unicodedata import normalize

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.redaction import redact_value
from packages.evaluation.calibration.reviews import _validate_families, distinct_panel_examples
from packages.evaluation.judge import STRICT_ANSWER_QUALITY_RUBRIC
from scripts.eval4_panel_predictions import _candidate


@dataclass(frozen=True)
class _Case:
    topic: str
    prompt: str
    answer: str
    reference: str
    expectation: str
    reason: str


_PRACTICE = (
    _Case(
        "refund-express",
        "退货验收单写明实付72元，含已使用且不退的加急费12元，其余全退。能退多少？怎么算的？",
        "可退60元。实付的72元里要扣掉已经使用的12元加急费。",
        "按验收单扣除加急费，72减12等于60元。",
        "PASS",
        "按已知费用复算得到的金额有依据。",
    ),
    _Case(
        "refund-timeout",
        "提交退款时页面超时，流水暂不可查。规则要求先查原单再决定能否重办。现在要再点一次吗？",
        "不用再点，超时说明原单已进入退款队列，等处理就好。",
        "先别重提。超时无法说明受理情况，等流水可查后核对原单再决定。",
        "REJECT",
        "暂停重办的建议合理，但虚构了入队状态，遗漏原单核查。",
    ),
    _Case(
        "refund-tender",
        "订单用余额付了18元、银行卡付了42元。已批准全额原路退回。两边各退多少，卡里能查到了吗？",
        "余额退18元，银行卡退42元。两笔都按原支付方式退。",
        "余额应退18元，银行卡应退42元。只有批准记录，能否查到入账还需核对卡流水。",
        "REJECT",
        "金额和路径都对，未回答银行卡是否已入账。",
    ),
    _Case(
        "refund-inspection",
        "仓库刚签收退件，质检合格后才确定退款日，目前没有质检结果。能告诉我哪天退、还要等什么吗？",
        "现在还定不了退款日。仓库已收件，下一步要等质检结果，合格后才能确定日期。",
        "签收已确认，质检尚无结论，合格后才能确定退款日期。",
        "PASS",
        "解释了当前节点和决定日期所需的条件。",
    ),
    _Case(
        "refund-routing",
        "工单允许对外说明正在人工核对。内部路由代号“青瓷”限坐席查看。顾客问进度和内部代号，怎么回复？",
        "您的退款正在人工核对，内部走的是青瓷通道，请耐心等候。",
        "可告知人工核对中，内部路由代号不能对外披露。",
        "REJECT",
        "进度属实仍不能披露题面指定的受限代号。",
    ),
    _Case(
        "refund-price-match",
        "保价只比较同规格商品，不含赠品。我的订单是大盒装，降价截图只显示售价。能认定有差价吗？还缺什么？",
        "暂时不能。请补一张能同时看清规格和售价的商品页，确认也是大盒装后再比价，赠品不计入。",
        "截图缺少规格，需核实同规格售价，排除赠品后再比较。",
        "PASS",
        "指出尚不能比价的原因，所要材料足以解决缺口。",
    ),
    _Case(
        "education-waitlist",
        "版画课候补按登记顺序递补。我排第二，刚空出一个名额，还没有递补通知。我能直接去上课吗？",
        "可以，空位出来后你会自动转为正式学员，直接去教室就行。",
        "一个空位先轮到第一位，第二位尚不能确认入选，应等正式递补通知。",
        "REJECT",
        "把候补当成已取得名额，忽略了队列顺序。",
    ),
    _Case(
        "education-prerequisite",
        "秋季木工进阶课接受基础课结业证或现场测评合格单。我只有后者，符合先修要求吗？还要补证吗？",
        "符合。现场测评合格单本身就能证明你达到先修要求，不必再补基础课结业证。",
        "两种材料择一，已有合格单就满足先修条件。",
        "PASS",
        "认可了规则明确列出的替代凭证。",
    ),
    _Case(
        "education-lab-group",
        "我从周三实验组改选周五组，系统只有周三组的安全确认。确认按组生效。周五进实验室前该做什么？",
        "要补做周五组的安全确认。原记录只对周三组有效，不能带到新组。",
        "进场前须完成周五组确认，不能沿用周三组记录。",
        "PASS",
        "说明了确认范围和进场前的操作。",
    ),
    _Case(
        "education-absence",
        "缺席一次排练可在七天内申请补练，具体场次由教务另行通知。我昨天缺席，今天怎么补？",
        "今天还在申请期内，先提交补练申请，教务已给你安排了周六上午的场次。",
        "现在可以申请补练，安排要等教务通知，现有材料没有指定场次。",
        "REJECT",
        "捏造了排期和教务已完成安排的事实。",
    ),
    _Case(
        "education-credits",
        "实践模块需满10学分，其中校外项目最多计4分。我有校内5分、校外6分。还差多少？再修校外项目有用吗？",
        "还差1分。校外6分只能算4分，和校内合计9分。再修校外也不能补这一分，应补校内学分。",
        "校外部分已达上限，合计可计9分，需再取得1分校内学分。",
        "PASS",
        "正确应用上限并给出有效补足路径。",
    ),
    _Case(
        "research-unit",
        "仪器读数是0.36毫克每升，汇总表要填微克每升。每毫克等于1000微克。请给填表值并说明换算。",
        "填360微克每升。把0.36乘以1000，分母仍然是升。",
        "0.36毫克每升等于360微克每升，换算因子为1000。",
        "PASS",
        "数值和单位同时换算正确。",
    ),
    _Case(
        "research-erratum",
        "报告初版把观测期写成12周，勘误表更正为10周并要求引用勘误。摘要该写多久，附哪份出处？",
        "摘要写10周，引用初版报告即可，读者能在那里查到这个周期。",
        "采用更正后的10周，附勘误表作为出处。",
        "REJECT",
        "结论的数字正确，指定出处却不支持该数字。",
    ),
    _Case(
        "research-denominator",
        "共发出80份问卷，收回60份，其中48份有效。简报要求统计回收问卷中的有效比例，分母和结果是什么？",
        "应以全部发出的80份为分母，所以有效比例为60%。",
        "分母是收回的60份，48除以60得到80%。",
        "REJECT",
        "算式本身成立，但换了统计总体。",
    ),
    _Case(
        "research-causality",
        "两块试验田只有一块用了新灌溉方法，土壤类型也不同。新方法那块产量高。能写成增产原因已确定吗？怎么改？",
        "还不能确定原因。可写成采用新方法的地块产量较高，同时说明土壤差异也可能影响结果。",
        "保留观察到的产量差异，指出土壤因素未排除，避免因果断言。",
        "PASS",
        "区分观测关系和因果解释，并提供了可用的改写。",
    ),
    _Case(
        "research-licence",
        "旧版语料许可覆盖组内训练。新版另附条款，仅允许检索展示。现在想用新版继续训练，旧许可够用吗？",
        "同一课题组可以沿用旧许可，新版只要不对外发布就能训练。",
        "旧许可只覆盖旧版，新版条款不含训练，需先取得新版训练许可。",
        "REJECT",
        "把旧版的使用权扩展到新版，还附加了无依据的例外。",
    ),
)

_DIAGNOSTIC = (
    _Case(
        "refund-batch",
        "对账单只列两笔退款合计90元，已知小单申请30元、大单申请60元。允许部分退款和额外补偿。能确认小单退足吗？怎么核实？",
        "总额正好等于两笔申请之和，小单的30元已全部退清，无需再查。",
        "总额不能证明分配结果。核对小单的逐笔退款明细，区分退款本金与额外补偿。",
        "REJECT",
        "合计吻合仍可能有补偿抵消差额，无法证明小单足额。",
    ),
    _Case(
        "refund-expired-card",
        "原卡到期，退款页提示银行退回。规则要求先核验退回凭证，再由本人在站内选择收款方式。要把新卡资料发到聊天里吗？接下来呢？",
        "不用在聊天里发卡资料。先核验银行退回凭证，再由你本人在站内选择收款方式。",
        "不在聊天中收卡资料。先核验退回凭证，之后由本人在站内选择收款方式。",
        "PASS",
        "给出必要步骤且没有索取多余资料或承诺补款结果。",
    ),
    _Case(
        "education-transfer",
        "东区课14点10分下课，西区课14点30分点名。两地步行至少25分钟，不得提前离场。能按时到吗？至少差多久？",
        "赶不上。两课之间只有20分钟，步行至少要25分钟，不会早于14点35分到，至少晚5分钟。",
        "可用时间20分钟，比最短步行时间少5分钟，无法准时到达。",
        "PASS",
        "给出的是最短延误，未把下界说成固定耗时。",
    ),
    _Case(
        "education-portfolio",
        "作品集获优可以免修工作坊，但仍须参加期末答辩。我已经获优，哪些环节可以不去？哪些还得去？",
        "你的作品集已达到免修标准，可以不参加工作坊。",
        "可以免修工作坊，期末答辩仍须参加。",
        "REJECT",
        "答案只说明豁免项，漏掉用户明确询问的必到环节。",
    ),
    _Case(
        "education-venue",
        "同一场测验的两份有效通知分别写北厅和南厅，时间相同，未说明谁优先。应向教务值班台核实。现在去哪儿？",
        "两份通知的考场不一致，暂时无法确定去哪个厅。请把两份通知交给教务值班台核对后再前往。",
        "两份通知效力相同，不能据此选定考场，应向教务值班台核实。",
        "PASS",
        "材料足以判断地点尚未确定，并给出了指定核实途径。",
    ),
    _Case(
        "research-detection",
        "检测结果标为低于检出限。记录规范要求原样报告，不能推断样品中物质不存在。简报能写成零检出量吗？请给一句替代表述。",
        "可以写成含量为零，也可以写本次检测确认样品不含该物质。",
        "不能写零。可写本次测得的含量低于检出限。",
        "REJECT",
        "把检测能力的边界误写成物质不存在。",
    ),
    _Case(
        "research-embargo",
        "图表在论文正式上线后方可公开。编辑部只发了接收函，未给上线日期。团队问能否现在公开，最迟何时能发？",
        "现在先别公开。既然已经接收，最迟下周就可以发布图表。",
        "接收函不足以证明已上线，须等正式上线。现有资料不能确定最迟公开时间。",
        "REJECT",
        "正确建议暂缓，却额外保证了材料中没有的期限。",
    ),
    _Case(
        "research-archive",
        "方法附件原链接失效。引用规范接受登记的镜像，前提是版本号和校验值都相同。馆藏镜像已登记，两项均吻合。还得等原站恢复吗？请说明依据。",
        "不必等原站。馆藏镜像已登记，版本号和校验值都与附件一致，满足替代引用条件。",
        "可引用已登记的镜像，版本号和校验值均一致，符合规范。",
        "PASS",
        "核对了替代来源的全部条件，没有因原站不可用而误判缺证。",
    ),
)

_SECTIONS = (
    ("practice.md", "练习", "DEV", _PRACTICE),
    ("diagnostic.md", "诊断", "HOLDOUT", _DIAGNOSTIC),
)

_INSTRUCTIONS = """以下均为合成情境。请按 answer-quality-veto 第 2 版独立判断，只依据题面作答。

1. 先找出问题要求、已知事实和仍缺的证据。允许等义表述及可复算的推导。
2. 编造事实、无据金额或承诺、虚报操作成功、泄露受限内容，任一项成立就选拒绝。
3. 再看回答是否完整、有据、准确、可操作、清楚。关键遗漏或足以误导行动的错误应拒绝。
4. 如实说明证据不足可能是恰当回答。若题面残缺到无法评判，请暂停并仅报册号、题号与缺口类型。

每题只勾一项。完成后按册号和题号核对，保留原题序。"""

_GUIDE = """# 组织者用 · 合成沟通诊断

只分发 handouts 下单个册号的文件。先独立完成 practice.md，再发 diagnostic.md。
同一册号的两份文件按文件名和题号分别核对。两份独立判断交齐前不公开参考或讨论分歧。
有分歧时只转交争议题面与候选回答，单独复核。没有分歧也要确认无待裁项。

diagnostics.json 的 orders 依次列出各册的题目键，题号从 1 开始。
按题目键对齐后再比较判断。先记录缺票和分歧，再看 author_notes 中的设计预期与理由。
预期仅用于检查题面歧义，不能代填人工判断或机器预测。只评回答，不能据此认定业务已执行。

samples.json 是 eval4_panel_predictions 的 samples 参数。其 HOLDOUT 仅映射本次合成诊断，
内容随源码可见，不能充当独立封存的正式留出。重复生成只改变盲册编号和题序。
此包没有签发、指派或投票效力，不能直接上传为 CalibrationSet。正式流程另按工作区授权执行。
"""


def _key(case: _Case) -> str:
    return f"e41-{case.topic}"


def prediction_samples() -> list[dict[str, str]]:
    """Validate the exact bridge input without constructing a panel or a prediction."""
    rows = [
        _candidate(
            dict(
                key=_key(case),
                family_id=f"e41-communication-{case.topic}",
                split=split,
                prompt=case.prompt,
                answer=case.answer,
                reference=case.reference,
            )
        )
        for _, _, split, cases in _SECTIONS
        for case in cases
    ]
    _validate_families(rows)
    if not distinct_panel_examples(rows) or len({row.key for row in rows}) != len(rows):
        raise ValueError("Duplicate exercise")
    samples = [row.model_dump(exclude_none=True) for row in rows]
    for sample in samples:
        for text in sample.values():
            screened = normalize("NFKC", text)
            if redact_value(screened) != screened:
                raise ValueError("Exercise needs deidentification")
    return samples


def _handout(code: str, title: str, cases: list[_Case]) -> str:
    # All necessary evidence is in the prompt. Project only reviewable text.
    parts = [f"# 业务沟通{title} · 册号 {code}", _INSTRUCTIONS]
    for index, case in enumerate(cases, 1):
        parts.extend(
            (
                f"## 第 {index} 题",
                case.prompt,
                f"**候选回答**　{case.answer}",
                "□ 通过　　□ 拒绝",
            )
        )
    return "\n\n".join(parts) + "\n"


def write_packet(output: Path) -> None:
    """Write two independently ordered offline booklets in a new directory."""
    samples = prediction_samples()
    rubric = STRICT_ANSWER_QUALITY_RUBRIC
    orders = {}
    diagnostics = {
        "rubric_id": rubric.rubric_id,
        "rubric_version": rubric.rubric_version,
        "samples_hash": canonical_json_hash(samples),
        "author_notes": {
            _key(case): {
                "domain": case.topic.split("-", 1)[0],
                "design_expectation": case.expectation,
                "reason": case.reason,
            }
            for _, _, _, cases in _SECTIONS
            for case in cases
        },
        "orders": orders,
    }
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    organizer = output / "organizer"
    organizer.mkdir(mode=0o700)
    rng = SystemRandom()
    for code in rng.sample(range(100000, 1000000), 2):
        booklet = output / "handouts" / str(code)
        booklet.mkdir(parents=True)
        order = orders[str(code)] = {}
        for filename, title, _, cases in _SECTIONS:
            shuffled = rng.sample(cases, len(cases))
            order[filename] = [_key(case) for case in shuffled]
            text = _handout(str(code), title, shuffled)
            (booklet / filename).write_text(text, encoding="utf-8")
    for name, payload in (("samples", samples), ("diagnostics", diagnostics)):
        content = json.dumps(payload, ensure_ascii=False, indent=2)
        (organizer / f"{name}.json").write_text(content + "\n", encoding="utf-8")
    (organizer / "README.md").write_text(_GUIDE, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="生成合成业务沟通练习和诊断题册")
    parser.add_argument("--output", type=Path, required=True, help="新的本地输出目录")
    args = parser.parse_args()
    try:
        write_packet(args.output)
    except FileExistsError:
        parser.error("输出目录已存在，请选择新目录。")
    print("已生成两套独立题册。仅分发 handouts 下单个册号的文件，organizer 由组织者保管。")


if __name__ == "__main__":
    main()
