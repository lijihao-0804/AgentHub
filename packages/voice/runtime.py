"""One authorized turn. All stream state and backpressure are local to this call."""

import asyncio
import re
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import asynccontextmanager
from time import perf_counter

from . import duplex, policy, practice
from .ambiguity import assess
from .brief import check_candidate, check_speech_fields
from .contracts import (
    MAX_INPUT_BYTES,
    MAX_OUTPUT_BYTES,
    MAX_SPEECH_CHARS,
    Emit,
    InterviewCue,
    Lookup,
    TurnStats,
    VoiceError,
    VoiceProvider,
)
from .fact_guard import check_answer
from .lexicon import interview_terms
from .policy import needs_role_review, role_review_messages
from .practice_turn import PracticeTurn
from .verification import calculation_evidence


@asynccontextmanager
async def _stream[T](iterator: AsyncIterator[T]):
    """Also close a suspended upstream generator on downstream failure."""
    try:
        yield iterator
    finally:
        close = getattr(iterator, "aclose", None)
        if close is not None:
            await close()


_PAIRS = {
    "(": ")",
    "（": "）",
    "[": "]",
    "【": "】",
    "{": "}",
    "“": "”",
    "‘": "’",
    "「": "」",
    "『": "』",
    "《": "》",
    "〈": "〉",
    "`": "`",
    '"': '"',
}
# At a soft pause keep conditions, negations and incomplete predicates attached
# to their object. In particular the fact guard must see the whole assertion.
_DEPENDENT = re.compile(
    r"^(?:当|若|假如|如果|只有|只要|除非|仅当|虽然|即使|尽管|对于|在|因为|要是|无论|不管)"
    r"|(?:不能|不会|并非|无法|不是|而非|并不|不一定|未必|没有|不|没|未|无|否|"
    r"可以|能够|必须|需要|可能|应该|是|为|能|会|让|保证|意味着|包括|比如|例如|"
    r"隔离级别|读已提交|读提交|执行计划|生成计划|估算|队列|前提下|时|下|之前|之后|的话)$"
)
_TRANSITION = re.compile(r"因此|所以|然后|接下来|与此同时|但是|不过|否则")
_WORD_END = re.compile(r"[a-zA-Z]{4,}$")
_STOPS = "。！？；!?;\n"


def _wildcard(text: str, index: int) -> bool:
    # A generic type argument can end the current token before its closing '>'.
    prefix = text[:index].rstrip()
    return prefix.endswith("<") or (prefix.endswith(",") and prefix.rfind("<") > prefix.rfind(">"))


def _boundary(text: str, first: bool, *, hard_only: bool = False) -> int:
    """Release clear stops immediately, and use lookahead for ambiguous ones.

    Like Pipecat's SimpleTextAggregator, decide on the stream of characters,
    independently of where the provider happens to split its tokens. The
    pending buffer is already bounded by MAX_SPEECH_CHARS.
    """
    stack = []
    for i, char in enumerate(text, 1):
        if stack and char == stack[-1]:
            stack.pop()
        elif char in _PAIRS:
            stack.append(_PAIRS[char])
        elif not stack:
            if char == "?" and _wildcard(text, i - 1):
                continue
            # Wait for lookahead on ASCII '!' (negation, !=, !==). A final
            # exclamation still leaves with the tail at normal stream EOF.
            if char == "!" and (
                i == 1 or i == len(text) or text[i] == "=" or text[i - 2].isspace()
            ):
                continue
            # No lookahead needed for an unambiguous Mandarin full stop.
            # Batch short subsequent sentences to avoid tiny TTS commits.
            if char in _STOPS and i >= (2 if first else 12):
                if any(c.isalnum() for c in text[: i - 1]):
                    return i
            if hard_only:
                continue
            if char == "." and i >= (5 if first else 12):
                # A trailing dot alone might be part of 3.14, a.b or U.S.
                word = _WORD_END.search(text[: i - 1])
                if (
                    word
                    and word[0].lower() not in {"prof", "dept", "approx", "misc"}
                    and re.match(r"\s+[A-Z一-鿿]", text[i:])
                ):
                    return i
            # Never split at an arbitrary character budget, a space in an
            # English phrase, or an ASCII comma (numbers and argument lists).
            comma = char == "，" and i >= (8 if first else 24)
            if comma or (i >= (19 if first else 33) and _TRANSITION.match(text, i - 1)):
                prefix = text[: i - 1].strip()
                if prefix and "一" <= prefix[-1] <= "鿿" and not _DEPENDENT.search(prefix):
                    return i if comma else i - 1
    return 0


def _checked_batch(
    question: str, segment: str, cards: list[dict], held_cut: int, tentative: bool
) -> str | None:
    """Keep TTS batching separate from the guard's single-assertion scope.

    None holds a provisional claim until a possible refutation arrives.
    """
    offset = 0
    while offset < len(segment):
        rest = segment[offset:]
        end = _boundary(rest, True, hard_only=True) or len(rest)
        clause = rest[:end]
        replacement = check_answer(question, clause, cards)
        if not replacement and "，" in clause:
            # Short follow-up sentences may bypass the initial soft pause.
            # Mark it only for the guard, retaining any qualification after it.
            pause = held_cut - offset
            if not 0 < pause < end:
                pause = _boundary(clause, True)
            if 0 < pause < end and clause[pause - 1] == "，":
                marked = clause[: pause - 1] + "；" + clause[pause:]
                replacement = check_answer(question, marked, cards)
        if replacement:
            if tentative and end == len(rest):
                return None
            return segment[:offset] + replacement
        offset += end
    return segment


# Streaming references (no dependency): LiveKit's buffered context and
# Pipecat's punctuation lookahead. Apply only to a complete, standalone ask.
# https://github.com/livekit/agents/blob/main/livekit-agents/livekit/agents/tokenize/basic.py
# https://github.com/pipecat-ai/pipecat/blob/main/src/pipecat/utils/text/simple_text_aggregator.py
_REQUEST = re.compile(
    r"请(?:你)?(?:先)?(?:简述|描述|介绍|说明|解释|讲讲|说说|谈谈|举例|比较|分析|讲一下|说一下)"
    r"|(?:please\s+)?(?:describe|explain|compare|outline|walk me through)\s+",
    re.I,
)


def _first_question(text: str, *, imperative: bool = False) -> str:
    """Only outer punctuation can end a probe, including when tokens split pairs."""
    if not any(c in text for c in ("?", "？", "。", ".")):
        return ""
    text = text.lstrip()
    stack = []
    outer = list(text)
    request = _REQUEST.match(text) if imperative else None
    for i, char in enumerate(text):
        if stack and char == stack[-1]:
            stack.pop()
        elif char in _PAIRS:
            stack.append(_PAIRS[char])
        elif not stack:
            if char in "?？" and not (char == "?" and _wildcard(text, i)):
                return _trim_probe(text[: i + 1], "".join(outer[: i + 1]))
            if request and (char == "。" or char == "." and _boundary(text, True) == i + 1):
                clause = text[:i].strip()
                # Require an object. Never release an introductory instruction
                # or condition while waiting for the actual question.
                obj = clause[request.end() :].strip()
                if (
                    sum(c.isalnum() for c in obj) >= 3
                    and not _DEPENDENT.search(clause)
                    and not re.fullmatch(r"(?:一下)?(?:这个|以下|下列|如下)(?:问题|内容|情况)", obj)
                ):
                    return text[: i + 1].strip()
                request = None
        if stack:
            outer[i] = "_"
    return ""


def _trim_probe(question: str, outer: str) -> str:
    """Avoid turning an inner list or a qualification into a separate probe."""
    # Trim only an independent second question. Do not split a list of objects
    # ("如何对比吞吐量以及延时？") or a dependent conditional clause.
    clauses = re.split(r"[,，；;]\s*(?:以及|还有|另外|同时|其次|并且|再问一下)", outer, maxsplit=1)
    ask = r"如何|怎么|怎样|哪|什么|为何|为什么|是否|能否|多少|吗|还是"
    if (
        len(clauses) == 2
        and all(re.search(ask, clause) for clause in clauses)
        and not _DEPENDENT.search(clauses[0].rstrip())
    ):
        return question[: len(clauses[0])].rstrip() + "？"
    # A single question mark may still hide two independent requests.
    pieces = re.split(r"[,，；;]", outer)
    cut = 0
    for i in range(1, len(pieces)):
        cut += len(pieces[i - 1]) + 1
        # A complete question and a request for an example can share a
        # question mark. Keep the latter when the first clause is conditional.
        prefix = pieces[i - 1].strip()
        if (
            re.search(r"如何|怎么|怎样|哪些|哪个|什么|为何|多少", prefix)
            and not _DEPENDENT.search(prefix)
            and not prefix.endswith(("时候", "情况下", "情形下", "要是"))
            and re.match(
                r"(?:你)?(?:能否|可否|能不能|可以|请)(?:再)?举(?:一?个|出|例)",
                pieces[i].lstrip(),
            )
        ):
            return question[: cut - 1].rstrip() + "？"
        if (
            re.search(ask, pieces[i - 1])
            and not re.search(r"不|未|没|无|而非|并非", pieces[i])
            and not pieces[i - 1].endswith(
                ("时", "时候", "的话", "情况下", "之后", "之前", "前提下")
            )
            and re.match(
                r"(?:具体|那|又|你又|当时|后续|可以|再|依据|原因|理由|为什么|如何|怎么)",
                pieces[i],
            )
            and re.search(ask, pieces[i])
        ):
            return question[: cut - 1].rstrip() + "？"
    return question


async def run_turn(
    *,
    provider: VoiceProvider,
    frames: AsyncIterable[bytes],
    emit: Emit,
    stats: TurnStats,
    lookup: Lookup,
    previous: InterviewCue | None = None,
    exercise: PracticeTurn | None = None,
) -> str:
    # The producer admits at most seven clauses and a final tail, with at
    # most MAX_SPEECH_CHARS in total. Let it finish validating the tail
    # while the first audio plays instead of blocking at the third clause.
    segments: asyncio.Queue[str | None] = asyncio.Queue(maxsize=8)
    input_end: float | None = None
    emitted = asyncio.Lock()
    synthesized = ""
    first_commit = True
    revoked = asyncio.Event()
    owner = asyncio.current_task()

    def check_active() -> None:
        # A provider may finish a pending read even after cancellation.
        if owner.cancelling() or asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        if revoked.is_set():
            raise VoiceError("revoked")

    def mark(key: str) -> None:
        if input_end is None:
            raise VoiceError("incomplete_input")
        stats.timings.setdefault(key, round((perf_counter() - input_end) * 1000, 3))

    async def send(item: dict[str, str] | bytes) -> None:
        if isinstance(item, dict):
            check_speech_fields(item["text"])
        async with emitted:
            check_active()
            await emit(item)

    async def enqueue(segment: str) -> None:
        nonlocal first_commit
        check_active()
        if first_commit:
            mark("first_phrase_ms")
        await segments.put(segment)
        if first_commit:
            first_commit = False
            # A non-full queue.put and a buffered model iterator need not
            # suspend. Give the warm speaker a turn before draining usage.
            await asyncio.sleep(0)

    async def audio() -> AsyncIterator[bytes]:
        nonlocal input_end
        total = 0
        async for frame in frames:
            if not isinstance(frame, bytes) or not frame or len(frame) % 2:
                raise VoiceError("invalid_input_pcm")
            total += len(frame)
            if total > MAX_INPUT_BYTES:
                raise VoiceError("input_limit")
            yield frame
        if not total:
            raise VoiceError("empty_input")
        input_end = perf_counter()

    async def route(text: str) -> str:
        question = previous.question if previous else ""
        mode = policy.interview_mode(text, question)
        kind = policy.intent(text)
        if mode in ("interview", "project") and kind not in ("control", "social"):
            # A candidate's short answer need not look like a technical question.
            kind = "tech"
        review = kind == "tech" and not previous and needs_role_review(text, mode)
        if kind == "ambiguous" or review:
            messages = (
                role_review_messages(text) if review else policy.classification_messages(text)
            )
            stats.classifier_called = True
            label = ""
            async with _stream(
                provider.generate(messages, purpose="classifier", max_tokens=4, usage=stats.usage)
            ) as stream:
                async for part in stream:
                    check_active()
                    label += part
                    if len(label) > 16:
                        raise VoiceError("invalid_intent")
            label = label.strip()
            if review and label not in ("1", "4", "5"):
                raise VoiceError("invalid_intent")
            if review and label == "1":
                mode = "answer"
            if label in ("4", "5"):
                kind = "tech"
                mode = "project" if label == "4" else "interview"
            else:
                kind = {"1": "tech", "2": "control", "3": "social"}.get(label)
        if kind not in ("tech", "control", "social"):
            raise VoiceError("invalid_intent")
        stats.intent = kind
        if kind == "tech":
            stats.interview_mode = mode
            if (
                previous
                and previous.mode == "project"
                and mode == "interview"
                and policy.continue_project(text)
            ):
                stats.interview_mode = "project"
        mark("routing_ms")
        return kind

    async def conduct(text: str, turn: PracticeTurn) -> str:
        state = turn.state
        if state is None:
            raise VoiceError("protocol")
        step = practice.plan(state, text)
        stats.intent = "tech"
        stats.interview_mode = step.mode
        mark("routing_ms")
        if step.reopened is not None:
            turn.previous = step.reopened.history[-1].question
        if step.local_question or step.action in {"replay", "pause", "verify"}:
            # Local questions and held answers still use the same speech
            # guards, synthesis and consent gates. No model call or filler.
            local = step.local_question or (step.piece.prompt if step.piece else turn.previous)
            if step.action == "verify":
                stats.recognition_review = True
            answer = turn.complete(text, local, step)
            await send(dict(type="answer", text=answer))
            await enqueue(answer)
            await segments.put(None)
            return answer
        if step.finished:
            # Retrieve against exactly the exchange admitted for review. An
            # earlier or superseded claim must not supply an unrelated fact.
            pairs = practice.review_pairs(state, text)
            cards = lookup(pairs[-1].question + " " + pairs[-1].response)[:2] if pairs else []
        elif step.verification or step.action in {"variant", "counterexample"}:
            cards = []
        else:
            cards = lookup(step.candidate(text))[:2]
        messages = practice.messages(state, text, step, cards)
        stats.evidence_count = len(cards)
        stats.expert_called = True
        content = answer = ""

        async def deliver(value: str) -> str:
            if not value:
                raise VoiceError("empty_answer")
            original = value
            value = turn.complete(text, value, step)
            if step.finished and value != original:
                stats.fact_corrected = True
            await send(dict(type="answer", text=value))
            await enqueue(value)
            return value

        # Only one question at a time. A review must be checked in full before
        # sharing any of it, even when a provider streams fragments of a brief.
        async with _stream(
            provider.generate(messages, purpose="expert", max_tokens=300, usage=stats.usage)
        ) as stream:
            async for part in stream:
                check_active()
                if not part:
                    continue
                mark("expert_first_token_ms")
                if answer:
                    continue
                content += part
                if len(content) > MAX_SPEECH_CHARS:
                    raise VoiceError("speech_limit")
                if (
                    not step.finished
                    and not step.verification
                    and step.mode in ("interview", "project")
                ):
                    answer = _first_question(content, imperative=True)
                    if answer:
                        answer = await deliver(answer)
        if not answer:
            answer = content.strip()
            answer = await deliver(answer)
        await segments.put(None)
        return answer

    async def produce() -> str:
        nonlocal previous
        async with _stream(audio()) as source:
            raw = await provider.recognize(source, stats.usage)
        mark("asr_final_ms")
        check_speech_fields(raw)
        if exercise and exercise.state is not None:
            check_candidate(raw)
            raw = interview_terms(raw, exercise.state.brief.role)
        text = policy.normalize(raw)
        check_speech_fields(text)
        if not text.strip():
            raise VoiceError("empty_transcript")
        if previous and policy.resets_topic(text):
            previous = None
        await send(dict(type="transcript", text=policy.correct_terms(raw)))
        if exercise and exercise.state is not None:
            return await conduct(text, exercise)
        chat = duplex.conversation(text)
        if chat:
            kind = stats.intent = "social"
            stats.interview_mode = None
            mark("routing_ms")
        else:
            kind = await route(text)
        if kind != "tech":
            answer = (
                await duplex.converse(provider, text, stats, mark)
                if chat
                else policy.simple_answer(text, kind)
            )
            policy.admit_speech(answer)
            await send(dict(type="answer", text=answer))
            await enqueue(answer)
        else:
            cards = lookup(text)[:2]
            asking = stats.interview_mode in ("project", "interview")
            calculation = None
            if not asking:
                review = assess(text)
                stats.recognition_review = review.risk
                if not review.risk:
                    calculation = calculation_evidence(text)
                stats.computed_check = calculation is not None
            prior_question = previous.question if previous else ""
            if (not asking and practice.standalone_definition(text, prior_question)) or (
                previous
                and previous.mode == "project"
                and stats.interview_mode == "interview"
                and not policy.continue_project(text)
            ):
                prior_question = ""
            messages = policy.expert_messages(
                text,
                cards,
                mode=stats.interview_mode,
                previous_question=prior_question,
                calculation=calculation,
            )
            stats.evidence_count = len(cards)
            stats.expert_called = True
            answer = pending = ""
            whitespace = ""
            first = True
            tts_count = 0
            tts_tail = ""
            held_cut = 0
            reason = not asking and policy.needs_reasoning(text)
            stats.reasoning_requested = reason
            intro = ""
            candidate = ""

            async def publish(segment: str, *, tentative: bool = False) -> bool:
                nonlocal answer, first, tts_count, tts_tail
                # Check complete clauses before either text or audio leaves the
                # process. Never splice a correction onto a known bad claim.
                checked = _checked_batch(text, segment, cards, held_cut, tentative)
                if checked is None:
                    return False
                if checked != segment:
                    stats.fact_corrected = True
                    segment = checked
                policy.admit_speech(segment)
                policy.admit_speech(answer + segment)
                answer += segment
                await send(dict(type="answer", text=answer))
                # Keep the tail intact once seven commits have gone out.
                # Some providers include earlier context in later usage counts.
                # Bound fan-out without skipping any per-clause checks.
                if tts_count < 7:
                    await enqueue(segment)
                    tts_count += 1
                    if first and intro:
                        # The opener used the initial yield. Give an idle
                        # speaker the expert's first clause before a buffered tail.
                        await asyncio.sleep(0)
                else:
                    tts_tail += segment
                first = False
                return True

            expert = provider.generate(
                messages,
                purpose="reasoning" if reason else "expert",
                max_tokens=2048 if reason else 240,
                usage=stats.usage,
            )
            relay = duplex.relay(
                provider,
                text,
                expert,
                stats,
                mark,
                enabled=reason and not stats.recognition_review and policy.allow_foreground(text),
                revoked=revoked,
            )
            async with _stream(expert), _stream(relay):
                async for opener, part in relay:
                    check_active()
                    if opener:
                        policy.admit_speech(part)
                        stats.foreground_used = stats.introduction = True
                        answer = intro = part
                        await send(dict(type="answer", text=answer))
                        await enqueue(answer)
                        tts_count = 1
                        continue
                    if not part:
                        continue
                    mark("expert_first_token_ms")
                    if asking:
                        # Start synthesis at the first complete question and
                        # drain the stream for billing without voicing a second.
                        if answer:
                            continue
                        candidate += part
                        if len(candidate) > MAX_SPEECH_CHARS:
                            raise VoiceError("speech_limit")
                        answer = _first_question(candidate, imperative=True)
                        if answer:
                            policy.admit_speech(answer)
                            await send(dict(type="answer", text=answer))
                            await enqueue(answer)
                        continue
                    if stats.fact_corrected:
                        # Finish consuming the original stream for billing.
                        continue
                    if len(answer) + len(pending) + len(whitespace) + len(part) > MAX_SPEECH_CHARS:
                        raise VoiceError("speech_limit")
                    # Hold trailing whitespace until the next word. A final newline
                    # after an already committed clause cannot form a TTS request.
                    chunk = whitespace + part
                    part = chunk.rstrip()
                    whitespace = chunk[len(part) :]
                    if not part:
                        continue
                    pending += part
                    if intro and first and pending.startswith(intro):
                        pending = pending[len(intro) :].lstrip()
                    # A verified quantity may be followed by an equivalent
                    # percentage, an exception or a refutation. A comma is not
                    # a safe point to commit either half of that assertion.
                    while cut := _boundary(
                        pending, first, hard_only=bool(held_cut) or calculation is not None
                    ):
                        if not await publish(
                            pending[:cut], tentative=pending[cut - 1] not in _STOPS
                        ):
                            held_cut = cut
                            continue
                        held_cut = 0
                        pending = pending[cut:]
                        if stats.fact_corrected:
                            pending = ""
                            break
            if asking and not answer and candidate.strip():
                # An imperative such as "请先简述你的职责。" is a legitimate opener.
                answer = candidate.strip()
                policy.admit_speech(answer)
                await send(dict(type="answer", text=answer))
                await enqueue(answer)
            # Streaming can split an ellipsis, repeated stops or a trailing
            # comma into a standalone last chunk. Do not bill a pause as a
            # sentence. Preserve operators, digits and technical symbols.
            if pending and not (answer and re.fullmatch(r"[\s。！？!?；;，,、…．.]+", pending)):
                await publish(pending)
            if not answer.strip() or answer == intro:
                raise VoiceError("empty_answer")
            policy.admit_speech(answer)
        if kind == "tech" and tts_tail:
            policy.admit_speech(tts_tail)
            await segments.put(tts_tail)
        await segments.put(None)
        return answer

    async def consume() -> None:
        nonlocal synthesized
        total = 0
        async with provider.speaker(stats.usage) as speak:
            done = False
            while not done and (segment := await segments.get()) is not None:
                check_active()
                # Do not wait for the next clause. After first sound, coalesce
                # already admitted text accumulated during playout to avoid
                # repeated commits and re-billing of the same prefix.
                while synthesized and not segments.empty():
                    following = segments.get_nowait()
                    if following is None:
                        done = True
                        break
                    segment += following
                    policy.admit_speech(segment)
                stats.tts_started += 1
                audible = False
                if not synthesized:
                    mark("tts_begin_ms")
                async with _stream(speak(segment)) as stream:
                    async for pcm in stream:
                        check_active()
                        if not isinstance(pcm, bytes) or not pcm or len(pcm) % 2:
                            raise VoiceError("invalid_output_pcm")
                        total += len(pcm)
                        if total > MAX_OUTPUT_BYTES:
                            raise VoiceError("output_limit")
                        if not audible:
                            start = len(pcm) - len(pcm.lstrip(b"\x00"))
                            if start == len(pcm):
                                continue
                            pcm = pcm[start - start % 2 :]
                            audible = True
                            mark("tts_first_audio_ms")
                        await send(pcm)
                if not audible:
                    raise VoiceError("silent_audio")
                stats.tts_finished += 1
                synthesized += segment

    # Start the speaker independently of ASR. Neither side can outlive the turn.
    speaker = asyncio.create_task(duplex._watch_revocation(revoked, consume))
    producer = asyncio.create_task(duplex._watch_revocation(revoked, produce))
    try:
        answer, _ = await asyncio.gather(producer, speaker)
        check_active()
        stats.script_matched = synthesized == answer
        if not stats.script_matched:
            raise VoiceError("script_mismatch")
        return answer
    except asyncio.CancelledError:
        # Cancellation can interrupt the receipt drain even after the last
        # PCM block. Preserve reported counts, never infer missing usage.
        stats.usage.complete = False
        raise
    finally:
        for task in (producer, speaker):
            if not task.done():
                task.cancel()
        await asyncio.gather(producer, speaker, return_exceptions=True)
        if revoked.is_set() or stats.tts_started != stats.tts_finished:
            stats.usage.complete = False
