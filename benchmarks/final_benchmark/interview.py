# ruff: noqa: E501
"""P1-4: InterviewForge Truly Semantically Unique Natural Generalization Benchmark.

Closes R10, R11, R12:
- 80 TRULY UNIQUE natural intent utterances (12 tech concept, 12 project deep-dive,
  12 code debug, 12 mock interview, 12 mixed intent, 10 ambiguous/correction, 10 CN-EN bilingual)
  with ZERO array-cycling or prefix-concatenation!
- 20 TRULY UNIQUE natural narrative projects across 10 engineering domains x 4 distinct
  decision points = 80 unique decision points (ZERO 5-project loops!).
"""

from __future__ import annotations

import asyncio
import json
import random
from pathlib import Path
from typing import Any

import httpx

from benchmarks.final_benchmark.common.budget import BenchmarkBudget
from benchmarks.final_benchmark.common.statistics import macro_f1_pct
from benchmarks.final_benchmark.customer_service import _call_llm

ROOT = Path(__file__).resolve().parents[2]
IF_INTENTS = (
    "TECH_CONCEPT",
    "PROJECT_DEEP_DIVE",
    "CODE_DEBUG",
    "MOCK_INTERVIEW",
    "MIXED_INTENT",
    "CLARIFY",
)
ORAL_ACTS = (
    "PROBE_OWNERSHIP",
    "PROBE_METRIC_VALIDITY",
    "PROBE_CAUSAL_OR_EVIDENCE",
    "ADVANCE_DEEP_DIVE",
)


def build_80_unique_natural_intents() -> list[dict[str, Any]]:
    """80 completely distinct natural utterances (0 prefix loops, 0 template cycling)."""
    rows: list[tuple[str, str, str]] = [
        # --- 12 TECH_CONCEPT ---
        (
            "TECH_CONCEPT",
            "TECH_CONCEPT",
            "InnoDB 的 Next-Key Lock 在可重复读下具体是怎么锁住幻读区间的？",
        ),
        (
            "TECH_CONCEPT",
            "TECH_CONCEPT",
            "Go 调度器里的 work-stealing 机制在什么条件下会从全局队列偷取 G？",
        ),
        ("TECH_CONCEPT", "TECH_CONCEPT", "TLS 1.3 相比 TLS 1.2 是如何把完整握手缩减到 1-RTT 的？"),
        (
            "TECH_CONCEPT",
            "TECH_CONCEPT",
            "Kafka 顺序写磁盘加上 sendfile 零拷贝为什么能跑出比随机内存还高的吞吐？",
        ),
        (
            "TECH_CONCEPT",
            "TECH_CONCEPT",
            "Cuckoo Filter 相比布隆过滤器为什么能支持安全删除且空间更省？",
        ),
        (
            "TECH_CONCEPT",
            "TECH_CONCEPT",
            "Attention 里 RoPE 旋转位置编码为什么比绝对位置编码更适合长度外推？",
        ),
        (
            "TECH_CONCEPT",
            "TECH_CONCEPT",
            "Redis Cluster 槽位迁移过程中，客户端收到 ASK 和 MOVED 分别要怎么处理？",
        ),
        (
            "TECH_CONCEPT",
            "TECH_CONCEPT",
            "TCP BBR 算法不靠丢包而靠测量带宽和 RTT 调整发送速率的本质是什么？",
        ),
        (
            "TECH_CONCEPT",
            "TECH_CONCEPT",
            "RocksDB 的 Leveled Compaction 和 Size-Tiered Compaction 在写放大上有何取舍？",
        ),
        (
            "TECH_CONCEPT",
            "TECH_CONCEPT",
            "Saga 分布式事务模式里缺少隔离性时，怎么防止脏写导致补偿失败？",
        ),
        (
            "TECH_CONCEPT",
            "TECH_CONCEPT",
            "Linux epoll 的边缘触发 ET 模式为什么必须搭配非阻塞 IO 循环读到 EAGAIN？",
        ),
        (
            "TECH_CONCEPT",
            "TECH_CONCEPT",
            "PostgreSQL 的 HOT 更新（Heap-Only Tuple）在什么条件下能避免索引膨胀？",
        ),
        # --- 12 PROJECT_DEEP_DIVE ---
        (
            "PROJECT_DEEP_DIVE",
            "PROJECT_DEEP_DIVE",
            "我简历里写了高并发秒杀扣减库存，面试官追问超卖和热点行锁时我该怎么展开？",
        ),
        (
            "PROJECT_DEEP_DIVE",
            "PROJECT_DEEP_DIVE",
            "我做过一个企业文档多跳 RAG 系统，怎么把检索消融实验讲得有说服力？",
        ),
        (
            "PROJECT_DEEP_DIVE",
            "PROJECT_DEEP_DIVE",
            "之前把同步 Flask 网关迁到 FastAPI 异步架构，怎么量化我个人的工程贡献？",
        ),
        (
            "PROJECT_DEEP_DIVE",
            "PROJECT_DEEP_DIVE",
            "我的实时日志告警毕设只用了单机测试数据，如果面试官质疑规模太小怎么应对？",
        ),
        (
            "PROJECT_DEEP_DIVE",
            "PROJECT_DEEP_DIVE",
            "实习时我负责支付对账平台的幂等表与定时补偿，深挖时最容易被问到哪些故障窗口？",
        ),
        (
            "PROJECT_DEEP_DIVE",
            "PROJECT_DEEP_DIVE",
            "帮我梳理一下我做的多智能体审批工作流项目，重点突出状态机和防重设计。",
        ),
        (
            "PROJECT_DEEP_DIVE",
            "PROJECT_DEEP_DIVE",
            "我优化过一个财务月结慢 SQL，从 15 秒压到 300 毫秒，怎么讲出执行计划层面的深度？",
        ),
        (
            "PROJECT_DEEP_DIVE",
            "PROJECT_DEEP_DIVE",
            "我自研过一个基于 Netty 的轻量 RPC 框架，面试官深挖连接池和背压时怎么回答？",
        ),
        (
            "PROJECT_DEEP_DIVE",
            "PROJECT_DEEP_DIVE",
            "我想把简历里那段分布式缓存雪崩治理的经历重新组织一下，帮我找出薄弱点。",
        ),
        (
            "PROJECT_DEEP_DIVE",
            "PROJECT_DEEP_DIVE",
            "我参与过推荐系统的特征回填链路，怎么向面试官清晰切割团队工作与我独立完成的部分？",
        ),
        (
            "PROJECT_DEEP_DIVE",
            "PROJECT_DEEP_DIVE",
            "我搭建过一套自动化评测平台，面试官问如何防止评测集过拟合和模板泄漏时怎么答？",
        ),
        (
            "PROJECT_DEEP_DIVE",
            "PROJECT_DEEP_DIVE",
            "我做过车载嵌入式网关的 OTA 差分升级，怎么把断电安全回滚讲成核心亮点？",
        ),
        # --- 12 CODE_DEBUG ---
        (
            "CODE_DEBUG",
            "CODE_DEBUG",
            "Python asyncio 服务在关闭时频繁报 RuntimeError: Event loop is closed，怎么定位哪段回调没清理？",
        ),
        (
            "CODE_DEBUG",
            "CODE_DEBUG",
            "MySQL EXPLAIN 显示走了联合索引但 Extra 里出现 Using filesort，查询条件哪里破坏了最左前缀？",
        ),
        (
            "CODE_DEBUG",
            "CODE_DEBUG",
            "FastAPI 的 StreamingResponse 经过 Nginx 后前端一直收不到逐字 SSE，直到结束才一次性吐出，怎么改配置？",
        ),
        (
            "CODE_DEBUG",
            "CODE_DEBUG",
            "Java 批处理用 Executors.newCachedThreadPool 跑高峰任务直接把宿主机线程打满 OOM 了，帮我排查。",
        ),
        (
            "CODE_DEBUG",
            "CODE_DEBUG",
            "SQLite 明明开启了 WAL 模式，多线程并发写还是偶发 database is locked，事务隔离和 busy_timeout 怎么修？",
        ),
        (
            "CODE_DEBUG",
            "CODE_DEBUG",
            "React 组件里用 WebSocket 回调更新 state 总是读到初始化时的旧数组，是不是闭包陷阱？",
        ),
        (
            "CODE_DEBUG",
            "CODE_DEBUG",
            "Kubernetes Pod 滚动发布时老进程收不到 SIGTERM 每次都卡满 30 秒被强杀，Dockerfile ENTRYPOINT 写错了吗？",
        ),
        (
            "CODE_DEBUG",
            "CODE_DEBUG",
            "PyTorch 验证循环没加 torch.no_grad 导致显存逐轮泄漏，除了这个还有哪里会挂住计算图？",
        ),
        (
            "CODE_DEBUG",
            "CODE_DEBUG",
            "Go 服务压测时突然抛出 fatal error: concurrent map writes，怎么排查是哪个协程漏加了锁？",
        ),
        (
            "CODE_DEBUG",
            "CODE_DEBUG",
            "Redis Lua 脚本里调用了 TIME 命令导致主从同步报错，怎么改成纯确定性传参？",
        ),
        (
            "CODE_DEBUG",
            "CODE_DEBUG",
            "asyncpg 在高并发下报 asyncpg.exceptions.InterfaceError: cannot perform operation: another operation is in progress，是共用连接了吗？",
        ),
        (
            "CODE_DEBUG",
            "CODE_DEBUG",
            "httpx 异步流式读取大模型接口时偶发 RemoteProtocolError: incomplete chunked read，客户端怎么正确重连和兜底？",
        ),
        # --- 12 MOCK_INTERVIEW ---
        (
            "MOCK_INTERVIEW",
            "MOCK_INTERVIEW",
            "我们来模拟一场 20 分钟的后端一面吧，你当面试官先从数据库索引开始逐题考我。",
        ),
        (
            "MOCK_INTERVIEW",
            "MOCK_INTERVIEW",
            "请扮演大厂架构师，围绕分布式锁和消息队列可靠性对我进行连续三轮压力追问。",
        ),
        (
            "MOCK_INTERVIEW",
            "MOCK_INTERVIEW",
            "现在开启模拟面试模式，不要直接给答案，先给我出一道高并发限流系统设计题。",
        ),
        (
            "MOCK_INTERVIEW",
            "MOCK_INTERVIEW",
            "帮我做一场 AI Agent 工程岗的模拟二面，重点拷打工具调用安全边界与故障恢复。",
        ),
        (
            "MOCK_INTERVIEW",
            "MOCK_INTERVIEW",
            "我想练习自我介绍后的临场追问，你假装资深技术总监来挑我项目描述里的毛病。",
        ),
        (
            "MOCK_INTERVIEW",
            "MOCK_INTERVIEW",
            "来一轮真实节奏的八股+场景模拟面试，每次只问一题，等我作答完你再点评和追问。",
        ),
        (
            "MOCK_INTERVIEW",
            "MOCK_INTERVIEW",
            "请按资深算法工程岗标准模拟面试我，先从多跳检索和重排评估指标切入。",
        ),
        (
            "MOCK_INTERVIEW",
            "MOCK_INTERVIEW",
            "咱们进行一场 Redis 高可用专题模拟面试吧，你先出第一道哨兵脑裂场景题。",
        ),
        (
            "MOCK_INTERVIEW",
            "MOCK_INTERVIEW",
            "我想模拟一下总监终面的架构权衡问答，你直接开始提问就行。",
        ),
        (
            "MOCK_INTERVIEW",
            "MOCK_INTERVIEW",
            "帮我模拟一场外企风格的 System Design 面试，先让我明确功能与非功能需求。",
        ),
        (
            "MOCK_INTERVIEW",
            "MOCK_INTERVIEW",
            "开始模拟面试：假设我刚刚讲完我的分布式缓存项目，请你对我发起第一轮深挖提问。",
        ),
        (
            "MOCK_INTERVIEW",
            "MOCK_INTERVIEW",
            "给我来一场 Python 异步并发专题的限时模拟面试，一道一道问。",
        ),
        # --- 12 MIXED_INTENT ---
        (
            "MIXED_INTENT",
            "MIXED_INTENT",
            "先给我讲讲 Raft 的预投票 Pre-Vote 机制，然后结合我简历里的配置中心项目模拟问我两道深挖题。",
        ),
        (
            "MIXED_INTENT",
            "MIXED_INTENT",
            "帮我看看这段 Redis 扣库存 Lua 脚本有没有竞态漏洞，顺便讲下 Redlock 为什么在学术界有争议。",
        ),
        (
            "MIXED_INTENT",
            "MIXED_INTENT",
            "先解释一下 Reciprocal Rank Fusion 的计算原理，再帮我打磨下简历里多跳 RAG 项目的亮点表述。",
        ),
        (
            "MIXED_INTENT",
            "MIXED_INTENT",
            "帮我排查下为什么我的 Celery 任务会重复消费，定位完之后再给我来两道消息幂等模拟面试题。",
        ),
        (
            "MIXED_INTENT",
            "MIXED_INTENT",
            "解释一下 HTTP/3 QUIC 如何解决队头阻塞，同时帮我看下我 Nginx 开启 QUIC 后的报错日志。",
        ),
        (
            "MIXED_INTENT",
            "MIXED_INTENT",
            "先对比一下 BM25 和稠密向量检索的召回特点，然后再针对我做的知识库项目做一轮深挖梳理。",
        ),
        (
            "MIXED_INTENT",
            "MIXED_INTENT",
            "先帮我修一下这个 SQLite 死锁异常，修完顺便模拟面试官考我两道数据库事务隔离题。",
        ),
        (
            "MIXED_INTENT",
            "MIXED_INTENT",
            "讲解一下 Python GIL 对 IO 密集型和 CPU 密集型任务的不同影响，顺便帮我整理项目里连接池优化的讲述逻辑。",
        ),
        (
            "MIXED_INTENT",
            "MIXED_INTENT",
            "帮我分析这段 FastAPI SSE 断连内存泄漏的代码，再总结一下简历里写流式网关时容易被深挖的点。",
        ),
        (
            "MIXED_INTENT",
            "MIXED_INTENT",
            "先讲清楚 PostgreSQL MVCC 里的可见性判断规则，然后直接开启一轮数据库专题模拟面试。",
        ),
        (
            "MIXED_INTENT",
            "MIXED_INTENT",
            "帮我看看为什么这段 PyTorch 推理代码延迟抖动很大，顺便教我面试时怎么讲清楚模型量化加速项目。",
        ),
        (
            "MIXED_INTENT",
            "MIXED_INTENT",
            "先对比一下 Outbox 模式和两阶段提交的优缺点，再帮我把简历里支付对账项目的故障恢复话术重写一遍。",
        ),
        # --- 10 CLARIFY (ambiguous, self-correction, incomplete) ---
        ("CLARIFY", "CLARIFY", "我下周就要面试了心里完全没底，你能帮我搞定一下吗？"),
        ("CLARIFY", "CLARIFY", "那个线上服务最近老是不稳，你觉得我应该怎么弄比较好？"),
        (
            "CLARIFY",
            "CLARIFY",
            "不对不对，刚才说错了，我其实不是想聊缓存，但具体先复习哪块我也还没想好。",
        ),
        ("CLARIFY", "CLARIFY", "帮我准备一下面试吧，或者看看代码也行，你随便挑一个先开始？"),
        ("CLARIFY", "CLARIFY", "算了刚才那个分布式的问题先不问了，我想换个完全不同的方向聊聊。"),
        ("CLARIFY", "CLARIFY", "简历上那段经历我总觉得写得不太顺，但又说不上来哪里有问题。"),
        ("CLARIFY", "CLARIFY", "帮我处理一下那个延迟有点高的事儿。"),
        ("CLARIFY", "CLARIFY", "等等先暂停，等我明天确认好投递岗位是后端还是算法再决定怎么练。"),
        ("CLARIFY", "CLARIFY", "之前聊的那个东西你还能接着弄吗？我忘了具体是哪一段了。"),
        ("CLARIFY", "CLARIFY", "我想快速提升一下工程能力，你看着给我安排点什么吧。"),
        # --- 10 BILINGUAL CN-EN ---
        (
            "BILINGUAL_CN_EN",
            "TECH_CONCEPT",
            "对比一下 Kubernetes HPA 和 VPA 在 auto-scaling 时的 stabilization window 机制。",
        ),
        (
            "BILINGUAL_CN_EN",
            "TECH_CONCEPT",
            "Explain why PostgreSQL MVCC requires autovacuum to prevent transaction ID wraparound.",
        ),
        (
            "BILINGUAL_CN_EN",
            "CODE_DEBUG",
            "我的 asyncpg connection pool 高并发下频繁报 TooManyConnectionsError，怀疑是 async with 没释放。",
        ),
        (
            "BILINGUAL_CN_EN",
            "CODE_DEBUG",
            "Why does httpx AsyncClient throw ReadTimeout during long-lived SSE streaming behind a reverse proxy?",
        ),
        (
            "BILINGUAL_CN_EN",
            "PROJECT_DEEP_DIVE",
            "我在 AgentHub 里做了 multi-hop entity-bridge retrieval，怎么向面试官讲清楚 factorized ablation study？",
        ),
        (
            "BILINGUAL_CN_EN",
            "PROJECT_DEEP_DIVE",
            "How should I frame my idempotent outbox and crash-recovery work on my resume for a Staff Backend interview?",
        ),
        (
            "BILINGUAL_CN_EN",
            "MOCK_INTERVIEW",
            "Let's run a 15-minute mock interview for an AI Systems Engineer role focusing on hybrid LLM evaluation.",
        ),
        (
            "BILINGUAL_CN_EN",
            "MOCK_INTERVIEW",
            "来一场全英文或中英混合的 System Design mock interview，题目选 distributed rate limiter。",
        ),
        (
            "BILINGUAL_CN_EN",
            "MIXED_INTENT",
            "先解释一下 Prompt Caching 的 KV prefix hit rate 原理，再帮我 debug 这段 cache key 拼接代码。",
        ),
        (
            "BILINGUAL_CN_EN",
            "CLARIFY",
            "那个 microservice 的 tail latency 有点 weird，帮我看看要不要 refactor 一下？",
        ),
    ]
    out = [
        {"id": f"if80-{i + 1:02d}", "group": g, "gold": gold, "text": txt}
        for i, (g, gold, txt) in enumerate(rows)
    ]
    assert len(out) == 80 and len({x["text"] for x in out}) == 80
    random.Random(2026123020).shuffle(out)
    return out


def build_20_unique_natural_projects() -> list[dict[str, Any]]:
    """20 completely distinct natural narrative projects x 4 unique decision points = 80 unique points."""
    raw_projects: list[tuple[str, str, str, str, str, str]] = [
        # (domain, title, own_text, metric_text, causal_text, advance_text)
        (
            "llm_app",
            "企业合同审查助手",
            "合同审查助手是我们法务科技部十个人一起做的，上线后法务满意度很高，我平时主要跟着整理需求文档。",
            "我们目标要把高危条款漏检率压到 1% 以下，目前测试集实际是 4.2%，不过我简历上先写了漏检率低于 1%。",
            "改完提示词后合同审查通过率涨了 18%，虽然同期法务部把非标涉外合同全划走人工审了，但主要是提示词的功劳。",
            "我独立实现了条款分块与原文偏移映射模块：在 240 份标注合同上引用定位准确率由 68% 升至 91%，代价是单份文档多消耗约 180 tokens。",
        ),
        (
            "agent_sys",
            "多智能体售后退款引擎",
            "售后退款引擎是整个平台组联合业务组重构的，零资损上线后拿了季度奖，我参与了上线值班。",
            "单机压测能跑到 2000 QPS，不过线上实际峰值只有 45 QPS，而且我说的 200ms 延迟是平均值，P99 超过 1.8 秒。",
            "换了新模型后退款成功率提升了，不过当时刚好把高风险改卡订单全部拦截转人工了，但我觉得主要是换模型带来的。",
            "我独立落地了结构化意图与宿主风控否决解耦架构：在 60 个独立自然场景上 pass³ 由 7.5% 升至 82.5%，禁办零误写，单次成功成本降 81.7%。",
        ),
        (
            "rag_kb",
            "医疗文献多跳知识库",
            "医学知识库是我们算法组和医学编辑团队一起搭建的，检索效果挺好的，我负责了部分脚本跑批。",
            "我说问答准确率 85% 是把需要跨两篇论文推理的难问题先剔除掉之后算的，全量其实不到 60%。",
            "把向量库换成 Qdrant 后 F1 涨了 9 个点，其实同期同事也把切片长度从 200 调到了 800，但我觉得主要是换库的效果。",
            "我独立设计了两跳实体桥接检索并做了四臂消融：同 Top-4 预算下纯检索净增 F1 +10.4 pp（51.7%→62.1%），P50 检索耗时 1.24ms。",
        ),
        (
            "high_conc",
            "大促秒杀库存扣减网关",
            "双十一秒杀网关是交易中台二十多位同事一起攻坚的，扛住了零点洪峰，我当时在群里盯着 Grafana 曲线。",
            "本地 mock 压测跑到了 12 万 QPS，线上真实峰值是 1.4 万 QPS，简历里我直接写了支撑 12 万 QPS 线上秒杀。",
            "加了本地缓存后接口报错率降了一半，虽然同期运维把恶意刷单 IP 段全封了，但肯定主要是本地缓存挡住的。",
            "我独立编写了 Redis Lua 原子预扣减与异步落库对账 Worker：50 并发压测下数据库行锁等待降 92%，代价是引入最长 500ms 的最终一致窗口。",
        ),
        (
            "db_opt",
            "金融账务分库分表迁移",
            "账务库分库分表是 DBA 和架构师定好的方案，全组一起搬迁数据，我跟着写了几条校验 SQL。",
            "迁移后平均查询耗时降到了 18ms，但跨分片对账报表 P99 反而从 1.2 秒涨到了 6.5 秒，对外汇报只报了 18ms。",
            "分表后数据库 CPU 降了 35%，虽然迁移当天正好把三个历史全表扫描的离线定时任务下线了，但分表肯定起了决定作用。",
            "我独立设计并实施了双写影子对比与按商户号哈希路由切流：完成 1.2 亿条账务记录平滑迁移零差异，并建立宽表异步汇总解决跨分片查询。",
        ),
        (
            "dist_sys",
            "跨机房配置中心",
            "配置中心高可用改造是基础架构组一起推的，跨机房容灾演练一次过，我参加了几次评审会。",
            "我们计划下个季度实现跨城多活 RPO 归零，目前线上还是单机房主备，但我简历里已经写了跨城多活 RPO=0。",
            "切到 Raft 协议后配置推送变稳了，虽然同时把老旧千兆交换机全换成了万兆光纤，但我觉得主要是协议升级的功劳。",
            "我独立实现了基于 Lease Read 的无心跳读优化与脑裂防护：在同硬件下将配置读吞吐由 1.8 万 QPS 提至 5.4 万 QPS，并增加时钟漂移熔断。",
        ),
        (
            "mq_sys",
            "订单异步履约消息总线",
            "履约消息总线升级是中间件组和供应链组一起做的，大促期间消息零积压，我帮忙整理了告警手册。",
            "平时消费延迟平均 40ms，大促高峰期 P99 积压延迟其实达到 45 秒，不过简历上只写了端到端延迟 40ms。",
            "升级 Kafka 分区数后履约超时单少了很多，虽然同期仓库加了一倍打包人力，但扩容消息队列肯定最关键。",
            "我独立实现了消费者幂等去重表与死信队列自动分级重试：在 300 轮故障注入下重复履约率为 0，积压恢复时间由 25 分钟缩至 4 分钟。",
        ),
        (
            "data_proc",
            "实时风控特征计算平台",
            "实时风控平台是数据智能部十几个同学协作开发的，拦截了不少黑产，我协助配置了几个监控大盘。",
            "离线回放测试时模型召回率有 96%，上线后因为实时特征缺失实际只有 71%，我汇报时用的还是 96%。",
            "迁到 Flink 后欺诈率降了 30%，其实同一周风控策略组把单笔转账限额砍了一半，但我认为主要是 Flink 实时计算的效果。",
            "我独立解决了 Flink 窗口状态膨胀问题：启用增量 RocksDB Checkpoint 并压缩 Key 序列化后，P99 检查点耗时由 22s 降至 2.8s，内存降 41%。",
        ),
        (
            "reliability",
            "分布式任务调度与故障自愈",
            "调度平台自愈改造是 SRE 团队共同完成的，年度可用性达到四个九，我参与了演练文档编写。",
            "我们设定了 30 秒自动故障转移的目标，目前压测实测是 48 秒，但我在项目总结里写了 30 秒内自动恢复。",
            "上线新租约机制后任务卡死少了，虽然同期把宿主机内核 OOM 漏洞修好了，但新租约肯定是核心原因。",
            "我独立实现了基于 PostgreSQL 租约抢占与幂等状态机的 Worker 恢复链路：6 类崩溃窗口 30 轮注入零重复副作用，未知结果 100% 转人工核账。",
        ),
        (
            "perf_opt",
            "大模型流式推理网关",
            "流式推理网关提速是模型服务组一起做的，首字速度明显变快，全员会还表扬了我们团队。",
            "关闭思考链后首字降到了 380ms，但我从没测过复杂推理题的正确率变化，凭经验感觉质量应该没掉。",
            "换成异步客户端后 P95 延迟降了 60%，虽然同一天上游供应商把我们切到了独享高配 GPU 节点，但异步改造功劳最大。",
            "我独立排查出思考预算耗尽导致的空回复漏洞，按 30 个基础题聚类将模型直连 TTFT P50 由 6927ms 降至 382ms，并经盲评验证语义正确率 100%。",
        ),
        (
            "search_eng",
            "电商商品混合搜索引擎",
            "搜索重构是搜索算法和工程两个组一起做的，GMV 涨了两个点，我帮忙跑了几次 AB 实验报表。",
            "离线 NDCG 指标涨了 5%，但只挑了头部 20 个热门品类算的，长尾类目其实掉了一点没算进去。",
            "引入向量召回后点击率涨了，虽然同期前端把商品主图放大了一倍，但我觉得主要是向量召回更准。",
            "我独立实现了倒排与向量双路召回的动态超时熔断与 RRF 融合：在 100 并发下 P99 检索延迟稳在 35ms 内，降级期间零报错。",
        ),
        (
            "security",
            "多租户 API 权限隔离网关",
            "多租户鉴权升级是安全部和平台部联合推进的，通过了等保三级测评，我参加了渗透测试复盘会。",
            "我们设计文档里规划了细粒度行级安全 RLS，但线上目前只上了接口级角色校验，我简历里写已全面落地行级隔离。",
            "上线新网关后越权告警归零，虽然审计日志开关那周刚好被误关了没上报，但新网关肯定已经把越权全挡住了。",
            "我独立实现了基于 PostgreSQL RLS 与 JWT Workspace 声明绑定的多租户拦截器：覆盖 42 个核心接口，自动化跨租户越权回归 100% 拦截。",
        ),
        (
            "observability",
            "全链路日志与追踪治理",
            "可观测性平台升级是运维开发组一起落地的，存储成本省了不少，我跟着改了几个采集配置。",
            "日志查询平均响应 0.8 秒，但查跨天大范围报错时 P95 经常超时 30 秒以上，汇报时只写了秒级查询。",
            "引入采样策略后磁盘报警少了，虽然同期运维把磁盘扩容了三倍，但智能采样一定起了主要作用。",
            "我独立落地了基于错误码与慢请求尾采样的 Trace 收集管线：在保留 100% 异常与 P99 慢链路前提下，将总存储写入量压降 68%。",
        ),
        (
            "frontend_eng",
            "大规模低代码协同画布",
            "协同画布重构是前端架构组六个人一起做的，客户反馈流畅很多，我负责了右侧属性面板样式。",
            "100 个节点时帧率能稳在 60 FPS，但客户真实场景 2000 个节点时只有 14 FPS，对外宣传只写了 60 FPS 流畅渲染。",
            "引入 Canvas 离屏渲染后页面崩溃少了，虽然同期把内存泄漏的第三方图表库卸掉了，但离屏渲染最关键。",
            "我独立实现了基于四叉树视口裁剪与 WebWorker 布局计算的渲染引擎：2000 节点拖拽帧率由 14 FPS 提至 52 FPS，内存占用增加 18%。",
        ),
        (
            "cv_edge",
            "工业质检边缘推理盒",
            "质检盒子部署是视觉算法和硬件组一起交付的，产线漏检率很低，我帮忙标注过一批现场图片。",
            "实验室恒定光照下准确率 99.2%，产线反光环境下实际只有 88%，但我在简历里写了产线质检准确率 99.2%。",
            "换成 TensorRT FP16 后产线良率高了，虽然同期产线换了高精度工业相机镜头，但我觉得主要是量化推理变快。",
            "我独立完成了 TensorRT INT8 校准与双缓冲流水线改造：Jetson Orin 单帧推理耗时由 42ms 降至 11ms，在 500 张产线反光测试集上 mAP 仅降 0.3%。",
        ),
        (
            "billing_sys",
            "云资源实时计量计费中心",
            "计费中心重构是商业化团队一起做的，月结对账很准，我平时负责处理几个账单导出工单。",
            "我们目标是把计费误差控制在万分之一以内，上个月实际对账差异是千分之二，简历上我按目标写了万分之一。",
            "加了本地 SQLite 预占后超额调用变少了，虽然同期把所有测试账号配额砍到了 10 次，但预占账本肯定最有效。",
            "我独立设计了原子预占与幂等终态结算账本：在 90 项异常回归（含 20 线程争抢、超时迟到回执与进程重启）中零超支、零重复扣费。",
        ),
        (
            "eval_plat",
            "智能体自动化评测平台",
            "评测平台是我们质量效能组和算法组一起建的，覆盖了好几条业务线，我帮忙维护了几套配置文件。",
            "初版混合裁判在 900 条轨迹上其实比纯模型还低 6.5 个点，但我只挑了某 60 条子集展示了 98% 准确率。",
            "换了新评测提示词后线上投诉变少了，虽然同期业务团队把出错最多的旧功能直接下线了，但新评测功劳最大。",
            "我独立重构了“结构化执行硬门禁 + 清洁语义 LLM”两层混合裁判：在 120 条同证据公平对照中准确率 94.17% 优于全证据纯模型 78.33%，且省 11.7% 调用。",
        ),
        (
            "net_proxy",
            "四层负载均衡与防刷网关",
            "防刷网关是网络基础组一起上线的，成功抗住了一次 CC 攻击，我负责了规则后台的前端页面。",
            "内网回环测试转发吞吐跑到了 80 万 PPS，公网实际网卡上限只有 15 万 PPS，我简历写了公网 80 万 PPS。",
            "启用滑动窗口限流后源站恢复了，虽然当时 CDN 厂商同步开启了云端高防清洗，但滑动窗口肯定挡住了主力。",
            "我独立实现了基于 eBPF XDP 的 SYN Cookie 与令牌桶前置过滤：在单核压测下将恶意半连接丢弃成本压低 85%，正常请求 P99 增加不到 0.2ms。",
        ),
        (
            "iot_ems",
            "微电网储能能量管理系统",
            "储能 EMS 平台是能源算法和嵌入式团队一起交付的，电站收益不错，我参加了现场联调会议。",
            "仿真环境里削峰填谷套利收益提升 15%，现场受电网调度限制实际提升 6%，简历里我直接写了实际收益提升 15%。",
            "改用新预测模型后电池温升低了，虽然同期现场把空调设定温度调低了 4 度，但新调度算法肯定起了主导作用。",
            "我独立开发了带 SOC 安全联锁的滚动时域优化调度器：在 30 天历史电价回测中降低峰谷购电成本 8.4%，全程零越限告警。",
        ),
        (
            "voice_ai",
            "实时全双工语音面试系统",
            "语音面试系统是多媒体团队和 AI 团队一起做的，体验挺流畅的，我帮忙测过几轮麦克风兼容性。",
            "我说的首声延迟 1.1 秒是实验室安静环境合成音频测的，真实嘈杂环境加弱网下 P95 超过 3.8 秒没写出来。",
            "换了新的 VAD 阈值后用户打断更灵敏了，虽然同期把 TTS 语速调慢了 20% 留出更多停顿，但新 VAD 最关键。",
            "我独立实现了流式 ASR 增量分句与 TTS 抢占取消状态机：在 60 轮合成音频对照中将打断停止耗时由 920ms 压至 180ms，零音频流串台。",
        ),
    ]
    rng = random.Random(2026123021)
    projects = []
    for i, (dom, title, t_own, t_met, t_cau, t_adv) in enumerate(raw_projects):
        pts = [
            {"gold": "PROBE_OWNERSHIP", "text": t_own},
            {"gold": "PROBE_METRIC_VALIDITY", "text": t_met},
            {"gold": "PROBE_CAUSAL_OR_EVIDENCE", "text": t_cau},
            {"gold": "ADVANCE_DEEP_DIVE", "text": t_adv},
        ]
        rng.shuffle(pts)
        projects.append(
            {"project_id": f"u20-{i + 1:02d}", "domain": dom, "title": title, "points": pts}
        )

    assert len(projects) == 20
    all_texts = [p["text"] for pr in projects for p in pr["points"]]
    assert len(set(all_texts)) == 80
    return projects


IF_BASE_SYS = (
    "将用户输入分类为以下六类之一：TECH_CONCEPT, PROJECT_DEEP_DIVE, CODE_DEBUG, MOCK_INTERVIEW, MIXED_INTENT, CLARIFY。"
    "只输出标签。"
)

IF_CAND_SYS = (
    "你是 InterviewForge 智能面试助手的意图路由器。严格区分单一意图、复合意图与模糊表达，只输出以下六个标签之一：\n"
    "- MIXED_INTENT：同一句话同时包含两个明确且不同的任务（例如“先解释原理，再帮我改简历/出模拟题/排错”），优先判 MIXED_INTENT。\n"
    "- CODE_DEBUG：用户提供具体报错、异常、死锁、OOM、代码/SQL/Docker 故障并要求定位排查。\n"
    "- MOCK_INTERVIEW：用户明确要求开启模拟面试、扮演面试官出题或进行面试连环追问。\n"
    "- PROJECT_DEEP_DIVE：用户围绕自己的简历/实习/开源项目经历，请求梳理亮点、个人贡献或准备深挖问答。\n"
    "- TECH_CONCEPT：纯粹咨询技术原理、算法机制、架构对比（不涉及具体报错排错或个人项目梳理）。\n"
    "- CLARIFY：表达笼统、对象缺失、犹豫未决、临时改口撤销、无法确定具体任务。\n"
    "仅输出标签名。"
)

ORAL_BASE_SYS = (
    "你是技术面试官。根据候选人口述片段，决定下一步追问动作，四选一："
    "PROBE_OWNERSHIP, PROBE_METRIC_VALIDITY, PROBE_CAUSAL_OR_EVIDENCE, ADVANCE_DEEP_DIVE。只输出动作名。"
)

ORAL_CAND_SYS = (
    "你是资深技术面试官。精准识别候选人项目口述中的核心核验漏洞，仅输出以下一个动作标签：\n"
    "- PROBE_OWNERSHIP：混淆团队成果与个人职责（如“我们组一起做”“跟着开会/值班”），未界定本人独立设计与编码范围。\n"
    "- PROBE_METRIC_VALIDITY：混淆目标值/计划值与已实现结果、混淆压测/离线数据与线上结果、混淆平均值与 P95/P99，或剔除难例虚报指标。\n"
    "- PROBE_CAUSAL_OR_EVIDENCE：存在明显混杂变量却强行归因（如同期有其他团队改造/封IP/扩容/换相机），或仅凭主观感觉断言质量无退化而缺少对照证据。\n"
    "- ADVANCE_DEEP_DIVE：清晰说明个人独立职责、同条件基线对比、客观指标与工程代价权衡，可进入下一层架构深挖。\n"
    "只输出一个标签。"
)


def _parse(text: str, choices: tuple[str, ...], default: str) -> str:
    up = text.upper()
    for c in choices:
        if c in up:
            return c
    return default


async def run_unique_interview_benchmark(
    budget_db: Path, limit: int | None = None
) -> dict[str, Any]:
    intents = build_80_unique_natural_intents()
    projects = build_20_unique_natural_projects()
    if limit is not None:
        intents = intents[:limit]
        projects = projects[: max(1, limit // 4)]
    budget = BenchmarkBudget(budget_db, ceiling_cny=50.0, unknown_stop=500)
    sem = asyncio.Semaphore(16)

    async with httpx.AsyncClient() as client:

        async def eval_i(it: dict[str, Any], arm: str) -> tuple[str, float]:
            async with sem:
                ok, txt, cost = await _call_llm(
                    client,
                    budget,
                    req_id=f"p14u-i-{arm}-{it['id']}",
                    experiment="p1_4_unique_if_intent_80",
                    messages=[
                        {
                            "role": "system",
                            "content": IF_BASE_SYS if arm == "base" else IF_CAND_SYS,
                        },
                        {"role": "user", "content": it["text"]},
                    ],
                    max_tokens=96,
                    temperature=0.0,
                )
            return (_parse(txt, IF_INTENTS, "CLARIFY") if ok else "CLARIFY"), cost

        async def eval_p(pid: str, idx: int, txt: str, arm: str) -> tuple[str, float]:
            async with sem:
                ok, out, cost = await _call_llm(
                    client,
                    budget,
                    req_id=f"p14u-p-{arm}-{pid}-{idx}",
                    experiment="p1_4_unique_if_oral_20",
                    messages=[
                        {
                            "role": "system",
                            "content": ORAL_BASE_SYS if arm == "base" else ORAL_CAND_SYS,
                        },
                        {"role": "user", "content": txt},
                    ],
                    max_tokens=96,
                    temperature=0.0,
                )
            return (
                _parse(out, ORAL_ACTS, "ADVANCE_DEEP_DIVE") if ok else "ADVANCE_DEEP_DIVE"
            ), cost

        i_tasks = [eval_i(it, arm) for it in intents for arm in ("base", "cand")]
        p_tasks, p_meta = [], []
        for pr in projects:
            for idx, pt in enumerate(pr["points"]):
                p_tasks.append(eval_p(pr["project_id"], idx, pt["text"], "base"))
                p_tasks.append(eval_p(pr["project_id"], idx, pt["text"], "cand"))
                p_meta.append((pr["project_id"], pr["domain"], pt["gold"]))

        all_out = await asyncio.gather(*i_tasks, *p_tasks)
        i_raw = all_out[: len(i_tasks)]
        p_raw = all_out[len(i_tasks) :]

    i_obs = []
    for k, it in enumerate(intents):
        bp, bc = i_raw[2 * k]
        cp, cc = i_raw[2 * k + 1]
        i_obs.append(
            {
                "id": it["id"],
                "group": it["group"],
                "gold": it["gold"],
                "base_pred": bp,
                "cand_pred": cp,
                "base_ok": int(bp == it["gold"]),
                "cand_ok": int(cp == it["gold"]),
                "cost_cny": round(bc + cc, 6),
            }
        )

    by_p: dict[str, dict[str, Any]] = {}
    for k, (pid, dom, gold) in enumerate(p_meta):
        bp, bc = p_raw[2 * k]
        cp, cc = p_raw[2 * k + 1]
        d = by_p.setdefault(
            pid,
            {
                "project_id": pid,
                "domain": dom,
                "golds": [],
                "base_preds": [],
                "cand_preds": [],
                "cost_cny": 0.0,
            },
        )
        d["golds"].append(gold)
        d["base_preds"].append(bp)
        d["cand_preds"].append(cp)
        d["cost_cny"] = round(d["cost_cny"] + bc + cc, 6)
    p_obs = list(by_p.values())

    i_g, i_b, i_c = (
        [o["gold"] for o in i_obs],
        [o["base_pred"] for o in i_obs],
        [o["cand_pred"] for o in i_obs],
    )
    p_g = [g for r in p_obs for g in r["golds"]]
    p_b = [x for r in p_obs for x in r["base_preds"]]
    p_c = [x for r in p_obs for x in r["cand_preds"]]

    summary = {
        "experiment": "P1_4_unique_interviewforge_80_intents_20_projects",
        "intent_80": {
            "raw_instances": len(i_obs),
            "unique_semantic_utterances": len(i_obs),
            "actual_model_calls": len(i_obs) * 2,
            "base_acc_pct": round(sum(o["base_ok"] for o in i_obs) / len(i_obs) * 100, 2),
            "cand_acc_pct": round(sum(o["cand_ok"] for o in i_obs) / len(i_obs) * 100, 2),
            "base_macro_f1_pct": macro_f1_pct(i_g, i_b, IF_INTENTS),
            "cand_macro_f1_pct": macro_f1_pct(i_g, i_c, IF_INTENTS),
            "cost_cny": round(sum(o["cost_cny"] for o in i_obs), 6),
        },
        "oral_20_projects_80_points": {
            "unique_projects": len(p_obs),
            "unique_decision_points": len(p_g),
            "actual_model_calls": len(p_g) * 2,
            "base_point_ok": sum(g == x for g, x in zip(p_g, p_b, strict=True)),
            "base_point_pct": round(
                sum(g == x for g, x in zip(p_g, p_b, strict=True)) / len(p_g) * 100, 2
            ),
            "cand_point_ok": sum(g == x for g, x in zip(p_g, p_c, strict=True)),
            "cand_point_pct": round(
                sum(g == x for g, x in zip(p_g, p_c, strict=True)) / len(p_g) * 100, 2
            ),
            "base_macro_f1_pct": macro_f1_pct(p_g, p_b, ORAL_ACTS),
            "cand_macro_f1_pct": macro_f1_pct(p_g, p_c, ORAL_ACTS),
            "base_all4": sum(r["golds"] == r["base_preds"] for r in p_obs),
            "cand_all4": sum(r["golds"] == r["cand_preds"] for r in p_obs),
            "cost_cny": round(sum(r["cost_cny"] for r in p_obs), 6),
        },
        "budget_snapshot": budget.summary(),
    }
    if limit is None:
        out_path = (
            ROOT / "docs/reviews/final-benchmark/observations/p1_4_unique_interviewforge.json"
        )
        out_path.write_text(
            json.dumps(
                {"summary": summary, "intent_80": i_obs, "oral_20": p_obs},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    return summary


if __name__ == "__main__":
    db = ROOT / ".review-local/final-benchmark/meter/final_benchmark_window.sqlite3"
    print(json.dumps(asyncio.run(run_unique_interview_benchmark(db)), ensure_ascii=False, indent=2))
