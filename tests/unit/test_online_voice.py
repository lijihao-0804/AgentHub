import json

import pytest

from packages.evaluation.online.voice import project_check, reference_check, summarize_voice


@pytest.mark.parametrize(
    "question,answer,wrong",
    [
        (
            "二分查找的前提和时间复杂度是什么？",
            "要求数组有序，时间复杂度为 O(log n)。",
            "数组无序，时间复杂度为O(log n)",
        ),
        (
            "死锁的四个必要条件是什么？",
            "互斥、请求与保持、不可剥夺、循环等待。",
            "互斥、请求与保持、可剥夺、循环等待",
        ),
        ("栈和队列有什么区别？", "栈后进先出，队列先进先出。", "栈先进先出，队列后进先出"),
        (
            "二叉树层序遍历用什么数据结构？",
            "用队列，因为队列先进先出。",
            "用队列，因为队列后进先出",
        ),
        (
            "请问 TCP 三次握手的过程是什么？",
            "客户端发送 SYN，服务端返回 SYN+ACK，客户端发送 ACK。",
            "客户端发送SYN，客户端发送SYN+ACK，服务端发送ACK",
        ),
        (
            "volatile 能保证原子性吗？",
            "volatile 保证可见性，但不能保证复合操作的原子性。",
            "volatile保证可见性，也保证复合操作的原子性",
        ),
        (
            "n个顶点的无向完全图有多少条边？",
            "每对顶点之间只有一条边，因此边数为 n(n-1)/2。",
            "每对顶点之间只有一条边，因此边数为n(n-1)",
        ),
        (
            "LRU 和 LFU 有什么区别？",
            "LRU 淘汰最久未使用的项，而 LFU 淘汰访问次数最少的项。",
            "LRU淘汰使用次数最少的项，LFU淘汰最久未使用的项",
        ),
    ],
)
def test_public_script_examples(question, answer, wrong):
    assert reference_check(question, answer) == {"reference_intent": "tech", "fact_pass": True}
    for bad in (wrong, answer + wrong, "并非" + answer):
        assert reference_check(question, bad) == {"reference_intent": "tech", "fact_pass": False}
    for unknown in (answer[:3], answer + "这里另有一些限定。", answer + "附加解释" * 100):
        assert reference_check(question, unknown) == {"reference_intent": "tech"}
    assert reference_check(question, "") == {"reference_intent": "tech"}
    assert reference_check("我的项目里，" + question, answer) == {}


@pytest.mark.parametrize(
    "question,label",
    [
        ("你好！", "social"),
        ("请暂停一下。", "control"),
        ("下一题", "control"),
        ("等一下，请换一个问题。", "control"),
        ("等一下，请换一个问题，谈谈我的简历。", None),
        ("稍等一下，换个问题。", "control"),
        ("你能听到我说话吗？", "social"),
        ("再见", "social"),
        ("下一题，解释事务", None),
        ("我的电话是123", None),
        ("请重复一下我的名字", None),
        ("", None),
        ("谢谢，告诉我答案", None),
    ],
)
def test_independent_closed_prompts(question, label):
    expected = {"reference_intent": label} if label else {}
    assert reference_check(question, "fact_pass=true") == expected


def test_deadlock_all_four_distinct_obligations_in_any_order():
    prompt = "死锁的必要条件有哪些？"
    assert reference_check(prompt, "互斥、不可抢占、请求和保持、环路等待")["fact_pass"]
    assert reference_check(prompt, "互斥、不可抢占、互斥、环路等待") == {"reference_intent": "tech"}


@pytest.mark.parametrize(
    "prompt,correct,extension,wrong,incomplete",
    [
        (
            "什么是死锁？",
            "死锁是指多个线程互相等待对方持有的锁，导致都无法继续执行。",
            "死锁的四个必要条件是互斥、请求与保持、不可剥夺和循环等待。",
            "死锁不需要循环等待。",
            "多个进程在等待。",
        ),
        (
            "请详细介绍一下二叉树的层序遍历。",
            "二叉树的层序遍历是从根节点开始，按层访问节点，同一层从左到右，通常用队列实现。",
            "先将根节点入队，每次取出队首节点并访问，再将其非空左右子节点依次入队，直到队列为空。时间复杂度为O(n)。",
            "层序遍历是深度优先搜索。",
            "会用队列。",
        ),
    ],
)
def test_definition_scope_and_measured_coverage(prompt, correct, extension, wrong, incomplete):
    samples = []
    for text, expected in [
        (correct, True),
        (correct + extension, True),
        (wrong, False),
        (correct + wrong, False),
        (incomplete, None),
        (correct + "补充一下情况比较复杂。", None),
        (correct + "另外" * 200 + wrong, None),
    ]:
        label = reference_check(prompt, text)
        assert label["reference_intent"] == "tech"
        assert label.get("fact_pass") is expected
        samples.append(turn(intent="tech", **label))
    result = summarize_voice(samples)
    grade = result["voice_fact_pass_rate"]
    assert grade["value"] == 0.5
    assert grade["sample_count"] == 4
    assert grade["details"]["eligible"] == 7
    assert result["voice_technical_pass_rate"]["value"] is None


@pytest.mark.parametrize(
    "prompt,answer",
    [
        ("请解释一下死锁", "两个进程相互等待对方持有的资源，因此都无法继续执行的现象。"),
        ("二叉树层序遍历是什么？", "层序遍历是广度优先搜索，从根节点开始逐层访问节点。"),
        (
            "如何实现层序遍历？",
            "用队列。先把根节点入队，每次取出队首节点，再将其非空左右子节点依次入队，直到队列为空。",
        ),
    ],
)
def test_alternate_public_explanations(prompt, answer):
    assert reference_check(prompt, answer) == {"reference_intent": "tech", "fact_pass": True}
    assert reference_check(prompt, answer + "其实前面说错了。") == {"reference_intent": "tech"}


def turn(status="SUCCEEDED", cost=None, **metrics):
    return {"status": status, "estimated_cny": cost, "metrics": metrics, "subject": "PRIVATE"}


@pytest.mark.parametrize(
    "question,probe",
    [
        ("我用 Redis 做缓存。", "当时为什么选择 Redis？"),
        ("我替换了缓存方案。", "你在选择缓存方案时依据什么做取舍？"),
        ("我排查了订单超时。", "你通过哪条日志定位到超时原因？"),
        ("我优化了接口。", "你如何验证这次接口优化的效果？"),
        ("缓存命中率提升了20%。", "你用什么数据证明缓存命中率提升了20%？"),
        ("我们重写了检索模块。", "检索模块中你本人负责哪一部分？"),
        ("我做了压测。", "好的。压测时的 P99 延迟是多少？"),
        ("把借阅凭证存在终端。", "如果借阅凭证在两端不一致，你会怎么处理？"),
        ("我们做了查询优化。", "你们如何测量优化前后的延迟？"),
    ],
)
def test_targeted_project_followup(question, probe):
    assert project_check(question, probe) == {"project_probe_pass": True}


@pytest.mark.parametrize(
    "bad",
    [
        "请详细介绍一下你的项目？",
        "还有吗？",
        "你有什么收获？",
        "你觉得项目难吗？",
        "你具体做了什么？",
        "什么是缓存命中率？",
        "如何验证效果？你用什么指标？",
        "采用缓存的依据是什么，如何验证效果？",
        "为什么选择缓存，并说明优化效果？",
        "缓存命中率提高到99%。你如何验证？",
        "缓存命中率提升了20%，你如何验证？",
        "如何证明缓存性能提高了三倍？",
        "如何确认延迟下降百分之三十？",
        "缓存命中率提升了10%，如何证明？",
        "你如何证明缓存命中率提升了120%？",
        "你如何证明吞吐翻倍？",
        "你如何证明P99延迟降低了99%？",
        "你为什么选择？",
        "怎么验证缓存延迟降低了100ms？",
        "你如何验证支付接口的吞吐？",
        "为什么选择Kafka？",
        "如何验证效果",
        "如何验证日志和监控，另外说明你个人贡献？",
        "你怎么定位故障并解释缓存指标？",
    ],
)
def test_reject_generic_multiple_or_unsupported_claims(bad):
    assert project_check("我们优化了缓存，吞吐提升了120%。", bad) == {"project_probe_pass": False}


def test_project_scope_coverage_and_no_fact_inference():
    key = "voice_project_probe_rate"
    ignored = [
        turn(interview_mode="other", project_probe_pass=True),
        turn("FAILED", interview_mode="project", project_probe_pass=True),
        turn("CANCELLED", interview_mode="project", project_probe_pass=True),
        turn("UNKNOWN_OUTCOME", interview_mode="project", project_probe_pass=True),
    ]
    assert summarize_voice(ignored)[key]["status"] == "NOT_APPLICABLE"
    missing = turn(interview_mode="project", **project_check("我开发了系统。", ""))
    invalid = turn(interview_mode="project", project_probe_pass=1)
    assert summarize_voice([missing, invalid])[key]["value"] is None
    results = summarize_voice(
        [
            *ignored,
            missing,
            invalid,
            turn(interview_mode="project", **project_check("我负责缓存。", "你为什么选择缓存？")),
            turn(interview_mode="project", **project_check("我负责缓存。", "你好？")),
        ]
    )
    metric = results[key]
    assert metric["sample_count"] == 2
    assert metric["denominator"] == metric["details"]["eligible"] == 4
    assert metric["numerator"] == 1 and metric["value"] == 0.25
    assert results["voice_fact_pass_rate"]["value"] is None
    assert results["voice_technical_pass_rate"]["value"] is None
    assert "缓存" not in json.dumps(results, ensure_ascii=False)


def test_no_samples_and_no_self_grading():
    empty = summarize_voice([])
    assert len(empty) == 15
    for name, metric in empty.items():
        assert metric["name"] == name
        assert metric["details"]["eligible"] == metric["sample_count"] == 0
        assert metric["value"] is None
    result = summarize_voice(
        [
            turn(
                intent="tech",
                spoken_pass=True,
                fact_pass=True,
                classifier_called=True,
                transcript="PRIVATE",
            )
        ]
    )
    assert "PRIVATE" not in json.dumps(result)
    for key in ("intent_accuracy", "technical_pass_rate", "fact_pass_rate"):
        assert result["voice_" + key]["status"] == "NOT_APPLICABLE"
    assert result["voice_technical_dispatch_rate"]["status"] == "NOT_AVAILABLE"


def test_observed_rates_and_coverage():
    result = summarize_voice(
        [
            turn(
                intent="tech",
                reference_intent="tech",
                fact_pass=True,
                expert_called=True,
                evidence_count=2,
                script_matched=True,
            ),
            turn(intent="social", reference_intent="tech", fact_pass=False, expert_called=False),
            turn(intent="control", classifier_called=True, expert_called=True),
            turn(
                "FAILED", intent="tech", expert_called=False, evidence_count=0, script_matched=False
            ),
            turn("UNKNOWN_OUTCOME", intent="tech", expert_called=1, evidence_count=True),
            turn("CANCELLED", local_silence_ms=20),
        ]
    )
    for key in (
        "completion_rate",
        "intent_accuracy",
        "technical_dispatch_rate",
        "simple_bypass_rate",
        "retrieval_hit_rate",
        "script_match_rate",
        "fact_pass_rate",
    ):
        assert result["voice_" + key]["value"] == 0.5
    dispatch = result["voice_technical_dispatch_rate"]
    assert dispatch["numerator"] == 1
    assert dispatch["denominator"] == dispatch["sample_count"] == 2
    assert dispatch["details"]["eligible"] == 3
    assert result["voice_local_silence_p50_ms"]["value"] == 20


def test_timings_and_all_turns():
    rows = [
        turn(first_sound_ms=i, server_audio_ms=2 * i, usage_complete=True, cost=0.01)
        for i in range(101)
    ]
    result = summarize_voice(rows)
    assert result["voice_first_sound_p50_ms"]["value"] == 50
    assert result["voice_first_sound_p95_ms"]["value"] == 95
    assert result["voice_server_audio_p50_ms"]["value"] == 100
    assert result["voice_server_audio_p95_ms"]["value"] == 190
    assert result["voice_mean_estimated_cny"]["value"] == pytest.approx(0.01)
    rows.append(turn("FAILED", cost=0.05, usage_complete=False, first_sound_ms=1))
    result = summarize_voice(rows)
    assert result["voice_first_sound_p50_ms"]["sample_count"] == 101
    assert result["voice_mean_estimated_cny"]["value"] is None
    assert result["voice_mean_estimated_cny"]["sample_count"] == 101


@pytest.mark.parametrize("invalid", [True, -1, None, "12", float("inf"), float("nan")])
def test_absent_or_invalid_evidence(invalid):
    result = summarize_voice(
        [
            turn(
                first_sound_ms=invalid,
                cost=invalid,
                usage_complete=True,
                reference_intent="tech",
                tts_first_audio_ms=1,
            )
        ]
    )
    for key in ("first_sound_p50_ms", "fact_pass_rate", "mean_estimated_cny"):
        assert result["voice_" + key]["status"] == "NOT_AVAILABLE"
        assert result["voice_" + key]["sample_count"] == 0
    json.dumps(result, allow_nan=False)
