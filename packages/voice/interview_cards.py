"""Public interview notes. No user history, query cache, network or external index."""

import unicodedata

from packages.voice.public_cards import _TOKENS, _URL, _Card, _contains

# Same cue language and word boundaries as public_cards. An ampersand denotes
# co-occurrence. Only the fact, never the URL or the cue, goes into expert_messages.
_CARDS = (
    _Card(
        "interview.ranking",
        "https://www.postgresql.org/docs/current/functions-window.html",
        "排名&并列 名次&并列 并列&排名函数 并列&窗口函数 并列&下一位 并列&排第 "
        "排名&跳号 排名&断档 排名&连续 窗口函数&分数 窗口函数&排名 窗口函数&名次 "
        "窗口函数&第一 窗口函数&同分 窗口函数&比分 窗口函数&排第 窗口函数&跳号 "
        "成绩&同分&第二 同分&排名 同分&名次 dense_rank rank&row_number",
        "需要并列且名次不跳号时，用 DENSE_RANK，密集排名。按分数降序时两人同分第一，"
        "下个较低分会排第二。RANK 则跳号排第三。ROW_NUMBER 为每行分配单独序号。"
        "并列由窗口的全部排序键决定，不要加唯一编号打散同分组。",
    ),
    _Card(
        "interview.go_append",
        "https://go.dev/ref/spec#Appending_and_copying_slices",
        "go&append golang&append go&切片&追加 golang&切片&追加 切片&append&底层数组",
        "Go 的 append 返回追加后的切片。容量够时复用原底层数组，不够时分配新数组并复制。"
        "只要追加了元素，两种情况下都要使用返回的切片才能取得新长度，原切片变量不会自动变长。"
        "扩容后返回值还会指向新数组。",
    ),
    _Card(
        "interview.array_view",
        "https://numpy.org/doc/stable/user/basics.copies.html",
        "numpy&切片 numpy&视图 numpy&拷贝 numpy&索引 数组&切片&原数组",
        "先区分语言和库。NumPy 数组的普通切片生成视图，共享数据，修改元素可能影响原数组。"
        "需要独立数据可显式复制。NumPy 高级索引读取则产生副本。不能推广至所有语言或容器。",
    ),
    _Card(
        "interview.embedding_similarity",
        "https://developers.google.com/machine-learning/recommendation/overview/candidate-generation",
        "余弦&点积 余弦&向量 点积&召回 向量&模长&推荐",
        "非零向量的点积等于模长乘积乘以夹角余弦。余弦只看方向，点积还受长度影响。"
        "都归一化为单位向量时两者等价。热门项若模长更大，在正相关时可能更占优势，"
        "应验证归一化前后排序，不能直接推定成因。",
    ),
    _Card(
        "interview.sql_null",
        "https://www.postgresql.org/docs/current/functions-comparisons.html",
        "notin&null notin&空值 sql&空值&不在 sql&空值&集合",
        "在通常的 SQL 等值语义下，NOT IN 遇到相等值就为假。若没有相等值而列表含空值，"
        "结果为未知。两种情况都无法通过 WHERE 的真值筛选。需要区分空集合与含空值的集合。",
    ),
    _Card(
        "interview.http_denial",
        "https://www.rfc-editor.org/rfc/rfc9110.html#section-15.5.4",
        "401&403 四零一&四零三 401&四零三 403&四零一 "
        "403&登录 四零三&登录 403&权限 四零三&权限 403&认证 四零三&认证 "
        "401&认证 四零一&认证 401&鉴权 403&鉴权 认证失败&拒绝访问",
        "HTTP 四零一表示缺少对目标资源有效的认证凭据，服务器必须给出认证挑战。"
        "四零三表示服务器理解请求但拒绝履行。身份已知但权限不足只是一个例子，"
        "也可能是与身份无关的访问策略拒绝。不能从四零三推断已经登录或认证成功。",
    ),
    _Card(
        "interview.dns_ttl",
        "https://www.rfc-editor.org/rfc/rfc2181.html#section-8",
        "dns&ttl 域名&ttl 解析器&ttl dns&旧地址 域名&旧地址 域名&旧记录 域名&缓存时间",
        "DNS 记录的 TTL 以秒计，是通常可当作新鲜记录复用的时长上限。"
        "权威记录更新后，客户端或递归解析器仍可能复用未过期的旧地址。"
        "允许提前刷新、淘汰或缩短缓存时长，不能说必须等到期才查询，也不能保证届时全网同步。",
    ),
    _Card(
        "interview.retry_after",
        "https://www.rfc-editor.org/rfc/rfc9110.html#section-10.2.3",
        "retryafter&http retryafter&响应 retryafter&头 retryafter&header retryafter&格式 "
        "retryafter&日期 retryafter&秒 retryafter&等待 retryafter&过期 retryafter&解析 "
        "retryafter&429 retryafter&503 http&重试&响应头&等待 http&重试&响应头&日期",
        "HTTP 响应头 Retry-After 有两种格式。秒数是只含数字的非负十进制整数，从收到响应时起算，"
        "零秒有效，负数和小数无效。HTTP 日期表示绝对时刻，等到该时刻即可。"
        "如果日期已过，这个字段的剩余等待时间为零。是否能安全重试还要另行判断。",
    ),
    _Card(
        "interview.python_csv",
        "https://docs.python.org/3/library/csv.html#csv.reader",
        "python&csv&换行 python&csv&跨行 python&csv&多行 python&csv&newline "
        "python&csv&回车 python&csv&crlf csvreader&newline csvreader&换行 "
        "csvreader&跨行 csvreader&多行 csvreader&crlf csvreader&open csv&open&newline",
        "Python 用 csv.reader 读文件时，按文本模式打开文件，把 open 的 newline 参数设为空字符串。"
        "这样文本层识别各种行尾，但保留原始换行符。默认值 None 会把回车和回车换行统一成换行符。"
        "把文件对象交给解析器。按当前 CSV 格式正确加引号的字段可以跨行，字段内的换行属于数据，"
        "一条记录可能占多行。",
    ),
    _Card(
        "interview.coverage",
        "https://coverage.readthedocs.io/en/latest/branch.html",
        "分支覆盖 语句覆盖 代码覆盖&条件 可执行语句&分支 所有语句&分支 "
        "测试&行覆盖 覆盖率&分支 全部语句&判断 branchcoverage",
        "语句覆盖关注各处可执行语句是否执行，分支覆盖还要求每个可能的跳转都走过。"
        "例如先令计数为零，若开关打开就加一，最后返回计数。没有否则分支的语句。"
        "只测打开就执行了全部语句，但从判断直接跳到返回的假路径没测。"
        "在两个分支里各写一遍相同语句仍然算两处，不能用它举这个反例。",
    ),
    # Match the topic suffix of db.join and net.http_cache. The API keeps the
    # more specific explanation instead of spending both slots on one topic.
    _Card(
        "interview.join",
        "https://www.postgresql.org/docs/current/queries-table-expressions.html#QUERIES-JOIN",
        "左连接&条件 左外连接&条件 左联接&条件 左外联接&条件 左连接&过滤 左外连接&过滤 "
        "左连接&筛 左外连接&筛 左联接&筛 左外联接&筛 左连接&右表 左外连接&右表 "
        "左连接&where 左外连接&where "
        "左连接&消失 左连接&保留 左外连接&保留 左联接&保留 左外联接&保留 "
        "左连接&丢行 左外连接&丢行 leftjoin&where leftouterjoin&where leftjoin&过滤 "
        "leftjoin&条件 外连接&on&where 左表&右表&保留 左表&右表&过滤 连接后&右表&条件",
        "左外连接先按连接条件找匹配。把右表的状态限制放在匹配条件里，"
        "没有合格匹配的左行仍保留，右侧补空值。放到连接后的过滤条件里，"
        "只保留判断为真的行。要求右侧状态等于某个值会滤掉补空行，允许空值的条件则未必。"
        "如果右表有匹配行却都不合格，事后再允许空值也补不回被过滤的左行。",
    ),
    _Card(
        "interview.http_cache",
        "https://www.rfc-editor.org/rfc/rfc9111.html#section-4.3.4",
        "缓存&304 http&304 浏览器&304 状态码&304 响应码&304 304&响应体 "
        "缓存&三零四 状态码&三零四 浏览器&三零四 缓存再验证 缓存重新验证 协商缓存&过期 "
        "浏览器&缓存&过期 浏览器&缓存&到期 浏览器&缓存&失效 http&缓存&过期 "
        "http&缓存&到期 缓存&条件请求 etag&过期 etag&304 ifnonematch&304",
        "缓存过期只说明副本不再新鲜，资源可能没变。浏览器可带原实体标签或最后修改时间发条件请求。"
        "验证通过时，三零四响应不带正文，缓存按响应头更新匹配条目的元数据并复用已有正文。"
        "资源已变时，普通条件读取通常返回二百和新正文。再验证仍有网络往返。",
    ),
    _Card(
        "interview.visibility_timeout",
        "https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/"
        "sqs-visibility-timeout.html",
        "可见性超时 消息&不可见时间 队列&visibilitytimeout sqs&可见性 sqs&续期 "
        "队列&消息&隐藏&一段时间 消息&领走&隐藏 领取消息&隐藏 消息被领取&隐藏 "
        "消息&隐藏&消费者 队列&领取&隐藏 队列&领走&看不见 消息&消费者&看不到 "
        "队列&消息&不可见 队列&消息&再次可见 队列&领走&再领 队列&领走&其他消费者 "
        "队列&消息&又能拿到 消息&隐藏&超时 消息&消费&可见时间 "
        "消息&领走&消费者 消息&其他消费者&领取 消息&消费者&再领 任务&消费者&又被领 "
        "队列&超时&续期 消息&超时&续期 消费者&消息&续期 队列&长任务&续期 "
        "消息队列&续租 消息&没处理完&再领 队列&没做完&又被领 消息&超时&重新领取 "
        "队列&长时间&重复拿到 队列&重复领取 长任务&重复领取 长任务&重复消费 "
        "消息&处理超时&重复 消息&消费超时&重复 消息&重复&处理太久",
        "在采用可见性超时的队列中，领取后消息暂时隐藏，其他消费者通常领不到。到期仍未删除，"
        "其他消费者就可能再次领取，原任务也可能还在运行。长任务可按进度定期续期，"
        "业务提交成功后再确认删除。续期不能保证只执行一次，消费端仍需按稳定业务键做幂等。",
    ),
    _Card(
        "interview.scaling_leakage",
        "https://scikit-learn.org/stable/common_pitfalls.html#data-leakage",
        "标准化&训练集 标准化&测试集 标准化&验证集 标准化&数据泄漏 标准化&数据泄露 "
        "标准化&交叉验证 标准化&划分数据 标准化&切分数据 标准化&数据集&划分 "
        "归一化&训练集 归一化&测试集 归一化&验证集 "
        "特征缩放&泄漏 训练集&测试集&均值 训练集&标准差 standardscaler&泄漏 "
        "standardscaler&训练集 standardscaler&测试集",
        "按特征做标准化时，先划分数据，只用训练集估计均值和标准差，"
        "再用同一组参数变换验证集、测试集和新样本。先在全量数据上估计参数，"
        "即使没用标签也会泄漏测试集的分布信息，使评估可能偏乐观。"
        "交叉验证时每一折都只在该折的训练部分重新拟合。",
    ),
    _Card(
        "interview.binary_float",
        "https://docs.python.org/3/tutorial/floatingpoint.html#representation-error",
        "浮点&误差 浮点&精度 浮点&表示 浮点&舍入 浮点&不相等 浮点&相加 "
        "二进制&小数&精确 二进制&小数&表示 二进制&十分之一 double&精度 float&精度",
        "有限位二进制浮点数只能精确表示一部分数。比如二分之一能精确表示，"
        "十分之一在二进制中无限循环，只能取邻近的可表示值。运算时还可能再次舍入，"
        "所以结果与十进制直算可能有细微差别。格式化只改变显示，不能恢复丢失的精度。",
    ),
    _Card(
        "interview.money",
        "https://www.postgresql.org/docs/current/datatype-numeric.html#DATATYPE-NUMERIC-DECIMAL",
        "金额&浮点 金额&存储 金额&存到 金额&类型 金额&数据库 金额&精度 金额&小数 金额&字段 "
        "金额&double 金额&float 金额&decimal 金额&整数 货币&浮点 货币&精度 "
        "价格&浮点 价格&字段 价格&decimal 钱&浮点数 钱&double 余额&浮点 余额&精度 "
        "账本&浮点 记账&浮点 货款&浮点 单价&浮点 账务&小数",
        "金额需要精确到约定单位。可用精确十进制类型，明确总位数和小数位数，"
        "或按币种约定的最小单位存整数，检查范围。二进制浮点数无法精确表示某些十进制金额，"
        "反复计算可能累积误差。"
        "税费和分摊仍需约定舍入时点、规则和尾差处理，超出列的小数位数也可能被舍入。",
    ),
    _Card(
        "interview.key_expiry",
        "https://redis.io/docs/latest/commands/set/",
        "redis&覆盖&过期 redis&set&过期 redis&set&ttl redis&覆盖&有效期 keepttl",
        "普通 SET 成功覆盖后清除已有过期时间。Redis 六点零起可在同一个写入命令上"
        "加保留原过期时间的选项 KEEPTTL。保留原截止时刻不同于重新指定一段时长。"
        "口头回答先讲语义，避免连续拼读多个相似命令。",
    ),
    _Card(
        "interview.open_reference",
        "https://man7.org/linux/man-pages/man2/unlink.2.html",
        "文件&删除&空间 文件&删&进程 文件&删&句柄 文件&删&写入 日志&删&磁盘 unlink&文件",
        "Linux 删除文件名只解除一个目录链接。通常必须同时满足硬链接数归零、所有进程"
        "对该文件的最后一个打开引用都已释放，才可回收占用。关注继承和复制的描述符。"
        "可先查仍打开已删除文件的进程，再按应用操作规程重新打开日志。",
    ),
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
        "核心线程&无界队列 核心线程&入队 threadpoolexecutor",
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
    _Card(
        "interview.spring_proxy",
        "https://docs.spring.io/spring-framework/reference/core/aop/proxying.html",
        "spring&自调用 spring&内部调用 spring&事务失效 spring&同类调用 spring&aop&代理 "
        "transactional&自调用 transactional&失效 spring&事务&不生效 spring&事务&自己调用",
        "Spring 代理模式下，目标对象用 this 调自己的方法会绕过代理，"
        "内层事务注解不会单独生效，外层已有事务仍可能存在。可拆到另一个 Bean 并通过代理调用。"
        "换成类代理也不能修复自调用。",
    ),
    _Card(
        "interview.spring_propagation",
        "https://docs.spring.io/spring-framework/reference/data-access/transaction/declarative/"
        "tx-propagation.html",
        "spring&事务&传播 spring&传播行为 spring&requiresnew spring&nested&事务 transactional&传播 "
        "事务&requiresnew required&requiresnew 事务&unexpectedrollbackexception",
        "Spring 的 REQUIRED 通常加入外层事务，内层标为仅回滚时，外层提交可能收到 "
        "UnexpectedRollbackException。REQUIRES_NEW "
        "独立提交或回滚，外层仍占连接，要考虑连接池耗尽。NESTED "
        "在支持时用同一物理事务的保存点局部回滚。",
    ),
    _Card(
        "interview.spring_rollback",
        "https://docs.spring.io/spring-framework/reference/data-access/transaction/declarative/"
        "rolling-back.html",
        "spring&事务&回滚 spring&异常&回滚 spring&受检异常 transactional&回滚 "
        "transactional&异常 transactional&rollbackfor",
        "Spring 声明式事务按默认规则对抛出到拦截器的 RuntimeException 和 "
        "Error 回滚，受检异常默认不触发回滚。可用 rollbackFor 指定异常类型。"
        "方法内部捕获后正常返回，拦截器看不到该异常，还要查事务是否已标成仅回滚。",
    ),
    _Card(
        "interview.class_init",
        "https://docs.oracle.com/javase/specs/jls/se21/html/jls-12.html#jls-12.4.1",
        "jvm&类初始化 java&类初始化 java&静态初始化 java&静态代码块 jvm&静态代码块 "
        "java&静态常量&初始化 jvm&静态常量&初始化",
        "Java 类加载和初始化是两个阶段。"
        "首次创建实例、调用该类声明的静态方法或读取它声明的非常量静态字段会触发初始化。"
        "通过子类名读取父类声明的字段不会因此初始化子类。读取编译期常量也不触发声明类初始化。",
    ),
    _Card(
        "interview.java_wait",
        "https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/lang/Object.html#wait()",
        "java&wait&锁 java&wait&唤醒 java&wait&循环 java&wait&notify objectwait&锁 wait&notifyall "
        "java&虚假唤醒",
        "Java 调用 Object.wait 须先持有该对象的监视器。等待时只释放这个监视器，"
        "返回前重新竞争它。notify 只选择一个等待者，通知者仍持锁。条件可能已变化，"
        "也可能虚假唤醒，所以用 while 重新检查条件。",
    ),
    _Card(
        "interview.implicit_commit",
        "https://dev.mysql.com/doc/refman/8.4/en/implicit-commit.html",
        "mysql&隐式提交 mysql&ddl&事务 mysql&ddl&回滚 mysql&truncate&回滚 "
        "mysql&建表&回滚 mysql&临时表&事务",
        "MySQL 8.4 中，普通 CREATE TABLE、ALTER TABLE 和 "
        "TRUNCATE TABLE 会先隐式提交当前事务，之后回滚也撤不回此前的写入。CREATE "
        "TEMPORARY TABLE 不会隐式提交，但回滚也不会移除刚建的临时表。",
    ),
    _Card(
        "interview.redis_eviction",
        "https://redis.io/docs/latest/develop/reference/eviction/",
        "redis&淘汰 redis&内存满 redis&内存打满 redis&maxmemory redis&noeviction redis&内存&不够",
        "Redis 达到内存上限后按策略处理。allkeys 从全部键中选，volatile "
        "只选设了过期时间的键，没有候选时表现如 noeviction，需增加内存的写命令会报错。"
        "LRU 近似看最近使用时间，LFU 近似看访问频率。淘汰可发生在到期前。",
    ),
    _Card(
        "interview.fork_cow",
        "https://man7.org/linux/man-pages/man2/fork.2.html",
        "linux&fork&内存 linux&fork&复制 fork&写时复制 fork&copyonwrite fork&页表 fork&cow",
        "Linux 的 fork 为子进程建立独立地址空间，复制页表并用写时复制共享私有页。"
        "父或子写入仍共享的私有页时才需要分离，不能据此认为 fork 零成本。"
        "共享映射的写入仍可被另一方看到。",
    ),
    _Card(
        "interview.http_idempotence",
        "https://www.rfc-editor.org/rfc/rfc9110.html#section-9.2.2",
        "http&幂等 put&delete&幂等 post&put&幂等 http&重复删除",
        "HTTP 幂等看多次相同请求对服务器的预期效果是否与一次相同。PUT 和 DELETE "
        "具有幂等语义，重复删除时响应码可以不同。POST 默认没有这一保证，"
        "连接中断后自动重试需要额外依据。",
    ),
    _Card(
        "interview.kafka_order",
        "https://kafka.apache.org/41/configuration/producer-configs/",
        "kafka&顺序消息 kafka&消息顺序 kafka&保序 kafka&有序 kafka&乱序 kafka&顺序消费 "
        "kafka&分区&顺序 kafka&顺序发送 kafka&maxinflight kafka&保证顺序",
        "Kafka 同一生产者向同一分区发送时，若未启用幂等且允许多个请求在途，"
        "前批失败重试可能晚于后批写入。可启用符合配置约束的幂等生产，或限制在途请求为一。"
        "这个保证不跨分区，也不保证并发业务处理的完成顺序。",
    ),
    _Card(
        "interview.rank_fusion",
        "https://www.elastic.co/docs/reference/elasticsearch/rest-apis/reciprocal-rank-fusion",
        "rag&混合检索 rag&混合召回 rag&rrf rrf&融合 rrf&检索 bm25&向量&融合 "
        "混合检索&融合 倒数排名融合",
        "混合检索可用倒数排名融合。每路把文档名次加上排名常数，再取倒数，"
        "最后对同一文档的各路贡献求和。名次从一开始，未入该路候选窗口贡献为零。"
        "这样无需直接相加量纲不同的原始分数。",
    ),
    _Card(
        "interview.rerank",
        "https://www.sbert.net/examples/sentence_transformer/applications/retrieve_rerank/"
        "README.html",
        "rag&重排 rag&rerank rag&reranker 检索&重排 召回&重排 向量检索&reranker 双塔&交叉编码器",
        "两阶段检索先快速取候选，再让交叉编码器联合读取问题和每个候选并打分重排。"
        "重排无法找回候选集外的证据。先看相关片段是否进候选，再查精排后位置。"
        "扩大候选集会增加重排开销。",
    ),
    _Card(
        "interview.mcp_errors",
        "https://modelcontextprotocol.io/specification/2025-06-18/server/tools",
        "mcp&工具&失败 mcp&工具&错误 mcp&iserror mcp&工具&异常 mcp&错误处理 mcp&错误码",
        "MCP 2025 年 6 月版区分协议错误和工具执行错误。未知工具等协议错误走 "
        "JSON-RPC 错误响应。业务执行失败可在工具结果里标记 isError 为真，供模型理解。"
        "只看传输成功不能判定工具操作成功。",
    ),
    _Card(
        "interview.prefix_cache",
        "https://docs.vllm.ai/en/stable/features/automatic_prefix_caching/",
        "vllm&前缀缓存 vllm&前缀复用 vllm&prefixcaching 大模型&前缀缓存 "
        "推理&前缀缓存 kv缓存&前缀 kvcache&前缀",
        "vLLM 自动前缀缓存复用相同词元前缀的 KV 计算，节省预填充时间，"
        "不直接减少逐词元解码时间。把稳定内容放在前面，检查实际词元命中率。共享前缀短或生成很长时，"
        "端到端收益可能很小。",
    ),
    _Card(
        "interview.chunked_prefill",
        "https://docs.vllm.ai/en/stable/configuration/optimization/",
        "vllm&分块预填 vllm&chunkedprefill vllm&maxnumbatchedtokens 分块预填充&解码",
        "vLLM V1 开启分块预填充时优先调度解码，用剩余词元预算处理预填充，放不下的长提示分块。"
        "较小的批次词元预算通常有利于降低输出词元间延迟，较大预算可改善首词元延迟。"
        "要按实际负载同时测两者。",
    ),
)

_CUES = tuple(tuple(tuple(cue.split("&")) for cue in card.cues.split()) for card in _CARDS)
# Do not infer a library, JVM or storage engine from a different named platform.
_OTHER = {
    "interview.retry_after": (
        ("sql", "mysql", "postgresql", "redis", "kafka", "rabbitmq"),
        ("http", "响应头", "header"),
    ),
    "interview.python_csv": (
        (
            "java",
            "opencsv",
            "golang",
            "go",
            "rust",
            "javascript",
            "csharp",
            "dotnet",
            "php",
            "csvhelper",
        ),
        ("python",),
    ),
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
        if term == "csvreader" and _contains(compact, "csv点reader", boundaries):
            return True
        return _contains(compact, term, boundaries)

    ranked = []
    for card, cues in zip(_CARDS, _CUES, strict=True):
        score = max(
            (sum(map(len, parts)) for parts in cues if all(map(has, parts))),
            default=0,
        )
        if not score:
            continue
        if (
            card.id == "interview.python_csv"
            and not has("csvreader")
            and any(map(has, ("pandas", "readcsv", "csvwriter", "dictwriter", "写入", "写出")))
        ):
            continue
        if card.id in _OTHER:
            exclude, include = _OTHER[card.id]
            if any(map(has, exclude)) and not any(map(has, include)):
                continue
        ranked.append((score, card))
    ranked.sort(key=lambda row: -row[0])
    return [{"id": card.id, "source": card.source, "fact": card.fact} for _, card in ranked[:2]]
