"""A single consented question. The transport owns the panel's lifetime."""

import re
from dataclasses import dataclass

from packages.voice import interview_cards, policy, practice
from packages.voice.brief import guard_reply
from packages.voice.contracts import VoiceError

_QUOTED = re.compile(r'[“「『‘"《]([^”」』’"》]+)[”」』’"》]')
_BLAME = re.compile(
    r"(?:你|上轮|上一轮|回答|作答|候选人).{0,24}(?:漏答|答错|没答|没有回答|未回答|未说明|没说明|"
    r"没提到|未提及|错误地|误以为|误认为|忽略了)|(?:漏答|遗漏了|你错在|你声称)"
)


def _ground_review(state: practice.PracticeState, text: str, answer: str) -> str:
    """An unanswered prompt, role brief or reference cannot support a quotation."""
    replies = [pair.response for pair in state.history if pair.response]
    if final := practice.last_reply(state, text):
        replies.append(final)
    if not replies:
        return "还没有可复盘的作答。下次先说出你的判断，再给一个能验证它的例子。"
    # Match a whole spoken clause, not a substring of a denial or a splice of
    # several answers. Never send a rejected review to either text or speech.
    clauses = {
        part.strip()
        for reply in replies
        for part in re.split(r"[，,。；;！!？?]", reply)
        if part.strip()
    }
    quotes = _QUOTED.findall(answer)
    if _BLAME.search(answer) or any(q.strip() not in clauses for q in quotes):
        if state.brief.style == "fundamentals" or state.track == "interview":
            # Use only the last actual reply, never an unanswered question,
            # a résumé, a caller-provided fact, or the rejected model text.
            matches = interview_cards.lookup_interview(replies[-1])
            if len(matches) == 1:
                fact = matches[0]["fact"]
                if len(fact) <= 150 and not re.search(r"[<>\x60\n]|://", fact):
                    return "这轮先不判对错。可以对照这条知识点复查。" + fact
            return (
                "这轮先不判对错。建议做一个对照实验，"
                "只改变一个前提，分别预测结果并核对判断的适用边界。"
            )
        return "这轮先不判对错。建议选一次亲手处理的事件，依次说明当时的约束、你的决策和验证结果。"
    return answer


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
        if step.finished:
            answer = _ground_review(self.state, text, answer)
            guard_reply(self.state.brief, answer)
        policy.admit_speech(answer)
        self.result = practice.advance(self.state, text, answer, step)
        return answer
