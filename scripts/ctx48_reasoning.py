"""Offline short-question prompt. No changes to retrieval or action admission."""

from scripts.ctx46_protocol import CANDIDATE_PROMPT

# Design sources in docs/reviews/context-evaluation-v47.md:
# MDR / IRCoT for intermediate links, ALCE for complete minimal support,
# Sufficient Context for distinguishing a missing premise from a proven one.
PROMPT = CANDIDATE_PROMPT + (
    "从所求倒查每个条件，再沿关联正向核验。"
    "一条路径足证即可，连同必要规则、适用事实及中间关联一起引用。"
    "已提交待核即使禁止重发仍选check，引用原单状态。"
    "明确要求执行、本次授权有效且条件齐备选write，须引本次授权、规则和状态。"
)
