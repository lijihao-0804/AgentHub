"""Turn-local foreground and concurrent expert. No shared dialogue or detached work."""

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing

from packages.voice import foreground, policy
from packages.voice.contracts import TurnStats, VoiceError, VoiceProvider

# Keep provider completion order independent of the order of speech.
# https://openai.com/index/continuous-voice-interaction-with-gpt-live/
# https://docs.livekit.io/agents/logic/turns/
_FRONT_DEADLINE = 1.65
_CONVERSATION = re.compile(
    r"(?:(?:你好|面试官好|我|今天|现在|面试前|有点|有些|很|太|挺|还是|第一次|马上|要|"
    r"开始|参加|技术|面试|紧张|焦虑|怕答错|没信心|怎么办|能不能|可以|陪我|跟我|先|帮我|"
    r"放松|聊聊|聊两句|热身|鼓励我|打个招呼|打打气|一下|吗|吧|啊|呢|了)\s*)++"
)


def conversation(text: str) -> bool:
    """Only small talk and interview warm-ups. Never replace a factual reply."""
    s = policy._compact(text)
    return bool(
        (_CONVERSATION.fullmatch(s) and re.search("紧张|怕答错|没信心|热身|打打气|鼓励我", s))
        or policy._CHAT.fullmatch(s)
        or re.fullmatch(r"你好[呀啊]?|您好|面试官好|你是谁|早上好|晚上好|嗨", s)
    )


def welcome_messages(text: str) -> list[dict[str, str]]:
    return policy._messages(
        "你是中文语音面试搭档。像同事一样简短自然地回应当前这句话。"
        "对方问身份就介绍自己；想聊聊就问他想聊什么；面试热身可以请他用一句话介绍熟悉的项目。"
        "只在对方提到紧张时安抚，不给医疗建议。只用汉字和中文标点，不用表情符号。"
        "合计不超过四十字。不要评价胜算或能力，不猜测任何经历，不索取隐私，"
        "不要声称已读取资料、保存信息或完成操作。只说适合朗读的中文。",
        json.dumps({"utterance": text}, ensure_ascii=False),
        [],
    )


async def _foreground(provider, text, messages, stats, mark, *, dialogue=False, ready=None) -> str:
    stats.foreground_called = True
    candidate = ""
    try:
        async with asyncio.timeout(3.0 if dialogue else _FRONT_DEADLINE):
            stream = provider.generate(
                messages, purpose="foreground", max_tokens=80, usage=stats.usage
            )
            async with aclosing(stream):
                async for fragment in stream:
                    if not fragment:
                        continue
                    if not candidate:
                        mark("foreground_first_token_ms")
                    candidate += fragment
                    if len(candidate) > 160:
                        raise VoiceError("speech_limit")
                    # The first Mandarin sentence is the entire speech unit.
                    # Never stream a prefix of a noun or a partial JSON object.
                    # Drain the same request for usage and authorization errors.
                    if ready is not None and not ready.done() and not candidate.startswith("{"):
                        sentence, stop, _ = candidate.partition("。")
                        if stop:
                            line = foreground.accept(text, sentence + stop)
                            mark("foreground_ready_ms")
                            ready.set_result(line)
            if ready is not None and ready.done():
                return ready.result()
            mark("foreground_ready_ms")
        if dialogue:
            line = re.sub(r"[~～〜]+", "，", candidate.strip()).strip("， ")
            if (
                not re.search(r"[一-鿿]{2}", line)
                or not re.fullmatch(r"[一-鿿，。！？、：；,.?!“”‘’—…（）()「」 ]{2,65}", line)
                or re.search(
                    r"保证|肯定能|必过|一定能|已经|手机号|微信|身份证|邮箱|密码|真实姓名|上传", line
                )
            ):
                raise VoiceError("invalid_voice_text")
            return line
        return foreground.accept(text, candidate)
    except (VoiceError, TimeoutError) as exc:
        stats.usage.complete = False
        if isinstance(exc, VoiceError) and exc.code == "revoked":
            raise
        if dialogue:
            raise VoiceError("voice_generate") from None
        return ""


async def converse(provider, text, stats, mark) -> str:
    line = await _foreground(provider, text, welcome_messages(text), stats, mark, dialogue=True)
    stats.foreground_used = True
    return line


async def _first(stream: AsyncIterator[str]) -> str:
    async for chunk in stream:
        if chunk and chunk.strip():
            return chunk
    raise VoiceError("empty_answer")


async def _watch_revocation(revoked: asyncio.Event | None, operation, *args, **kwargs):
    # Signal inside the failing task. Waiting for the race or gather to unwind
    # leaves a ready PCM reader free to publish during stream cleanup.
    try:
        return await operation(*args, **kwargs)
    except VoiceError as exc:
        if revoked is not None and exc.code == "revoked":
            revoked.set()
        raise


async def _race(
    provider: VoiceProvider,
    text: str,
    expert: AsyncIterator[str],
    stats: TurnStats,
    mark: Callable[[str], None],
    *,
    enabled: bool,
    revoked: asyncio.Event | None,
) -> AsyncIterator[tuple[bool, str]]:
    """Only a complete, accepted foreground utterance can precede visible expert text.

    Never charge for a second speech channel or synthesize speculative expert output.
    If the expert wins, any late opener is discarded. Allow its receipt to arrive
    while the expert streams, but never wait for it to end a turn.
    """
    messages = []
    if enabled and not stats.recognition_review:
        try:
            if policy.allow_foreground(text):
                messages = foreground.messages(text)
        except VoiceError:
            # Narrower than expert admission. Do not delegate sensitive prompts.
            pass
    if not messages:
        try:
            async for chunk in expert:
                yield False, chunk
        except VoiceError as exc:
            # Direct reads have no worker watching them. Fence PCM before
            # the caller starts closing the expert (which may suspend).
            if revoked is not None and exc.code == "revoked":
                revoked.set()
            raise
        return
    pending = asyncio.create_task(_watch_revocation(revoked, _first, expert))
    ready = asyncio.get_running_loop().create_future()
    front = asyncio.create_task(
        _watch_revocation(revoked, _foreground, provider, text, messages, stats, mark, ready=ready)
    )
    try:
        await asyncio.wait((pending, front, ready), return_when=asyncio.FIRST_COMPLETED)
        # Recheck the floor at dispatch, including ties and a concurrent denial.
        line = ""
        if front.done():
            line = front.result()
        elif ready.done():
            line = ready.result()
        if line and not pending.done():
            yield True, line
        # A late opener is silent, but a denial on its authorization path
        # invalidates the whole turn, including a currently stalled expert.
        while True:
            if not pending.done() and not front.done():
                await asyncio.wait((pending, front), return_when=asyncio.FIRST_COMPLETED)
            if front.done():
                front.result()
            try:
                chunk = await pending
            except StopAsyncIteration:
                return
            yield False, chunk
            if front.done():
                break
            pending = asyncio.create_task(_watch_revocation(revoked, anext, expert))
        front.result()
        async for chunk in expert:
            yield False, chunk
    except VoiceError as exc:
        # Once the foreground is done, expert reads run in this task.
        if revoked is not None and exc.code == "revoked":
            revoked.set()
        raise
    finally:
        for task in (front, pending):
            if not task.done():
                if task is front and stats.foreground_called:
                    stats.usage.complete = False
                if not task.cancelling():
                    task.cancel()
        await asyncio.gather(front, pending, return_exceptions=True)


async def relay(
    provider: VoiceProvider,
    text: str,
    expert: AsyncIterator[str],
    stats: TurnStats,
    mark: Callable[[str], None],
    *,
    enabled: bool,
    revoked: asyncio.Event | None = None,
) -> AsyncIterator[tuple[bool, str]]:
    """Suppress only a repeated opening sentence, even across token boundaries."""
    openings: set[str] = set()
    pending = ""
    if revoked is None:
        revoked = asyncio.Event()

    def check_active() -> None:
        # A provider may swallow cancellation and return a final fragment.
        # Check before dispatch, before touching the prefix and again at EOF.
        if asyncio.current_task().cancelling():
            stats.usage.complete = False
            raise asyncio.CancelledError
        if revoked.is_set():
            raise VoiceError("revoked")

    check_active()
    async with aclosing(
        _race(provider, text, expert, stats, mark, enabled=enabled, revoked=revoked)
    ) as parts:
        async for intro, chunk in parts:
            check_active()
            if intro:
                # Only the checked unit goes to synthesis. Equivalent noun
                # frames are for comparison only, never additional speech.
                spoken = foreground._handoff(text, chunk)
                if not spoken:
                    continue
                openings = foreground._opening_forms(chunk, spoken)
                chunk = spoken
            elif openings:
                pending += chunk
                # Hold only a possible duplicate. A different predicate, a
                # negation or an unfinished sentence must pass through intact.
                body, stop, tail = pending.partition("。")
                prefix = body.strip().replace(" ", "")
                if not stop and len(pending) <= 64 and any(s.startswith(prefix) for s in openings):
                    continue
                chunk = tail if stop and prefix in openings else pending
                openings.clear()
                pending = ""
                if not chunk:
                    continue
            yield intro, chunk
            # The consumer may have suspended us to enqueue the opener.
            # Do not start another potentially stalled read after revocation.
            check_active()
        # A cancelled foreground can report denial during the existing join
        # at expert EOF. Do not release a buffered tail or report success.
        check_active()
        if pending:
            yield False, pending
