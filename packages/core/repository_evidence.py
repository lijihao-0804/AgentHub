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


@dataclass(frozen=True, slots=True)
class RepositoryProbe(Verification):
    basis: str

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


def summary_probe(source: "Source") -> RepositoryProbe:
    """A confirmed observation can have unknown provenance and authorship."""
    claim = _claim(source)
    if denies_role(claim) or _UNRESOLVED.search(claim):
        return RepositoryProbe("这项工作", "分工还不明确", "交付与复核记录", "项目摘要")
    if re.search(
        r"状态码|status[ _-]?code|http(?:/\d(?:\.\d)?)?\s*[:：]?\s*[1-5]\d\d(?!\d)", claim, re.I
    ):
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
    shared = set.intersection(*(_topics(value) for value in records.values()))
    topic = max(shared, key=lambda word: (len(word), word), default="这项变更")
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
    if review and (code or commit):
        basis += "与评审意见"
    return RepositoryProbe(topic, change, observation, basis)
