"""Read only the explicitly selected summaries in a single Coach grant.

The site owns repository access and locators. A source kind is a hint about
what to check, never proof of authorship, approval, merging or deployment.
"""

import re
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING

from packages.core import project_checks
from packages.core.project_checks import Verification
from packages.core.project_evidence import denies_role, effective_fact, separate_scopes, subjects

if TYPE_CHECKING:
    from packages.core.project_material import Source


_KIND = re.compile(
    r"^(?:GitHub\s*)?(?:(代码|源码|code)|"
    r"(提交(?:历史|记录)?|commit)|(PR|pull request|拉取请求|合并请求))\s*:\s*(?=\S)",
    re.I,
)
_NAMES = ("代码", "提交", "评审")
_UNRESOLVED = re.compile(r"不确定|无法确认|未核实|待确认|归属不明|分工不明|未经核实")
_TOPICS = (
    ("缓存过期", r"缓存过期|缓存有效期|到期时间|ttlcache|cache.{0,10}expir"),
    ("缓存淘汰", r"缓存淘汰|淘汰顺序|lrucache|lfucache|缓存驱逐"),
    ("重试", r"重试|retry|retries"),
    ("超时", r"超时|timeout"),
    ("分页", r"分页|pagination|page_size"),
    ("解析", r"解析|parser"),
    ("排序", r"排序|sorting"),
    ("连接池", r"连接池|connectionpool"),
    ("队列容量", r"队列容量|队列满|queue_capacity"),
    ("速率限制", r"速率限制|ratelimit"),
)


def _text(source: "Source") -> str:
    return unicodedata.normalize("NFKC", source.fact).strip()


def source_kind(source: "Source") -> str:
    match = _KIND.match(_text(source))
    return _NAMES[match.lastindex - 1] if match and match.lastindex else ""


def _claim(source: "Source") -> str:
    return effective_fact(_KIND.sub("", _text(source)))


def _topics(claim: str) -> set[str]:
    topics = subjects(claim)
    topics.update(name for name, pattern in _TOPICS if re.search(pattern, claim, re.I))
    if re.search("cache", claim, re.I):
        topics.add("缓存")
    return topics


def _anchors(claim: str) -> set[str]:
    # Keep distinctive identifiers for matching only, never for rendering.
    keys = {
        key for key in project_checks._keys(claim) if "_" in key or re.search("[a-z][A-Z]", key)
    }
    return _topics(claim) | keys


def _conflict(a: str, b: str) -> bool:
    if separate_scopes(a, b):
        return True
    specific = {"缓存过期", "缓存淘汰", "缓存回填", "缓存预热"}
    left, right = _topics(a) & specific, _topics(b) & specific
    return bool(left and right and left.isdisjoint(right))


def select_records(sources: tuple["Source", ...]) -> tuple["Source", ...]:
    """Keep the focus and at most one record per kind, in signed order."""
    focus = sources[0]
    kind = source_kind(focus)
    if not kind and not any(source_kind(s) for s in sources[1:]):
        return ()
    claim = _claim(focus)
    if not kind:
        # A denial of implementation can coexist with a verification remit.
        if focus.ownership != "本人" or _UNRESOLVED.search(claim):
            return ()
        if denies_role(claim):
            claim = project_checks._remit(claim)
        if not claim or not re.search(
            "负责|参与|核对|核验|测试|回归|复核|验证|评审|开发|实现", claim
        ):
            return ()
    elif _disputed(focus):
        return (focus,)
    selected = [focus]
    used = {kind}
    common = _anchors(claim)
    for source in sources[1:]:
        other = source_kind(source)
        if not other or other in used or _disputed(source):
            continue
        candidate = _claim(source)
        shared = common & _anchors(candidate)
        if not shared or any(_conflict(_claim(s), candidate) for s in selected):
            continue
        selected.append(source)
        used.add(other)
        common = shared
    return tuple(selected) if kind or len(selected) > 1 else ()


def _disputed(source: "Source") -> bool:
    return bool(
        source.ownership == "待确认"
        or denies_role(_claim(source))
        or _UNRESOLVED.search(_claim(source))
    )


# A check on one execution has no before/after versions. In particular the
# model may not invent a patch just because the user supplied test evidence.
_OBSERVATION_WORDS = sorted(
    {
        word
        for word in project_checks._WORDS
        if not re.search("改|变|版本|先|原|旧|新|前|后|调整|分支", word)
    }
    | set("处理 独立 完整 只记 恰好 一次 遗漏 重复 依据 核实 核验 证据 对应".split()),
    key=lambda word: (-len(word), word),
)


@dataclass(frozen=True, slots=True)
class RepositoryProbe(Verification):
    basis: str

    @property
    def observation_only(self) -> bool:
        return self.basis == "项目摘要" or "提交" not in self.basis

    @property
    def vocabulary(self) -> list[str]:
        return (
            _OBSERVATION_WORDS if self.observation_only else super(RepositoryProbe, self).vocabulary
        )

    def task(self) -> str:
        if not self.observation_only:
            return Verification.task(self)
        return (
            "只依据给出的条件，追问一种独立核验最终结果的方法。"
            "只问一个可核查点，不补充背景，不推定作者或执行成功。"
            f"题干是「{self.premise}」。只写接在末尾逗号后的问句。"
            f"原样包含观察项「{self.observation}」，只出现一次。"
            "以怎样、如何、哪或什么开头，以问号结束。"
            "用设计、输入、观察、依据、通过、核对、验证、判断、排除、误判、"
            "结果、预期、完整、遗漏等通用词组句。不要写人称、标号或说明。"
        )

    @property
    def context(self) -> str:
        return (
            "只把变更、评审和测试建议视作待验证的线索。不推定提交人、合并状态、部署情况或测试结果。"
        )

    @property
    def premise(self) -> str:
        if self.basis == "项目摘要":
            return f"分工尚未核实。只看{self.topic}，如果{self.change}，"
        return f"核对{self.topic}的{self.basis}时，如果{self.change}，"

    def fallback(self, variant: int = 0) -> str:
        if self.change == "分工还不明确":
            return (
                f"核对{self.topic}的分工时，哪条记录能区分实际实施者和复核者？",
                f"仅凭{self.basis}还不能确定分工，如何核实实际参与范围？",
            )[variant]
        if variant:
            return f"{self.premise}只看{self.observation}可能漏掉什么情况？"
        return f"{self.premise}怎样用{self.observation}区分两种行为？"


_OBSERVE = (
    (r"恰好到期|刚好到期|到期边界|正好过期|刚好过期|临界时刻", "到期瞬间的读取结果"),
    (r"达到上限|刚好满|容量边界|临界值|临界点", "临界值两侧的测试结果"),
    (r"重复写入|重复消费|去重|幂等", "同一请求重放后的写入次数"),
    (r"回滚", "失败后保留的记录"),
    (r"告警|报警", "故障注入后的告警记录"),
    (r"队列|排队|拒绝策略", "满载时任务的去向"),
    (r"淘汰|移到末尾", "重复访问后各键的去留"),
    (r"过期|到期|有效期", "到期前后的读取结果"),
    (r"超时|重试", "超时后的实际调用次数"),
    (r"顺序", "返回结果的先后顺序"),
)

_COMPARISON = re.compile(r"(?:大于|小于)等于|大于|小于|不等于|等于|>=|<=|==|!=|(?<!-)>|<")
_STATUS = re.compile(
    r"状态码|status[ _-]?code|http(?:/\d(?:\.\d)?)?\s*[:：]?\s*[1-5]\d\d(?!\d)", re.I
)


@dataclass(frozen=True, slots=True)
class CompletionProbe(RepositoryProbe):
    """Both an intermediate signal and an independent check must survive rendering."""

    unassigned: bool

    @property
    def premise(self) -> str:
        role = "分工尚未核实。" if self.unassigned else ""
        return f"{role}假设{self.change}，等{self.topic}后，"

    @property
    def observation_only(self) -> bool:
        return True

    def fallback(self, variant: int = 0) -> str:
        if "是否恰好" in self.observation:
            return f"{self.premise}怎样独立验证{self.observation}？"
        if variant:
            return f"{self.premise}哪种异常会让{self.observation}与预期不符？"
        if "重复到达" in self.change:
            return f"{self.premise}怎样通过{self.observation}判断是否发生了重复处理？"
        return f"{self.premise}怎样核对{self.observation}来判断处理是否完整？"


# Work in one claim. A count in the initial response is not a count of the
# final artifact. No captured text, dates or quantities enter a question.
_COMPLETION = re.compile(
    r"(?:异步(?:作业|任务|处理|流程)?|后台(?:作业|任务|处理)?|任务|作业|批处理|"
    r"消息消费|消费端|消费者|导出|导入|同步|回调|下游处理|落库|写入|处理|job|worker)"
    r"[^,;。！？\n]{0,12}?(?:完成|结束|完毕|成功|终态|处理完|执行完|落库|生效|finished|completed)"
    r"|(?:收到回调|消费完毕|落库后|写入后|达到终态|进入终态|处理完后|执行完后)"
    r"|(?<!未)(?:完成|结束|完毕)(?=之?后)",
    re.I,
)
_MILESTONES = (
    (r"消费|消息", "消息消费结束"),
    (r"回调", "收到回调"),
    (r"异步|后台|worker", "后台任务结束"),
    (r"作业|任务|job", "任务结束"),
    (r"导出", "导出结束"),
    (r"导入", "导入结束"),
    (r"同步", "同步结束"),
    (r"批处理", "批次处理结束"),
    (r"写入|落库", "写入完成"),
)
_FINAL_ARTIFACTS = (
    (r"校验和|校验值|checksum|哈希|摘要值", "校验值"),
    (r"流水|对账单|账本", "对账流水"),
    (r"余额", "余额变化"),
    (r"库存", "库存变化"),
    (r"文件|报表|csv", "输出文件"),
    (r"清单|列表|名册|台账", "清单条目"),
    (r"消息|事件", "下游消息"),
    (r"结果|记录|明细|写入|入库|落库|数据表|数据库|行数|条数", "结果记录"),
)
_VERIFY_FINAL = (
    r"核对|核验|核查|核实|检查|校验|查验|查询|查看|验证|比对|对比|对照|"
    r"断言|统计|读取|对账|复核|确认"
)
_QUANTITY = re.compile(
    r"行数|条数|数量|总数|计数|笔数|记录数|数目|唯一|重复|[零一二两三四五六七八九十\d]+[条笔行次份]|count\b",
    re.I,
)
_REPLAY = re.compile(
    r"重复|重投|重发|重放|重传|再次投递|多次触发|幂等|去重|"
    r"(?:同一|同个|相同|同样|同批).{0,40}?(?:两次|多次|二次|再次|连续|[2-9]次|第二次)|"
    r"(?:两次|多次|二次|再次|连续|[2-9]次).{0,40}?(?:同一|相同|同样|同批)"
)
_ONE = re.compile(
    r"(?<![同每第零一二两三四五六七八九十百千万\d])(?:一|1)(?:条|笔|行|项|份)(?![到至]|以上|以下)"
    r"|(?:数量|条数|笔数|行数|计数)(?:应|必须)?(?:等于|为|是|=|==)\s*(?:一|1)(?!\d)"
)
_SINGLE_CHECKS = {
    "清单条目": "清单中是否恰好有一条对应记录",
    "结果记录": "是否恰好写入一条对应记录",
    "对账流水": "账本中是否恰好有一笔对应流水",
    "下游消息": "下游是否恰好收到一条对应消息",
}
_NEGATED_CHECK = re.compile(
    rf"(?:不(?:再|用|必|要|需要)?|无需|无须|未曾?|没有|取消|跳过|禁止|避免|不允许)"
    rf"(?:单独|独立|再次)?(?:{_VERIFY_FINAL})"
)


def _final_observation(after: str) -> str:
    """Prefer an explicit check on a specific artifact over generic result text."""
    checks = re.split(r"[,;。！？\n]", after)
    choices = []
    for index, clause in enumerate(checks):
        if _NEGATED_CHECK.search(clause):
            continue
        artifact = project_checks._match(clause, _FINAL_ARTIFACTS)
        if not artifact:
            continue
        tail = clause
        following = checks[index + 1 : index + 2]
        if (
            following
            and not _NEGATED_CHECK.search(following[0])
            and re.match(
                r"\s*(?:并|还|再)?(?:确认|检查|核对|比对|统计)?(?:其|总)?(?:条数|笔数|数量|行数|记录数)",
                following[0],
            )
        ):
            tail += following[0]
        counted = bool(_QUANTITY.search(tail))
        if not counted and not re.search(_VERIFY_FINAL, tail):
            continue
        single = bool(
            artifact in _SINGLE_CHECKS
            and _ONE.search(tail)
            and not re.search("至少|至多|最多|不超过|不止|不少于|多于|超过|不是|少于|并非", tail)
        )
        priority = (single, artifact != "结果记录", counted)
        if single:
            artifact = _SINGLE_CHECKS[artifact]
        elif counted:
            artifact = {
                "输出文件": "输出文件的行数" if "行数" in tail else "输出文件及其数量",
                "清单条目": "清单中对应的条目数",
                "结果记录": "结果记录及其条数",
                "对账流水": "流水明细及其笔数",
                "下游消息": "下游消息及其数量",
            }.get(artifact, artifact)
        choices.append((priority, artifact))
    return max(choices, key=lambda choice: choice[0])[1] if choices else ""


def _completion_probe(claim: str, basis: str, *, unassigned: bool) -> CompletionProbe | None:
    if denies_role(claim) or _UNRESOLVED.search(claim):
        return None
    steps = list(_COMPLETION.finditer(claim))
    if not steps:
        return None
    step = steps[-1]
    before, after = claim[: step.start()], claim[step.end() :]
    if re.search(r"(?:无需|不必|不用|未|没有|不再|跳过|不)(?:等待|等到|等|轮询)\s*$", before):
        return None
    if re.search(r"未|没有|不会|取消|之前|以前", step[0]) or re.match("之?前", after):
        return None
    artifact = _final_observation(after)
    if not artifact:
        return None
    trigger = before + step[0]
    if _REPLAY.search(trigger):
        subject = project_checks._match(
            trigger, ((r"告警|报警|预警|警报", "告警"), (r"消息", "消息"), (r"请求", "请求"))
        )
        signal = f"同一{subject or '事件'}重复到达"
    elif _STATUS.search(before):
        signal = "两次请求的状态码相同"
    elif re.search(r"受理|接收|提交|投递|发送|入队|回执|应答|响应|返回|ack\b", before, re.I):
        signal = "两次提交收到相同的回执"
    else:
        signal = "两次处理的输入相同"
    stage = project_checks._match(step[0], _MILESTONES) or "处理结束"
    return CompletionProbe(stage, signal, artifact, basis, unassigned)


def summary_probe(source: "Source") -> RepositoryProbe:
    """A confirmed observation can have unknown provenance and authorship."""
    claim = _claim(source)
    if denies_role(claim) or _UNRESOLVED.search(claim):
        return RepositoryProbe("这项工作", "分工还不明确", "交付与复核记录", "项目摘要")
    if ordered := _completion_probe(claim, "项目摘要", unassigned=True):
        return ordered
    if _STATUS.search(claim):
        return RepositoryProbe("接口响应", "状态码相同但业务处理结果不同", "响应内容", "项目摘要")
    topic = max(_topics(claim), key=lambda word: (len(word), word), default="这项工作")
    observation = project_checks._match(claim, _OBSERVE + project_checks._OBSERVATIONS)
    if observation:
        return RepositoryProbe(topic, "只改变一个输入条件", observation, "项目摘要")
    return RepositoryProbe(topic, "分工还不明确", "交付与复核记录", "项目摘要")


def _comparison(text: str) -> str:
    # Compare only when there is one unambiguous operator per record.
    values = set(_COMPARISON.findall(text))
    return project_checks._match(values.pop(), project_checks._CHANGES) if len(values) == 1 else ""


def repository_probe(sources: tuple["Source", ...]) -> RepositoryProbe:
    records = {source_kind(s): _claim(s) for s in sources}
    code, commit, review = (records.get(name, "") for name in _NAMES)
    basis = "、".join(name for name in _NAMES[:2] if name in records) or "评审建议"
    if review and (code or commit):
        basis += "与评审意见"
    shared = set.intersection(*(_topics(value) for value in records.values()))
    topic = max(shared, key=lambda word: (len(word), word), default="这项变更")
    for claim in (review, code, commit):
        if ordered := _completion_probe(claim, basis, unassigned=sources[0].ownership == "待确认"):
            return ordered
    if _disputed(sources[0]) and source_kind(sources[0]):
        return RepositoryProbe(topic, "分工还不明确", "交付与复核记录", basis)
    # A change summary may include both the old and new operator. Compare
    # against the new condition only. A review alone establishes no change.
    after = re.split(r"改为|改成|调整为|替换为|变更为|改用|→|->", commit)[-1]
    observation = project_checks._match(
        review or code or commit, _OBSERVE + project_checks._OBSERVATIONS
    )
    change = project_checks._match(after, project_checks._REORDER + project_checks._CHANGES)
    current, proposed = _comparison(code), _comparison(after)
    if current and proposed and current != proposed:
        change = "两个版本的判断条件不一致"
    if not change:
        change = project_checks._match(code, project_checks._REORDER + project_checks._CHANGES)
    if not change:
        change = (
            "只撤回这次提交" if commit else "让输入刚好落在判断边界" if code else "建议尚未落实"
        )
    if not observation:
        observation = "同一输入的前后结果" if commit else "边界用例的实际结果"
    return RepositoryProbe(topic, change, observation, basis)
