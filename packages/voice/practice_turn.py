"""A single consented question. The transport owns the panel's lifetime."""

from dataclasses import dataclass

from packages.voice import policy, practice
from packages.voice.brief import guard_reply
from packages.voice.contracts import VoiceError


@dataclass(slots=True, repr=False)
class PracticeTurn:
    """State is only published by the authorized, successful done path."""

    previous: str = ""
    prior: practice.PracticeState | None = None
    state: practice.PracticeState | None = None
    result: practice.PracticeState | None = None

    def consent(self, brief: practice.Brief) -> None:
        if self.state is not None or (self.prior is not None and self.prior.brief != brief):
            raise VoiceError("protocol")
        self.state = self.prior or practice.PracticeState(brief)
        self.previous = self.state.history[-1].question if self.state.history else ""

    def check_input(self) -> None:
        if self.prior is not None and self.state is None:
            # Do not silently reuse prior opt-in on a later WebSocket.
            raise VoiceError("protocol")

    def _distinct(self, answer: str, step: practice.Step) -> str:
        """Avoid repeating a delivered question on the same topic, without a second call."""
        if not self.state or step.mode == "answer" or step.action == "switch":
            return answer

        def normalized(value):
            return "".join(c for c in value.casefold() if c.isalnum())

        asked = {normalized(item.question) for item in self.state.history}
        if normalized(answer) not in asked:
            return answer
        alternatives = {
            "scope": "其中哪一项是你亲自决定的？",
            "principle": "这个判断依赖的关键前提是什么？",
            "decision": "你还考虑过什么替代做法，为什么没有选它？",
            "evidence": "哪一条可观察的记录能验证你的判断？",
            "risk": "什么情况下这个做法会失效？",
        }
        return next(
            q
            for q in (alternatives[step.focus], *alternatives.values())
            if normalized(q) not in asked
        )

    def complete(self, text: str, answer: str, step: practice.Step) -> str:
        if self.state is None or self.result is not None:
            raise VoiceError("protocol")
        answer = self._distinct(answer, step)
        guard_reply(self.state.brief, answer)
        policy.admit_speech(answer)
        self.result = practice.advance(self.state, text, answer, step)
        return answer
