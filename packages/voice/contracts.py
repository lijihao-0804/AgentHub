"""Neutral, transient contracts for a single authorized voice turn."""

from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Literal, Protocol

ASR = "qwen3-asr-flash-realtime"
EXPERT = "deepseek-v4.1-flash-1214"
FOREGROUND = "qwen-flash"
TTS = "qwen3-tts-flash-realtime"
VOICE = "Ethan"
MAX_INPUT_BYTES = 16000 * 2 * 30
MAX_OUTPUT_BYTES = 24000 * 2 * 45
MAX_SPEECH_CHARS = 320
Intent = Literal["tech", "control", "social"]
InterviewMode = Literal["project", "interview", "answer"]
Emit = Callable[[dict[str, str] | bytes], Awaitable[None]]
Lookup = Callable[[str], list[dict[str, str]]]
Speak = Callable[[str], AsyncIterator[bytes]]


class VoiceError(Exception):
    """Machine code only. No upstream messages or user data cross this boundary."""

    def __init__(self, code: str, *, tts_wait: str | None = None):
        self.tts_wait = tts_wait
        self.code = code
        super().__init__(code)


@dataclass(slots=True)
class Usage:
    """One isolated object per turn. Counts accumulate across all TTS segments."""

    asr_seconds: int = 0
    tts_characters: int = 0
    expert_in: int = 0
    expert_out: int = 0
    reasoning_tokens: int = 0  # Subset of expert_out, never billed twice.
    classifier_in: int = 0
    classifier_out: int = 0
    complete: bool = True
    foreground_in: int = 0
    foreground_out: int = 0


@dataclass(slots=True)
class TurnStats:
    usage: Usage = field(default_factory=Usage)
    intent: str | None = None
    interview_mode: InterviewMode | None = None
    expert_called: bool = False
    reasoning_requested: bool = False
    introduction: bool = False
    tts_started: int = 0
    tts_finished: int = 0
    classifier_called: bool = False
    evidence_count: int = 0
    recognition_review: bool | None = None
    computed_check: bool | None = None
    fact_corrected: bool = False
    script_matched: bool | None = None
    timings: dict[str, float] = field(default_factory=dict)
    foreground_called: bool = False
    foreground_used: bool = False


@dataclass(frozen=True, slots=True)
class InterviewCue:
    """One previously delivered interviewer question. Never part of the receipt."""

    mode: Literal["project", "interview"]
    question: str = field(repr=False)


class VoiceProvider(Protocol):
    async def recognize(self, frames: AsyncIterable[bytes], usage: Usage) -> str: ...

    def speaker(self, usage: Usage) -> AbstractAsyncContextManager[Speak]: ...

    def generate(
        self,
        messages: list[dict[str, str]],
        *,
        purpose: Literal["classifier", "expert", "reasoning", "foreground"],
        max_tokens: int,
        usage: Usage,
    ) -> AsyncIterator[str]: ...
