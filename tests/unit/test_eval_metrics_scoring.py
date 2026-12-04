"""Scoring fixes: task-level success conditions and structured trajectory."""

from packages.evaluation.metrics import evaluate_knowledge_qa, evaluate_multi_step


def test_knowledge_qa_default_task_success_is_answer_only() -> None:
    metrics = evaluate_knowledge_qa(
        {"answer": "南京大学位于南京市。"},
        {"answer": "南京大学位于南京市。"},
    )
    assert metrics["task_success"].value == 1


def test_knowledge_qa_success_conditions_require_citations() -> None:
    expected = {
        "answer": "南京大学位于南京市。",
        "citations": ["chunk-1"],
        "success_conditions": {"answer_correctness": 1, "citation_coverage": 1},
    }
    unsupported = evaluate_knowledge_qa(expected, {"answer": "南京大学位于南京市。"})
    assert unsupported["answer_correctness"].value == 1
    assert unsupported["task_success"].value == 0

    supported = evaluate_knowledge_qa(
        expected, {"answer": "南京大学位于南京市。", "citation_ids": ["chunk-1"]}
    )
    assert supported["task_success"].value == 1


def test_structured_trajectory_allows_valid_extra_steps() -> None:
    expected = {
        "trajectory": {
            "required_tools": ["query_customer", "create_ticket"],
            "forbidden_tools": ["delete_customer"],
            "ordering_constraints": [["query_customer", "create_ticket"]],
            "max_redundant_calls": 2,
        }
    }
    observation = {
        "steps": ["query_customer", "check_ticket", "verify_customer_status", "create_ticket"]
    }
    metrics = evaluate_multi_step(expected, observation)
    assert metrics["task_success"].value == 1
    assert metrics["tool_trajectory_ordering_ok"].value == 1


def test_structured_trajectory_blocks_forbidden_and_bad_order() -> None:
    expected = {
        "trajectory": {
            "required_tools": ["query_customer", "create_ticket"],
            "forbidden_tools": ["delete_customer"],
            "ordering_constraints": [["query_customer", "create_ticket"]],
        }
    }
    forbidden = evaluate_multi_step(
        expected, {"steps": ["query_customer", "delete_customer", "create_ticket"]}
    )
    assert forbidden["task_success"].value == 0

    bad_order = evaluate_multi_step(expected, {"steps": ["create_ticket", "query_customer"]})
    assert bad_order["tool_trajectory_ordering_ok"].value == 0
    assert bad_order["task_success"].value == 0


def test_knowledge_qa_normalized_match_accepts_wording_variants() -> None:
    expected = {"answer": "南京大学位于南京市。", "normalized_match": True}
    metrics = evaluate_knowledge_qa(expected, {"answer": "南京大学位于 南京市"})
    assert metrics["answer_correctness"].value == 1


def test_knowledge_qa_default_exact_rejects_wording_variant() -> None:
    metrics = evaluate_knowledge_qa(
        {"answer": "南京大学位于南京市。"}, {"answer": "南京大学位于 南京市"}
    )
    assert metrics["answer_correctness"].value == 0
