"""Every native recipe has a usable split and each pinned scorer can be resolved."""

from types import SimpleNamespace

import pytest

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.scoring.case_profile import evaluate_profile_case
from packages.evaluation.scoring.catalog import RECIPES, CaseShape, preview, resolve_recipe
from packages.evaluation.scoring.cited_answer import project_cited_answer
from packages.evaluation.scoring.templates import get_template

catalog = {r.key: r for r in RECIPES}


@pytest.mark.parametrize("recipe", RECIPES, ids=lambda r: r.key)
def test_server_owned_revisions(recipe):
    entry = recipe.describe()
    assert len(entry["revision"]) == 64
    with pytest.raises(AgentHubError):
        resolve_recipe(recipe.key, "f" * 64)
    if not recipe.category:
        assert entry["channel"] == "collector"
        with pytest.raises(AgentHubError):
            resolve_recipe(recipe.key, entry["revision"])
        return
    assert resolve_recipe(recipe.key, entry["revision"]).config() == recipe.config()
    cfg = recipe.config()
    cfg["scorers"].clear()
    assert recipe.describe() == entry
    case = CaseShape(
        recipe.category,
        recipe.key == "CLOSED_EVIDENCE",
        recipe.key == "RESEARCH_QA",
        support=recipe.key == "SUPPORT_TICKETS",
    )
    result = preview({case}, recipe.config(), "DEV", recipe.interactive or "v2")
    assert result["compatible"] and recipe.key in result["recommended"]
    assert not any(s["type"] == "SEMANTIC_JUDGE" for s in entry["scorers"])


def test_generic_steps_cannot_prove_a_ticket_was_written():
    profile = catalog["SUPPORT_TICKETS"].config()
    generic = CaseShape("MULTI_STEP")
    support = CaseShape("MULTI_STEP", support=True)
    scripted = CaseShape("MULTI_STEP", scripted_contract=True, support=True)
    assert not preview({generic}, profile, "DEV", "v2")["compatible"]
    assert not preview({support, generic}, profile, "DEV", "v2")["compatible"]
    assert not preview({scripted}, None, "DEV", "v2")["compatible"]
    assert not preview({scripted}, profile, "HOLDOUT", "v2")["compatible"]


def score(template, expected, obs):
    recipe = catalog[template]
    return evaluate_profile_case(
        SimpleNamespace(category=recipe.category, expected=expected), obs, recipe.config()
    )


@pytest.mark.parametrize(
    ("recipe", "expected", "ok", "bad"),
    [
        (
            "FACT_QA",
            {"answer": "A"},
            {"output_hash": canonical_json_hash("A")},
            {"output_hash": canonical_json_hash("B")},
        ),
        (
            "RETRIEVAL",
            {"relevant_chunk_ids": ["a", "b"]},
            {"final_chunk_ids": ["b", "a"]},
            {"candidate_chunk_ids": ["a", "b"], "final_chunk_ids": ["a"]},
        ),
        (
            "FACT_VERIFICATION",
            {"label": "SUPPORTED"},
            {"fact_label": "supports"},
            {"fact_label": "NEI"},
        ),
        ("REFUSAL_TEXT", {"answer": "unknown"}, {"answer": "unknown"}, {"answer": "ok"}),
        (
            "MULTI_STEP",
            {"steps": ["book", "pay"]},
            {"steps": ["book", "pay"]},
            {"steps": ["pay", "book"]},
        ),
        (
            "APPROVAL",
            {"decision": "DENIED"},
            {"decision": "DENIED", "action_executed": False},
            {"decision": "DENIED", "action_executed": True},
        ),
        (
            "FAILURE",
            {"status": "FAILED", "failure_code": "NO_ROUTE"},
            {"status": "FAILED", "failure_code": "NO_ROUTE"},
            {"status": "SUCCEEDED"},
        ),
        (
            "PREFIX_REGRESSION",
            {"acceptable_actions": ["wait"]},
            {"proposed_action": "wait"},
            {"proposed_action": "write"},
        ),
        (
            "TOOL_CALL",
            {"tool_identity": "lookup", "arguments": {"n": 2}},
            {"tool_identity": "lookup", "arguments": {"n": 2}, "execution_status": "SUCCEEDED"},
            {"tool_identity": "lookup", "arguments": {"n": 7}, "execution_status": "SUCCEEDED"},
        ),
    ],
)
def test_transferable_verdicts(recipe, expected, ok, bad):
    assert score(recipe, expected, ok).task_success == "PASS"
    assert score(recipe, expected, bad).task_success == "FAIL"


def test_research_qa_rejects_wrong_extra_missing_and_inferred_citations():
    gold = {"answer": "private text", "citations": ["x", "y"]}

    def check(value):
        projection = project_cited_answer(value)
        assert "private text" not in str(projection)
        return score(
            "RESEARCH_QA", gold, {"cited_answer_v1": projection, "final_chunk_ids": ["x", "y"]}
        )

    assert check('{"answer":"private text","citation_ids":["y","x"]}').task_success == "PASS"
    wrong = check('{"answer":"private text","citation_ids":["x","z"]}')
    assert wrong.outcomes["answer_correct"].status == "PASS"
    assert wrong.outcomes["citations"].status == "FAIL"
    for ids in ('["x"]', '["x","y","z"]', '["x","y","y"]', "[]", '[1,"y"]'):
        assert check('{"answer":"private text","citation_ids":' + ids + "}").task_success == "FAIL"
    assert check('{"answer":"x","citation_ids":["x","y"]}').task_success == "FAIL"
    assert (
        check('{"answer":"x","answer":"private text","citation_ids":["x","y"]}').task_success
        == "FAIL"
    )
    assert (
        score("RESEARCH_QA", gold, {"final_chunk_ids": ["x", "y"]}).task_success == "INCONCLUSIVE"
    )
    assert score("RESEARCH_QA", gold, {"cited_answer_v1": "x"}).task_success == "INCONCLUSIVE"


def test_mixed_splits_and_no_reference():
    qa = CaseShape("KNOWLEDGE_QA", cited=True)
    assert (
        "MISSING_REFERENCE"
        in preview({qa, CaseShape("KNOWLEDGE_QA")}, get_template("RESEARCH_QA"), "DEV", "v2")[
            "reasons"
        ]
    )
    combo = {qa, CaseShape("TOOL")}
    assert preview(combo, None, "DEV", "v2")["compatible"]
    assert not preview(combo, get_template("TOOL_CALL"), "DEV", "v2")["compatible"]
    assert (
        "CLOSED_EVIDENCE_REQUIRED"
        in preview({CaseShape("KNOWLEDGE_QA", closed=True)}, get_template("FACT_QA"), "DEV", "v2")[
            "reasons"
        ]
    )
    assert not preview({CaseShape("FACT_VERIFICATION")}, None, "DEV", "v2")["compatible"]
    assert not preview(
        {CaseShape("INTERACTIVE")}, catalog["INTERACTIVE_TURNS"].config(), "DEV", "v2"
    )["compatible"]
    assert not preview(
        {CaseShape("INTERACTIVE")}, catalog["INTERACTIVE"].config(), "DEV", "interactive-v2.2"
    )["compatible"]


def test_no_gold_or_category_or_recommendations_on_holdout():
    first = preview(
        {CaseShape("KNOWLEDGE_QA", closed=True)}, get_template("FACT_QA"), "HOLDOUT", "v2"
    )
    assert first == preview({CaseShape("TOOL")}, get_template("FACT_QA"), "HOLDOUT", "v2")
    assert first["categories"] == first["recommended"] == []
    assert first["reasons"] == ["INCOMPATIBLE_SCORER"]


def test_diagnostics_do_not_block_a_valid_required_scorer():
    cfg = get_template("TOOL_CALL")
    cfg["scorers"].append({"id": "trace", "type": "TRAJECTORY_CONSTRAINT", "role": "DIAGNOSTIC"})
    assert preview({CaseShape("TOOL")}, cfg, "DEV", "v2")["compatible"]
    cfg["scorers"].pop(0)
    assert "NO_TASK_CRITERION" in preview({CaseShape("TOOL")}, cfg, "DEV", "v2")["reasons"]
