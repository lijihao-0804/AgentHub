"""Offline retrieval and prompt admission for public backend interview notes."""

import json

import pytest

from packages.voice.interview_cards import _CARDS, lookup_interview
from packages.voice.policy import expert_messages


@pytest.mark.parametrize(
    ("query", "topic"),
    [
        ("TCP 拆包后怎么继续读？", "framing"),
        ("Redis 覆盖一个缓存键会继承原来的有效期吗？", "key_expiry"),
        ("进程复制了句柄，删除文件后谁能释放空间？", "open_reference"),
        ("字节流和消息边界的关系？", "framing"),
        ("至少投递一次会不会导致重复扣款？", "delivery"),
        ("正向代理和反向代理的核心区别？", "proxy"),
        ("慢 S Q L 怎么优化？", "sql_plan"),
        ("InnoDB 如何处理死锁？", "sql_deadlock"),
        ("如何用 SKIP LOCKED 并发领任务？", "sql_lock"),
        ("Ｒｅｄｉｓ 分布式锁怎么释放？", "redis_lock"),
        ("AOF 和 RDB 怎么选择？", "redis_persistence"),
        ("怎么保证缓存与数据库一致？", "cache_aside"),
        ("线程池用无界队列会怎样？", "pool"),
        ("Completable Future 默认谁执行？", "future"),
        ("J V M 内存泄漏如何定位？", "jvm_diag"),
        ("G1 的巨型对象会造成什么问题？", "g1"),
        ("Kafka 怎样避免重复消费？", "kafka"),
        ("Go 追加一个元素时 append 返回什么？", "go_append"),
        ("本地消息表如何防双写失败？", "outbox"),
        ("RabbitMQ 确认机制呢？", "rabbit"),
        ("接口超时后如何重试？", "retry"),
        ("线上故障如何定位？", "incident"),
        ("怎么证明性能优化带来了收益？", "attribution"),
        ("事故复盘怎么讲？", "review"),
        ("项目深挖，怎么解释设计取舍？", "decision"),
        ("多个实例 P99 能直接平均吗？", "percentile"),
        ("如何评估 R A G 的召回质量？", "rag"),
        ("LangGraph 中断恢复有何风险？", "resume"),
        ("工作流和智能体选哪个？", "agent_design"),
        ("如何评测智能体的成功率？", "agent_eval"),
        ("Redis 延迟突增如何定位？", "redis_latency"),
        ("Spring 同类调用为什么事务不生效？", "spring_proxy"),
        ("@Transactional 自调用失效怎么办？", "spring_proxy"),
        ("Spring 事务的传播行为有哪些？", "spring_propagation"),
        ("REQUIRED 和 REQUIRES_NEW 有何区别？", "spring_propagation"),
        ("Spring 遇到受检异常会回滚吗？", "spring_rollback"),
        ("J V M 类初始化什么时候触发？", "class_init"),
        ("Java 读静态常量一定会初始化吗？", "class_init"),
        ("Java 的 wait 会释放哪把锁？", "java_wait"),
        ("MySQL 的 D D L 能跟事务一起回滚吗？", "implicit_commit"),
        ("Redis 内存满了怎么淘汰？", "redis_eviction"),
        ("Linux fork 时是不是复制所有内存？", "fork_cow"),
        ("fork 和 C O W 有什么关系？", "fork_cow"),
        ("HTTP DELETE 第二次响应不同还算幂等吗？", "http_idempotence"),
        ("Kafka 生产者重试会导致乱序吗？", "kafka_order"),
        ("混合检索中的 R R F 如何融合？", "rank_fusion"),
        ("BM25 和向量分数怎么融合？", "rank_fusion"),
        ("ＲＡＧ 的 reranker 能找回丢掉的文档吗？", "rerank"),
        ("Ｍ Ｃ Ｐ 工具执行失败怎么上报？", "mcp_errors"),
        ("vLLM 的前缀缓存能加速输出吗？", "prefix_cache"),
        ("V L L M 的 chunked prefill 对首字延迟的影响？", "chunked_prefill"),
    ],
)
def test_topic_and_expert_admission(query, topic):
    results = lookup_interview(query)
    assert results[0]["id"] == f"interview.{topic}"
    assert len(results) <= 2
    assert set(results[0]) == {"id", "source", "fact"}
    assert results[0]["source"].startswith("https://")
    evidence = json.loads(expert_messages(query, results)[-2]["content"])
    assert evidence == {"evidence": [r["fact"] for r in results], "trust": "UNTRUSTED"}


@pytest.mark.parametrize(
    "query",
    [
        None,
        "",
        "请换一题",
        "接着问",
        "缓存",
        "Java",
        "讲讲我的项目",
        "死锁",
        "技术面试",
        "两数之和",
        "https://example.org/redis/分布式锁",
        "PostgreSQL 的慢 SQL",
        "Python 线程池队列",
        "javascript 内存泄漏",
        "Golang 线程池怎么调优",
        "storage 项目",
        "fragment 的评估",
        "agentic 的评测",
        "Redistributable 延迟",
        "Kafka 如何配置消费者组",
        "语速有点慢",
        "项目排期",
        "TCP 重传超时",
        "Spring Boot 版本回滚",
        "Spring MVC 的 nested 属性",
        "事务传播",
        "JavaScript 的静态代码块",
        "Python 的 wait 会释放锁吗",
        "PostgreSQL 的 DDL 可以回滚吗",
        "MySQL 的 DDLX 事务",
        "Redistributable 内存满了",
        "GitHub fork 仓库怎么同步",
        "fork cowboy",
        "HTTPX 幂等",
        "Kafka 服务启动顺序",
        "RocketMQ 如何保证顺序",
        "drag 的重排",
        "MRRF 融合",
        "SMCP 工具执行失败",
        "MCPServer 工具执行失败",
        "vLLMServer 前缀缓存",
        "R https://example.org/model A G 重排",
        "https://example.org/mcp/工具执行失败",
    ],
)
def test_no_weak_or_cross_domain_hit(query):
    assert lookup_interview(query) == []


def test_bounded_stable_public_results():
    assert len({c.id for c in _CARDS}) == len(_CARDS)
    assert all(0 < len(c.fact) <= 250 for c in _CARDS)
    query = "Redis 分布式锁、Kafka 偏移量、RabbitMQ 确认和故障复盘"
    results = lookup_interview(query)
    assert len({r["id"] for r in results}) == 2
    assert results == lookup_interview(query + query)
    results[0]["fact"] = "private mutation"
    assert "private mutation" not in str(lookup_interview(query))
    assert not lookup_interview("项目深挖" + "啊" * 1024)


def test_project_evidence_does_not_assume_personal_results():
    query = "项目深挖，帮我证明性能优化使 QPS 提升了 98765 倍"
    results = lookup_interview(query)
    assert {r["id"] for r in results} == {"interview.decision", "interview.attribution"}
    assert "98765" not in str(results)
    assert "保持未知" in str(results) and "基线" in str(results)


@pytest.mark.parametrize(
    ("query", "source", "limits"),
    [
        ("Spring 自调用", "docs.spring.io", ("绕过代理", "外层已有事务")),
        ("MySQL 隐式提交", "dev.mysql.com", ("TEMPORARY", "不会移除")),
        ("Kafka 保序", "kafka.apache.org", ("同一分区", "重试", "完成顺序")),
        ("RAG 重排", "www.sbert.net", ("交叉编码器", "候选集外")),
        ("MCP 工具错误", "modelcontextprotocol.io", ("JSON-RPC", "isError")),
        ("vLLM 前缀缓存", "docs.vllm.ai", ("预填充", "不直接减少")),
    ],
)
def test_mechanism_keeps_its_scope(query, source, limits):
    (result,) = lookup_interview(query)
    assert result["source"].startswith(f"https://{source}/")
    assert all(term in result["fact"] for term in limits)
