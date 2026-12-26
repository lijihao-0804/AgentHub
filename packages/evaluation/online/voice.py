"""Content-free C voice rollups over authorized, deduplicated terminal turns."""

import math
import re
import unicodedata
from collections.abc import Iterable

from packages.evaluation.metrics import MetricStatus, MetricValue, percentile
from packages.evaluation.voice_metrics import expert_handoff_ms

VERSION = "voice-online-v1"
_INTENTS = ("tech", "control", "social")


def continuity_metrics(turns: list[dict], sessions: int) -> dict[str, dict]:
    """Additional diagnostics only. Preserve the original online evaluator and its cohorts."""
    result = {}
    completed = [t["metrics"] for t in turns if t["status"] == "SUCCEEDED"]
    # CANCELLED also includes disconnects and revocations. Require explicit
    # cancellation and evidence of playback before attributing a barge-in.
    cancelled = [
        t["metrics"]
        for t in turns
        if t["status"] == "CANCELLED" and t["metrics"].get("failure_code") == "cancelled"
    ]
    interrupted = [
        m
        for m in cancelled
        if type(m.get("first_sound_ms")) is int and 0 <= m["first_sound_ms"] <= 120000
    ]
    silence = [
        m["local_silence_ms"]
        for m in interrupted
        if type(m.get("local_silence_ms")) is int and 0 <= m["local_silence_ms"] <= 5000
    ]

    def record(key, eligible, reason, values=(), rank=None):
        name = "voice_" + key
        value = percentile(values, rank) if rank is not None else None
        status = MetricStatus.AVAILABLE
        if not eligible:
            status, reason = MetricStatus.NOT_APPLICABLE, "no_eligible_observations"
        elif value is None:
            status = MetricStatus.NOT_AVAILABLE
        result[name] = MetricValue(
            name,
            status,
            value,
            len(values),
            reason=reason if value is None else None,
            evaluator_version="voice-continuity-v1",
            details={"eligible": eligible},
        ).to_dict()

    for rank in (50, 95):
        record(
            f"cancelled_first_sound_p{rank}_ms",
            len(cancelled),
            "client_playback_required",
            [m["first_sound_ms"] for m in interrupted],
            rank / 100,
        )
        record(
            f"interruption_p{rank}_ms",
            len(interrupted),
            "client_mute_required",
            silence,
            rank / 100,
        )
    record("first_useful_ms", len(completed), "useful_playback_annotation_required")
    record(
        "playout_gap_ms",
        sum(m.get("introduction") is True for m in completed),
        "client_segment_boundaries_required",
    )
    record("session_task_success_rate", sessions, "independent_task_outcome_required")
    record("text_voice_delta", len(turns), "paired_text_outcome_required")
    return result


def _number(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value < 1e12 and math.isfinite(value)


def summarize_voice(turns: list[dict], *, include_empty_v2: bool = False) -> dict[str, dict]:
    """Use observed denominators and expose coverage, never infer a missing grade.

    Dispatch describes the actual routed cohort. Only the public checks compare
    against independent labels. No transcript or caller-provided label is echoed.
    Legacy consumers expect exactly the original keys on an empty window.
    """
    result = {}
    rows = [(t["status"], t.get("metrics") or {}) for t in turns]
    all_metrics = [m for _, m in rows]
    completed = [m for s, m in rows if s == "SUCCEEDED"]
    tech = [m for m in all_metrics if m.get("intent") == "tech"]
    simple = [m for m in all_metrics if m.get("intent") in ("control", "social")]
    labeled = [m for m in all_metrics if m.get("reference_intent") in _INTENTS]
    public = [m for m in completed if m.get("reference_intent") == "tech"]

    def emit(
        key, eligible, n, value, *, passed=None, denominator=None, unavailable=None, **details
    ):
        name = "voice_" + key
        status = MetricStatus.AVAILABLE
        reason = None
        if unavailable or not eligible:
            status = MetricStatus.NOT_APPLICABLE
            reason = unavailable or "no_eligible_turns"
        elif value is None:
            status = MetricStatus.NOT_AVAILABLE
            reason = "insufficient_voice_evidence"
        result[name] = MetricValue(
            name,
            status,
            value,
            n,
            passed,
            (denominator or n) if passed is not None else None,
            reason=reason,
            evaluator_version=VERSION,
            details={"eligible": eligible, **details},
        ).to_dict()

    def rate(key: str, cohort: list, values: Iterable[object], *, full_cohort: bool = False):
        observed = [v for v in values if type(v) is bool]
        n = len(observed)
        passed = sum(observed)
        denominator = len(cohort) if full_cohort else n
        emit(
            key,
            len(cohort),
            n,
            passed / denominator if n else None,
            passed=passed if n else None,
            denominator=denominator,
        )

    rate("completion_rate", rows, (s == "SUCCEEDED" for s, _ in rows))
    rate("technical_dispatch_rate", tech, (m.get("expert_called") for m in tech))
    rate(
        "simple_bypass_rate",
        simple,
        (m["expert_called"] is False for m in simple if type(m.get("expert_called")) is bool),
    )
    # Include failed synthesis checks: a mismatch itself can terminate the turn.
    rate("script_match_rate", rows, (m.get("script_matched") for m in all_metrics))
    rate(
        "intent_accuracy",
        labeled,
        (m["intent"] == m["reference_intent"] for m in labeled if m.get("intent") in _INTENTS),
    )
    rate("fact_pass_rate", public, (m.get("fact_pass") for m in public))
    # Missing checks cannot raise the success rate. Show no score at all until
    # at least one turn was checked, and keep coverage separate from the target.
    project = [m for m in completed if m.get("interview_mode") == "project"]
    rate(
        "project_probe_rate",
        project,
        (m.get("project_probe_pass") for m in project),
        full_cohort=True,
    )
    rate(
        "retrieval_hit_rate",
        tech,
        (count > 0 for m in tech if type(count := m.get("evidence_count")) is int and count >= 0),
    )
    emit("technical_pass_rate", len(tech), 0, None, unavailable="independent_listening_required")

    def latency(field, cohort, ranks=(50, 95)):
        times = [m[field] for m in cohort if _number(m.get(field))]
        for rank in ranks:
            emit(f"{field[:-3]}_p{rank}_ms", len(cohort), len(times), percentile(times, rank / 100))

    latency("first_sound_ms", completed)
    latency("server_audio_ms", completed)
    latency(
        "local_silence_ms",
        [m for s, m in rows if s == "CANCELLED" or "local_silence_ms" in m],
        (50,),
    )

    costs = [
        t["estimated_cny"]
        for t in turns
        if (t.get("metrics") or {}).get("usage_complete") is True
        and _number(t.get("estimated_cny"))
    ]
    mean = math.fsum(costs) / len(costs) if costs and len(costs) == len(turns) else None
    emit("mean_estimated_cny", len(turns), len(costs), mean, currency="CNY", invoice=False)
    if not rows and not include_empty_v2:
        return result

    if rows:
        # A discarded opening still consumed a call and may have timing evidence.
        # V3 introductions also have conclusion audio, without any foreground call.
        called = [m for m in completed if m.get("foreground_called") is True]
        introduced = [m for m in completed if m.get("introduction") is True]
        rate("foreground_use_rate", called, (m.get("foreground_used") for m in called))
        latency("foreground_first_token_ms", called)
        latency("foreground_ready_ms", called)
        latency("expert_audio_ms", introduced)
        spans = [span for m in introduced if (span := expert_handoff_ms(m)) is not None]
        for rank in (50, 95):
            emit(
                f"expert_handoff_p{rank}_ms",
                len(introduced),
                len(spans),
                percentile(spans, rank / 100),
                start="server_audio_ms",
                stop="expert_audio_ms",
            )

        # A server mark is relative to the end of the drained ASR input. The
        # client and server commit clocks are independent; compare durations
        # only, on the same turn. The residual also includes relay and playout.
        for label, start, stop in (
            ("recognition", None, "asr_final_ms"),
            ("phrase_wait", "asr_final_ms", "first_phrase_ms"),
            ("speaker_wait", "first_phrase_ms", "tts_begin_ms"),
            ("synthesis", "tts_begin_ms", "tts_first_audio_ms"),
            ("relay_playout", "server_audio_ms", "first_sound_ms"),
        ):
            values = []
            for m in completed:
                a = m.get(start) if start else 0
                b = m.get(stop)
                if not (_number(a) and _number(b) and a <= b <= 120000):
                    continue
                if stop == "first_sound_ms" and type(b) is not int:
                    continue
                values.append(round(b - a, 3))
            for rank in (50, 95):
                emit(
                    f"{label}_p{rank}_ms",
                    len(completed),
                    len(values),
                    percentile(values, rank / 100),
                )

    # Keep client measurements on the same turn and within the bounds of
    # VoiceLedger's wire projection. Never add two independently ranked p95s.
    endpoint = [
        m for m in completed if type(m.get("endpoint_ms")) is int and 0 <= m["endpoint_ms"] <= 10000
    ]
    combined = [
        m["endpoint_ms"] + m["first_sound_ms"]
        for m in endpoint
        if type(m.get("first_sound_ms")) is int and 0 <= m["first_sound_ms"] <= 120000
    ]
    for key, values in (("endpoint", [m["endpoint_ms"] for m in endpoint]), ("combined", combined)):
        for rank in (50, 95):
            emit(f"{key}_p{rank}_ms", len(completed), len(values), percentile(values, rank / 100))

    # A successful response with an unsolicited mute is not a barge-in.
    cancelled = [m for status, m in rows if status == "CANCELLED"]
    silence = [
        m["local_silence_ms"]
        for m in cancelled
        if type(m.get("local_silence_ms")) is int and 0 <= m["local_silence_ms"] <= 5000
    ]
    emit("local_silence_p95_ms", len(cancelled), len(silence), percentile(silence, 0.95))

    probes = [
        m
        for m in completed
        if m.get("interview_mode") in ("interview", "project")
        and m.get("practice_finished") is not True
    ]
    # The matcher emits positive links but can abstain. Report established
    # links / all probes; sample_count counts only actual verdicts. For other
    # checks an absent verdict must not silently count as a negative.
    for signal in ("relevant", "repeat", "depth", "practical"):
        field = "coaching_" + signal
        rate(
            field + "_rate",
            probes,
            (m.get(field) for m in probes),
            full_cohort=signal == "relevant",
        )

    # The fact guard runs on ordinary direct answers only. Neither an
    # interviewer question nor a practice review can establish correctness.
    direct = [
        m
        for m in completed
        if m.get("intent") == "tech"
        and m.get("interview_mode") in (None, "answer")
        and "practice_finished" not in m
    ]
    rate("fact_corrected_rate", direct, (m.get("fact_corrected") for m in direct))
    rate("usage_complete_rate", rows, (m.get("usage_complete") for m in all_metrics))
    return result


# Project-mode rubric. Check the interviewer turn only, never infer whether
# the candidate's assertions are true or whether a project actually exists.
_ASK = re.compile(
    r"为什么|为何|凭什么|什么|如何|怎么(?:样)?|怎样|哪(?:个|些|条|项|种|一步|部分|里|段|点|次|一)?"
    r"|多少|几(?:次|个|倍|秒|条|毫秒)|是否|有没有|能否|能不能|可否|可不可以"
)
_EVIDENCE = re.compile(
    r"证据|依据|日志|监控|链路|埋点|调用栈|火焰图|快照|告警|压测|基准|基线|对照|指标"
    r"|耗时|时延|延迟|吞吐|成功率|失败率|错误率|命中率|可用性|准确率|召回率"
    r"|p(?:50|90|95|99)|qps|tps|trace|profile|测试用例|实验|数据来源"
)
_VERIFY = re.compile(
    r"验证|证明|确认|判断|排查|排除|定位|复现|衡量|量化|评估|测量|测出|统计|采集"
    r"|采样|计算|观测|对比|比较|发现|确定|说明|区分|归因|回放|复核|追踪"
)
_DECISION = re.compile(r"选择|选用|选型|采用|取舍|权衡|放弃|改用|而不是|替代|代价|约束|折中")
_OWNERSHIP = re.compile(
    r"你(?:本人|自己|个人|亲自|独立|具体|实际|主要|在.{1,16}中)?(?:负责|实现|主导|完成|修改|设计|贡献|做了|承担)"
    r"|你(?:当时)?(?:在.{1,30}(?:中|里|上))?[,，]?(?:具体|主要|亲自|独立)?(?:负责|主导|承担)"
    r"|你(?:本人|个人|自己)的(?:具体)?贡献|由你(?:本人|亲自|独立)?(?:负责|完成|实现)"
)
_TOPIC = re.compile(
    r"缓存|数据库|索引|慢查询|队列|锁|订单|支付|库存|秒杀|接口|服务|检索|召回|排序|模型"
    r"|部署|故障|超时|瓶颈|性能|优化|并发|架构|限流|降级|一致性|提速|改造|上线|改动"
)
_CLAIM = re.compile(
    r"(?:翻倍|翻番|减半|零故障|零宕机)|"
    r"(?:降低|下降|提高|提升|减少|增加|缩短|达到|节省|下降到|优化到|从|到|至)?(?:了)?"
    r"(?:百分之[零一二两三四五六七八九十百千万点\d]+|"
    r"(?:\d+(?:\.\d+)?|[零一二两三四五六七八九十百千万点]+)"
    r"(?:个百分点|%|毫秒|秒|分钟|小时|倍|成|万|亿|ms|qps|tps|gb|mb|s)"
    r"|\d+(?:\.\d+)?)"
)
_MEASURE = re.compile(
    r"吞吐量?|命中率|响应时间|耗时|延迟|时延|可用性|准确率|召回率|错误率|失败率|成功率|成本|qps|tps|p(?:50|90|95|99)"
)


def _claims(text: str) -> set[tuple[str, str]]:
    # A percentile label is a metric, not an asserted measurement. Pair each
    # asserted value with its nearest preceding metric in the same clause.
    claims = set()
    for clause in re.split(r"[,。;!?]", text):
        measure = ""
        for token in re.finditer(rf"(?P<metric>{_MEASURE.pattern})|{_CLAIM.pattern}", clause):
            if token.lastgroup == "metric":
                measure = token.group()
            else:
                claims.add((measure, token.group()))
    return claims


def _project_text(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).lower())


_COMPARISON = re.compile(
    r"(?<![不未非没])(?:大于等于|小于等于|超过|不足|至少|至多|最多|大于|小于|低于|高于|达到)"
    r"(?:阈值|\d+(?:\.\d+)?(?:/\d+)?(?:毫秒|秒|分钟|小时|天|%)?)"
)


def _opening_test(source: str, body: str) -> bool:
    """Check the question against evidence, without consulting a generated key or draft."""
    if not _VERIFY.search(body) or re.search(
        r"你|负责|主导|上线|发布|已经|实测|证明了|已完成|必然|一定", body
    ):
        return False
    bounds = _COMPARISON.findall(body)
    if bounds:
        # An abstract threshold can replace a literal. Preserve the direction
        # and inclusivity of each comparison, and check any stated unit.
        observed = _COMPARISON.findall(source)
        for bound in bounds:
            match = next(
                (
                    item
                    for item in observed
                    if item == bound or re.sub(r"\d.*", "阈值", item) == bound
                ),
                None,
            )
            if not match:
                return False
            observed.remove(match)
        return bool(
            not observed
            and re.search(r"等于|临界|边界|恰好", body)
            and re.search(r"输入|用例|反例|对照|样本", body)
        )
    # Require two distinct objects and their common attribute from
    # one clause. A shared topic alone cannot establish a comparison.
    if not re.search(r"区分|比较|对比", body):
        return False
    for clause in re.split(r"[,。;!?]", source):
        parts = re.split(r"不同|独立", clause.rsplit(":", 1)[-1])
        if len(parts) != 2:
            continue
        attribute = parts[1].removeprefix("的")
        objects = re.split(r"与|和|及|、", re.sub(r"(?:使用|采用|对应|按|用)$", "", parts[0]))
        if (
            len(objects) == len(set(objects)) == 2
            and all(len(term) >= 2 and term in body for term in (*objects, attribute))
            and re.search(r"核对|检验|查验|验证|对照|反例", body)
        ):
            return True
    return False


def _single_probe(source: str, probe: str, *, opening: bool = False) -> bool:
    # At most a neutral acknowledgment before the one question. Do not let
    # a declarative invented result pass as a preamble to a valid question.
    probe = re.sub(r"^(?:好的|明白了|了解了|谢谢)[,。!]", "", probe)
    if not probe.endswith("?") or re.search(r"[?。!;；]|(?<!\d)\.|\.(?!\d)", probe[:-1]):
        return False
    body = probe[:-1]
    # A subordinate yes/no object of a verification verb is not a second
    # request. Keep the independent interrogative and all multi-ask vetoes.
    syntax = body
    if opening and re.search(r"区分|比较|对比", body):
        syntax = re.sub(r"并(?:核对|查验|检验|验证)是否", "并核验", body, count=1)
    # A nested object in "如何判断哪些记录..." still has one operative question.
    asks = _ASK.findall(
        re.sub(
            r"(如何|怎么|怎样)(判断|确认|验证|区分|识别|决定)(哪些|哪个|哪条|是否|有没有)",
            r"\1\2",
            syntax,
        )
    )
    if len(asks) > 1 or (not asks and not body.endswith(("吗", "呢"))):
        return False
    if re.search(
        r"另外|其次|顺便|同时请|还有|再请|分别|以及|并(?:且)?(?:说明|解释|举例|给出|介绍)|[,、](?:再|请|你还)",
        body,
    ):
        return False
    if re.search(r"假设|假如|据说|我猜|编造|虚构|显然|肯定已经", body):
        return False
    # No new measurements, units, multipliers or named technologies. Compare
    # complete tokens so 20% cannot be supported by a mention of 120%.
    claims = _claims(body)
    if claims and (
        claims - _claims(source) or re.search(r"没有|未能|并未|不曾|假设|目标是", source)
    ):
        return False
    names = set(re.findall(r"[a-z][a-z0-9]*", body))
    allowed = {"qps", "tps", "p50", "p90", "p95", "p99", "trace", "profile", "ms", "s"}
    if names - allowed - set(re.findall(r"[a-z][a-z0-9]*", source)):
        return False
    # Reject unrelated technical premises. General requests for evidence or
    # individual responsibility may refer back to the preceding turn implicitly.
    topics = set(_TOPIC.findall(body))
    if topics and not any(topic in source for topic in topics):
        return False
    if opening and (_COMPARISON.search(body) or re.search(r"区分|比较|对比", body)):
        if topics - set(_TOPIC.findall(source)):
            return False
        return _opening_test(source, body)
    evidence = _EVIDENCE.search(body)
    if _OWNERSHIP.search(body):
        return bool(re.search(r"哪|代码|模块|改动|部分|职责|贡献|组件|功能|任务|方案", body))
    # A counterfactual should test a specific failure mode in the candidate's
    # mechanism, including domains outside the predefined technology names.
    if (
        re.search(r"如果|若|一旦|遇到", body)
        and re.search(r"怎么|如何|怎样", body)
        and re.search(r"处理|避免|保证|解决|应对|恢复|兜底|检测|发现", body)
    ):
        shared_phrase = any(
            token in source
            for token in re.findall(r"(?=([\u4e00-\u9fff]{4}))", body)
            if token not in ("如果出现", "这种情况", "怎么处理", "如何处理")
        )
        if shared_phrase:
            return True
    if _DECISION.search(body):
        return bool(
            re.search(r"为什么|为何|依据|约束|代价|取舍|权衡|考虑|标准", body)
            and (topics or names or re.search(r"方案|设计|技术|约束|代价|备选|方式|做法", body))
        )
    if evidence and re.search(r"哪|什么|多少|依据|请给出|举出|举例", body):
        return not re.search(r"什么是|是什么原理|什么叫", body)
    # Concrete edge cases must share a stated mechanism with the candidate.
    shared = set(re.findall(r"去重|补传|重放|重试|断网|分桶|幂等|回滚|回源|缓存|限流|并发", source))
    if any(term in body for term in shared) and re.search(
        r"同一.{0,4}事务|原子|一致|确认|判断|验证|失效|失败|超时|遗漏|丢失|重复|冲突|边界", body
    ):
        return True
    return bool(
        _VERIFY.search(body)
        and (
            evidence
            or topics
            or re.search(r"效果|收益|结果|根因|原因|问题|有效|改善|改进|变化", body)
        )
    )


def project_check(
    question: str, answer: str, *, opening_fact: str | None = None
) -> dict[str, bool]:
    """Caller selects project mode. Return a structural check without content."""
    if not isinstance(question, str) or not isinstance(answer, str) or not question.strip():
        return {}
    if not answer.strip() or len(question) > 8192:
        return {}
    if opening_fact is not None:
        if (
            not isinstance(opening_fact, str)
            or not opening_fact.strip()
            or len(opening_fact) > 8192
        ):
            return {}
        question = opening_fact
    return {
        "project_probe_pass": len(answer) <= 240
        and _single_probe(
            _project_text(question), _project_text(answer), opening=opening_fact is not None
        )
    }


# A public prompt selects a proposition and an explicit counterclaim. Unknown
# wording (including extra claims) supplies no grade in either direction.
_CONTROL = {
    "换个问题",
    "换一个问题",
    "换个题目",
    "换一题",
    "下一道题",
    "跳过这一题",
    "等一下",
    "等一等",
    "重复一下问题",
    "再说一遍问题",
    "说慢点",
    "给个提示",
    "暂停",
    "暂停一下",
    "下一题",
    "换一道题",
    "再说一遍",
    "重复一下",
    "说慢一点",
    "给我一个提示",
    "继续",
}
_SOCIAL = {
    "你好",
    "您好",
    "你好呀",
    "面试官你好",
    "谢谢",
    "谢谢你",
    "再见",
    "早上好",
    "能听到我吗",
    "你好啊",
    "你能听到我说话吗",
    "你好能听见吗",
    "辛苦了",
    "下午好",
    "晚上好",
}
_EXPLAIN = r"(?:详细|简单|简要)?(?:介绍|解释|讲解|说说|讲讲|描述)(?:一下)?"
_CONDITIONS = (
    r"(?:死锁的?(?:(?:四|4)个?)?必要条件(?:是|包括|有)?)?"
    r"(?=.*互斥)(?=.*请求)(?=.*不可)(?=.*等待)"
    r"(?:(?:和|以及)?(?:互斥|请求(?:与|和|并)保持|不可(?:剥夺|抢占)|(?:循环|环路)等待)(?:条件)?){4}"
)
_LEVEL = r"(?:二叉树的?)?层序遍历"
_QUEUE = r"(?:通常|一般)?(?:使用|用|采用)(?:先进先出的?)?队列(?:来?实现)?"
_BFS = r"(?:广度优先搜索|广度优先遍历|bfs)"
_ORDER = (
    r"(?:从根(?:节|结)点开始)?(?:从上到下|自上而下|自顶向下)?"
    r"(?:逐层|按层|一层一层地?)(?:访问|遍历)(?:二叉树的?|所有|各个)?(?:节点|结点)?"
    r"(?:同一?层(?:内)?(?:按|按照)?(?:从左到右|自左向右)(?:访问|遍历)?(?:节点|结点)?)?"
)
_STEPS = (
    r"先(?:将|把)根节点入队每次(?:取出队首节点|从队首取出一个节点)(?:并访问)?"
    r"(?:再|然后)?(?:将|把)其非空左右子节点依次入队(?:直到队列为空)?"
)
_RULES = (
    (
        rf"什么(?:是|叫|叫做)死锁|死锁(?:是什么|是什么意思)|{_EXPLAIN}死锁(?:的概念)?",
        r"(?:死锁(?:是指|指的是|就是|指|是))?(?:两个或多个|多个|两个及以上|两个|两个以上)"
        r"(?:进程|线程|进程或线程|线程或进程)(?:因|因为|由于)?(?:各自持有资源)?"
        r"(?:(?:相互|互相|循环)等待(?:对方|彼此|其他进程|其他线程)(?:所)?(?:持有|占有|释放)的?(?:资源|锁)"
        r"|都在等待对方释放资源)(?:形成循环等待)?"
        r"(?:从而|导致|使得|因此|而|结果)?(?:它们|大家|所有进程|所有线程)?(?:都|均|谁也)?"
        r"(?:无法|不能)(?:继续向前|继续|向前)?(?:执行|推进|运行|进行)(?:的(?:状态|现象|局面))?"
        rf"(?:(?:其|它的)?{_CONDITIONS})?",
        r"死锁(?:是指|就是|是)?(?:一个线程等待一会儿|暂时阻塞|普通的阻塞|活锁|饥饿)"
        r"|死锁(?:并)?(?:不需要|不要求|没有)循环等待|死锁(?:一定|总是|会)自动解除",
    ),
    (
        rf"{_EXPLAIN}{_LEVEL}|什么是{_LEVEL}|{_LEVEL}(?:是什么|怎么实现|如何实现|怎么做)|如何实现{_LEVEL}",
        rf"(?:{_LEVEL}(?:是指|就是|是|指)?)?"
        rf"(?:(?:一种)?{_BFS}{_ORDER}(?:{_QUEUE}(?:{_STEPS})?)?"
        rf"|{_ORDER}(?:{_QUEUE}(?:{_STEPS})?|(?:即|属于|也叫|也称为){_BFS})"
        rf"|{_QUEUE}{_STEPS})"
        r"(?:时间复杂度(?:为|是)?o\(n\)(?:最坏空间复杂度(?:为|是)?o\(n\))?)?",
        rf"(?:{_LEVEL}(?:是|就是|采用|使用)?)?(?:深度优先遍历|深度优先搜索|dfs|先序遍历|中序遍历)"
        r"|(?:层序遍历)?(?:用|使用)?(?:后进先出的栈|队列后进先出)|层序遍历从叶子节点开始",
    ),
    (
        r"(?:二分查找|二分搜索)(?:的)?(?:前提(?:条件)?和(?:最坏)?时间复杂度|时间复杂度和前提条件)(?:是什么|是多少)?",
        r"(?:二分查找|二分搜索)?(?:的)?(?:前提是|要求|需要)(?:数组|序列|数据)(?:是|已)?有序"
        r"(?:最坏)?时间复杂度(?:是|为)?(?:o\(logn\)|对数级(?:别)?)",
        r"(?:二分查找)?(?:要求)?数组无序(?:时间复杂度为o\(logn\))?|二分查找不要求有序",
    ),
    (
        r"(?:产生)?死锁的?(?:(?:四|4)个?)?必要条件(?:是什么|有哪些)?",
        _CONDITIONS,
        r"互斥请求(?:与|和|并)保持可(?:剥夺|抢占)循环等待|死锁不需要循环等待",
    ),
    (
        rf"(?:{_EXPLAIN})?栈和队列的?(?:区别|出入顺序)(?:是什么)?|栈和队列有什么区别",
        r"栈(?:是|遵循|采用)?(?:后进先出|先进后出|lifo)(?:而)?(?:普通)?队列(?:是|遵循|采用)?(?:先进先出|fifo)",
        r"栈(?:是)?先进先出(?:队列后进先出)?|队列(?:是)?后进先出",
    ),
    (
        r"(?:二叉树的?)?层序遍历(?:用|使用)什么数据结构(?:为什么)?",
        r"(?:二叉树的?)?(?:层序遍历)?(?:通常|一般)?(?:使用|用|采用)?(?:先进先出的?队列|队列"
        r"(?:因为|利用|依靠)?(?:队列的?|它的?|其)?(?:具有|是|遵循)?先进先出(?:的?(?:特性|原则))?"
        r"(?:按层访问节点)?)",
        r"(?:用队列因为)?队列后进先出|使用后进先出的栈",
    ),
    (
        rf"(?:{_EXPLAIN})?tcp(?:的)?(?:三|3)次握手(?:的)?(?:(?:过程|顺序|步骤)(?:是什么)?)?|tcp如何(?:进行)?三次握手",
        r"(?:第一次(?:握手)?)?客户端(?:向服务端)?发送syn(?:第二次(?:握手)?)?"
        r"(?:服务端|服务器)(?:回复|返回|发送)syn(?:\+|和|-)?ack(?:第三次(?:握手)?)?"
        r"客户端(?:再|最后)?(?:回复|返回|发送)ack",
        r"客户端发送syn客户端发送syn\+ack服务端发送ack|服务端先发送syn",
    ),
    (
        r"(?:java中)?volatile(?:能(?:否|不能)保证原子性|能保证原子性吗)",
        r"(?:不能)?(?:java中)?volatile(?:可以|能)?保证(?:变量的?|内存)?可见性"
        r"(?:但|但是|却)?(?:不能|不)保证(?:i\+\+|自增(?:操作)?|复合操作)的?原子性",
        r"volatile(?:保证可见性也)?(?:能|可以)?保证(?:复合操作|i\+\+|自增)的?原子性",
    ),
    (
        r"(?:无向完全图|完全无向图)有n个(?:顶点|节点)有多少条边|n个(?:顶点|节点)的无向完全图有多少条边",
        r"(?:每对(?:不同)?(?:顶点|节点)(?:之间)?(?:恰好|只有|有)?一条边)"
        r"(?:所以|因此)?(?:总共|一共)?(?:边数为|有)?(?:n\*?\(n-1\)/2|n乘以?括号n减一括号除以二)(?:条边)?",
        r"(?:每对顶点之间只有一条边因此)?边数为n\(n-1\)",
    ),
    (
        rf"(?:{_EXPLAIN})?lru和lfu(?:有什么区别|的区别(?:是什么)?)",
        r"lru(?:优先)?淘汰(?:最近最久未使用|最久未(?:被)?(?:使用|访问))的?(?:数据|元素|项|缓存项)?"
        r"(?:而)?lfu(?:优先)?淘汰(?:访问次数最少|使用频率最低|使用次数最少)的?(?:数据|元素|项|缓存项)?",
        r"lru淘汰使用次数最少的项(?:lfu淘汰最久未使用的项)?",
    ),
)


def _normalized(text: str) -> str:
    return re.sub(r"[\s,、。:;]+", "", unicodedata.normalize("NFKC", text).lower())


def reference_check(transcript: str, answer: str) -> dict[str, str | bool]:
    """Transient public-rule labels only. An absent answer has no fact verdict."""
    if not isinstance(transcript, str) or len(transcript) > 128:
        return {}
    question = _normalized(transcript).rstrip(".!?").removeprefix("请问").removeprefix("请")
    command = re.sub(r"^(?:等一下|等一等|稍等一下|暂停一下)(?:请|麻烦)?", "", question)
    if question in _CONTROL or command in _CONTROL:
        return {"reference_intent": "control"}
    if question in _SOCIAL:
        return {"reference_intent": "social"}
    for prompt, required, contradiction in _RULES:
        if re.fullmatch(prompt, question):
            result: dict[str, str | bool] = {"reference_intent": "tech"}
            if not isinstance(answer, str) or len(answer) > 320:
                return result
            script = _normalized(answer).rstrip(".!")
            if re.fullmatch(required, script):
                result["fact_pass"] = True
            elif re.fullmatch(rf"(?:{required})?(?:{contradiction})", script) or (
                script.startswith("并非") and re.fullmatch(required, script[2:])
            ):
                result["fact_pass"] = False
            return result
    return {}
