"""Ephemeral continuity for ordinary voice and opt-in interview practice."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import UUID

from apps.api.voice_access import VoiceGrant
from packages.voice.contracts import MAX_SPEECH_CHARS, InterviewCue, TurnStats, VoiceError

if TYPE_CHECKING:
    from packages.voice.practice import PracticeState

_MAX_PANELS = 1024
_IDLE_SECONDS = 180


@dataclass(slots=True)
class _Panel:
    owner: tuple[UUID, ...]
    timer: asyncio.TimerHandle = field(repr=False)
    cue: InterviewCue | None = field(default=None, repr=False)
    practice: PracticeState | None = field(default=None, repr=False)
    # None is unsigned. A signed brief without repository binding has an empty scope.
    site_scope: str | None = field(default=None, repr=False)
    running: asyncio.Event | None = field(default=None, repr=False)
    delivered_turn: UUID | None = None


class InterviewQuestions:
    """Keep the ordinary single cue or the opted-in state only within this panel.

    One process owns the slots. The route checks consent and consumes practice.
    Superseded, expired or revoked slots cannot be repopulated by a late send.
    """

    def __init__(self):
        self._slots: dict[UUID, _Panel] = {}

    def discard(self, thread: UUID) -> None:
        panel = self._slots.pop(thread, None)
        if panel:
            panel.timer.cancel()
            if panel.running is not None:
                panel.running.set()
                panel.running = None
            panel.cue = None
            panel.practice = None
            panel.site_scope = None

    def discard_if_current(self, thread: UUID, panel: _Panel) -> None:
        if self._slots.get(thread) is panel:
            self.discard(thread)

    def close(self) -> None:
        for thread in list(self._slots):
            self.discard(thread)

    def _current(self, thread: UUID, panel: _Panel) -> bool:
        # Panel identity is the generation token. Never discard a newer slot.
        if self._slots.get(thread) is not panel:
            return False
        if panel.timer.cancelled() or panel.timer.when() <= asyncio.get_running_loop().time():
            self.discard(thread)
            return False
        return True

    def _refresh(self, thread: UUID, panel: _Panel) -> None:
        panel.timer.cancel()
        panel.timer = asyncio.get_running_loop().call_later(_IDLE_SECONDS, self.discard, thread)

    def delivered_turn(self, thread: UUID) -> UUID | None:
        panel = self._slots.get(thread)
        if panel and self._current(thread, panel):
            return panel.delivered_turn
        return None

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
        if prior and prior.running is not None and prior.owner != owner:
            raise VoiceError("voice_busy")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _IDLE_SECONDS
        cue = None
        practice = None
        if prior and prior.owner == owner and self._current(thread, prior):
            cue = prior.cue
            practice = prior.practice
            if practice is not None:
                # Admission precedes brief validation. A rejected or interrupted
                # attempt must not extend the last delivered practice state.
                deadline = prior.timer.when()
        site_scope = prior.site_scope if practice is not None else None
        delivered_turn = prior.delivered_turn if practice is not None else None
        self.discard(thread)
        if len(self._slots) >= _MAX_PANELS:
            # Only evict this subject's idle state. Capacity cannot be used
            # to interrupt another owner's socket or erase their consent.
            for candidate, slot in self._slots.items():
                if slot.running is None and slot.owner[:3] == owner[:3]:
                    self.discard(candidate)
                    break
            else:
                raise VoiceError("voice_busy")
        panel = _Panel(
            owner,
            loop.call_at(deadline, self.discard, thread),
            practice=practice,
            site_scope=site_scope,
            delivered_turn=delivered_turn,
        )
        self._slots[thread] = panel
        return panel, cue

    @staticmethod
    def next_cue(stats: TurnStats, answer: str) -> InterviewCue | None:
        mode = stats.interview_mode
        if stats.intent == "control" and answer.startswith("下一题"):
            mode = "interview"
        if (
            mode not in ("interview", "project")
            or not answer.endswith(("？", "?"))
            or answer.count("？") + answer.count("?") != 1
            or not 1 <= len(answer) <= MAX_SPEECH_CHARS
        ):
            return None
        return InterviewCue(mode, answer)

    def finish(self, thread: UUID, panel: _Panel, stats: TurnStats, answer: str) -> None:
        if not self._current(thread, panel):
            return
        cue = self.next_cue(stats, answer)
        if cue is None:
            self.discard(thread)
            return
        panel.cue = cue
        panel.practice = None
        panel.site_scope = None
        self._refresh(thread, panel)

    def finish_practice(self, thread_id: UUID, panel: _Panel, state: PracticeState) -> None:
        """Publish only after the route rechecks access and successfully sends done."""
        if not self._current(thread_id, panel):
            return
        if state.finished:
            self.discard(thread_id)
            return
        panel.cue = None
        panel.practice = state
        self._refresh(thread_id, panel)


def questions(app) -> InterviewQuestions:
    if not hasattr(app.state, "voice_questions"):
        app.state.voice_questions = InterviewQuestions()
    return app.state.voice_questions
