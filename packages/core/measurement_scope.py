"""Check applicability of an already authorized snapshot before interpreting quantities.

True only permits downstream validation. It never authenticates a selected span.
"""

from __future__ import annotations

import re
from typing import Protocol
from unicodedata import normalize


class Source(Protocol):
    @property
    def ownership(self) -> str: ...
    @property
    def fact(self) -> str: ...


# A warning may precede the target list, follow a value, or occupy its own source.
_REVOKED = re.compile(
    r"(?:撤回|撤销|收回|取消|终止|不再给|不同意|不再允许).{0,5}(?:许可|授权|同意|使用|引用)"
    r"|(?:授权|许可).{0,5}(?:撤|失效|过期|取消)|禁止(?:再)?(?:使用|引用)|别再用|别引用|不得使用|无权使用|不要引用|不再授权|不许用|无授权"
)
_DENY = re.compile(
    r"非本(?:人|组|团队|单位|站)|(?:不是|不算|并非|不归|不属于)(?:我|咱|本组|本队|本单位)"
    r"|(?:与|跟|和)(?:我|咱|本).{0,6}(?:无关|没关系)|不能(?:算|记|归).{0,5}(?:我|咱|本)"
    r"|(?:归属|来源|谁的|哪家).{0,8}(?:未知|不明|待定|没弄清|不清|不确定|没确认|不详)"
    r"|(?:借来|借过来|借用|借的(?:数|表|记录)|抄来|挪用|转述|转抄|代报|听来|听说|据说|听人说|传闻|道听途说)"
)
_OTHER = re.compile(
    r"(?:外地|外部|外市|外省|外馆|外站|外组|外包|邻(?:站|市|区|组|班|队|厂|县|校|馆|省|村|仓|居)|隔壁|别家|(?<![识区鉴甄判])别的|他人|他组|另一个组|另一组|另外一组|兄弟组|别组|别班|别队|外队|其他(?:人|小组|站|队|班|部门|单位|组织)|对面|对方|第三方)"
    r"|(?:外协|兄弟单位|旁边那|外县|外区|友商|友队|别处|竞品)"
    r"|(?:甲|乙|丙|丁|合作|物流|承印|施工|供货|采购|委托|客户|运营|承包|承运|委外)方"
    r"|(?:供应|承运|承包|经销|服务|开发|代理|分包)商|合作单位|同事|朋友|同学|同行"
    r"|(?<![我咱本全们])(?:院|局|处|中心|公司|部门|厂家|单位|站|组)(?:报来|提供|自己统计|上报|那边|报的|给的)"
    r"|(?:来自|取自|出自|引自|照搬|抄自|沿用)(?!本组|本队|本次|本站|我|咱).{0,10}(?:站|组|仓|馆|处|公司|部门|机构|工厂|实验室|班|市|校|队)"
    r"|(?:他们|她们|人家)(?:那|的|报|给|提供)|(?<![组队我咱们])(?:报来|发来|提供|转来|转交|转发)的(?:读数|数据|结果|统计|底单|记录)"
)
_PRIVATE = re.compile(
    r"(?:我|本人)(?:个人|独自|单独|一人)|个人(?:指标|数据|统计|结果)|只(?:说|算|计|看)我(?!们)"
    r"|(?:我负责|我做)的(?:部分|那份)|分到我手里"
)
_EXCLUDED = re.compile(
    r"(?:没有用|没用|不用|未使用|没采用|未采用|不采用|不计入|不含|排除|剔除)"
    r"[^,。;!?\d]{1,16}(?:数据|结果|报表|记录|底单|数字|样本|读数|统计)"
)
_SUPPORT = re.compile(
    r"只(?:管|借|负责|做|提供)(?:出题|设备|场地|交接|转运|报点|运输|协调|协助|传文件)"
    r"|(?:对了|分着做|做完以后|核对过|配合|协作|负责报点)"
)
_UNCERTAIN = re.compile(
    r"不确定|不可靠|没把握|说不准|不敢保证|不敢确认|待核|未核|无把握|不知真假|没准|未实测|没实测|不保真|未验证|未落实|未统计|非实测|没法确认|未经检验|(?:无法|没法|不能)保证|尚无定论|没有定论"
    r"|(?:尚未|未曾|未经|未|没有|没|待|还得|还要|再)(?:经)?(?:核实|核对|查证|验证|确认|复核|查清)"
    r"|(?:没|未)(?:查|测|量|做过统计|归零|看清|算完|跑完)|分不清|没弄清|记不清"
    r"|(?:实测|结果|报告|修订版|计时单|底单|数据).{0,5}(?:没出|没来|没拿到|没回来|未出|没到)"
    r"|只是假|仅供参考|未经实测|没定稿|不作依据|还是草稿|待审|草拟|没最终确认|未定稿|初步估|初步统计|暂定|尚待|没法核|没有核|不便核|未证实|待查|存疑|有疑问|不属实|不作数|不可信|未经证实|别采信|不能采信|尚无结论|不保证|对不上|没核过|未经审核|未审核|没验证|未校准|未复核|未确认|未验收|未经确认|无从核实"
    r"|可能|大概|估计|估算|假设|假定|举例|假数据|举个例子|示例数据|示意数|样例值|猜|左右|上下浮动|编的|瞎写|虚构|杜撰|捏造|随便填"
    r"|(?:数字|读数|结果|数据|数值|记录|报告|这个数|那个数).{0,5}(?:无效|有误|不准|不可信|不算数|别采信)"
    r"|不是(?:实测|实际|结果|最终)|复述目标|不是真实|没做实测"
    r"|\d(?:\.\d+)?[^\d,;。!?]{0,4}(?:或(?:者)?|到|至|~|还是)\d"
)
_PART = re.compile(
    r"样本量不足|仅(?:包括|覆盖|计入|统计|抽了|统计了)|并非全量|非全量|不是全量|部分样本|局部数据|仅为样本|只(?:计入|录入|统计|算|含|覆盖|看了|抽取|选取|包括)|抽查(?!数量|件数|次数|比例|人数|率)(?:了)?[^,;。!?]{1,8}(?:[,;。!?]|$)"
    r"|子集|不能代表|漏(?:算|计|掉|录)|(?:分母|分子).{0,8}(?:没去掉|有误|算错|不对)"
    r"|(?:样本|数据|记录).{0,5}(?:少了|缺失|不完整|不全)|去重前|未去重|没去重"
)
_PENDING = re.compile(
    r"(?:还在|仍在|正在|尚在|尚未|还没|没有|未)(?:进行|结束|恢复|完成|跑批|计时|计数|清点|统计|结算|收尾|验收)"
    r"|计时器还在走|暂报|暂填|先填|先记作|等.{0,8}再(?:核|确认)|有待核"
)
_STALE = re.compile(
    r"(?:老|旧|上个?)版本|上一批|去年同期|上个周期|上轮|上季度|上月|之前|曾经|早期|最初|初报"
    r"|演练|试验环境|沙箱|模拟环境|灰度环境|测试环境|预演|彩排|试运行|预发布|非正式"
)
_INTENT = re.compile(r"预计|预期|预测|计划|目标(?:是|为)|希望达到|争取|最多|至少|不到(?=\d)")
_CORRECT = re.compile(
    r"不对|报错了|说错了|记错了|说反了|作废(?![\u4e00-\u9fff]{0,3}(?:数|量))|撤回(?!授权)|更正|改口"
)
_FINAL = re.compile(
    r"(?:最终|终审|终检|终稿|正式验收|本轮|重新核|实际|复测|实测|核实后|应为|改成|更正为)"
    r"[^。;!?]{0,22}\d"
)
_DIGIT = re.compile(r"\d")


def _parts(text):
    return (s for s in re.split(r"[,;。!?\n]", text) if s)


def _different_pending(text, match):
    # Only detach a digit-free pending clause if it names a separate metric
    # and the preceding reading itself names a metric with the same suffix.
    clause = re.split(r"[,;。!?\n]", text[: match.start()])[-1]
    name = re.fullmatch(r"([\u4e00-\u9fff]{1,8})(数量|次数|件数|台数|人数|时长|重量|率)", clause)
    if not name:
        return False
    before = text[: match.start() - len(clause)]
    return (
        clause not in before
        and bool(re.search(r"[\u4e00-\u9fff]+" + name[2] + r"[^,。;!?]{0,6}\d", before))
        and not _DIGIT.search(re.split(r"[,;。!?\n]", text[match.end() :])[0])
    )


def reason(sources: tuple[Source, ...]) -> str | None:
    if not sources:
        return "empty"
    texts = [re.sub(r"\s+", "", normalize("NFKC", s.fact)) for s in sources]
    from packages.core import project_observation_scope as provenance

    if any(_REVOKED.search(text) or provenance.withdrawn(text) for text in texts):
        return "revoked"
    owner = sources[0].ownership
    if owner not in ("团队", "本人") or any(s.ownership != owner for s in sources):
        return "ownership"
    return _content_reason(texts, owner)


def _content_reason(texts: list[str], owner: str) -> str | None:
    """Shared disqualifiers after the caller has established a single reporting scope."""
    if not all(texts):
        return "empty"
    from packages.core import project_observation_scope as provenance
    from packages.core.project_restatement import _source_text

    for i, text in enumerate(texts):
        if owner == "团队":
            text = provenance.custody(text)
        text = _source_text(text)
        if re.search(r"(?:原单|凭证|原件|报告|记录|材料|授权).{0,6}(?:撤回|撤销|作废|失效)", text):
            return "uncertain"
        for part in _parts(text):
            clause = _EXCLUDED.sub("", part)
            if owner == "团队" and not _DIGIT.search(clause):
                clause = re.sub(
                    r"(?:不是|并非|不属于|不算)(?:我|咱|本)(?:个人|一人|独自)", "", clause
                )
            if _DENY.search(clause) or re.search(
                r"(?:不代表|不属于|不算作|不归属)(?:本|我|咱|这)", clause
            ):
                return "disclaimed"
            if owner == "团队" and _PRIVATE.search(clause):
                return "individual"
            if owner == "本人" and re.search(r"全组|团队|我们|集体|大家|全队|咱们", clause):
                return "collective"
            if _OTHER.search(clause) and (
                _DIGIT.search(clause)
                or not _SUPPORT.search(clause)
                or re.search(r"读数|数据|统计|实测|指标|结果|那份|负责的|报来|报的|底单", clause)
            ):
                return "external"
        if _UNCERTAIN.search(text) or re.search(
            r"没(?:有)?(?:测量|测过|核实|确认|测试|采集|记录|实测)|未(?:采集|记录)|(?:数据|数字|原始值|这条|读数).{0,6}(?:是假的|编造|作假|被否定|未经|无依据|不是真|不准确|没法用)",
            text,
        ):
            return "uncertain"
        if _PART.search(text if i else re.sub(r"(?:未|没)去重的(?=[一-龥]{1,5}[,。;])", "", text)):
            return "subset"
        for pending in _PENDING.finditer(text):
            if not _different_pending(text, pending):
                return "pending"
        # A target may legitimately define an intention, except a disclaimer
        # describing the status of readings across the snapshot.
        if i and _INTENT.search(text):
            return "intent"
        if not i and re.search(
            r"(?:数字|数据|读数|结果|数值|记录|统计|以下|下列|这些数).{0,10}(?:预期|预测|预计|计划|假设)"
            r"|(?:预期|预测|计划|假设)(?:的)?(?:数字|数据|读数|结果|数值|记录|统计)",
            text,
        ):
            return "intent"
        for m in _STALE.finditer(text):
            if not i or not re.search(
                r"(?:[,;。!?]|改为|改用)[^;。!?]{0,12}(?:本轮|现在|本次|本期|本批|当前|这次|正式|生产环境|上线后|最终复测|更正.{0,6}终审)[^;。!?]{0,26}\d",
                text[m.end() :],
            ):
                return "stage"
        for m in _CORRECT.finditer(text):
            # A later source cannot silently clear this correction.

            if not i or not _FINAL.search(text[m.start() :]):
                return "correction"
    return None


def accepts(sources: tuple[Source, ...]) -> bool:
    return reason(sources) is None
