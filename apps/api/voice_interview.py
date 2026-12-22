"""Ephemeral, at-most-one-question continuity for the dedicated Coach process."""

import asyncio
from dataclasses import dataclass, field
from uuid import UUID

from apps.api.voice_access import VoiceGrant
from packages.voice.contracts import MAX_SPEECH_CHARS, InterviewCue, TurnStats

_MAX_PANELS = 1024
_IDLE_SECONDS = 180


@dataclass(slots=True)
class _Panel:
    owner: tuple[UUID, ...]
    timer: asyncio.TimerHandle = field(repr=False)
    cue: InterviewCue | None = field(default=None, repr=False)


class InterviewQuestions:
    """Do not retain user audio, a transcript, a token, or a chain of answers.

    One process owns the slots. New turns consume the previous question once.
    Superseded, expired or revoked slots cannot be repopulated by a late send.
    """

    def __init__(self):
        self._slots: dict[UUID, _Panel] = {}

    def discard(self, thread: UUID) -> None:
        panel = self._slots.pop(thread, None)
        if panel:
            panel.timer.cancel()

    def close(self) -> None:
        for thread in list(self._slots):
            self.discard(thread)

    def begin(self, grant: VoiceGrant) -> tuple[_Panel, InterviewCue | None]:
        access = grant.access
        owner = (
            UUID(access.context.workspace_id),
            UUID(access.context.user_id),
            access.subject_id,
            grant.conversation_id,
            access.agent_id,
            grant.agent_version_id,
        )
        thread = grant.thread_id
        prior = self._slots.get(thread)
        loop = asyncio.get_running_loop()
        cue = None
        if prior and prior.owner == owner and prior.timer.when() > loop.time():
            cue = prior.cue
        self.discard(thread)
        if len(self._slots) >= _MAX_PANELS:
            self.discard(next(iter(self._slots)))
        panel = _Panel(owner, loop.call_later(_IDLE_SECONDS, self.discard, thread))
        self._slots[thread] = panel
        return panel, cue

    def finish(self, thread: UUID, panel: _Panel, stats: TurnStats, answer: str) -> None:
        if self._slots.get(thread) is not panel:
            return
        mode = stats.interview_mode
        if stats.intent == "control" and answer.startswith("下一题"):
            mode = "interview"
        if (
            mode not in ("interview", "project")
            or not answer.endswith(("？", "?"))
            or answer.count("？") + answer.count("?") != 1
            or not 1 <= len(answer) <= MAX_SPEECH_CHARS
        ):
            self.discard(thread)
            return
        panel.cue = InterviewCue(mode, answer)
        panel.timer.cancel()
        panel.timer = asyncio.get_running_loop().call_later(_IDLE_SECONDS, self.discard, thread)


def questions(app) -> InterviewQuestions:
    if not hasattr(app.state, "voice_questions"):
        app.state.voice_questions = InterviewQuestions()
    return app.state.voice_questions
