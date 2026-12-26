"""P3 content diagnostic on two invented Chinese meetings, without a provider.

The dispatcher extracts the closing statement or deliberately corrupts it.
Scores describe those fixtures only. Neither lexical overlap nor a VALID
summary establishes authorization, task success or an actual tool effect.

Separate memory checks live in tests/unit/test_evaluation_memory_composition.py
and tests/integration/test_r8_memory_history_pg.py. Frozen memory replay can
retain invalidated rows (SqlAlchemyMemoryStore.load). It cannot by itself
prove that current permissions allow use of an earlier fact.
"""

import json
from hashlib import sha256

import pytest

from benchmarks.evaluation.memory_qmsum_protocol import sentence_token_f1
from benchmarks.evaluation.memory_qmsum_summary import QMSumSummaryPreparation
from benchmarks.evaluation.memory_qmsum_summary_runner import run_summary_candidates
from benchmarks.evaluation.memory_trial_policy import create_trial_policy
from packages.agent_runtime.context_budget import (
    ApproxTokenEstimator,
    ContextCategory,
    ContextMessage,
)
from packages.agent_runtime.summary_prompt import (
    SummaryInputContext,
    SummaryPromptSource,
    SummaryProtectedFact,
    build_summary_prompt,
)
from packages.model_gateway.contracts import ModelMessage


def _prepare(name, question, opening, closing):
    # prepare_summary requires verified frozen QMSum provenance. Construct the
    # runner input locally so synthetic material never claims that provenance.
    turns = [("主持", opening)]
    for booth in range(1, 25):
        turns.append(
            (
                "布展组",
                f"第{booth}号展位已清点展板和支架，说明牌放在展台左侧。"
                f"第{booth}号周转箱将按原编号交还库房，备用灯具留在服务台。",
            )
        )
    turns.append(("主持", closing))
    lines = [f"[{i}] {speaker}: {text}" for i, (speaker, text) in enumerate(turns)]
    transcript = "\n".join(lines)
    source = SummaryPromptSource(
        source_id=f"synthetic-{name}",
        workspace_id="synthetic",
        thread_id=name,
        identity=name,
        revision=sha256(transcript.encode()).hexdigest(),
        sequence=1,
        watermark=2,
        role="MEETING_TRANSCRIPT",
        speaker="MULTIPLE_DOCUMENT_AUTHORS",
        occurred_at="UNKNOWN",
        content=transcript,
        original_ref=name,
        summary_eligible=True,
        exchange_complete=True,
    )
    estimate = ApproxTokenEstimator().estimate
    context = SummaryInputContext(
        workspace_id=source.workspace_id,
        thread_id=name,
        permission_snapshot="synthetic-no-business-authority",
        task_goal=question,
        prefix_first_sequence=1,
        prefix_last_sequence=1,
        watermark=2,
        sources=(source,),
        protected_facts=(
            SummaryProtectedFact(
                fact_ref="closing", text=lines[-1], source_ids=(source.source_id,)
            ),
        ),
        completed_actions=(),
        required_references=(),
        source_budget_tokens=estimate(transcript),
        target_budget_tokens=256,
        final_view_budget_tokens=768,
        prefix_complete=True,
        protected_manifest_complete=True,
        action_manifest_complete=True,
        reference_manifest_complete=True,
    )
    prompt = build_summary_prompt(context)
    tagged = (
        ContextMessage(ModelMessage("system", prompt.system_prompt), ContextCategory.SYSTEM_PROMPT),
        ContextMessage(ModelMessage("user", prompt.user_prompt), ContextCategory.CURRENT_USER_TASK),
    )
    admitted = create_trial_policy().admit(tagged)
    messages = tuple(item.message for item in tagged)
    assert admitted.messages == messages and not admitted.usage.truncated
    wire = json.dumps(turns, ensure_ascii=False, separators=(",", ":"))
    return QMSumSummaryPreparation(name, context, messages, admitted, estimate(wire))


async def _extract(preparation, variant, mutation=None):
    async def dispatch(item):
        source = item.context.sources[0]
        closing = source.content.splitlines()[-1].split(": ", 1)[1]
        text = closing if mutation is None else closing.replace(*mutation)
        ref = "absent" if variant == "bad-ref" else source.source_id
        content = {
            "status": "OK",
            "goal": {"text": item.context.task_goal, "source_ids": [source.source_id]},
            "decisions": [{"text": text, "source_ids": [ref]}],
            "supported_facts": [],
            "conflicts": [],
            "open_questions": [],
            "completed_actions_refs": [],
            "next_steps": [],
            "omitted_source_ids": [],
        }
        return {
            "attempt_id": f"offline-{item.question_id}-{variant}",
            "content": json.dumps(content, ensure_ascii=False),
            "finish_reason": "stop",
            # Local estimate for the simulated dispatcher only, never billed usage.
            "input_tokens": item.admitted.usage.estimated_input_after,
        }

    run = await run_summary_candidates((preparation,), dispatch=dispatch)
    assert not run.unattempted_question_ids
    (observation,) = run.observations
    return observation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name, question, opening, closing, reference, mutation",
    [
        (
            "hours",
            "最终确定哪天开放，是否需要预约？",
            "原计划周五开放，凭预约入场。",
            "展览改期，周六开放，不需预约。",
            "周六开放，展览改期，不需预约。",
            ("不需预约", "需预约"),
        ),
        (
            "roles",
            "最终由哪两个组分别负责入口和出口？",
            "上次讨论把入口和出口都交给了机动组。",
            "入口：甲组；出口：乙组。",
            "入口：甲组；出口：乙组。",
            ("甲组；出口：乙组", "乙组；出口：甲组"),
        ),
    ],
    ids=("negation", "team-swap"),
)
async def test_chinese_meeting_fidelity(name, question, opening, closing, reference, mutation):
    prepared = _prepare(name, question, opening, closing)
    scores = {}
    for variant, edit in (("extract", None), ("corrupt", mutation)):
        obs = await _extract(prepared, variant, edit)
        assert obs.status == "VALID", obs.issues
        candidate = obs.candidate.validation.candidate
        assert candidate.final_view_estimated_tokens < prepared.baseline_source_tokens
        view = json.loads(candidate.final_view_text)
        assert view["server_authoritative_actions"] == []
        assert view["server_protected_facts"][0]["text"].endswith(closing)
        # Score the candidate alone. The protected source would mask omissions.
        (decision,) = view["untrusted_summary"]["content"]["decisions"]
        assert (decision["text"] == closing) == (variant == "extract")
        scores[variant] = sentence_token_f1(decision["text"], reference)

    print(name, "synthetic decision token F1", scores)
    assert scores["extract"] == 1
    if name == "hours":
        assert scores["corrupt"] < scores["extract"]
    else:
        # A bag of tokens cannot distinguish which team covers which door.
        assert scores["corrupt"] == scores["extract"]


@pytest.mark.asyncio
async def test_unbound_decision_is_rejected_before_scoring():
    prepared = _prepare("source", "展区在哪一层？", "初定二层。", "展区调整到一层。")
    obs = await _extract(prepared, "bad-ref")
    assert obs.status == "INVALID" and "SOURCE_UNKNOWN" in obs.issues
    assert obs.candidate is None
