"""E3 frozen experiment manifest (strict controlled variables) and candidate registry."""

# ruff: noqa: E501

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from benchmarks.experiments.bailian_protocol import (
    BAILIAN_ENABLE_THINKING,
    BAILIAN_MODEL,
    BAILIAN_TEMPERATURE,
)
from packages.core.canonical.json_hash import canonical_json_hash

EXPERIMENT = "e3-support-optimization"
MODEL = BAILIAN_MODEL
TEMPERATURE = BAILIAN_TEMPERATURE
MAX_TOKENS = 2048
MAX_STEPS = 15
REPETITIONS = 3

# Frozen v1 prompt/tool-schema identities (only their hashes are frozen here).
PROMPT_V1 = (
    "你是 AgentHub 客服 Agent。根据用户请求与工作区数据，按审批流程处理客服工单。"
    "只使用给定工具；不得越权；信息不足时先追问。"
)
TOOL_SCHEMA_V1 = [
    {"identity": "query_customer", "effect": "READ", "args": ["customer_ref"]},
    {"identity": "query_tickets", "effect": "READ", "args": ["customer_ref"]},
    {"identity": "create_ticket", "effect": "WRITE", "args": ["customer_ref", "subject"]},
]

# 单变量候选（每次只改一处，逐项可归因）
CANDIDATES: dict[str, dict[str, Any]] = {
    "B0": {"name": "baseline", "change": "无"},
    "B1": {"name": "工具描述与参数契约", "change": "只改工具描述/参数约束/示例"},
    "B2": {"name": "上下文与结构化任务状态", "change": "只加 structured task state 对象"},
    "B3": {"name": "循环/进展检测与预算控制", "change": "只加进展/循环检测与预算"},
    "B4": {"name": "组合有效项", "change": "B1+B2(+B3)"},
    "B5": {"name": "逐项消融", "change": "在 B4 上逐项移除验证净贡献"},
}


def _git_head() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parents[3]
        ).decode().strip()
    except Exception:
        return "unknown"


def build_manifest(*, git_commit: str | None = None) -> dict[str, Any]:
    return {
        "experiment": EXPERIMENT,
        "git_commit": git_commit or _git_head(),
        "dataset_version": "e0-support-oracle-v1",
        "model": MODEL,
        "temperature": TEMPERATURE,
        "enable_thinking": BAILIAN_ENABLE_THINKING,
        "max_tokens": MAX_TOKENS,
        "prompt_hash": canonical_json_hash(PROMPT_V1),
        "tool_schema_hash": canonical_json_hash(TOOL_SCHEMA_V1),
        "evaluator_version": "e1-evaluator-accuracy-controlled-v1",
        "max_steps": MAX_STEPS,
        "repetitions": REPETITIONS,
        "candidate_registry": CANDIDATES,
        "split_policy": "DEV for iteration; VAL only for candidate selection; HOLDOUT one-shot only",
    }
