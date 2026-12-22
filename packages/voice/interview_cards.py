"""Public interview notes. No user history, query cache, network or external index."""

import unicodedata

from packages.voice.public_cards import _TOKENS, _URL, _Card, _contains

# Same cue language and word boundaries as public_cards. An ampersand denotes
# co-occurrence. Only the fact, never the URL or the cue, goes into expert_messages.
_CARDS = (
    _Card(
        "interview.framing",
        "https://docs.python.org/3/howto/sockets.html#using-a-socket",
        "字节流&消息 字节流&边界 字节流&写 字节流&分帧 tcp&粘包 tcp&拆包 "
        "半包&缓冲 套接字&边界 socket&半包 读写&消息边界",
        "可靠有序字节流不保留发送边界，一次读取可能只有半条消息或含多条。"
        "按长度前缀、固定长度或可转义分隔符定界。接收端先累积数据，循环取出完整帧，"
        "不完整的头部或正文要保留在缓冲区，等下次读取再拼接。",
    ),
    _Card(
        "interview.delivery",
        "https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/"
        "standard-queues-at-least-once-delivery.html",
        "至少&投递&一次 至少一次&消息 重复投递&扣款 消息队列&扣款 消息&重复&扣 "
        "消息&重复&去重 消费端&业务编号 消费&确认&崩溃",
        "至少一次语义在系统承诺的投递范围和故障假设内允许重试与重复，不保证端到端不丢或只执行一次。"
        "消费端用稳定业务键，使去重记录与业务写入同事务，提交后再确认。"
        "外部扣款要向支付方复用同一幂等键，结果不明先查单或对账，不能只查本地表就重扣。",
    ),
    _Card(
        "interview.proxy",
        "https://www.rfc-editor.org/rfc/rfc9110.html#section-3.7",
        "正向代理 反向代理 代理&代表谁 代理&转发&区别 代理&网关&区别",
        "正向代理代表客户端转发请求，反向代理作为服务端入口接收请求并转交上游。"
        "区分时看它代表哪一方，是否显式配置、是否隐藏地址和是否负载均衡都不是必要判据。",
    ),
    _Card(
        "interview.sql_plan",
        "https://dev.mysql.com/doc/refman/8.4/en/explain.html",
        "慢sql sql&慢查询 sql&执行计划 mysql&慢查询 mysql&explain sql&explain mysql&索引失效 "
        "sql&优化 mysql&优化 mysql&执行计划 mysql&慢日志",
        "MySQL 先用 EXPLAIN 看访问路径和估算行数。EXPLAIN ANALYZE 会实际执行语句，"
        "宜在可控环境对照每个算子的估算行数、实际行数、循环次数和耗时，找最早出现偏差的环节。",
    ),
    _Card(
        "interview.sql_deadlock",
        "https://dev.mysql.com/doc/refman/8.4/en/innodb-deadlocks-handling.html",
        "innodb&死锁 mysql&死锁 数据库死锁 sql&死锁 事务死锁",
        "InnoDB 死锁时从最近的死锁报告还原持锁与等待关系。"
        "缩短事务、统一访问顺序并为锁定查询建合适索引。被回滚的一方需考虑重试整个事务，"
        "先核对外部副作用。",
    ),
    _Card(
        "interview.sql_lock",
        "https://dev.mysql.com/doc/refman/8.4/en/innodb-locking-reads.html",
        "skiplocked forupdate mysql&锁定读 innodb&当前读 mysql&抢任务",
        "InnoDB 在显式事务中可用 SELECT FOR UPDATE 锁定读取的记录。SKIP LOCKED 跳过已锁行，"
        "适合多个消费者领取队列任务，但结果可能不完整，不适合要求一致视图的查询。",
    ),
    _Card(
        "interview.redis_lock",
        "https://redis.io/docs/latest/develop/clients/patterns/distributed-locks/",
        "redis&分布式锁 redis&加锁 redis&解锁 redis&锁过期 setnx&锁",
        "单实例 Redis 可用 SET 加 NX、过期时间和唯一令牌获取锁，释放时原子比较令牌再删除。"
        "持有者暂停超过租期后仍可能继续写，关键资源须能拒绝过期持有者的操作。",
    ),
    _Card(
        "interview.redis_persistence",
        "https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/",
        "redis&持久化 redis&丢数据 redis&rdb redis&aof rdb&aof",
        "Redis 的 RDB 保存时点快照，故障时可能丢失快照后的写入。AOF 记录写操作，"
        "每秒刷盘通常仍有约一秒的丢失窗口。选型需比较容忍的数据损失、恢复时间和写入开销。",
    ),
    _Card(
        "interview.cache_aside",
        "https://learn.microsoft.com/en-us/azure/architecture/patterns/cache-aside",
        "缓存&数据库&一致 缓存双写 缓存一致性 先删缓存 先更新数据库 cacheaside 缓存&脏读",
        "旁路缓存未命中时读库再回填。更新通常先写库再失效缓存，先删除可能让并发读把旧值填回。"
        "两步仍非原子，需说明旧读回填和失效失败时能容忍多久的陈旧数据。",
    ),
    _Card(
        "interview.pool",
        "https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/ThreadPoolExecutor.html",
        "线程池&拒绝 线程池&队列 线程池&参数 线程池&打满 线程池&满了 线程池&调优 "
        "threadpoolexecutor",
        "Java 线程池通常先补到核心线程数，再尝试入队，队列满才继续扩到最大值，"
        "饱和后触发拒绝策略。无界队列可能积压，最大线程数难以发挥作用。"
        "评审时同时看排队时间和下游容量。",
    ),
    _Card(
        "interview.future",
        "https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/concurrent/CompletableFuture.html",
        "completablefuture java&异步编排 java&异步任务&线程池",
        "CompletableFuture 的非异步回调可能由完成前序任务的线程执行。"
        "未指定执行器的异步方法通常用公共 ForkJoinPool。阻塞任务可显式指定独立执行器，"
        "说明超时后底层工作是否仍在运行。",
    ),
    _Card(
        "interview.jvm_diag",
        "https://docs.oracle.com/en/java/javase/21/docs/specs/man/jcmd.html",
        "jcmd jvm&内存泄漏 java&内存泄漏 java&oom jvm&oom java&cpu飙高 jvm&排查 jvm&堆转储",
        "JVM 排障先分清线程忙、堆增长还是堆外占用。jcmd 的 Thread.print 可看线程栈，"
        "GC.class_histogram 可看类实例分布。直方图和堆转储可能高开销，单次对象数量不能证明泄漏。",
    ),
    _Card(
        "interview.g1",
        "https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-garbage-collector-tuning.html",
        "g1&停顿 g1&调优 g1&回收 g1&大对象 g1&巨型对象 g1&fullgc g1gc",
        "G1 出现长停顿先对照 GC 日志区分疏散失败、并发标记赶不上分配和巨型对象占用。"
        "核对堆余量、分配速率和巨型对象区域变化，再验证调参对吞吐与停顿的影响。",
    ),
    _Card(
        "interview.kafka",
        "https://kafka.apache.org/41/design/design/",
        "kafka&恰好一次 kafka&exactlyonce kafka&偏移量 kafka&重复消费 kafka&消息可靠 "
        "kafka&不丢 kafka&事务 kafka&消息丢失 kafka&投递语义",
        "Kafka 消费后先写结果再提交偏移量，期间崩溃可能重复处理。写回 Kafka "
        "时可把输出和偏移量纳入同一事务，下游使用已提交读。"
        "写外部数据库还需协调提交或按业务键去重。",
    ),
    _Card(
        "interview.outbox",
        "https://docs.aws.amazon.com/prescriptive-guidance/latest/cloud-design-patterns/transactional-outbox.html",
        "outbox 本地消息表 事务发件箱 消息&数据库&一致 mq&数据库&一致 消息&双写 消息幂等 "
        "消费幂等 消息重复消费 mq&重复消费 消息&重复&去重 消费&业务编号&去重 "
        "确认消息&写数据库 消费&确认&崩溃 消息&幂等 消息&至少&一次 消息&重复&扣 "
        "至少一次&扣款",
        "事务发件箱把业务变更和待发事件写进同一数据库事务。"
        "转发器可能在发送成功、标记完成前崩溃，导致重发。消费者应按稳定事件标识去重，"
        "并让去重与本地业务更新一起提交。",
    ),
    _Card(
        "interview.rabbit",
        "https://www.rabbitmq.com/docs/confirms",
        "rabbitmq&确认 rabbitmq&丢 rabbitmq&可靠 rabbitmq&ack 消费者确认&生产者确认",
        "RabbitMQ 发布确认反映生产者与代理之间的接收情况，不能证明消费者已处理。"
        "消费者在业务成功后手动确认；若处理成功后确认丢失，仍可能重投，需核验消费幂等。",
    ),
    _Card(
        "interview.retry",
        "https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/",
        "重试风暴 重试&幂等 重试&退避 重试&超时 接口&重复扣款 重试&雪崩",
        "超时只说明调用方没等到结果。先按请求标识核对副作用，再决定是否重试。"
        "对可安全重试的短暂故障，限制次数与总时间，集中在一层做有上限的指数退避并加入随机抖动。",
    ),
    _Card(
        "interview.incident",
        "https://sre.google/sre-book/effective-troubleshooting/",
        "线上故障 故障排查 线上排障 排查&接口慢 接口&突然变慢 接口&超时&排查 线上&延迟飙升 "
        "线上&排查",
        "故障追问先确认用户影响、起始时间和受影响范围，必要时先止损。用正常实例作对照，"
        "逐层提出可证伪假设并验证。只描述有证据的排查动作，区分相关现象与已确认根因。",
    ),
    _Card(
        "interview.attribution",
        "https://sre.google/workbook/canarying-releases/",
        "性能&归因 性能&证明 性能优化&证明 优化效果&证明 提升&归因 压测&对照 qps&提升 "
        "吞吐量&提升 延迟&降低&项目 项目&性能数据 性能提升&多少 压测&基线 项目&压测",
        "性能归因可用同期对照，保持请求构成、并发、资源和观测窗口可比，只改变待验证因素。"
        "同时看尾延迟、吞吐和错误率。没有基线、样本量和原始测量时，不能给出个人提升比例。",
    ),
    _Card(
        "interview.review",
        "https://sre.google/sre-book/postmortem-culture/",
        "故障复盘 事故复盘 项目&故障&复盘 项目&踩坑 线上事故 项目&最大挫折",
        "复盘按影响、时间线、触发条件、促成因素、缓解和验证组织。区分本人实际操作与团队决策，"
        "改进项明确负责人和验证方式。缺少亲历记录时只能给分析框架。",
    ),
    _Card(
        "interview.decision",
        "https://docs.aws.amazon.com/prescriptive-guidance/latest/architectural-decision-records/adr-process.html",
        "项目深挖 项目&追问 项目&职责 项目&负责什么 项目&负责了 项目&贡献 项目&难点 项目&亮点 "
        "面试&项目&介绍 介绍一下你的项目 项目&选型 技术选型 架构评审 设计取舍 方案&权衡 "
        "项目&取舍 项目&为什么用",
        "项目评审可追问目标与约束、候选方案、选择依据、代价和重新评估条件。"
        "要求用设计记录、变更或实测说明个人贡献与团队分工。未提供的经历、规模和收益保持未知。",
    ),
    _Card(
        "interview.percentile",
        "https://prometheus.io/docs/practices/histograms/",
        "p99&计算 p95&计算 p99&聚合 p99&平均 分位数&聚合 prometheus&直方图 prometheus&分位数",
        "多实例 P99 不能直接平均。经典 Prometheus 直方图需确保桶边界兼容，"
        "在相同窗口按桶上界汇总各实例桶计数的速率，再估算分位数。桶宽会影响精度。",
    ),
    _Card(
        "interview.rag",
        "https://learn.microsoft.com/en-us/azure/ai-foundry/concepts/evaluation-evaluators/rag-evaluators",
        "rag&评估 rag&评测 rag&召回 rag&幻觉 rag&项目 rag&准确率 检索增强生成&评估 "
        "知识库&召回率 检索&忠实度",
        "RAG 分开评估检索和生成。有相关性标注时检查前几条是否找全证据，"
        "再核对回答是否有检索依据、是否覆盖参考答案。忠实于错误材料仍可能答错，"
        "项目指标须说明样本与标注口径。",
    ),
    _Card(
        "interview.resume",
        "https://docs.langchain.com/oss/python/langgraph/interrupts",
        "langgraph&恢复 langgraph&中断 智能体&断点 智能体&审批 agent&审批 agent&断点 "
        "interrupt&resume",
        "LangGraph 中断恢复需要持久检查点和相同线程标识。恢复会从节点开头重新执行，"
        "中断前的副作用可能重复。可把写操作放到审批后独立节点，再按稳定业务键保证幂等。",
    ),
    _Card(
        "interview.agent_design",
        "https://www.anthropic.com/engineering/building-effective-agents",
        "agent&工作流 智能体&工作流 agent&选型 智能体&选型 agent&项目 智能体&项目 多智能体&必要",
        "智能体项目先说明任务能否预先拆成固定步骤。路径明确时优先验证简单工作流，"
        "步骤难以预判时再考虑模型自主选工具，并限定停止条件、成本和人工检查点。"
        "用同一组任务比较收益。",
    ),
    _Card(
        "interview.agent_eval",
        "https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents",
        "agent&评测 agent&评估 智能体&评测 智能体&评估 智能体&成功率 agent&成功率 工具调用&评估",
        "智能体评测先定义可观察的任务终态，核对真实业务状态和工具轨迹。每个任务重复试验，"
        "分别统计多次中至少一次成功和每次都成功，报告试验次数、成本及失败类型。",
    ),
    _Card(
        "interview.redis_latency",
        "https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/",
        "redis&延迟 redis&慢查询 redis&变慢 redis&阻塞 redis&卡顿",
        "Redis 延迟排查先区分客户端往返和服务器执行耗时。慢日志可查耗时命令，"
        "同时核对持久化分叉、系统调度和交换分区活动。慢日志为空也不能排除网络或宿主机抖动。",
    ),
)

_CUES = tuple(tuple(tuple(cue.split("&")) for cue in card.cues.split()) for card in _CARDS)
# Do not infer a JVM or storage engine from a different named platform.
_OTHER = {
    "interview.pool": (("python", "golang", "go", "rust", "c加加", "dotnet"), ("java", "jvm")),
    "interview.sql_plan": (("postgresql", "postgres", "sqlite", "oracle"), ("mysql",)),
    "interview.sql_lock": (("postgresql", "postgres", "sqlite", "oracle"), ("mysql", "innodb")),
    "interview.sql_deadlock": (("postgresql", "postgres", "sqlite", "oracle"), ("mysql", "innodb")),
}


def lookup_interview(query: str) -> list[dict[str, str]]:
    """Rank full cues by specificity. Ties follow the frozen catalog order."""
    if not isinstance(query, str) or not query:
        return []
    text = unicodedata.normalize("NFKC", query[-1024:]).lower()
    # Prevent joining fragments across a URL, and don't count terms inside it.
    tokens = _TOKENS.findall(_URL.sub(" urlseparator ", text).replace("+", "加"))
    compact = "".join(tokens)
    if not compact:
        return []
    boundaries = {0}
    end = 0
    for token in tokens:
        end += len(token)
        boundaries.add(end)

    def has(term: str) -> bool:
        return _contains(compact, term, boundaries)

    ranked = []
    for card, cues in zip(_CARDS, _CUES, strict=True):
        score = max(
            (sum(map(len, parts)) for parts in cues if all(map(has, parts))),
            default=0,
        )
        if not score:
            continue
        if card.id in _OTHER:
            exclude, include = _OTHER[card.id]
            if any(map(has, exclude)) and not any(map(has, include)):
                continue
        ranked.append((score, card))
    ranked.sort(key=lambda row: -row[0])
    return [{"id": card.id, "source": card.source, "fact": card.fact} for _, card in ranked[:2]]
