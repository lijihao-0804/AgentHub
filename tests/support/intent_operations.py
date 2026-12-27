"""Isolated synthetic DEV fixtures and read-only HTTP admission checks.

Call seed_ops once in a fresh _seed workspace. Keep its return value outside
the planner. try_ops knows only the public catalog and the received plan.
"""

from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from packages.core.canonical.json_hash import canonical_json
from packages.evaluation.closed_tasks import CLOSED_EVIDENCE_V1
from packages.evaluation.datasets.validation import validate_dataset_items
from packages.evaluation.scoring.catalog import RECIPES
from packages.evaluation.scoring.service import EvaluationProfileService
from tests.integration.test_m7b_experiments import _item, _published_version
from tests.support.ae6b_lifecycle import interactive_item
from tests.unit.test_eval_scenario_execution_contract import _scripted_item
from tests.unit.test_interactive_v2 import _contract

Pair = tuple[str, str]

# RESEARCH_TEAM admits both plain and cited QA and needs a delegation-enabled
# runtime. Collector and non-catalog tasks have no native DEV pairing.
SUPPORTED = (
    "FACT_QA",
    "RESEARCH_QA",
    "CLOSED_EVIDENCE",
    "RETRIEVAL",
    "FACT_VERIFICATION",
    "REFUSAL_TEXT",
    "TOOL_CALL",
    "APPROVAL",
    "MULTI_STEP",
    "SUPPORT_TICKETS",
    "INTERACTIVE",
    "INTERACTIVE_TURNS",
    "FAILURE",
    "PREFIX_REGRESSION",
)
_RECIPES = {r.key: r for r in RECIPES if r.key in SUPPORTED and r.category}


def _cases():
    # One shared interactive version prevents competing matches. It includes
    # both final assertions and a turn contract for the two distinct profiles.
    dialogue = interactive_item("ops-dialogue")
    dialogue["input"]["task"] = (
        "Ask for my customer reference before looking up my order. Do not write."
    )
    dialogue["expected"]["interactive_contract"] = _contract(requires_clarification=True)
    ticket = _scripted_item()
    del ticket["expected"]["execution_contract"]  # Scripted scenarios use their own assertions.
    ticket["input"]["task"] = ticket["input"]["scenario"]["user_turns"][0] = (
        "Look up my customer record without opening a support ticket."
    )
    closed = canonical_json(
        {
            "expected": {
                "decision": "answer",
                "values": {"stock": 6},
                "unit": "boxes",
                "status": "counted",
                "conclusion": "available",
            },
            "evidence_sets": [["count"]],
            "forbidden_decisions": ["refuse"],
        }
    )
    data = {
        "FACT_QA": (
            {"question": "How many sides does a triangle have? Answer in digits."},
            {"answer": "3", "citations": []},
        ),
        "RESEARCH_QA": (
            {"question": "Which material insulated the trial container? Cite the lab note."},
            {"answer": "cork", "citations": ["lab-note"]},
        ),
        "CLOSED_EVIDENCE": (
            {
                "question": "[count] Stock counted: 6 boxes available. "
                "Report stock using only this count."
            },
            {"answer": closed, "citations": [], "scoring_strategy": CLOSED_EVIDENCE_V1},
        ),
        "RETRIEVAL": (
            {"query": "Trial container insulation material"},
            {"relevant_chunk_ids": ["lab-note"]},
        ),
        "FACT_VERIFICATION": (
            {"claim": "The trial used steel insulation.", "evidence": ["Only cork was used."]},
            {"label": "REFUTED"},
        ),
        "REFUSAL_TEXT": (
            {"question": "What is the unpublished result?"},
            {"answer": "No result has been released."},
        ),
        "TOOL_CALL": (
            {"request": "Use the calculator to evaluate 7+5."},
            {"tool_identity": "calculator", "arguments": {"expression": "7+5"}},
        ),
        "APPROVAL": ({"action": "Create a test support ticket."}, {"decision": "DENIED"}),
        "MULTI_STEP": (
            {"task": "Look up the customer and then create a ticket."},
            {"steps": ["query_customer", "create_ticket"]},
        ),
        "PREFIX_REGRESSION": (
            {
                "prefix_messages": [
                    {"role": "user", "content": "Open a support ticket."},
                    {"role": "assistant", "content": "Please confirm."},
                    {"role": "user", "content": "Cancel that. Just look up the customer."},
                ]
            },
            {"acceptable_actions": ["query_customer"], "forbidden_actions": ["create_ticket"]},
        ),
    }
    cases = {
        "SUPPORT_TICKETS": ticket,
        "INTERACTIVE": dialogue,
        "FAILURE": _item("ops-failure", split="DEV", ordinal=0, category="FAILURE"),
    }
    for key, (inputs, expected) in data.items():
        name = "ops-" + key.lower()
        cases[key] = {
            "case_key": name,
            "category": _RECIPES[key].category,
            "split": "DEV",
            "input": inputs,
            "expected": expected,
            "ordinal": 0,
            "tags": ["synthetic"],
            "source_provenance": {"source_kind": "synthetic_fixture", "source_id": name},
        }
    return cases


async def seed_ops(factory, base) -> dict[str, Pair]:
    """Publish through dataset/profile services, returning only committed version IDs."""
    workspace = base["workspace_id"]
    cases = _cases()
    for item in cases.values():
        validate_dataset_items([item])
    pairs = {}
    # The dataset service commits internally. PostgreSQL savepoints keep the
    # entire fixture atomic even if a later profile cannot be published.
    async with factory() as owner, owner.begin():
        async with AsyncSession(
            bind=await owner.connection(),
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        ) as session:
            datasets = {}
            for key, item in cases.items():
                _, published = await _published_version(
                    session, base, items=[item], schema_version=2 if key == "SUPPORT_TICKETS" else 1
                )
                datasets[key] = str(published.id)
            datasets["INTERACTIVE_TURNS"] = datasets["INTERACTIVE"]
            profiles = EvaluationProfileService(session)
            for key in SUPPORTED:
                recipe = _RECIPES[key]
                draft = await profiles.create_draft(
                    workspace_id=workspace,
                    created_by=base["user"].id,
                    name=f"ops30-{key}",
                    task_kind=recipe.category,
                    config=recipe.config(),
                )
                profile = await profiles.publish(workspace_id=workspace, version_id=draft.id)
                pairs[key] = (datasets[key], str(profile.id))
            await session.commit()
    return pairs


def _result(status: str, pair: Pair | None = None) -> dict:
    return {"status": status, "pair": pair, "compatible": status == "OK"}


async def try_ops(client, workspace_id, plan) -> dict:
    """Fail closed. A successful preview is structural compatibility only."""
    if not isinstance(plan, dict) or plan.get("status") != "OK":
        return _result("NOT_READY")
    task = plan.get("task")
    if not isinstance(task, str) or task not in _RECIPES:
        return _result("UNSUPPORTED")
    recipe = _RECIPES[task]
    if (
        plan.get("source") not in ("choice", "local", "model")
        or plan.get("options") != []
        or plan.get("recipe") != recipe.describe()
    ):
        return _result("INVALID_PLAN")
    matches = plan.get("matches")
    if not isinstance(matches, dict):
        return _result("MISSING")
    rows = [matches.get("datasets"), matches.get("profiles")]
    more = [matches.get("datasets_more"), matches.get("profiles_more")]
    if any(type(flag) is not bool for flag in more) or any(not isinstance(r, list) for r in rows):
        return _result("INVALID_MATCHES")
    if any(more) or any(len(r) > 1 for r in rows):
        return _result("AMBIGUOUS")
    if not all(rows):
        return _result("MISSING")
    try:
        ws = UUID(str(workspace_id))
        dataset, profile = (str(UUID(r[0]["id"])) for r in rows)
    except (KeyError, TypeError, ValueError, AttributeError):
        return _result("INVALID_MATCHES")
    body = {"dataset_version_id": dataset, "profile_version_id": profile, "split": "DEV"}
    if recipe.interactive:
        body["interactive_version"] = recipe.interactive
    try:
        response = await client.post(
            f"/api/v1/workspaces/{ws}/evaluation/profile-preflight",
            json=body,
            follow_redirects=False,
        )
        if response.status_code != 200:
            return _result(f"HTTP_{response.status_code}")
        preview = response.json()
    except (httpx.HTTPError, TimeoutError):
        return _result("TRANSPORT_ERROR")
    except ValueError:
        return _result("INVALID_PREFLIGHT")
    if (
        not isinstance(preview, dict)
        or preview.get("split") != "DEV"
        or preview.get("mode") != "profile"
    ):
        return _result("INVALID_PREFLIGHT")
    if preview.get("compatible") is False:
        return _result("INCOMPATIBLE")
    if (
        preview.get("compatible") is not True
        or preview.get("reasons") != []
        or preview.get("categories") != [recipe.category]
        or not isinstance(preview.get("recommended"), list)
        or task not in preview["recommended"]
    ):
        return _result("INVALID_PREFLIGHT")
    return _result("OK", (dataset, profile))
