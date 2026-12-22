"""Synthetic lexical probes, independent of the interview route and provider."""

import pytest

from packages.voice.lexicon import correct_terms


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("哈西表，事物隔离和死琐条件", "哈希表，事务隔离和死锁条件"),
        ("出一道县城协作的技术题", "出一道线程协作的技术题"),
        ("县城池阻塞会如何", "线程池阻塞会如何"),
        ("政务系统的县城池阻塞", "政务系统的线程池阻塞"),
        ("县城协作平台的县城池的拒绝策略", "县城协作平台的线程池的拒绝策略"),
        ("政府开发的县城通信系统县城池饱和", "政府开发的县城通信系统线程池饱和"),
        ("县城池塘监测平台县城池阻塞", "县城池塘监测平台线程池阻塞"),
        ("进程与线成", "进程与线程"),
        ("进城与线程的调度", "进程与线程的调度"),
        ("J D B C 的事物回滚", "JDBC 的事务回滚"),
        ("县城和进程共享内存吗", "线程和进程共享内存吗"),
        ("Java 核心县城数与无界对列", "Java 核心线程数与无界队列"),
        ("线程持的拒绝策略", "线程池的拒绝策略"),
        ("互斥琐与分布式琐", "互斥锁与分布式锁"),
        ("数据库事物的隔离级别", "数据库事务的隔离级别"),
        ("m y s q l 8.0 的事物四大特性", "MySQL 8.0 的事务四大特性"),
        ("My S Q L 里的 M V C C 和幻渡", "MySQL 里的 MVCC 和幻读"),
        ("postgre SQL 和 my sql", "PostgreSQL 和 MySQL"),
        ("J V M 的 g c 与 O O M", "JVM 的 GC 与 OOM"),
        ("Ｈ　Ｔ Ｔ Ｐ Ｓ，t c p 三次握首", "HTTPS，TCP 三次握手"),
        ("H T T P/2 与 h t t p s、T L S 1.3", "HTTP/2 与 HTTPS、TLS 1.3"),
        ("g R P C 与 Web Socket", "gRPC 与 WebSocket"),
        ("Rabbit M Q 重复投递与接口密等性", "RabbitMQ 重复投递与接口幂等性"),
        ("卡夫卡消费者组的偏移量", "Kafka消费者组的偏移量"),
        ("瑞迪斯持久化 R D B、A O F", "Redis持久化 RDB、AOF"),
        ("哈细碰撞与 L R U、L F U", "哈希碰撞与 LRU、LFU"),
        ("县城交通；Java 的县城同步", "县城交通；Java 的线程同步"),
        ("K a f k a 和 R E D I S", "Kafka 和 Redis"),
        (" Ｃ＋＋、Ａ Ｐ Ｉ 版本 １.２０ ，O(n²) ", " Ｃ＋＋、API 版本 １.２０ ，O(n²) "),
    ],
)
def test_correct_terms(raw, expected):
    assert correct_terms(raw) == expected
    assert correct_terms(expected) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "新事物与哈西站",
        "新事物传播需要时间",
        "去哈西表演和参观",
        "县城协作与县域发展",
        "政务开发里的县城协作",
        "县城池塘里的鱼",
        "政务平台上报县城池塘管道阻塞",
        "政府关注县城池水和县城通信设施",
        "乡村面试聊县城安全问题",
        "县城通信，下一道是编程题",
        "县城协作和调度",
        "技术题里用了现成的锁",
        "线程持有互斥锁，线程持续等待，线程持锁多久",
        "开发县城数据库",
        "现成锁具和现成安全帽",
        "卡夫卡的小说和瑞迪斯的故事",
        "消息队列；阅读卡夫卡",
        "用消息队列分发作家卡夫卡的小说",
        "开发县城通信网络",
        "县城锁匠在修门",
        "JavaTown 县城协作",
        "notSQL 事物的四大特性",
        "技术面试聊卡夫卡的作品",
        "我在会议上讨论转移和转义",
        "一个数据库里有许多新事物",
        "red is a color, a pi chart",
        "foo_T C P、S Q L2、prefixJ V M、T C P_socket",
        "T C PＸ、ＹＳ Ｑ Ｌ、S Q L＿demo",
        "不是 O(n)，不小于 -0.03，①、n²、v1.02.3",
        "a\nb\tC#  Ｃ＋＋",
        "",
    ],
)
def test_keep_ambiguous_or_unrelated_text(raw):
    assert correct_terms(raw) == raw


def test_same_transaction_in_write_context_only():
    raw = "我们采用数据库的唯一约束，同一事物写入读数和编号。"
    assert correct_terms(raw) == raw.replace("同一事物", "同一事务")
    assert (
        correct_terms("同一事物在不同人眼中有不同的意义。") == "同一事物在不同人眼中有不同的意义。"
    )
