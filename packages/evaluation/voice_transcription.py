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


# Independent sidecar only. The archived benchmark validates the exact v1 keys.
# Chinese ITN distinction between digit strings, positional units and signs:
# https://github.com/wenet-e2e/WeTextProcessing/blob/master/itn/chinese/rules/cardinal.py
# https://docs.python.org/3/library/unicodedata.html#unicodedata.decimal
FIDELITY_VERSION = "voice-fidelity-v3.1"
_DECIMAL = str.maketrans("零〇一二两三四五六七八九", "001223456789")
_PLACES = {"千": 1000, "百": 100, "十": 10}
_FIGURE = r"[\d零〇一二两三四五六七八九]"
_QUANTITY = re.compile(
    rf"(?P<sign>[正负+-]?)(?P<percent>百分之)?(?P<inner>[正负+-]?)"
    rf"(?P<whole>\d+(?:,\d+)+|[\d{_DIGITS}]+|(?=\.\d))(?P<tail>(?:[点.]{_FIGURE}+)*)"
    r"(?P<suffix> *%)?"
)
# Avoid treating common non-count words as standalone numbers or negatives.
_WORDS = re.compile(r"一致|一定|一起|一般|一样|唯一|统一|二叉|万一|非常|未来|是否")
_POLARITY = re.compile(
    r"没有|禁止|严禁|拒绝|避免|[不没未无非否勿]|"
    r"(?<![a-z0-9_])(?:not|no|never|without|cannot|[a-z]+n't)(?![a-z0-9_])"
)
_UNIT = re.compile(
    r" *(毫秒|微秒|纳秒|秒|分钟|小时|字节|比特|位|次|个|天|"
    r"(?:ms|us|ns|s|min|h|gb|mb|kb|b)(?![a-z]))"
)
_TIME_UNITS = {"毫秒": "ms", "微秒": "us", "纳秒": "ns", "秒": "s", "分钟": "min", "小时": "h"}
_PER = r"次|毫秒|秒|分钟|小时|天|个"
_RATE_PREFIX = re.compile(rf"每({_PER}) *")
_RATE_SUFFIX = re.compile(rf" */ *({_PER}|ms|s|min|h)(?![a-z])")
_PRODUCT = re.compile(r" *(乘以|乘|×|\*) *")
_FRACTION = re.compile(r" *(分之|/) *")
_BOUND = re.compile(
    r"(?:不超过|不少于|不低于|不高于|不大于|不小于|不等于|至少|至多|超过|低于|高于|"
    r"大于等于|小于等于|大于|小于|等于|>=|<=|!=|==|[≥≤≠<>=])$"
)


def _figures(text: str) -> str:
    return "".join(
        str(unicodedata.decimal(c)) if c.isdecimal() else c for c in text.translate(_DECIMAL)
    )


def _cardinal(text: str) -> str | None:
    """Only canonical groups, with explicit zeroes across missing places."""
    digits = _figures(text)
    if not digits:
        return None
    if "," in digits:
        if re.fullmatch(r"[1-9]\d{0,2}(?:,\d{3})+", digits):
            return digits.replace(",", "")
        return None
    if "万" in digits:
        if digits.count("万") != 1:
            return None
        high, low = digits.split("万")
        upper = _cardinal(high)
        if not upper or len(upper) > 4 or upper.startswith("0"):
            return None
        if not low:
            return upper + "0000"
        lower = _cardinal(low.removeprefix("0"))
        if not lower or len(lower) > 4 or lower.startswith("0"):
            return None
        if low.startswith("0") != (len(lower) < 4):
            return None  # 一万二 does not determine a value.
        return upper + lower.zfill(4)
    if digits.isdecimal():
        return digits  # Keep leading zeros in codes.
    if not re.fullmatch(r"(?:[1-9]千)?(?:0?[1-9]百)?(?:0?[1-9]?十)?(?:0?[1-9])?", digits):
        return None
    value = 0
    for digit, unit in re.findall(r"([1-9]?)([千百十])", digits):
        value += int(digit or 1) * _PLACES[unit]
    if digits[-1].isdigit():
        value += int(digits[-1])
    # Require the standard reading. In particular 一百二 may mean 120 or 102.
    reading = ""
    gap = False
    for unit, place in (*_PLACES.items(), ("", 1)):
        digit = value // place % 10
        if digit:
            reading += ("0" if gap else "") + str(digit) + unit
            gap = False
        elif reading:
            gap = True
    if digits == reading or (10 <= value < 20 and digits == reading[1:]):
        return str(value)
    return None


def _quantity_key(match: re.Match[str]) -> str | None:
    whole = _cardinal(match["whole"] or "0")
    if whole is None or (match["percent"] and match["suffix"]):
        return None
    if match["sign"] and match["inner"]:
        return None
    sign = (match["sign"] or match["inner"]).replace("负", "-").replace("正", "+")
    tail = _figures(match["tail"]).replace("点", ".")
    return sign + whole + tail + ("%" if match["percent"] or match["suffix"] else "")


def _operand(text: str, first: re.Match[str]) -> tuple[str | None, int]:
    """Treat a simple fraction as one ordered operand, never evaluate or reduce it."""
    key = _quantity_key(first)
    end = first.end()
    sep = _FRACTION.match(text, end)
    if not sep or not (second := _QUANTITY.match(text, sep.end())):
        return key, end
    other = _quantity_key(second)
    end = second.end()
    if not key or not other or not all(re.fullmatch(r"[+-]?\d+", n) for n in (key, other)):
        return None, end
    sign = key[0] if key[0] in "+-" else ""
    numerator, denominator = key[len(sign) :], other
    if sep[1] == "分之":
        numerator, denominator = denominator, numerator
        if numerator[0] in "+-":
            if sign:
                return None, end
            sign, numerator = numerator[0], numerator[1:]
    if denominator.lstrip("+-").startswith("0") or re.match(r" *(?:/|分之) *\d", text[end:]):
        return None, end
    return f"{sign}{numerator}/{denominator}", end


def _fidelity_text(text: str):
    # Preserve token boundaries before removing spaces for character alignment.
    text = unicodedata.normalize("NFKC", text).casefold().replace("−", "-").replace("’", "'")
    text = re.sub(rf"(?<=[正负+-])\s+(?=[\d{_DIGITS}.])", "", text)
    text = re.sub(r"[^\w.,+×*#%<>=!/'≥≤≠-]", " ", text)
    ignored = {i for m in _WORDS.finditer(text) for i in range(*m.span())}
    numbers = {}
    negatives = set()
    chars = []
    pos = 0
    unresolved = set()
    after_number = False
    while pos < len(text):
        if text[pos] == " ":
            pos += 1
            continue
        start = len(chars)
        product = _PRODUCT.match(text, pos) if after_number else None
        prefix = _RATE_PREFIX.match(text, pos)
        offset = product.end() if product else prefix.end() if prefix else pos
        quantity = _QUANTITY.match(text, offset) if offset not in ignored else None
        after_number = False
        if quantity:
            key, end = _operand(text, quantity)
            unit = _UNIT.match(text, end)
            label = unit[1] if unit else ""
            suffix = _RATE_SUFFIX.match(text, unit.end() if unit else end)
            per = prefix[1] if prefix else suffix[1] if suffix else ""
            if prefix and suffix:
                key = None
            raw = text[pos : suffix.end() if suffix else end]
            if product and key:
                key = "×" + key
            chars.extend(key or raw)
            if key is None:
                unresolved.add((start, len(chars)))
            pos = end
            after_number = not per
            bound = _BOUND.search("".join(chars[max(0, start - 4) : start]))
            normalized_unit = _TIME_UNITS.get(label, label)
            if per:
                normalized_unit += "/" + _TIME_UNITS.get(per, per)
                pos = suffix.end() if suffix else unit.end() if unit else end
            numbers[start, len(chars)] = (
                raw,
                normalized_unit,
                "=" if bound and bound[0] == "等于" else bound[0] if bound else "",
                (quantity["sign"] or quantity["inner"]) in ("-", "负"),
            )
            if per:
                chars.extend(normalized_unit)
        elif pos not in ignored and (negative := _POLARITY.match(text, pos)):
            chars.extend(negative[0])
            negatives.add((start, len(chars)))
            pos = negative.end()
        else:
            chars.append(text[pos])
            pos += 1
    return "".join(chars), numbers, negatives, unresolved


def score_fidelity_v3(reference: str, actual: str) -> dict[str, int | bool | str | None]:
    """Call alongside score_transcript, never as a replacement in a v1 packet.

    Compare complete aligned number and negation occurrences. Value includes
    order, signs, precision and percent. Unit and bound changes concern matched numbers
    only. Notation-only concerns numbers, not the rest of the utterance.
    Unsupported numerals abstain unless an independent change is established.
    No evidence gives null flags. These are lexical alerts, not semantic grades.
    """
    result: dict[str, int | bool | str | None] = {
        "version": FIDELITY_VERSION,
        "available": False,
        "number_reference": None,
        "number_actual": None,
        "number_matches": None,
        "number_unresolved": None,
        "number_value_changed": None,
        "number_notation_changes": None,
        "number_notation_only": None,
        "unit_changed": None,
        "bound_changed": None,
        "negation_reference": None,
        "negation_actual": None,
        "negation_matches": None,
        "negation_changed": None,
    }
    for value in (reference, actual):
        if not 0 < len(_normalize(value).replace(" ", "")) <= _MAX_CHARS:
            return result
    ref, left, neg_ref, unknown_left = _fidelity_text(reference)
    hyp, right, neg_hyp, unknown_right = _fidelity_text(actual)
    if max(len(ref), len(hyp)) > _MAX_CHARS:
        return result
    hits, *_ = _align(ref, hyp)

    def aligned(a: int, b: int) -> tuple[int, int]:
        end = hits[a] + b - a
        return (hits[a], end) if hits[a:b] == list(range(hits[a], end)) else (-1, -1)

    pairs = [
        (item, right[key])
        for span, item in left.items()
        if span not in unknown_left
        and (key := aligned(*span)) in right
        and key not in unknown_right
    ]
    unresolved = len(unknown_left) + len(unknown_right)
    changed: bool | None = not len(left) == len(pairs) == len(right)
    if unresolved:
        # Only compare independently resolved positions. Never certify an
        # entire utterance from a partial match or ignore a separate sign flip.
        changed = None
        if len(left) == len(right):
            for a, b in zip(left, right, strict=True):
                x, y = ref[slice(*a)], hyp[slice(*b)]
                if a not in unknown_left and b not in unknown_right:
                    if x != y:
                        changed = True
                elif left[a][3] != right[b][3]:
                    changed = True
    notation = sum(a[0] != b[0] for a, b in pairs)
    units = any(a[1] != b[1] for a, b in pairs)
    bounds = any(a[2] != b[2] for a, b in pairs)
    neg_hits = sum(aligned(*span) in neg_hyp for span in neg_ref)
    result.update(
        available=True,
        number_reference=len(left),
        number_actual=len(right),
        number_matches=len(pairs),
        number_unresolved=unresolved,
        number_value_changed=changed if left or right else None,
        number_notation_changes=notation,
        number_notation_only=bool(notation and not changed and not units and not bounds)
        if (left or right) and changed is not None
        else None,
        unit_changed=units if any(a[1] or b[1] for a, b in pairs) else None,
        bound_changed=bounds if any(a[2] or b[2] for a, b in pairs) else None,
        negation_reference=len(neg_ref),
        negation_actual=len(neg_hyp),
        negation_matches=neg_hits,
        negation_changed=(
            not len(neg_ref) == neg_hits == len(neg_hyp) if neg_ref or neg_hyp else None
        ),
    )
    return result
