"""Public interview vocabulary. Signed facts select tests, never output strings."""

import re
from dataclasses import dataclass

from packages.core.project_evidence import denies_role, effective_fact, separate_scopes
from packages.core.repository_evidence import source_kind

# Each entry maps an observable operation to two possible ways of testing it.
# A cue is never proof that a user performed it or that a release took effect.
_PROBES = (
    (
        r"撤销|撤权|过期|停用|回收权限",
        "失效",
        "把请求放在失效前后各执行一次，哪条结果能证明边界处没有继续放行",
        "如果失效前已经有请求在途，怎样核实哪些结果仍可能送达",
    ),
    (
        r"先后|逆序|倒序|先于|晚于|早于|更早|更晚|顺序相反|先.{1,16}(?:再|后).{1,16}",
        "事件顺序",
        "怎样对齐同一事件在两个阶段的记录，区分发生顺序与观察顺序",
        "若把两个事件的到达顺序交换，哪条记录能验证最终判断仍符合业务顺序",
    ),
    (
        r"计时|时间窗|时钟|延迟|超时|时间戳|有效期|到期|时区",
        "时间边界",
        "固定同一输入，在临界时刻前后分别操作，怎样判断边界是否算在有效范围内",
        "如果两端记录时间不同，应该用哪一端的哪条记录还原真实顺序",
    ),
    (
        r"重放|重试|重投|补偿|重复|幂等|去重",
        "重复处理",
        "怎样通过一组只改变请求标识的重放，确定两次操作会不会产生两份结果",
        "如果结果已经落地但回执丢失，哪条记录可以判断能否安全重试",
    ),
    (
        r"序号|顺序|乱序|并发|覆盖|竞态|互斥|版本号|加锁",
        "执行顺序",
        "让两个操作交换完成顺序，怎样判断原先的结果有没有被错误覆盖",
        "用什么可重复的交错顺序能暴露顺序执行时看不出的异常",
    ),
    (
        r"失败|原子|事务|回滚|崩溃|中断|断点|恢复|异常|提交点",
        "中断恢复",
        "如果进程在写入与确认之间退出，凭哪组前后状态判断应从哪里恢复",
        "在哪一步注入失败最能证明相关状态不会只更新一部分",
    ),
    (
        r"分片|分页|游标|批次|水位|分区|批量|断续|续跑",
        "分段处理",
        "怎样用跨越分段边界的一组数据核对有没有漏项或重复项",
        "如果处理期间原数据发生变化，哪组前后记录可以复原每段的实际处理范围",
    ),
    (
        r"过滤|权限|越权|隔离|鉴权|成员|租户|角色|共享|授权",
        "访问范围",
        "固定请求只更换主体，怎样同时验证该放行的结果没有被误拦、该隔离的结果也没有泄露",
        "如果访问条件在处理中变化，在哪一步重新核对才能避免结果发错人",
    ),
    (
        r"命中|淘汰|失效|刷新|缓存|回源|回填|陈旧",
        "数据新鲜度",
        "如果更新后仍读到旧值，怎样设计对照区分源数据未变和读取链路仍在复用",
        "固定同一内容连续读取，哪组时间和版本记录能证明返回值取自哪一次更新",
    ),
    (
        r"引用|证据|检索|召回|切片|排序|重排|向量|索引|候选|截断",
        "证据交付",
        "同一条依据最早在哪个环节消失，怎样用前后两份记录核实",
        "固定查询和数据版本，只改变一个处理环节，怎样核实新增命中有没有挤掉原有依据",
    ),
    (
        r"消息|投递|消费|队列|确认|回执|回调|通知",
        "交付",
        "如果没有收到确认，怎样区分没有执行和已执行但确认丢失",
        "哪两端的记录能对齐一次交付，排除仅凭发送成功就认定已处理的误判",
    ),
    (
        r"比例|单位|换算|精度|取整|阈值|上限|下限|默认|数量|最大|最小",
        "取值范围",
        "能否用一个刚好越过边界的输入，逐步说明传入值和最终参与判断的值",
        "如果改动一端的取值约定，怎样用对照输入定位最先出现偏差的一步",
    ),
    (
        r"对照|吞吐|耗时|准确|样本|指标|均值|分母|统计|下降|优化",
        "测量口径",
        "怎样固定样本和时间范围，让前后差异只反映被验证的改动",
        "若把失败和超时也放回统计，怎样验证原先的判断是否仍成立",
    ),
    (
        r"执行|验证|核对|检查|断言|预期|测试|验收",
        "验证",
        "只改变一个前置条件，怎样让预期行为和错误实现产生不同的结果",
        "哪条可复核记录可以把实际结果和事先写下的预期区分开",
    ),
)
_REVISION = re.compile(r"改口|更正|纠正|澄清|收回|修正|改为|并非|实际上|之前说|补充说明")
_ASSIGNMENT = re.compile(
    r"(?:本人|我)?(?:只|仅)(?:负责|参与|做|验收|测试|核对|核验|验证|复核|评审|回归)"
    r"|由同事|另一个人|分工|职责"
)
_UNCERTAIN = re.compile(r"计划|提议|建议|拟|待定|未确认|不清楚|待验证|暂未|未上线|尚未")
_PUBLIC_FALLBACK = (
    "只改动一个条件，怎样构造能区分两种处理结果的最小反例",
    "哪组输入与可观察结果可以证实这一步确实生效",
)


@dataclass(frozen=True, slots=True, repr=False)
class ProbeChoices:
    left: str
    right: str


def choices(records) -> ProbeChoices:
    """Compute two bounded public alternatives from one authorized snapshot."""
    if not records or len(records) > 3 or len({s.label for s in records}) != len(records):
        raise ValueError("Invalid focus set")
    if any(source_kind(s) for s in records) or any(
        separate_scopes(left.fact, right.fact)
        for i, left in enumerate(records)
        for right in records[i + 1 :]
    ):
        raise ValueError("Unrelated or typed material")
    last = records[-1]
    final = effective_fact(last.fact)
    rewrite = bool(_REVISION.search(last.fact))
    role = bool(denies_role(last.fact) or _ASSIGNMENT.search(last.fact))
    frames = [effective_fact(s.fact) for s in reversed(records)]
    candidates = []
    for frame in frames:
        for pat, topic, first, second in _PROBES:
            if re.search(pat, frame) and topic not in [v[0] for v in candidates]:
                candidates.append((topic, first, second))
    topic, one, two = candidates[0] if candidates else ("这个环节", *_PUBLIC_FALLBACK)
    # The latest operation may repeat a prior topic. Offer a different test
    # when the new statement introduces a distinct condition or outcome.
    if len(frames) > 1 and not role and not rewrite:
        earlier = [name for pat, name, *_ in _PROBES if re.search(pat, frames[1])]
        current = [name for pat, name, *_ in _PROBES if re.search(pat, final)]
        introduced = [v for v in candidates if v[0] in current and v[0] not in earlier]
        if introduced and topic in earlier:
            topic, one, two = introduced[0]
        elif current and earlier and topic == earlier[0]:
            one, two = (
                "怎样把新增条件单独去掉，核对哪一步的观察结果应该随之改变",
                "用什么反例可以推翻前一次判断，又能排除测试环境变化的影响",
            )
    if role:
        if re.search(r"验收|复核|核对|核验|测试|验证|评审|回归", final):
            return ProbeChoices(
                f"只看核验范围，针对{topic}，{one}？",
                f"针对{topic}，如何用一份验收记录分清核验结论和实际实现责任？",
            )
        return ProbeChoices(
            f"就{topic}而言，哪条交接记录能区分个人参与的步骤和其他人的工作？",
            f"如果只核实{topic}中的分工，哪项可复查的产物最能界定个人负责的边界？",
        )
    if last.ownership == "待确认" or _UNCERTAIN.search(final):
        return ProbeChoices(
            f"关于{topic}，哪条实际执行记录能确认设想是否已经生效？",
            f"若要区分{topic}的预期与实况，怎样设计一次有明确判据的核验？",
        )
    if len(records) == 1:
        return ProbeChoices(f"以{topic}为例，{one}？", f"聚焦{topic}，{two}？")
    if rewrite:
        return ProbeChoices(
            f"以这次更正为准，针对{topic}，怎样构造能区分新旧说法的对照？",
            f"按最新说明复核{topic}，{two}？",
        )
    if len(records) >= 3:
        return ProbeChoices(
            f"按补充条件核查{topic}，{two}？",
            f"要检验补充材料是否改变了对{topic}的判断，{one}？",
        )
    return ProbeChoices(f"结合补充条件复核{topic}，{one}？", f"从{topic}的实际行为看，{two}？")
