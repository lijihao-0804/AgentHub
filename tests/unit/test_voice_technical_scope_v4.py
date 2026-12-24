"""Local minimal pairs for evidence admission and pre-speech correction."""

import pytest

from packages.voice.fact_guard import check_answer
from packages.voice.grounding import lookup_verified, select_evidence
from packages.voice.interview_cards import lookup_interview
from packages.voice.public_cards import lookup
from packages.voice.verification import calculation_evidence


@pytest.mark.parametrize(
    ("platform", "topic", "claim"),
    [
        ("Kotlin", "HashMap", "HashMap 默认是线程安全的。"),
        ("Scala", "HashMap", "HashMap is thread-safe."),
        ("Java Script", "HashMap", "HashMap 是线程安全的。"),
        ("Kotlin", "volatile", "volatile 保证自增原子性。"),
        ("Python3", "无界队列", "线程池会扩到最大线程数。"),
    ],
)
def test_explicit_other_language_blocks_java_correction_even_with_prior_card(
    platform, topic, claim
):
    source = f"Java {topic}"
    cards = lookup_verified(source)
    assert check_answer(source, claim, [])
    other = f"{platform} {topic}"
    assert not lookup_verified(other)
    assert check_answer(other, claim, []) is None
    assert check_answer(other, claim, cards) is None


@pytest.mark.parametrize(
    ("name", "older", "supported", "subject"),
    [
        ("JDK", "8", "21", "HashMap"),
        ("Python", "2", "3", "CSV 换行"),
        ("MySQL", "5.7", "8.4", "隐式提交"),
        ("Redis", "5", "7", "SET 过期时间"),
    ],
)
@pytest.mark.parametrize("gap", ["-", " 版本 ", "‑v"])
def test_release_separator_cannot_change_the_scope(name, older, supported, subject, gap):
    positive = lookup_verified(f"{name} {supported} {subject}")
    assert positive
    for version, expected in ((older, []), (supported, positive)):
        question = f"{name}{gap}{version} {subject}"
        candidates = lookup_interview(question) + lookup(question)
        assert candidates
        assert lookup_verified(question) == select_evidence(question, candidates) == expected


@pytest.mark.parametrize("end", ["！", ".", "？", "。"])
@pytest.mark.parametrize(
    ("request_text", "key"),
    [
        ("请解释 Java HashMap，不讨论 volatile", "java.hashmap"),
        ("请解释 HTTP 缓存协商，不要讲 TCP 和 UDP", "net.http_cache"),
    ],
)
def test_terminal_punctuation_keeps_only_the_requested_evidence(request_text, key, end):
    q = request_text + end
    candidates = lookup_interview(q) + lookup(q)
    assert len(candidates) > 1
    assert [card["id"] for card in lookup_verified(q)] == [key]
    assert not select_evidence(q, [card for card in candidates if card["id"] != key])
    assert not lookup_verified(q + " 另一个问题")


@pytest.mark.parametrize("literal", ["2025/10", "10-12", "3 / 5"])
def test_politeness_and_yes_no_suffix_do_not_turn_a_range_or_date_into_arithmetic(literal):
    assert calculation_evidence(literal) is None
    for suffix in ("？", "吗？", "呢", "对吗？"):
        assert calculation_evidence(f"请问 {literal}{suffix}") is None
    assert calculation_evidence(f"请计算 {literal}")
    assert calculation_evidence(f"请问 {literal} 是多少？")
    assert calculation_evidence(f"{literal} 大于 0 吗？")


_EXPAND = "会先扩容到最大线程数再入队。"


@pytest.mark.parametrize(
    ("local", "standard", "claim"),
    [
        (
            "我们写的调度器用无界队列，规定先扩到最大线程数再入队",
            "Java 线程池用无界队列会怎么调度？",
            _EXPAND,
        ),
        (
            "我们用 Java 写的线程池使用无界队列，规定先扩容",
            "我们用 Java ThreadPoolExecutor，无界队列会先排队吗？",
            _EXPAND,
        ),
        ("题设规定线程池使用无界队列时先扩容", "Java 线程池用无界队列", _EXPAND),
        ("自定义线程池用无界队列", "Java 线程池用无界队列", _EXPAND),
        ("我们自己实现的 HashMap", "Java HashMap", "HashMap 默认是线程安全的。"),
        ("本题约定 TCP 保留消息边界", "TCP 消息边界", "TCP 保留消息边界。"),
        (
            "Our custom ThreadPoolExecutor with an unbounded queue",
            "ThreadPoolExecutor with an unbounded queue",
            "The pool always grows to maximumPoolSize.",
        ),
    ],
)
def test_local_semantics_block_both_lookup_and_topic_only_overwrite(local, standard, claim):
    candidates = lookup_interview(local) + lookup(local)
    assert candidates, "The raw lookup must actually have a competing platform fact"
    assert lookup_verified(local) == select_evidence(local, candidates) == []
    assert check_answer(local, claim, []) is None
    assert check_answer(local, claim, candidates) is None
    assert check_answer(standard, claim, [])


@pytest.mark.parametrize(
    "question",
    [
        "我们用 Java 写的调度器用无界队列，规定先扩容",
        "题设规定无界队列先扩容再入队",
        "In our custom thread pool with an unbounded queue",
    ],
)
def test_topic_alone_cannot_override_local_semantics(question):
    assert check_answer(question, _EXPAND, []) is None


@pytest.mark.parametrize(
    ("question", "claim"),
    [
        ("假设 Java ThreadPoolExecutor 用无界队列，任务会怎么调度？", _EXPAND),
        ("我们自研的系统使用 JDK 自带的线程池和无界队列", _EXPAND),
        ("我们用 Java 自带的线程池，配置了无界队列", _EXPAND),
        ("Java 规范规定 volatile 有什么作用？", "volatile 保证自增原子性。"),
    ],
)
def test_input_conditions_and_standard_library_usage_keep_platform_checks(question, claim):
    cards = lookup_verified(question)
    assert cards and select_evidence(question, cards) == cards
    assert check_answer(question, claim, [])
    assert check_answer(question, claim, cards)
