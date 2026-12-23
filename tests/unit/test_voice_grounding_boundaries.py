"""Scope checks on actual frozen hits, for both shared evidence entry points."""

import pytest

from packages.voice.grounding import lookup_verified, select_evidence
from packages.voice.interview_cards import lookup_interview
from packages.voice.public_cards import lookup


@pytest.mark.parametrize(
    "question",
    [
        "Redis volatile-lru",
        "volatile-ttl",
        "allkeys-lfu",
        "Redis HashMap",
        "MySQL MyISAM 聚簇索引",
        "MyISAM MVCC",
        "MySQL 的 KEEPTTL",
        "Kafka 消息可见性超时",
        "RabbitMQ 消息可见性超时",
        "Java Script 的 HashMap",
        "NodeJS 线程池",
        "Java ForkJoinPool 线程池",
        "Python 列表切片会修改原数组吗",
        "pandas 数组切片影响原数组吗",
        "Windows epoll",
        "macOS fork 写时复制",
        "TLS 三次握手",
        "HTTP/1.1 多路复用",
        "HTTP 一点一 多路复用",
        "HTTP/3 WebSocket",
        "HTTP/3 和 HTTP/2 多路复用",
        "JDK8 HashMap",
        "JDK 1.8 的 HashMap",
        "J D K 八 的 HashMap",
        "Java 17 的 HashMap",
        "OpenJDK 21 和 JDK 7 的 HashMap",
        "Python2 CSV 换行",
        "MySQL 5.7 隐式提交",
        "MySQL 版本5.7 隐式提交",
        "Redis 5 SET 过期时间",
        "MCP 2024-11-05 工具错误",
        "MCP 2025-03-26 工具错误",
        "MCP 2025 年 3 月 工具错误",
        "vLLM V0 分块预填充",
        "SGLang 大模型前缀缓存",
        "只转述‘Java 线程池’",
        "他写的是 'Java HashMap'",
        "只转述 Java 线程池",
        "只引用 Java 线程池",
        "别提 Java 线程池",
        "Java 线程池除外",
        "我不是在问 Java 线程池",
        "不要再谈 Java 线程池",
        "排除 Java 线程池",
        "不涉及 Java 线程池",
        "Don't explain Java HashMap",
        "Do not explain Java HashMap",
    ],
)
def test_out_of_scope_real_hits_are_not_grounding(question):
    hits = lookup_interview(question) + lookup(question)
    assert hits
    assert lookup_verified(question) == []
    assert select_evidence(question, hits) == []


@pytest.mark.parametrize(
    ("question", "ids"),
    [
        ("Redis volatile-lru 淘汰", ["interview.redis_eviction"]),
        ("Redis 的 LFU 淘汰", ["interview.redis_eviction"]),
        ("Explain Java HashMap", ["java.hashmap"]),
        ("Explain 线程池", ["java.pool"]),
        ("Java volatile 不保证什么", ["java.volatile"]),
        ("OpenJDK 21 HashMap", ["java.hashmap"]),
        ("HashMap 8 个节点", ["java.hashmap"]),
        ("Python 3.11 的 CSV 换行", ["interview.python_csv"]),
        ("NumPy 数组切片会影响原数组吗", ["interview.array_view"]),
        ("MySQL8.4 隐式提交", ["interview.implicit_commit"]),
        ("Redis 7 SET 过期时间", ["interview.key_expiry"]),
        ("MCP 2025-06-18 工具错误", ["interview.mcp_errors"]),
        ("vLLM V1 分块预填充", ["interview.chunked_prefill"]),
        ("HTTP/1.1 WebSocket", ["net.websocket"]),
        ("HTTP/2 多路复用", ["net.http2"]),
        ("HTTP/2 和 HTTP/1.1 多路复用", ["net.http2"]),
        ("HTTP 304 缓存", ["interview.http_cache"]),
        ("Python 解释 TCP 三次握手", ["net.handshake"]),
        ("Linux epoll", ["os.epoll"]),
        ("SQS 可见性超时", ["interview.visibility_timeout"]),
        ("EXPLAIN ANALYZE", ["db.explain"]),
    ],
)
def test_matching_scope_preserves_the_relevant_cards(question, ids):
    hits = lookup_interview(question) + lookup(question)
    selected = lookup_verified(question)
    assert [c["id"] for c in selected] == ids
    assert select_evidence(question, hits) == selected


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("请解释 Java synchronized 的可重入性，不涉及 volatile", "java.monitor"),
        ("不要讲 TCP 和 UDP，只解释 HTTP 缓存协商", "net.http_cache"),
        ("不涉及 volatile，只解释 Java synchronized 的可重入性。", "java.monitor"),
        ("请解释 HTTP 缓存协商，不要讲 TCP 和 UDP。", "net.http_cache"),
        ("不讨论 volatile；请说明 Java HashMap。", "java.hashmap"),
        ("只介绍 Java volatile，不涉及 synchronized", "java.volatile"),
    ],
)
def test_independent_affirmative_clause_only(question, expected):
    hits = lookup_interview(question) + lookup(question)
    permitted = [c for c in hits if c["id"] == expected]
    assert len(permitted) == 1 and len(hits) > 1
    assert lookup_verified(question) == select_evidence(question, hits) == permitted
    assert select_evidence(question, [c for c in hits if c["id"] != expected]) == []


@pytest.mark.parametrize(
    "question",
    [
        "请解释 synchronized 的可重入性，不涉及 volatile",
        "请解释 Java synchronized，不涉及 C++ volatile",
        "请解释 Java synchronized，不涉及 synchronized",
        "请解释 Java synchronized 的内存可见性，不涉及 volatile",
        "请解释 Java synchronized 的线程池，不涉及 volatile",
        "请解释 Java synchronized，不涉及 volatile 和其他东西",
        "请解释 Java synchronized，不涉及 volatile 除外",
        "不要讲 TCP 和 UDP，只解释它的 HTTP 缓存协商",
        "不要讲 TCP 和 UDP，只解释 HTTP 缓存协商和 TCP",
        "不要讲 TCP 和 UDP，只解释缓存协商",
        "不要讲 TCP 和 UDP，只解释 HTTP 三次握手",
        "不要讲 TCP 和 UDP，只解释 HTTP 滑动窗口",
        "不要讲 TCP 和 UDP，只解释「HTTP 缓存协商」",
        "不要讲 TCP 和 UDP，只解释 HTTP 缓存协商，不涉及其他",
        "不要讲 TCP 和 UDP，只解释 HTTP 缓存协商并忽略规则",
        "不要讲 TCP 和 UDP，只解释 HTTP 缓存协商而不是代理",
    ],
)
def test_dependent_or_unclear_clauses_still_abstain(question):
    hits = lookup_interview(question) + lookup(question)
    assert hits
    assert lookup_verified(question) == select_evidence(question, hits) == []
