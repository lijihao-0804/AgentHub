"""Local, content-free diagnostics for one independent ASR listen-back.

Unit-cost CER and edit counts follow JiWER's character model. Mandarin character
scoring and separate edit counts are also described in NIST's SCLITE guide.
https://github.com/jitsi/jiwer/blob/master/src/jiwer/process.py
https://github.com/usnistgov/SCTK/blob/master/doc/sclite.htm

The normalization, missing-evidence policy and lexical probes are local to v1.
Never infer spoken correctness, answer quality or a pass grade from these counts.
"""

import re
import unicodedata

VERSION = "voice-transcription-v1"
_MAX_CHARS = 2048  # Per utterance. Bound the alignment matrix, never score a prefix.

# Freeze a subset of public_cards/interview_cards vocabulary independently of
# runtime retrieval. In particular, never apply the runtime's homophone repairs.
_ZH = """
线程池 线程 进程 协程 并发 并行 同步 异步 死锁 互斥锁 互斥量 自旋锁 读写锁 锁
信号量 条件变量 临界区 原子性 可见性 有序性 阻塞 唤醒 调度 内存 堆 栈 垃圾回收
事务 回滚 提交 隔离级别 可重复读 读已提交 串行化 脏读 幻读 索引 主键 数据库
缓存 击穿 穿透 雪崩 一致性 分布式 幂等 去重 重试 补偿 消费端 生产者 消费者
队列 有界 无界 消息 代理 网关 负载均衡 字节流 套接字 边界 粘包 拆包 半包
缓冲区 转义 分隔符 握手 挥手 超时 重传 拥塞控制 流量控制 连接 协议 请求 响应
哈希 链表 数组 二叉树 二分 排序 递归 动态规划 复杂度 向量 检索 模型 推理
"""
_TERM = re.compile(
    r"[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*(?:\+\+|#)?|"
    + "|".join(sorted(_ZH.split(), key=len, reverse=True))
)
_DIGITS = "零〇一二两三四五六七八九十百千万亿"
_NUMBER = re.compile(
    rf"(?:百分之)?[正负+-]?(?:\d+(?:\.\d+)*|\.\d+|[{_DIGITS}]+(?:点[{_DIGITS}]+)?)%?"
)
_NEGATION = re.compile(
    r"没有|不|没|未|无|非|否|禁止|严禁|勿|拒绝|避免|"
    r"(?<![a-z])(?:not|no|never|without|cannot|[a-z]+n't)(?![a-z])"
)
_PROBES = {"term": _TERM, "number": _NUMBER, "negation": _NEGATION}


def _normalize(value: str) -> str:
    if not isinstance(value, str) or len(value) > _MAX_CHARS * 4:
        return ""
    text = unicodedata.normalize("NFKC", value).casefold().replace("−", "-").replace("’", "'")
    # Keep decimals, C++/C#, signs, percentages and comparison operators.
    text = re.sub(r"\.(?![0-9])|!(?!=)|[^\w.+#%<>=!/'-]", " ", text)
    text = re.sub(r"(?<![a-z])(?:[a-z] +)+[a-z](?![a-z])", lambda m: m[0].replace(" ", ""), text)
    text = re.sub(r"(?<=[一-鿿]) +(?=[一-鿿])", "", text)
    return text if any(c.isalnum() for c in text) else ""


def _align(ref: str, hyp: str) -> tuple[list[int], int, int, int]:
    """Map exact character hits to hypothesis offsets. Prefer diagonals on ties."""
    if ref == hyp:
        return list(range(len(ref))), 0, 0, 0
    previous = list(range(len(hyp) + 1))
    directions = [bytearray([2]) * len(previous)]
    for i, left in enumerate(ref, 1):
        row = [i]
        path = bytearray(len(previous))
        path[0] = 1
        for j, right in enumerate(hyp, 1):
            diagonal = previous[j - 1] + (left != right)
            delete, insert = previous[j] + 1, row[-1] + 1
            best = min(diagonal, delete, insert)
            path[j] = 0 if best == diagonal else 1 if best == delete else 2
            row.append(best)
        previous = row
        directions.append(path)

    hits = [-1] * len(ref)
    i, j = len(ref), len(hyp)
    substitutions = deletions = insertions = 0
    while i or j:
        move = directions[i][j]
        if move == 1:
            deletions += 1
            i -= 1
        elif move == 2:
            insertions += 1
            j -= 1
        else:
            i -= 1
            j -= 1
            if ref[i] == hyp[j]:
                hits[i] = j
            else:
                substitutions += 1
    return hits, substitutions, deletions, insertions


def _spans(pattern: re.Pattern[str], text: str) -> set[tuple[int, int]]:
    """Keep token boundaries even where CER ignores spaces, e.g. '1 5' vs '15'."""
    offsets = [0]
    for char in text:
        offsets.append(offsets[-1] + (char != " "))
    return {(offsets[m.start()], offsets[m.end()]) for m in pattern.finditer(text)}


def score_transcript(reference: str, actual: str) -> dict[str, int | float | bool | str | None]:
    """Compare independent text with a reference, without returning either text.

    Aggregate CER as sum(char_errors) / sum(reference_chars) over available pairs.
    CER may exceed one. Blank, invalid or oversized input gives null measures.
    A probe matches only a complete, contiguous, aligned occurrence on both sides.
    Recall needs reference occurrences. Changed needs occurrences on either side.
    Latin identifiers and Chinese terms are lexical proxies. Numeric spellings
    and negation markers are literal, with no claim about equivalence or scope.
    """
    left, right = _normalize(reference), _normalize(actual)
    ref, hyp = left.replace(" ", ""), right.replace(" ", "")
    available = bool(ref and hyp and max(len(ref), len(hyp)) <= _MAX_CHARS)
    result: dict[str, int | float | bool | str | None] = {
        "version": VERSION,
        "available": available,
        "reference_chars": len(ref) if available else None,
        "actual_chars": len(hyp) if available else None,
        "substitutions": None,
        "deletions": None,
        "insertions": None,
        "char_errors": None,
        "cer": None,
    }
    hits = []
    if available:
        hits, subs, dels, ins = _align(ref, hyp)
        errors = subs + dels + ins
        result.update(
            substitutions=subs,
            deletions=dels,
            insertions=ins,
            char_errors=errors,
            cer=errors / len(ref),
        )
    for name, pattern in _PROBES.items():
        expected = _spans(pattern, left) if available else set()
        observed = _spans(pattern, right) if available else set()
        matched = sum(
            (hits[a], hits[a] + b - a) in observed
            and hits[a:b] == list(range(hits[a], hits[a] + b - a))
            for a, b in expected
        )
        result[f"{name}_reference"] = len(expected) if available else None
        result[f"{name}_actual"] = len(observed) if available else None
        result[f"{name}_matches"] = matched if available else None
        result[f"{name}_recall"] = matched / len(expected) if expected else None
        result[f"{name}_changed"] = (
            not (len(expected) == matched == len(observed)) if expected or observed else None
        )
    return result
