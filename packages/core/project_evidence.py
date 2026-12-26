"""Conservative links inside one consented selection. No lookup or history."""

import re
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from packages.core.project_material import Source


@dataclass(frozen=True, slots=True)
class Comparison:
    priority: int
    questions: tuple[str, str]


# A bare number, a person, "the project" or "testing" does not identify a
# common subject. Only public terminology from this table can reach a question.
_OBJECTS = (
    ("消息重投", r"重投|重复投递|重复消费|消息重发|消息重试|消费去重|消息去重|消息幂等|消费幂等"),
    ("幂等处理", r"幂等|去重|唯一约束|唯一索引"),
    ("缓存回填", r"缓存回填|回填缓存|缓存更新|更新缓存"),
    ("缓存预热", r"缓存预热|预热缓存"),
    ("分布式锁", r"分布式锁|锁续期|锁过期"),
    ("线程池", r"线程池|threadpoolexecutor"),
    ("事务回滚", r"事务回滚|回滚事务"),
    ("事务隔离", r"事务隔离|隔离级别"),
    ("查询优化", r"慢查询|执行计划|联合索引|复合索引"),
    ("向量检索", r"向量检索|向量召回|向量索引"),
    ("检索重排", r"检索重排|重排|rerank"),
    ("告警", r"告警|报警"),
    ("限流", r"限流|令牌桶|漏桶"),
    ("灰度发布", r"灰度发布|灰度上线|灰度部署"),
    ("缓存", r"缓存"),
    ("订单接口", r"订单接口|下单接口"),
    ("支付接口", r"支付接口"),
)
_METRICS = (
    ("尾延迟", r"p99(?!\d)"),
    ("尾延迟", r"p95(?!\d)"),
    ("吞吐量", r"qps"),
    ("吞吐量", r"tps"),
    ("缓存命中率", r"(?:缓存|cache)命中率"),
    ("错误率", r"错误率|失败率"),
    ("成功率", r"成功率"),
    ("召回率", r"召回率|recall@"),
    ("平均耗时", r"平均(?:耗时|延迟|响应时间)"),
    ("超时时间", r"超时时间|超时阈值"),
    ("重复写入次数", r"重复写入次数|重复写入.{0,6}\d+次"),
    ("核心线程数", r"核心线程数"),
    ("最大线程数", r"最大线程数"),
    ("队列容量", r"队列容量|队列长度"),
)
_UNCERTAIN = re.compile(r"待确认|尚未确认|不确定|无法确认|未核实|可能由|分工不明|归属不明")
DISOWNED = re.compile(r"(?:跟|与|和)(?:我本人|我|本人)(?:无关|没(?:有)?关系)")
_DENY_ROLE = re.compile(
    r"未参与|不负责|未负责|没(?:有)?(?:负责|参与)|并非本人|不是我|不是本人|仅协助"
    r"|(?:并非|不是|不属于|未由|并不由)(?:由)?(?:我|本人|团队|本组)"
    r"|(?:本人|我(?:们)?|团队)(?:并非|不是)(?:该项)?(?:实施|实现|设计|开发|复核|负责)[者人]"
    r"|(?:^|[,。;!:])(?:也|并|从)*(?:没(?:有)?|未)(?:复核|评审|核对)"
    r"|(?:我(?:们)?|本人|团队|本组)(?:也|并|从|根本|其实|都|均)*"
    r"(?:没(?:有)?|未|不曾|不再)(?:亲自|直接|实际)?"
    r"(?:做|实现|设计|开发|主导|上线|部署|承担|编写|复核|核对|评审|验证|测试|验收|参与|负责)"
    r"|(?:实际(?:上)?|其实|最后确认|后来确认)(?:是|由)(?:同事|别人|他人|其他团队)"
)
_NEGATION = re.compile(
    r"(?:并未|没有|不再|尚未|未|没|不)(?:使用|采用|启用|上线|部署|实现|开启|支持|通过|验证|生效|做|接入|引入|执行|发生|出现|进行)"
)
_CHECK = re.compile(r"压测|验证|验收|核对|复核|测试|回归|回放|对照|对账|复测|核验|抽检|排查|监测")
_IMPLEMENT = re.compile(r"实现|负责|设计|开发|采用|使用|启用|接入|上线|部署|改造|引入|方案|优化")
_DISTINCT = (
    re.compile(r"(?:系统|仓库|版本)(?:名为|为|[:：])?([甲乙丙丁]|[a-z0-9._-]+)"),
    re.compile(r"([甲乙丙丁]|[a-z0-9_-]+)(?:系统|仓库)"),
    re.compile(r"(订单|库存|支付|退款|搜索|登录|结算|商品|物流|用户)(?:服务|系统|接口|模块)"),
    re.compile(r"(?<![a-z0-9])v(\d+(?:\.\d+)*)"),
    re.compile(r"缓存(预热|回填|更新|淘汰|穿透|击穿)"),
    re.compile(r"(p9[59]|qps|tps|核心线程数|最大线程数|平均耗时|失败率|成功率|命中率|召回率)"),
)
OTHER_PROJECT = re.compile(r"(?:另(?:外)?(?:一[个项]?)?|别的|其他|其它|不同的?)项目")
_CORRECTION = re.compile(
    r"(?:^|[，,。;；!！\n])\s*(?:更正为|准确地说|说准确点|纠正一下|口误|说错了"
    r"|更正(?:一下)?(?=[\s，,。:：])"
    r"|(?:其实|实际上?)(?=\s*(?:我(?!们)|本人)(?:只|仅|负责|并未|没有|未参与)))"
)
_REVIEW_REMIT = re.compile(
    r"^(?:但|而|不过)?(?:我|本人)(?:只|仅)(?:是|负责|参与|做了?)?(?:复核|核对|审查|评审)"
)
_PROJECT_NAMES = (
    re.compile(r"项目(?:名为|为|:)?([甲乙丙丁]|[a-z0-9._-]+)"),
    re.compile(r"项目(?:名为|为|:)?[「『“《\x22]([^」』”》\x22]{1,32})[」』”》\x22]"),
    re.compile(r"([甲乙丙丁]|[a-z0-9_-]+)项目"),
    re.compile(r"(?:^|[,。;:])(?:本人|我|团队)?(?:在|为|参与|负责)?([一-鿿]{2,12})项目"),
)


def _projects(text: str) -> set[str]:
    # Compare explicit scope locally. Do not treat a project name as a
    # technical subject, echo it or forward it as a separate identifier.
    # In "甲项目 parse_value" the trailing method is not a second project
    # name. Whitespace has already been normalized at this point.
    prefix = {name for pattern in _PROJECT_NAMES[2:] for name in pattern.findall(text)} - {
        "这个",
        "当前",
        "同一",
        "本次",
        "该项",
        "同一个",
    }
    return prefix or {name for pattern in _PROJECT_NAMES[:2] for name in pattern.findall(text)}


def effective_fact(fact: str) -> str:
    """A replacement task with its own subject supersedes the disclaimed one."""
    latest = _CORRECTION.split(fact)[-1].lstrip(" ，,。:：\n")
    if not latest:
        return fact
    clauses = [part.strip() for part in re.split(r"[,，。;；!！\n]|而是", latest) if part.strip()]
    denied = denies_role(latest)
    if len(clauses) > 1 and not denied:
        # A limited personal review need not name an implementation topic.
        # Never project an adjacent team claim as a step performed by the reviewer.
        for part in reversed(clauses):
            if _REVIEW_REMIT.match(_normalized(part)):
                return part
    if denied or (
        re.search(r"(?:我|本人)(?:只|仅)", latest) and re.search(r"团队|同事|他人|别人", latest)
    ):
        excluded = set().union(*(_objects(part) for part in clauses if denies_role(part)))
        for part in reversed(clauses):
            topics = _objects(part)
            if denies_role(part) and not topics:
                # A later unqualified withdrawal can refer to the entire prior remit.
                break
            if (
                not denies_role(part)
                and not re.search(r"团队|同事|他人|别人", part)
                and re.search(r"我(?:做的是|只|仅)|(?:只|仅)(?:负责|核对|复核|做|验证|参与)", part)
                and topics
                and topics.isdisjoint(excluded)
            ):
                return part.strip()
    return latest


def denies_role(text: str) -> bool:
    text = _normalized(text)
    return bool(_DENY_ROLE.search(text) or DISOWNED.search(text))


def _normalized(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).casefold())


def _claim(fact: str) -> str:
    return _normalized(effective_fact(fact))


def _common(left: str, right: str, vocabulary: tuple[tuple[str, str], ...]) -> str:
    for name, pattern in vocabulary:
        if re.search(pattern, left) and re.search(pattern, right):
            return name
    return ""


def _separate(left: str, right: str) -> bool:
    if OTHER_PROJECT.search(left) or OTHER_PROJECT.search(right):
        return True
    projects, other_projects = _projects(left), _projects(right)
    if projects and other_projects and projects.isdisjoint(other_projects):
        return True
    for pattern in _DISTINCT:
        a, b = set(pattern.findall(left)), set(pattern.findall(right))
        if a and b and a.isdisjoint(b):
            return True
    return False


def _objects(text: str) -> set[str]:
    claim = _normalized(text)
    return {name for name, pattern in _OBJECTS if re.search(pattern, claim)}


def subjects(text: str) -> set[str]:
    """Use public technical objects to anchor a spoken follow-up to its reply."""
    return _objects(effective_fact(text))


def separate_scopes(left: str, right: str) -> bool:
    """Explicit scope differences veto a link even when both mention the same object."""
    return _separate(_normalized(left), _normalized(right))


def comparison(primary: "Source", other: "Source") -> Comparison | None:
    """Prefer unresolved responsibility, polarity and measurement over generic overlap."""
    a, b = _claim(primary.fact), _claim(other.fact)
    owners = {primary.ownership, other.ownership}
    if not a or not b or primary.label == other.label or separate_scopes(primary.fact, other.fact):
        return None
    if len(owners) == 1 and a.rstrip("。.!") == b.rstrip("。.!"):
        return None
    subject = _common(a, b, _OBJECTS)
    metric = _common(a, b, _METRICS)
    if not subject and (not metric or (_objects(a) and _objects(b))):
        return None
    topic = subject or metric
    if "待确认" in owners or any(_UNCERTAIN.search(s) or denies_role(s) for s in (a, b)):
        return Comparison(
            5,
            (
                f"关于{topic}的分工，哪条交付记录能区分实施和核验的范围？",
                f"核对{topic}的职责时，什么证据能区分方案实施和结果验证？",
            ),
        )
    if bool(_NEGATION.search(a)) != bool(_NEGATION.search(b)):
        return Comparison(
            4,
            (
                f"要核实{topic}是否实际生效，哪条运行记录能区分方案和实际行为？",
                f"怎样用同一组输入复核{topic}在两种条件下的实际表现？",
            ),
        )
    if metric and all(re.search(r"\d", re.sub(r"p9[59]|v[0-9.]+", "", s)) for s in (a, b)):
        return Comparison(
            3,
            (
                f"对照两份{metric}记录时，如何确认样本范围和统计口径一致？",
                f"要复核两份{metric}记录，怎样在相同负载下统一单位和测量窗口？",
            ),
        )
    tested = [bool(_CHECK.search(s)) for s in (a, b)]
    if {"本人", "非本人"} <= owners and tested[0] == tested[1]:
        return Comparison(
            2,
            (
                f"针对{topic}的分工，哪一条交付记录能核实实际负责人？",
                f"如何核对{topic}的变更记录来区分实施者和验收者？",
            ),
        )
    if not any(tested) or not any(_IMPLEMENT.search(s) for s in (a, b)):
        return None
    if topic == "消息重投":
        return Comparison(
            1,
            (
                "怎样用同一业务请求的重投测试，验证业务写入只生效一次？",
                "模拟提交成功后确认丢失，哪条业务记录能验证重投没有造成重复写入？",
            ),
        )
    if topic == "缓存回填":
        return Comparison(
            1,
            (
                "怎样安排两个请求的返回顺序，验证缓存回填不会覆盖更新后的值？",
                "如果数据库已经更新，哪条时间线能核实缓存回填用的是哪一版数据？",
            ),
        )
    if topic == "线程池":
        return Comparison(
            1,
            (
                "怎样构造线程池刚好满载的场景，验证下一个任务的实际去向？",
                "压测时哪组记录能区分线程池排队耗时和任务执行耗时？",
            ),
        )
    return Comparison(
        1,
        (
            f"怎样设计一组对照测试，单独验证{topic}这一步是否生效？",
            f"如果{topic}的测试通过但实际结果不符，先核对哪项环境差异？",
        ),
    )
