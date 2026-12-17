"""Unit tests for the P1-05 retrieval-only adaptive routers."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import pytest

from benchmarks.experiments.e4_rag_e2e.p1_05_router import (
    FEATURE_NAMES,
    LogisticRouter,
    RuleRouter,
    _grouped_folds,
    compute_router_features,
    fit_frozen_policy,
    fit_logistic_router,
    fit_rule_router,
    grouped_cross_validate_logistic,
    grouped_cross_validate_rule,
    main,
    pareto_curve,
    prepare_confirmation_routes,
    rule_feature_ablations,
    select_cost_lambda,
)
from benchmarks.experiments.e4_rag_e2e.p1_05_run import load_route_artifact


def _ranked(
    bodies: list[str],
    *,
    scores: list[float] | None = None,
    documents: list[str] | None = None,
) -> list[dict[str, object]]:
    ranking_scores = scores or [float(12 - index) for index in range(12)]
    ranking_documents = documents or [
        "d1",
        "d1",
        "d2",
        "d2",
        "d3",
        "d3",
        "d4",
        "d4",
        "d5",
        "d5",
        "d6",
        "d6",
    ]
    return [
        {
            "chunk_id": f"chunk-{index}",
            "document_id": ranking_documents[index],
            "body": bodies[index],
            "rerank_score": ranking_scores[index],
        }
        for index in range(12)
    ]


def _feature_row(index: int) -> dict[str, float]:
    signal = 1.0 if index % 2 else 0.0
    return {
        "top5_avg_similarity": signal,
        "top5_source_doc_count": 0.0,
        "top1_top5_gap": 0.0,
        "top5_top12_gap": 0.0,
        "query_entity_coverage": 0.0,
        "content_duplication_rate": 0.0,
    }


def _class_row(signal: float, noise: float) -> dict[str, float]:
    return {
        "top5_avg_similarity": signal,
        "top5_source_doc_count": noise,
        "top1_top5_gap": 0.0,
        "top5_top12_gap": 0.0,
        "query_entity_coverage": 0.0,
        "content_duplication_rate": 0.0,
    }


def test_six_features_use_only_retrieval_inputs() -> None:
    bodies = [
        "Paris river alpha beta",
        "Paris river alpha beta",
        "gamma delta epsilon zeta",
        "gamma delta epsilon zeta",
        "eta theta iota kappa",
        "other six",
        "other seven",
        "other eight",
        "other nine",
        "other ten",
        "other eleven",
        "other twelve",
    ]
    ranked = _ranked(bodies)
    before = json.loads(json.dumps(ranked))
    features = compute_router_features("Which river passes Paris?", ranked)

    assert tuple(features) == FEATURE_NAMES
    assert features["top5_avg_similarity"] == pytest.approx(10.0)
    assert features["top5_source_doc_count"] == 3.0
    assert features["top1_top5_gap"] == pytest.approx(4.0)
    assert features["top5_top12_gap"] == pytest.approx(7.0)
    assert features["query_entity_coverage"] == pytest.approx(2 / 3)
    assert features["content_duplication_rate"] == pytest.approx(0.2)
    assert ranked == before

    changed_unused_fields = [
        {**item, "answer": "gold", "hops": 4, "support_group": "test-only"}
        for item in ranked
    ]
    assert compute_router_features("Which river passes Paris?", changed_unused_fields) == features


def test_feature_inputs_fail_closed_on_incomplete_or_invalid_evidence() -> None:
    ranked = _ranked(["alpha beta gamma delta"] * 12)
    with pytest.raises(ValueError, match="at least 12"):
        compute_router_features("What is alpha?", ranked[:11])
    with pytest.raises(ValueError, match="finite"):
        compute_router_features(
            "What is alpha?", [{**ranked[0], "rerank_score": math.nan}, *ranked[1:]]
        )
    missing_body = [{key: value for key, value in ranked[0].items() if key != "body"}]
    with pytest.raises(ValueError, match="body"):
        compute_router_features("What is alpha?", [*missing_body, *ranked[1:]])

    identical = _ranked(["alpha beta gamma delta"] * 12)
    same_features = compute_router_features("What is alpha?", identical)
    assert same_features["query_entity_coverage"] == 1.0
    assert same_features["content_duplication_rate"] == 1.0

    disjoint = _ranked(
        [f"word{i} pair{i} triple{i} quad{i}" for i in range(12)]
    )
    disjoint_features = compute_router_features("What is alpha?", disjoint)
    assert disjoint_features["query_entity_coverage"] == 0.0
    assert disjoint_features["content_duplication_rate"] == 0.0


def test_grouped_folds_never_split_a_support_group() -> None:
    groups = ["a", "a", "a", "b", "b", "c", "d", "d", "e", "f"]
    folds = _grouped_folds(groups, n_splits=4, seed=11)

    assert len(folds) == 4
    holdouts: list[int] = []
    for train, holdout in folds:
        assert not ({groups[index] for index in train} & {groups[index] for index in holdout})
        holdouts.extend(holdout)
    assert sorted(holdouts) == list(range(len(groups)))


def test_rule_router_learns_ablates_and_roundtrips() -> None:
    features = [_feature_row(index) for index in range(100)]
    deltas = [1.0 if index % 2 else -0.5 for index in range(100)]
    groups = [f"g{index % 10}" for index in range(100)]

    router = fit_rule_router(features, deltas)
    assert len(router.conditions) == 1
    condition = router.conditions[0]
    assert condition.feature == "top5_avg_similarity"
    assert condition.op == ">="
    assert condition.weight == pytest.approx(0.75)
    assert router.trigger(features[1]) is True
    assert router.trigger(features[0]) is False

    cv_result = grouped_cross_validate_rule(
        features, deltas, groups, feature_names=FEATURE_NAMES
    )
    assert cv_result["metrics"]["triggered_count"] == 50
    assert cv_result["metrics"]["mean_delta_lift"] == pytest.approx(0.5)

    ablations = rule_feature_ablations(features, deltas, groups)
    assert ablations["incremental"]["top5_avg_similarity"]["mean_delta_lift"] == pytest.approx(
        0.5
    )
    restored = RuleRouter.from_dict(json.loads(json.dumps(router.to_dict())))
    assert restored == router
    assert [restored.trigger(row) for row in features] == [
        router.trigger(row) for row in features
    ]


def test_logistic_router_predicts_expected_delta_and_applies_lambda_cost() -> None:
    features: list[dict[str, float]] = []
    deltas: list[float] = []
    for group in range(12):
        for offset in range(12):
            signal = [-1.0, 0.0, 1.0][offset % 3]
            noise = ((group * 7 + offset * 5) % 11) / 10.0
            features.append(_class_row(signal, noise))
            deltas.append(1.0 if signal > 0 else (-0.5 if signal < 0 else 0.0))

    router = fit_logistic_router(features, deltas, regularization_c=2.0)
    high = router.predict_expected_delta(_class_row(1.0, 0.2))
    middle = router.predict_expected_delta(_class_row(0.0, 0.2))
    low = router.predict_expected_delta(_class_row(-1.0, 0.2))
    assert high > middle > low

    restored = LogisticRouter.from_dict(json.loads(json.dumps(router.to_dict())))
    assert restored.predict_expected_delta(_class_row(0.0, 0.2)) == pytest.approx(middle)
    assert restored == router

    at_cost = router.with_lambda(middle, default_cost=1.0)
    assert at_cost.trigger(_class_row(0.0, 0.2), cost=1.0) is False
    assert at_cost.trigger(_class_row(0.0, 0.2), cost=0.5) is True
    assert at_cost.trigger(_class_row(0.0, 0.2)) is False
    assert at_cost.with_lambda(middle, default_cost=0.5).trigger(_class_row(0.0, 0.2)) is True

    constant = fit_logistic_router(features, [0.0] * len(features))
    assert constant.classes == (1,)
    assert constant.predict_expected_delta(features[0]) == 0.0
    assert constant.trigger(features[0]) is False


def test_grouped_logistic_cv_and_cost_pareto_curve() -> None:
    features: list[dict[str, float]] = []
    deltas: list[float] = []
    groups: list[str] = []
    for group in range(12):
        for offset in range(10):
            signal = (offset - 4.5) / 5.0
            noise = ((group * 3 + offset) % 7) / 10.0
            features.append(_class_row(signal, noise))
            deltas.append(1.0 if signal > 0.15 else (-0.4 if signal < -0.15 else 0.0))
            groups.append(f"g{group}")

    cv_result = grouped_cross_validate_logistic(
        features, deltas, groups, regularization_c=2.0
    )
    assert cv_result["fold_count"] == 5
    assert len(cv_result["predicted_deltas"]) == len(features)
    high_mean = sum(
        prediction
        for row, prediction in zip(features, cv_result["predicted_deltas"], strict=True)
        if row["top5_avg_similarity"] > 0.2
    ) / sum(row["top5_avg_similarity"] > 0.2 for row in features)
    low_mean = sum(
        prediction
        for row, prediction in zip(features, cv_result["predicted_deltas"], strict=True)
        if row["top5_avg_similarity"] < -0.2
    ) / sum(row["top5_avg_similarity"] < -0.2 for row in features)
    assert high_mean > low_mean

    predictions = [0.8, 0.2, 0.05, -0.1]
    observed = [0.5, -0.4, -0.2, 0.0]
    costs = [1.0, 1.0, 1.0, 1.0]
    curve = pareto_curve(predictions, observed, costs=costs)
    assert [point["triggered_count"] for point in curve["points"]] == sorted(
        point["triggered_count"] for point in curve["points"]
    )[::-1]
    assert all(
        point["mean_cost"] >= 0.0 and point["trigger_rate"] >= 0.0
        for point in curve["points"]
    )
    selected = select_cost_lambda(predictions, observed, costs=costs)
    assert selected["lambda_cost"] == pytest.approx(0.2)
    assert selected["triggered_count"] == 1
    assert selected["net_value"] == pytest.approx(0.075)
    capped = select_cost_lambda(
        predictions, observed, costs=costs, max_trigger_rate=0.5
    )
    assert capped["triggered_count"] <= 2
    assert capped["mean_delta_lift"] == pytest.approx(0.125)
    assert "trigger_rate_at_most" in capped["selection_rule"]


def test_frozen_policy_is_json_serializable_and_reproduces_routes() -> None:
    features = [_feature_row(index) for index in range(80)]
    deltas = [1.0 if index % 2 else -0.5 for index in range(80)]
    groups = [f"g{index % 5}" for index in range(80)]
    costs = [0.002 + (index % 4) * 0.0001 for index in range(80)]

    policy = fit_frozen_policy(
        features, deltas, groups, costs=costs, n_splits=4
    )
    serialized = json.loads(json.dumps(policy))
    assert serialized["feature_order"] == list(FEATURE_NAMES)
    assert serialized["training"]["operating_max_trigger_rate"] == 0.5
    assert set(serialized) == {
        "schema_version",
        "feature_order",
        "training",
        "rule_policy",
        "logistic_policy",
    }
    assert "decisions" not in serialized["rule_policy"]["grouped_cv"]
    assert "predicted_deltas" not in serialized["logistic_policy"]["grouped_cv"]

    rule = RuleRouter.from_dict(serialized["rule_policy"])
    logistic = LogisticRouter.from_dict(serialized["logistic_policy"])
    assert rule.feature_names == FEATURE_NAMES
    assert logistic.feature_names == FEATURE_NAMES
    assert logistic.lambda_cost == serialized["logistic_policy"]["lambda_cost"]
    assert all(
        logistic.trigger(row, cost=cost) in {True, False}
        for row, cost in zip(features, costs, strict=True)
    )


def _confirmation_fixture(tmp_path: Path) -> dict[str, object]:
    from benchmarks.experiments.e4_rag_e2e.independent_confirmation_candidates import (
        make_chunks,
    )

    raw_dir = tmp_path / "raw"
    raw_dir.mkdir(parents=True)
    raw_path = raw_dir / "musique_ans_v1.0_dev.jsonl"
    paragraphs = [
        {
            "idx": index,
            "title": f"doc-{index}",
            "paragraph_text": f"alpha beta river topic{index}",
            "is_supporting": index == 0,
        }
        for index in range(12)
    ]
    raw_row = {
        "id": "case-0",
        "question": "Which river does alpha beta describe?",
        "paragraphs": paragraphs,
        "answer": "GOLD_SHOULD_NOT_LEAK",
        "answer_aliases": ["POISON_ALIAS"],
        "supporting_facts": [{"title": "doc-0", "sent_id": 0}],
    }
    raw_path.write_text(json.dumps(raw_row) + "\n", encoding="utf-8")
    raw_sha = hashlib.sha256(raw_path.read_bytes()).hexdigest()

    units = [
        {
            "document_id": "case-0::paragraph::" + str(index),
            "ordinal": index,
            "title": f"doc-{index}",
            "text": paragraph["paragraph_text"],
        }
        for index, paragraph in enumerate(paragraphs)
    ]
    chunks = make_chunks(units)
    ranking = [
        {
            "chunk_id": chunk["chunk_id"],
            "document_id": chunk["document_id"],
            "rerank_score": float(20 - index),
        }
        for index, chunk in enumerate(chunks[:20])
    ]
    candidates = [
        {
            "query_id": "case-0",
            "case_id": "case-0",
            "group_id": "group-0",
            "arms": {"qwen3_rerank": {"rerank_ranking": ranking}},
        }
    ]
    candidate_bytes = json.dumps(
        candidates, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    candidate_sha = hashlib.sha256(candidate_bytes).hexdigest()
    rankings_path = tmp_path / "rankings.json"
    rankings_path.write_text(
        json.dumps(
            {
                "protocol": "exp-e45-confirmation-rankings-v1",
                "scope": "confirmation-100-20261218",
                "candidate_count": len(candidates),
                "candidate_sha256": candidate_sha,
                "source_sha256": raw_sha,
                "candidates": candidates,
            }
        ),
        encoding="utf-8",
    )

    training_features = [_feature_row(index) for index in range(80)]
    training_deltas = [1.0 if index % 2 else -0.5 for index in range(80)]
    training_groups = [f"g{index % 5}" for index in range(80)]
    training_costs = [0.002 + (index % 4) * 0.0001 for index in range(80)]
    policy = fit_frozen_policy(
        training_features,
        training_deltas,
        training_groups,
        costs=training_costs,
        n_splits=4,
    )
    policy_path = tmp_path / "router_policy.json"
    policy_path.write_text(json.dumps(policy), encoding="utf-8")
    return {
        "raw_path": raw_path,
        "rankings_path": rankings_path,
        "policy_path": policy_path,
        "candidate_sha": candidate_sha,
        "policy_sha": hashlib.sha256(policy_path.read_bytes()).hexdigest(),
    }


def test_prepare_confirmation_routes_applies_frozen_policy_without_gold(
    tmp_path: Path,
) -> None:
    fixture = _confirmation_fixture(tmp_path)
    routes_path = tmp_path / "out" / "routes.json"
    evidence_path = tmp_path / "out" / "evidence.json"

    summary = main(
        [
            "--prepare-routes",
            "--rankings",
            str(fixture["rankings_path"]),
            "--policy",
            str(fixture["policy_path"]),
            "--raw-data",
            str(fixture["raw_path"]),
            "--routes-output",
            str(routes_path),
            "--evidence-output",
            str(evidence_path),
        ]
    )

    assert summary["scope"] == "confirmation-100-20261218"
    assert summary["candidate_sha256"] == fixture["candidate_sha"]
    assert summary["router_policy_sha256"] == fixture["policy_sha"]
    assert hashlib.sha256(Path(fixture["policy_path"]).read_bytes()).hexdigest() == fixture[
        "policy_sha"
    ]

    route_artifact = load_route_artifact(
        routes_path,
        expected_query_ids=["case-0"],
        candidate_sha256=str(fixture["candidate_sha"]),
        expected_scope="confirmation-100-20261218",
    )
    assert set(route_artifact.decisions) == {"R4.1", "R4.2"}
    assert set(route_artifact.decisions["R4.1"]) == {"case-0"}
    assert set(route_artifact.decisions["R4.2"]) == {"case-0"}
    assert all(
        isinstance(decision, bool)
        for arm in route_artifact.decisions.values()
        for decision in arm.values()
    )

    routes = json.loads(routes_path.read_text(encoding="utf-8"))
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert routes["schema"] == "p1-05-frozen-route-decisions-v1"
    assert evidence["schema"] == "p1-05-confirmation-route-evidence-v1"
    assert summary["aggregates"] == evidence["aggregates"]
    assert evidence["aggregates"]["cases"] == 1
    case = evidence["cases"][0]
    assert tuple(case["features"]) == FEATURE_NAMES
    assert all(math.isfinite(value) for value in case["features"].values())
    assert math.isfinite(case["rule_score"])
    assert math.isfinite(case["expected_delta"])
    assert case["rule_decision"] == int(route_artifact.decisions["R4.1"]["case-0"])
    assert case["logistic_decision"] == int(route_artifact.decisions["R4.2"]["case-0"])

    serialized = routes_path.read_text(encoding="utf-8") + evidence_path.read_text(
        encoding="utf-8"
    )
    assert "GOLD_SHOULD_NOT_LEAK" not in serialized
    assert "POISON_ALIAS" not in serialized
    assert "supporting_facts" not in serialized


def test_prepare_confirmation_routes_fails_closed_on_hash_mismatch(
    tmp_path: Path,
) -> None:
    fixture = _confirmation_fixture(tmp_path)
    rankings_path = Path(fixture["rankings_path"])
    raw_path = Path(fixture["raw_path"])
    output_kwargs = {
        "policy_path": Path(fixture["policy_path"]),
        "raw_data_path": raw_path,
        "routes_output": tmp_path / "bad" / "routes.json",
        "evidence_output": tmp_path / "bad" / "evidence.json",
    }

    rankings = json.loads(rankings_path.read_text(encoding="utf-8"))
    rankings["candidate_sha256"] = "0" * 64
    rankings_path.write_text(json.dumps(rankings), encoding="utf-8")
    with pytest.raises(ValueError, match="candidate_sha256"):
        prepare_confirmation_routes(rankings_path=rankings_path, **output_kwargs)

    fixture = _confirmation_fixture(tmp_path / "second")
    raw_path = Path(fixture["raw_path"])
    raw_path.write_bytes(raw_path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="raw data sha256"):
        prepare_confirmation_routes(
            rankings_path=Path(fixture["rankings_path"]),
            policy_path=Path(fixture["policy_path"]),
            raw_data_path=raw_path,
            routes_output=tmp_path / "bad2" / "routes.json",
            evidence_output=tmp_path / "bad2" / "evidence.json",
        )
