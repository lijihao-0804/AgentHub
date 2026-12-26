"""A single consented question. The transport owns the panel's lifetime."""

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, replace

from packages.core import project_assertions, project_evidence
from packages.core.practice_probe import guard_practice_output
from packages.core.repository_evidence import RepositoryProbe, RuleProbe, source_kind
from packages.voice import (
    clarification,
    interview_cards,
    policy,
    practice,
    project_probes,
    public_cards,
)
from packages.voice.brief import echoes_source, guard_reply
from packages.voice.contracts import MAX_SPEECH_CHARS, VoiceError

_QUOTED = re.compile(r"""[“”「」『』‘’"《》]|(?<!\w)'|'(?!\w)""")
_BLAME = re.compile(
    r"(?:你|上轮|上一轮|回答|作答|候选人).{0,24}(?:漏答|答错|没答|没有回答|未回答|未说明|没说明|"
    r"没提到|未提及|错误地|误以为|误认为|忽略了)|(?:漏答|遗漏了|你错在|你声称)"
)
_ATTRIBUTION = re.compile(
    r"(?:你们?|您|候选人|面试者|回答中|作答中|刚才|上轮|上一轮)"
    r"(?:自己|本人|当时|之前|刚才|已经|曾经?|明确|还|也|只|其实|的回答中?)?"
    r"(?:说|提到|表示|认为|指出|主张|声称|断言|承认|讲过|觉得|回答了|答的是|给出的结论|"
    r"亲自|独立|主导|负责|实现|完成|提升|降低|带领|参与|做了|用了|采用|验证了|证明了|成功|"
    r"批准|审批|决策|拍板|签字|审核|验收|部署|上线|决定|核对了|抽检了|复核了)"
    r"|(?:缺少|缺乏|欠缺|忽视了|漏掉|答非所问|混淆了|没有提|未提到|没讲|没说|未能|未讲)"
)
_NUMBER = re.compile(
    r"[-+−正负]?[0-9]+(?:[.][0-9]+)?(?:%|毫秒|微秒|秒|分钟|小时|天|件|份|批|人|条|次|倍)?"
    r"|[-+−正负][零〇一二三四五六七八九十百千万两点]+(?:毫秒|微秒|秒|分钟|小时|度|次|份)?"
    r"|[一二三四五六七八九十百千万两]+(?:次|个点|倍|份|条|人|天|毫秒|微秒|秒|批|成|件)"
)
_EMPTY = re.compile(
    r"^(?:回答|整体|表现|你|不错|很好|很棒|清晰|思路|得|非常|继续努力|继续加油|加油|[,。!\s])+$"
)
_GRADING = re.compile(
    r"评分|打分|得分|扣分|给分|满分|零分|判错|算错|答错|判为?错误|不及格|"
    r"(?:作答|回答|表现|本题|这题|上题|你).{0,6}不合格|"
    r"(?:[0-9零〇一二三四五六七八九十百两]+(?:点[零一二三四五六七八九]+)?分)(?!钟|贝)|"
    r"跳过|未作答|未答|没答|标弱|薄弱|弱项|已.{0,6}(?:训练卡|错题本)"
)
_ACCEPTANCE_ONLY = re.compile(r"我(?:只|仅|只是|仅仅)(?:负责|做|参与)?了?(?:项目)?验收")
_DESIGN_CREDIT = re.compile(r"设计|主导|拍板|决策|架构师|方案负责人|亲自决定")
_UNSUPPORTED_PROJECT = re.compile(
    r"(?:你|您|本人).{0,15}(?:当时|负责|拍板|决定|选用|选择|实现|设计|开发|优化|主导|交付|参与|完成)|"
    r"提升|提高|增长|降低|下降|改善|减少|缩短|翻倍|成功率|优化了|节省|%|\d+(?:倍|秒|毫秒|次)",
)


def _unsafe_source_draft(brief: practice.Brief, answer: str) -> bool:
    """The model never sees the labelled brief. Still guard short or split echoes."""
    folded = unicodedata.normalize("NFKC", answer)
    return bool(
        echoes_source(brief, folded)
        or project_evidence.OTHER_PROJECT.search(folded)
        or _UNSUPPORTED_PROJECT.search(folded)
        or _ATTRIBUTION.search(folded)
        or _QUOTED.search(folded)
    )


def _project_check(reply: str) -> str:
    """Select a testable next exercise without replaying private candidate text."""
    if (
        practice._OTHER_OWNER.search(reply)
        and re.search("唯一约束|去重|幂等|业务编号|防重复", reply)
        and not practice._HYPOTHETICAL.search(reply)
    ):
        return (
            "下次区分团队方案和本人验证。保持业务编号不变，模拟两次并发写入，"
            "核对最终记录数和实际生效次数。"
        )
    if practice._OTHER_OWNER.search(reply) or re.search("不是我|并非我|不负责", reply):
        return "下次分清个人和团队的环节。选一次交接，说明收到什么、核查哪一项、何时退回。"
    if practice._HYPOTHETICAL.search(reply):
        return "先把设想和实际结果分开。下次选一个小范围试验，事先说清观察什么、何时停止。"
    if re.search(r"抽检|抽查|取样|抽样|样本|测量|复测", reply):
        return "下次说明取样规则，让另一人按同一标准复测同批样本，看差异是否改变验收结论。"
    if re.search(r"核对|比对|复核|校对|对账|核实", reply):
        return "下次拿一条不一致的记录，说明比对哪两份原件、以哪份为准，再说修正后怎么复核。"
    if "验收" in reply:
        return "下次选一项验收标准，说明用什么记录核对，结果不一致时怎样复验。"
    if re.search(r"访谈|走访|调研", reply):
        return "下次选两条意见相反的反馈，说明受访者如何选取，再用一项可观察的行为核实判断。"
    if re.search(r"去重|防重|幂等", reply):
        return "下次用同一业务编号重复提交，再用不同编号作对照，核对最终记录和实际生效次数。"
    return "下次选一次实际任务，说清当时的限制、放弃的做法，再用同一验收标准比较两种结果。"


def _unsupported(answer: str, reply: str) -> bool:
    normalized = unicodedata.normalize("NFKC", answer)
    if _BLAME.search(normalized) or _ATTRIBUTION.search(normalized) or _EMPTY.fullmatch(normalized):
        return True
    # Even exact clauses can splice a denial or disclose a private utterance.
    source = unicodedata.normalize("NFKC", reply)
    numbers = set(_NUMBER.findall(normalized))
    if numbers and (
        practice._OTHER_OWNER.search(source)
        or practice._HYPOTHETICAL.search(source)
        or re.search(r"不是|而非|并非|不到|不超过|不等于|低于|少于|高于|超过", source)
    ):
        # Token overlap cannot validate a number's owner, polarity or bound.
        return True
    return bool(_QUOTED.search(normalized) or numbers - set(_NUMBER.findall(source)))


def _acceptance_claim(replies: Iterable[str]) -> str:
    """Newest explicit role wins. A short acknowledgement cannot change it."""
    for response in replies:
        claim = practice._current_claim(response)
        if _ACCEPTANCE_ONLY.search(claim):
            return claim
        if re.search(r"我(?:本人|负责|参与|亲自|主导)?设计", claim):
            break
    return ""


def _ground_review(state: practice.PracticeState, text: str, answer: str | None) -> str:
    """An unanswered prompt, role brief or reference cannot support a quotation."""
    pairs = practice.review_pairs(state, text)
    if not pairs:
        return "还没有可复盘的作答。下次先说出你的判断，再给一个能验证它的例子。"
    pair = pairs[-1]
    reply = practice._current_claim(pair.response)
    task = reply
    if state.brief.sources and not state.use_material and state.track != "interview":
        # The rejected subject may occur verbatim in a denial, even in a short review.
        task = project_probes.reply_task(reply)
        if answer and project_evidence.subjects(answer) - project_evidence.subjects(task):
            answer = None
    if (
        answer is None
        or _unsupported(answer, reply)
        or _GRADING.search(unicodedata.normalize("NFKC", answer))
        or (
            _DESIGN_CREDIT.search(answer) and _acceptance_claim(p.response for p in reversed(pairs))
        )
    ):
        if state.brief.style == "fundamentals" or state.track == "interview":
            # Use only the last actual reply, never an unanswered question,
            # a résumé, a caller-provided fact, or the rejected model text.
            # Require an independent reply hit and consistency with the asked
            # platform. A Java default, for instance, cannot answer a Python prompt.
            lookup = interview_cards.lookup_interview
            matches = lookup(reply)
            if not matches:
                lookup = public_cards.lookup
                matches = lookup(reply)
            if len(matches) == 1:
                card = matches[0]
                fact = card["fact"]
                if (
                    card.get("source")
                    and card in lookup(pair.question + " " + reply)
                    and len(fact) <= 150
                    and not re.search(r"[<>\x60\n]|://", fact)
                ):
                    return "这轮先不判对错。可以对照这条知识点复查。" + fact
            return (
                "这轮先不判对错。建议做一个对照实验，"
                "只改变一个前提，分别预测结果并核对判断的适用边界。"
            )
        return "这轮先不判对错。" + _project_check(task)
    return answer


_BOUND = re.compile(
    r"(?<![不未非没])(?:超过|不足|大于等于|小于等于|至少|至多|最多|大于|小于|低于|高于|达到)"
    r"(?:阈值|[0-9]{1,5}(?:\.[0-9]{1,5})?)"
    r"(?![0-9./])(?:毫秒|秒|分钟|小时|天|%)?"
)


def _boundary_question(focus: practice.Source, check: RepositoryProbe) -> str:
    """Recover only comparison operators and bounded quantities, never raw clauses."""
    if (
        type(check) is not RepositoryProbe
        or check.basis != "代码"
        or check.change != "分工还不明确"
        or focus.ownership != "待确认"
        or source_kind(focus) != "代码"
    ):
        return ""
    fact = unicodedata.normalize("NFKC", focus.fact)
    if project_evidence.denies_role(fact) or re.search(
        r"撤回|作废|取消|更正|不再|不确定|未确认|并非|不是|计划|建议|改为|变更|指令", fact
    ):
        return ""
    # Revalidate complete comparison sentences before extracting any values.
    # Never admit a number just because a surrounding clause was rejected.
    sentences = []
    for sentence in re.split(r"[。;\n]", fact.partition(":")[2]):
        normalized = re.sub(r"(?<![0-9./])[0-9]{1,5}/[1-9][0-9]{0,4}(?![0-9./])", "阈值", sentence)
        if _BOUND.search(normalized):
            rule = project_assertions.rule_projection(normalized, {})
            if not rule:
                return ""
            sentences.append(rule)
    bounds = _BOUND.findall("，".join(sentences))
    if not 1 <= len(bounds) <= 2:
        return ""
    terms = []
    for projected in bounds:
        if projected.endswith(("秒", "分钟", "小时", "天")):
            projected = "时间间隔" + projected
        terms.append(projected)
    return f"针对{'、'.join(terms)}的条件，怎样用恰好等于阈值的输入验证边界判断？"


def _short_rule_question(check: RuleProbe) -> str:
    """Use only bounded contrasts from the selected, already projected rule."""
    for rule in (check.observation, check.change):
        for clause in rule.split("，"):
            pair = re.fullmatch(
                r"([一-鿿]{2,6}?)(?:和|与|及)([一-鿿]{2,6}?)(?:使用|采用|用|对应|按)"
                r"(?:不同|独立)的?([一-鿿]{1,5})",
                clause,
            )
            if pair and not re.search(r"你|我|指令|姓名|负责|人员|身份|署名|不要|请", clause):
                left, right, kind = pair.groups()
                return f"怎样区分{left}与{right}各自的{kind}，并核对是否存在重复或漏报？"
    if check.compares_rules:
        return "怎样用同一组输入区分调整前后的判断？"
    return "怎样设计一组对照输入，检验这条判断在边界处是否符合预期？"


def _sourced_answer(
    state: practice.PracticeState, text: str, step: practice.Step, draft: str
) -> str:
    if step.local_question:
        return step.local_question
    if step.verification:
        check = step.verification
        question = check.question(draft)
        if step.action == "open" and isinstance(check, RepositoryProbe):
            brief = (step.reopened or state).brief
            if isinstance(check, RuleProbe):
                try:
                    guard_reply(brief, question)
                except VoiceError:
                    # The replacement still passes all normal speech guards.
                    return _short_rule_question(check)
            elif boundary := _boundary_question(brief.sources[0], check):
                return boundary
        return question
    if step.action in {"pause", "verify", "replay"}:
        return draft
    # Discard any unsafe draft in full, before splitting, captions or TTS.
    unsafe = _unsafe_source_draft(state.brief, draft)
    if step.finished:
        return _ground_review(state, text, None if unsafe else draft)
    if step.action == "clarify":
        return "只需要说出你的判断和一条能核实它的依据。" if unsafe else draft
    if step.action == "switch" and project_evidence.OTHER_PROJECT.search(text):
        return project_probes.source_follow_up((), text, (), "" if unsafe else draft)
    if step.action in {"switch", "variant", "counterexample"} or step.mode == "interview":
        if step.action == "switch" and any(draft == item.question for item in state.history):
            unsafe = True
        return "如果只改变一个条件，什么情况会让判断失效？" if unsafe else draft
    active = step.reopened or state
    asked = tuple(item.question for item in (*active.answers, *active.history))
    return project_probes.source_follow_up(
        active.brief.sources if step.use_material else (),
        step.candidate(text),
        asked,
        "" if unsafe else clarification.trim_opening(draft),
    )


@dataclass(slots=True, repr=False)
class PracticeTurn:
    """State is only published by the authorized, successful done path."""

    previous: str = ""
    prior: practice.PracticeState | None = None
    state: practice.PracticeState | None = None
    result: practice.PracticeState | None = None
    _latest_only: bool = False

    def consent(self, brief: practice.Brief) -> None:
        if self.state is not None or (self.prior is not None and self.prior.brief != brief):
            raise VoiceError("protocol")
        self.state = self.prior or practice.PracticeState(brief)
        self.previous = self.state.history[-1].question if self.state.history else ""

    def check_input(self) -> None:
        if self.prior is not None and self.state is None:
            # Do not silently reuse prior opt-in on a later WebSocket.
            raise VoiceError("protocol")

    def _distinct(self, answer: str, step: practice.Step, text: str) -> str:
        """Avoid repeating a delivered question on the same topic, without a second call."""
        if not self.state or step.mode == "answer" or step.action == "switch":
            return answer

        def normalized(value):
            return "".join(c for c in value.casefold() if c.isalnum())

        active = step.reopened or self.state
        asked = {normalized(item.question) for item in active.history}
        if normalized(answer) not in asked:
            return answer
        if active.brief.sources:
            return project_probes.source_follow_up(
                (), text, tuple(item.question for item in active.history), ""
            )
        alternatives = {
            "scope": "其中哪一项是你亲自决定的？",
            "principle": "这个判断依赖的关键前提是什么？",
            "decision": "当时还有什么可行的替代做法？",
            "evidence": "哪一条可观察的记录能验证你的判断？",
            "risk": "什么情况下这个做法会失效？",
        }
        if step.mode == "project":
            claim = practice._current_claim(text)
            if practice._OTHER_OWNER.search(claim) or practice._HYPOTHETICAL.search(claim):
                alternatives[step.focus] = "在这次分工中，你本人交付的具体内容是什么？"
            elif re.search(r"核对|比对|复核|对账|校对", claim):
                alternatives[step.focus] = "如果两份记录对不上，你依据什么判定哪份可信？"
            elif re.search(r"抽检|抽查|抽样|测量|复测", claim):
                alternatives[step.focus] = "如果换一批样本，怎样检验结论是否稳定？"
        return next(
            q
            for q in (alternatives[step.focus], *alternatives.values())
            if normalized(q) not in asked
        )

    def messages(
        self, text: str, step: practice.Step, cards: list[dict[str, str]]
    ) -> list[dict[str, str]]:
        """Choose the review scope before dispatch, on the final serialized packet."""
        if self.state is None or self.result is not None:
            raise VoiceError("protocol")
        try:
            return practice.messages(self.state, text, step, cards)
        except VoiceError as exc:
            if (
                exc.code != "context_budget"
                or not step.finished
                or len(practice.review_pairs(self.state, text)) < 2
            ):
                raise
        # Only the whole session and the last intact answer have wire scopes.
        # Keep the vetted facts for that same last answer. No provider retry.
        packet = practice.messages(self.state, text, step, cards, latest_only=True)
        self._latest_only = True
        return packet

    def complete(self, text: str, answer: str, step: practice.Step) -> str:
        if self.state is None or self.result is not None:
            raise VoiceError("protocol")
        active = step.reopened or self.state
        candidate_text = step.candidate(text)
        sourced = bool(active.brief.sources)
        draft = answer
        if sourced:
            answer = _sourced_answer(self.state, text, step, draft)
        # Free-text drafts and local selections still pass the speech guards.
        guard_reply(self.state.brief, answer)
        practice._plain(answer, MAX_SPEECH_CHARS)
        if step.action == "switch" and _GRADING.search(unicodedata.normalize("NFKC", answer)):
            answer = "换一个问题，怎样用一个反例检查判断的适用范围？"
        if step.mode in {"interview", "project"}:
            answer = clarification.trim_opening(answer)
        answer = self._distinct(answer, step, candidate_text)
        if (
            not sourced
            and (
                step.mode == "project"
                or (
                    self.state.brief.style == "mixed"
                    and step.mode == "interview"
                    and step.track is None
                    and step.action in {"probe", "repair"}
                )
            )
            and step.action in {"open", "probe", "repair"}
        ):
            material, candidate = practice.project_sources(active, candidate_text, step)
            answer = project_probes.improve_probe(
                answer,
                material=material,
                candidate=candidate,
                asked=tuple(item.question for item in active.history),
                opening=step.action == "open",
            )
        if step.action in {"variant", "counterexample"} or (
            active.retrying and step.action in {"probe", "repair"}
        ):
            mode = {"variant": "transfer", "counterexample": "counter"}.get(step.action, "predict")
            answer = guard_practice_output(mode, active.history[-1].question, answer)
        answer = self._distinct(answer, step, candidate_text)
        if (
            step.mode == "project"
            and step.action in {"probe", "repair", "redirect", "switch"}
            and _DESIGN_CREDIT.search(answer)
        ):
            claims = (candidate_text, *(pair.response for pair in reversed(active.answers)))
            if claim := _acceptance_claim(claims):
                answer = project_probes.source_follow_up(
                    (), claim, tuple(item.question for item in active.history), ""
                )
        guard_reply(self.state.brief, answer)
        if step.finished and not sourced:
            answer = _ground_review(self.state, text, answer)
            guard_reply(self.state.brief, answer)
        policy.admit_speech(answer)
        self.result = practice.advance(self.state, text, answer, step)
        if step.finished and (self._latest_only or answer != draft):
            # A small packet or local repair can rely only on the last eligible pair.
            self.result = replace(self.result, latest_only=True)
        return answer
