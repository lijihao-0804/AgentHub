"""R4.1/R4.2 adaptive routers fitted from retrieval-visible features only."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from statistics import mean, median
from typing import Any

FEATURE_NAMES: tuple[str, ...] = (
    "top5_avg_similarity",
    "top5_source_doc_count",
    "top1_top5_gap",
    "top5_top12_gap",
    "query_entity_coverage",
    "content_duplication_rate",
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "being",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "for",
        "from",
        "had",
        "has",
        "have",
        "he",
        "her",
        "here",
        "hers",
        "him",
        "his",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "may",
        "might",
        "must",
        "of",
        "on",
        "or",
        "our",
        "ours",
        "she",
        "should",
        "than",
        "that",
        "the",
        "their",
        "theirs",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "us",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "whom",
        "whose",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
        "yours",
    }
)
_ZERO_TOLERANCE = 1e-12


def _check_finite(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    return number


def _passage_body(row: Mapping[str, Any], body_keys: Sequence[str]) -> str:
    for key in body_keys:
        value = row.get(key)
        if isinstance(value, str):
            return value
    raise ValueError("each Top5 passage must expose non-missing string body text")


def _content_terms(text: str) -> set[str]:
    return {
        token
        for token in _TOKEN_RE.findall(text.casefold())
        if token not in _STOPWORDS and (len(token) > 1 or token.isdigit())
    }


def _word_bigrams(text: str) -> set[tuple[str, str]]:
    tokens = _TOKEN_RE.findall(text.casefold())
    return set(zip(tokens, tokens[1:], strict=False))


def compute_router_features(
    question: str,
    ranked: Sequence[Mapping[str, Any]],
    *,
    score_key: str = "rerank_score",
    body_keys: Sequence[str] = ("body", "text", "snippet"),
) -> dict[str, float]:
    """Compute the six retrieval-only features for one ranked candidate list.

    The caller supplies question text and the retrieved/reranked passages. No
    answer, hop count, support group, or evaluation label is accepted here.
    """

    if not isinstance(question, str) or not question.strip():
        raise ValueError("question text must be a non-empty string")
    if len(ranked) < 12:
        raise ValueError("at least 12 ranked passages are required for the Top5–Top12 gap")

    scores: list[float] = []
    for index, row in enumerate(ranked[:12]):
        if not isinstance(row, Mapping):
            raise ValueError(f"ranked passage {index} must be a mapping")
        scores.append(_check_finite(row.get(score_key), f"ranked passage {index} {score_key}"))

    top5 = ranked[:5]
    document_ids: list[str] = []
    bodies: list[str] = []
    for index, row in enumerate(top5):
        document_id = row.get("document_id")
        if not isinstance(document_id, str) or not document_id:
            raise ValueError(f"Top5 passage {index} is missing document_id")
        document_ids.append(document_id)
        bodies.append(_passage_body(row, body_keys))

    query_terms = _content_terms(question)
    visible_terms: set[str] = set()
    for body in bodies:
        visible_terms.update(_TOKEN_RE.findall(body.casefold()))
    coverage = (
        len(query_terms & visible_terms) / len(query_terms) if query_terms else 0.0
    )

    bigram_sets = [_word_bigrams(body) for body in bodies]
    pair_overlaps: list[float] = []
    for left in range(len(bigram_sets)):
        for right in range(left + 1, len(bigram_sets)):
            union = bigram_sets[left] | bigram_sets[right]
            pair_overlaps.append(
                len(bigram_sets[left] & bigram_sets[right]) / len(union) if union else 0.0
            )

    return {
        "top5_avg_similarity": sum(scores[:5]) / 5.0,
        "top5_source_doc_count": float(len(set(document_ids))),
        "top1_top5_gap": scores[0] - scores[4],
        "top5_top12_gap": scores[4] - scores[11],
        "query_entity_coverage": coverage,
        "content_duplication_rate": mean(pair_overlaps),
    }


def _validate_feature_rows(
    features: Sequence[Mapping[str, float]],
    feature_names: Sequence[str],
) -> list[list[float]]:
    names = tuple(feature_names)
    if not names or len(set(names)) != len(names):
        raise ValueError("feature_names must be non-empty and unique")
    rows: list[list[float]] = []
    for row_index, row in enumerate(features):
        if not isinstance(row, Mapping):
            raise ValueError(f"feature row {row_index} must be a mapping")
        values = [
            _check_finite(row.get(name), f"row {row_index} feature {name}") for name in names
        ]
        rows.append(values)
    if not rows:
        raise ValueError("at least one training example is required")
    return rows


def _validate_targets(
    deltas: Sequence[float],
    groups: Sequence[str],
    costs: Sequence[float] | None,
    expected_length: int,
) -> tuple[list[float], list[str], list[float]]:
    if len(deltas) != expected_length:
        raise ValueError("deltas length must match features")
    if len(groups) != expected_length:
        raise ValueError("groups length must match features")
    target = [_check_finite(value, f"delta {index}") for index, value in enumerate(deltas)]
    group_labels = list(groups)
    if any(not isinstance(group, str) or not group for group in group_labels):
        raise ValueError("every group must be a non-empty string")
    if costs is None:
        cost_values = [1.0] * expected_length
    else:
        if len(costs) != expected_length:
            raise ValueError("costs length must match features")
        cost_values = [_check_finite(value, f"cost {index}") for index, value in enumerate(costs)]
        if any(value < 0 for value in cost_values):
            raise ValueError("costs must be non-negative")
    return target, group_labels, cost_values


def _grouped_folds(
    groups: Sequence[str],
    *,
    n_splits: int = 5,
    seed: int = 20261218,
) -> list[tuple[list[int], list[int]]]:
    if n_splits < 2:
        raise ValueError("n_splits must be at least 2")
    unique_groups = list(dict.fromkeys(groups))
    if len(unique_groups) < 2:
        raise ValueError("at least two distinct groups are required for grouped CV")
    fold_count = min(n_splits, len(unique_groups))
    shuffled = list(unique_groups)
    random.Random(seed).shuffle(shuffled)
    fold_by_group = {group: index % fold_count for index, group in enumerate(shuffled)}
    folds: list[tuple[list[int], list[int]]] = []
    for fold in range(fold_count):
        train = [index for index, group in enumerate(groups) if fold_by_group[group] != fold]
        holdout = [index for index, group in enumerate(groups) if fold_by_group[group] == fold]
        if train and holdout:
            folds.append((train, holdout))
    return folds


def routing_metrics(
    triggered: Sequence[bool],
    deltas: Sequence[float],
    *,
    costs: Sequence[float] | None = None,
    cost_penalty: float = 0.0,
) -> dict[str, Any]:
    if len(triggered) != len(deltas):
        raise ValueError("triggered length must match deltas")
    cost_values = [1.0] * len(deltas) if costs is None else list(costs)
    if len(cost_values) != len(deltas):
        raise ValueError("costs length must match deltas")
    if len(deltas) == 0:
        raise ValueError("at least one observation is required")
    penalty = _check_finite(cost_penalty, "cost_penalty")
    if penalty < 0:
        raise ValueError("cost_penalty must be non-negative")
    delta_values = [_check_finite(value, "delta") for value in deltas]
    cost_values = [_check_finite(value, "cost") for value in cost_values]
    flags = [bool(flag) for flag in triggered]
    count = sum(flags)
    lifts = [delta if flag else 0.0 for flag, delta in zip(flags, delta_values, strict=True)]
    selected_costs = [
        cost if flag else 0.0 for flag, cost in zip(flags, cost_values, strict=True)
    ]
    triggered_mean = (
        sum(delta for flag, delta in zip(flags, delta_values, strict=True) if flag) / count
        if count
        else None
    )
    return {
        "cases": len(flags),
        "triggered_count": count,
        "trigger_rate": count / len(flags),
        "mean_delta_lift": mean(lifts),
        "triggered_mean_delta": triggered_mean,
        "mean_cost": mean(selected_costs),
        "net_value": mean(
            delta - penalty * cost
            for delta, cost in zip(lifts, selected_costs, strict=True)
        ),
    }


def _pearson(values: Sequence[float], targets: Sequence[float]) -> float | None:
    if len(values) != len(targets) or not values:
        return None
    mean_values = mean(values)
    mean_targets = mean(targets)
    covariance = sum(
        (value - mean_values) * (target - mean_targets)
        for value, target in zip(values, targets, strict=True)
    )
    variance_values = sum((value - mean_values) ** 2 for value in values)
    variance_targets = sum((target - mean_targets) ** 2 for target in targets)
    if variance_values <= 1e-18 or variance_targets <= 1e-18:
        return None
    return covariance / math.sqrt(variance_values * variance_targets)


def _positive_delta_auc(values: Sequence[float], deltas: Sequence[float]) -> float | None:
    positives = [value for value, delta in zip(values, deltas, strict=True) if delta > 0]
    negatives = [value for value, delta in zip(values, deltas, strict=True) if delta <= 0]
    if not positives or not negatives:
        return None
    wins = 0.0
    for positive in positives:
        for negative in negatives:
            if positive > negative:
                wins += 1.0
            elif positive == negative:
                wins += 0.5
    return wins / (len(positives) * len(negatives))


@dataclass(frozen=True)
class RuleCondition:
    feature: str
    op: str
    threshold: float
    weight: float

    def match(self, value: float) -> bool:
        if self.op == ">=":
            return value >= self.threshold
        if self.op == "<=":
            return value <= self.threshold
        raise ValueError(f"unsupported condition operator: {self.op}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature": self.feature,
            "op": self.op,
            "threshold": self.threshold,
            "weight": self.weight,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> RuleCondition:
        op = payload.get("op")
        if op not in {">=", "<="}:
            raise ValueError("rule condition op must be '>=' or '<='")
        feature = payload.get("feature")
        if not isinstance(feature, str) or not feature:
            raise ValueError("rule condition feature must be a non-empty string")
        weight = _check_finite(payload.get("weight"), "rule condition weight")
        if weight < 0:
            raise ValueError("rule condition weight must be non-negative")
        return cls(
            feature=feature,
            op=op,
            threshold=_check_finite(payload.get("threshold"), "rule condition threshold"),
            weight=weight,
        )


@dataclass(frozen=True)
class RuleRouter:
    """Frozen R4.1 score-based multi-feature rule."""

    feature_names: tuple[str, ...]
    conditions: tuple[RuleCondition, ...]
    threshold: float
    cost_penalty: float = 0.0
    default_cost: float = 1.0

    def score(self, features: Mapping[str, float]) -> float:
        total = 0.0
        for condition in self.conditions:
            value = _check_finite(
                features.get(condition.feature), f"feature {condition.feature}"
            )
            if condition.match(value):
                total += condition.weight
        return total

    def trigger(self, features: Mapping[str, float], *, cost: float | None = None) -> bool:
        selected_cost = self.default_cost if cost is None else _check_finite(cost, "cost")
        if selected_cost < 0:
            raise ValueError("cost must be non-negative")
        return self.score(features) - self.cost_penalty * selected_cost >= self.threshold

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": "R4.1_multi_feature_rule",
            "feature_names": list(self.feature_names),
            "conditions": [condition.to_dict() for condition in self.conditions],
            "threshold": self.threshold,
            "cost_penalty": self.cost_penalty,
            "default_cost": self.default_cost,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> RuleRouter:
        names = tuple(payload.get("feature_names", ()))
        if not names or len(set(names)) != len(names):
            raise ValueError("frozen rule policy requires unique feature_names")
        conditions = tuple(
            RuleCondition.from_dict(item) for item in payload.get("conditions", ())
        )
        if any(condition.feature not in names for condition in conditions):
            raise ValueError("rule condition references an unknown feature")
        return cls(
            feature_names=names,
            conditions=conditions,
            threshold=_check_finite(payload.get("threshold"), "rule threshold"),
            cost_penalty=_check_finite(
                payload.get("cost_penalty", 0.0), "rule cost_penalty"
            ),
            default_cost=_check_finite(payload.get("default_cost", 1.0), "rule default_cost"),
        )


def _fit_rule_conditions(
    rows: Sequence[Mapping[str, float]],
    deltas: Sequence[float],
    feature_names: Sequence[str],
    *,
    costs: Sequence[float] | None,
    cost_penalty: float,
    min_triggered: int | None,
    min_branch_size: int | None,
    max_trigger_rate: float | None,
) -> RuleRouter:
    import numpy as np

    matrix = np.asarray(_validate_feature_rows(rows, feature_names), dtype=float)
    target, _, cost_values = _validate_targets(
        deltas, ["group"] * len(rows), costs, len(rows)
    )
    deltas_array = np.asarray(target, dtype=float)
    costs_array = np.asarray(cost_values, dtype=float)
    sample_count = len(target)
    penalty = _check_finite(cost_penalty, "cost_penalty")
    if penalty < 0:
        raise ValueError("cost_penalty must be non-negative")
    minimum_triggers = min_triggered if min_triggered is not None else max(1, sample_count // 10)
    if minimum_triggers < 0 or minimum_triggers > sample_count:
        raise ValueError("min_triggered must be within [0, len(features)]")
    maximum_triggers = sample_count
    if max_trigger_rate is not None:
        rate = _check_finite(max_trigger_rate, "max_trigger_rate")
        if not 0.0 <= rate <= 1.0:
            raise ValueError("max_trigger_rate must be within [0, 1]")
        maximum_triggers = int(math.floor(rate * sample_count + 1e-12))
    min_branch = min_branch_size or max(1, sample_count // 20)
    overall_mean = float(deltas_array.mean())

    conditions: list[RuleCondition] = []
    for column, name in enumerate(feature_names):
        values = matrix[:, column]
        unique = np.unique(values)
        if len(unique) < 2:
            continue
        best: tuple[float, float, str, float] | None = None
        for left_value, right_value in zip(unique[:-1], unique[1:], strict=True):
            threshold = float((left_value + right_value) / 2.0)
            upper = values >= threshold
            upper_count = int(upper.sum())
            lower_count = sample_count - upper_count
            if upper_count < min_branch or lower_count < min_branch:
                continue
            upper_mean = float(deltas_array[upper].mean())
            lower_mean = float(deltas_array[~upper].mean())
            gain = upper_count * lower_count * (upper_mean - lower_mean) ** 2
            if best is None or gain > best[0] + 1e-15:
                if upper_mean >= lower_mean:
                    best = (gain, threshold, ">=", upper_mean)
                else:
                    best = (gain, threshold, "<=", lower_mean)
        if best is not None and best[3] > overall_mean:
            conditions.append(
                RuleCondition(
                    feature=name,
                    op=best[2],
                    threshold=best[1],
                    weight=best[3] - overall_mean,
                )
            )

    if not conditions:
        return RuleRouter(
            feature_names=tuple(feature_names),
            conditions=(),
            threshold=1.0,
            cost_penalty=penalty,
            default_cost=median(cost_values),
        )

    condition_by_feature = {condition.feature: condition for condition in conditions}
    raw_score = np.zeros(sample_count, dtype=float)
    for column, name in enumerate(feature_names):
        condition = condition_by_feature.get(name)
        if condition is None:
            continue
        values = matrix[:, column]
        mask = (
            values >= condition.threshold
            if condition.op == ">="
            else values <= condition.threshold
        )
        raw_score += np.where(mask, condition.weight, 0.0)
    adjusted = raw_score - penalty * costs_array
    unique_scores = np.unique(adjusted)
    candidates = [float(unique_scores[0] - 1.0)]
    candidates.extend(
        float((low + high) / 2.0)
        for low, high in zip(unique_scores[:-1], unique_scores[1:], strict=True)
    )
    candidates.append(float(unique_scores[-1] + 1.0))

    best_threshold = candidates[-1]
    best_objective = 0.0
    best_count = 0
    for threshold in candidates:
        triggered = adjusted >= threshold
        count = int(triggered.sum())
        if count and (count < minimum_triggers or count > maximum_triggers):
            continue
        objective = float(
            (deltas_array[triggered] - penalty * costs_array[triggered]).sum() / sample_count
        )
        if objective > best_objective + 1e-15 or (
            abs(objective - best_objective) <= 1e-15 and count < best_count
        ):
            best_threshold = threshold
            best_objective = objective
            best_count = count

    return RuleRouter(
        feature_names=tuple(feature_names),
        conditions=tuple(conditions),
        threshold=float(best_threshold),
        cost_penalty=penalty,
        default_cost=median(cost_values),
    )


def fit_rule_router(
    features: Sequence[Mapping[str, float]],
    deltas: Sequence[float],
    *,
    costs: Sequence[float] | None = None,
    cost_penalty: float = 0.0,
    min_triggered: int | None = None,
    min_branch_size: int | None = None,
    max_trigger_rate: float | None = None,
    feature_names: Sequence[str] = FEATURE_NAMES,
) -> RuleRouter:
    """Fit a frozen rule score and threshold using training data only."""

    return _fit_rule_conditions(
        features,
        deltas,
        feature_names,
        costs=costs,
        cost_penalty=cost_penalty,
        min_triggered=min_triggered,
        min_branch_size=min_branch_size,
        max_trigger_rate=max_trigger_rate,
    )


def grouped_cross_validate_rule(
    features: Sequence[Mapping[str, float]],
    deltas: Sequence[float],
    groups: Sequence[str],
    *,
    costs: Sequence[float] | None = None,
    cost_penalty: float = 0.0,
    min_triggered: int | None = None,
    min_branch_size: int | None = None,
    max_trigger_rate: float | None = None,
    feature_names: Sequence[str] = FEATURE_NAMES,
    n_splits: int = 5,
    seed: int = 20261218,
) -> dict[str, Any]:
    names = tuple(feature_names)
    matrix_rows = _validate_feature_rows(features, names)
    target, group_labels, cost_values = _validate_targets(
        deltas, groups, costs, len(matrix_rows)
    )
    folds = _grouped_folds(group_labels, n_splits=n_splits, seed=seed)
    decisions = [False] * len(matrix_rows)
    scores = [0.0] * len(matrix_rows)
    for train, holdout in folds:
        router = fit_rule_router(
            [features[index] for index in train],
            [target[index] for index in train],
            costs=[cost_values[index] for index in train],
            cost_penalty=cost_penalty,
            min_triggered=min_triggered,
            min_branch_size=min_branch_size,
            max_trigger_rate=max_trigger_rate,
            feature_names=names,
        )
        for index in holdout:
            row = features[index]
            scores[index] = router.score(row)
            decisions[index] = router.trigger(row, cost=cost_values[index])
    return {
        "model": "R4.1_multi_feature_rule",
        "fold_count": len(folds),
        "feature_names": list(names),
        "decisions": decisions,
        "scores": scores,
        "metrics": routing_metrics(
            decisions, target, costs=cost_values, cost_penalty=cost_penalty
        ),
    }


def rule_feature_ablations(
    features: Sequence[Mapping[str, float]],
    deltas: Sequence[float],
    groups: Sequence[str],
    *,
    costs: Sequence[float] | None = None,
    cost_penalty: float = 0.0,
    min_triggered: int | None = None,
    min_branch_size: int | None = None,
    max_trigger_rate: float | None = None,
    feature_names: Sequence[str] = FEATURE_NAMES,
    n_splits: int = 5,
    seed: int = 20261218,
) -> dict[str, Any]:
    names = tuple(feature_names)
    full = grouped_cross_validate_rule(
        features,
        deltas,
        groups,
        costs=costs,
        cost_penalty=cost_penalty,
        min_triggered=min_triggered,
        min_branch_size=min_branch_size,
        max_trigger_rate=max_trigger_rate,
        feature_names=names,
        n_splits=n_splits,
        seed=seed,
    )
    without: dict[str, dict[str, Any]] = {}
    incremental: dict[str, dict[str, float]] = {}
    for removed in names:
        remaining = tuple(name for name in names if name != removed)
        if not remaining:
            continue
        reduced = grouped_cross_validate_rule(
            features,
            deltas,
            groups,
            costs=costs,
            cost_penalty=cost_penalty,
            min_triggered=min_triggered,
            min_branch_size=min_branch_size,
            max_trigger_rate=max_trigger_rate,
            feature_names=remaining,
            n_splits=n_splits,
            seed=seed,
        )
        without[removed] = reduced["metrics"]
        incremental[removed] = {
            "mean_delta_lift": (
                full["metrics"]["mean_delta_lift"] - reduced["metrics"]["mean_delta_lift"]
            ),
            "net_value": full["metrics"]["net_value"] - reduced["metrics"]["net_value"],
            "trigger_rate": (
                full["metrics"]["trigger_rate"] - reduced["metrics"]["trigger_rate"]
            ),
        }
    return {
        "model": "R4.1_multi_feature_rule",
        "full": full["metrics"],
        "without_feature": without,
        "incremental": incremental,
    }


@dataclass(frozen=True)
class LogisticRouter:
    """Frozen R4.2 multinomial logistic expected-delta router."""

    feature_names: tuple[str, ...]
    means: tuple[float, ...]
    scales: tuple[float, ...]
    classes: tuple[int, ...]
    class_conditional_deltas: tuple[float, ...]
    coef: tuple[tuple[float, ...], ...]
    intercept: tuple[float, ...]
    lambda_cost: float = 0.0
    default_cost: float = 1.0
    regularization_c: float = 1.0
    random_state: int = 0

    def _row_values(self, features: Mapping[str, float]) -> list[float]:
        return [
            _check_finite(features.get(name), f"feature {name}") for name in self.feature_names
        ]

    def predict_expected_delta(self, features: Mapping[str, float]) -> float:
        values = self._row_values(features)
        if len(self.classes) == 1:
            return self.class_conditional_deltas[0]
        normalized = [
            (value - mean_value) / scale
            for value, mean_value, scale in zip(
                values, self.means, self.scales, strict=True
            )
        ]
        logits = [
            intercept + sum(coef * value for coef, value in zip(row, normalized, strict=True))
            for row, intercept in zip(self.coef, self.intercept, strict=True)
        ]
        maximum = max(logits)
        exponentials = [math.exp(logit - maximum) for logit in logits]
        denominator = sum(exponentials)
        probabilities = [value / denominator for value in exponentials]
        return sum(
            probability * delta
            for probability, delta in zip(
                probabilities, self.class_conditional_deltas, strict=True
            )
        )

    def with_lambda(
        self, lambda_cost: float, *, default_cost: float | None = None
    ) -> LogisticRouter:
        penalty = _check_finite(lambda_cost, "lambda_cost")
        if penalty < 0:
            raise ValueError("lambda_cost must be non-negative")
        selected_cost = self.default_cost if default_cost is None else default_cost
        validated_cost = _check_finite(selected_cost, "default_cost")
        if validated_cost < 0:
            raise ValueError("default_cost must be non-negative")
        return replace(self, lambda_cost=penalty, default_cost=validated_cost)

    def trigger(self, features: Mapping[str, float], *, cost: float | None = None) -> bool:
        selected_cost = self.default_cost if cost is None else _check_finite(cost, "cost")
        if selected_cost < 0:
            raise ValueError("cost must be non-negative")
        return self.predict_expected_delta(features) > self.lambda_cost * selected_cost

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": "R4.2_logistic_expected_delta",
            "feature_names": list(self.feature_names),
            "means": list(self.means),
            "scales": list(self.scales),
            "classes": list(self.classes),
            "class_conditional_deltas": list(self.class_conditional_deltas),
            "coef": [list(row) for row in self.coef],
            "intercept": list(self.intercept),
            "lambda_cost": self.lambda_cost,
            "default_cost": self.default_cost,
            "regularization_c": self.regularization_c,
            "random_state": self.random_state,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> LogisticRouter:
        names = tuple(payload.get("feature_names", ()))
        if not names or len(set(names)) != len(names):
            raise ValueError("frozen logistic policy requires unique feature_names")
        means = tuple(_check_finite(value, "scaler mean") for value in payload.get("means", ()))
        scales = tuple(
            _check_finite(value, "scaler scale") for value in payload.get("scales", ())
        )
        if len(means) != len(names) or len(scales) != len(names):
            raise ValueError("scaler parameters must align with feature_names")
        if any(value <= 0 for value in scales):
            raise ValueError("scaler scales must be positive")
        classes = tuple(int(value) for value in payload.get("classes", ()))
        conditional = tuple(
            _check_finite(value, "class conditional delta")
            for value in payload.get("class_conditional_deltas", ())
        )
        coef = tuple(
            tuple(_check_finite(value, "coefficient") for value in row)
            for row in payload.get("coef", ())
        )
        intercept = tuple(
            _check_finite(value, "intercept") for value in payload.get("intercept", ())
        )
        if len(classes) != len(conditional):
            raise ValueError("classes and conditional deltas must have equal length")
        if coef:
            if len(coef) != len(classes) or len(intercept) != len(classes):
                raise ValueError("coef and intercept rows must align with classes")
            if any(len(row) != len(names) for row in coef):
                raise ValueError("every coefficient row must align with feature_names")
        return cls(
            feature_names=names,
            means=means,
            scales=scales,
            classes=classes,
            class_conditional_deltas=conditional,
            coef=coef,
            intercept=intercept,
            lambda_cost=_check_finite(payload.get("lambda_cost", 0.0), "lambda_cost"),
            default_cost=_check_finite(payload.get("default_cost", 1.0), "default_cost"),
            regularization_c=_check_finite(
                payload.get("regularization_c", 1.0), "regularization_c"
            ),
            random_state=int(payload.get("random_state", 0)),
        )


def fit_logistic_router(
    features: Sequence[Mapping[str, float]],
    deltas: Sequence[float],
    *,
    feature_names: Sequence[str] = FEATURE_NAMES,
    lambda_cost: float = 0.0,
    default_cost: float = 1.0,
    regularization_c: float = 1.0,
    max_iter: int = 1000,
    random_state: int = 0,
) -> LogisticRouter:
    """Fit a deterministic logistic expected-delta router without refitting later."""

    import numpy as np
    from sklearn.linear_model import LogisticRegression
    from sklearn.preprocessing import StandardScaler

    names = tuple(feature_names)
    matrix = np.asarray(_validate_feature_rows(features, names), dtype=float)
    target = np.asarray(
        [_check_finite(value, f"delta {index}") for index, value in enumerate(deltas)],
        dtype=float,
    )
    if len(target) != len(matrix):
        raise ValueError("deltas length must match features")
    penalty = _check_finite(lambda_cost, "lambda_cost")
    cost = _check_finite(default_cost, "default_cost")
    if penalty < 0 or cost < 0:
        raise ValueError("lambda_cost and default_cost must be non-negative")

    class_ids = np.where(
        target < -_ZERO_TOLERANCE,
        0,
        np.where(target > _ZERO_TOLERANCE, 2, 1),
    )
    present_classes = [int(value) for value in np.unique(class_ids)]
    conditional_by_class = {
        class_id: float(target[class_ids == class_id].mean()) for class_id in present_classes
    }
    if len(present_classes) == 1:
        only_class = present_classes[0]
        return LogisticRouter(
            feature_names=names,
            means=tuple(0.0 for _ in names),
            scales=tuple(1.0 for _ in names),
            classes=(only_class,),
            class_conditional_deltas=(conditional_by_class[only_class],),
            coef=(),
            intercept=(),
            lambda_cost=penalty,
            default_cost=cost,
            regularization_c=_check_finite(regularization_c, "regularization_c"),
            random_state=random_state,
        )

    scaler = StandardScaler().fit(matrix)
    scaled = scaler.transform(matrix)
    model = LogisticRegression(
        C=_check_finite(regularization_c, "regularization_c"),
        max_iter=max_iter,
        solver="lbfgs",
        random_state=random_state,
    ).fit(scaled, class_ids)
    classes = tuple(int(value) for value in model.classes_)
    raw_coefficients = tuple(tuple(float(value) for value in row) for row in model.coef_)
    raw_intercepts = tuple(float(value) for value in model.intercept_)
    if len(classes) == 2:
        coefficients = (
            tuple(0.0 for _ in names),
            raw_coefficients[0],
        )
        intercepts = (0.0, raw_intercepts[0])
    else:
        coefficients = raw_coefficients
        intercepts = raw_intercepts
    return LogisticRouter(
        feature_names=names,
        means=tuple(float(value) for value in scaler.mean_),
        scales=tuple(float(value) for value in scaler.scale_),
        classes=classes,
        class_conditional_deltas=tuple(conditional_by_class[value] for value in classes),
        coef=coefficients,
        intercept=intercepts,
        lambda_cost=penalty,
        default_cost=cost,
        regularization_c=float(regularization_c),
        random_state=random_state,
    )


def grouped_cross_validate_logistic(
    features: Sequence[Mapping[str, float]],
    deltas: Sequence[float],
    groups: Sequence[str],
    *,
    feature_names: Sequence[str] = FEATURE_NAMES,
    n_splits: int = 5,
    seed: int = 20261218,
    regularization_c: float = 1.0,
    max_iter: int = 1000,
    random_state: int = 0,
    costs: Sequence[float] | None = None,
    lambda_cost: float | None = None,
    default_cost: float = 1.0,
) -> dict[str, Any]:
    names = tuple(feature_names)
    matrix = _validate_feature_rows(features, names)
    target, group_labels, cost_values = _validate_targets(
        deltas, groups, costs, len(matrix)
    )
    folds = _grouped_folds(group_labels, n_splits=n_splits, seed=seed)
    predicted = [0.0] * len(matrix)
    for train, holdout in folds:
        router = fit_logistic_router(
            [features[index] for index in train],
            [target[index] for index in train],
            feature_names=names,
            lambda_cost=0.0,
            default_cost=default_cost,
            regularization_c=regularization_c,
            max_iter=max_iter,
            random_state=random_state,
        )
        for index in holdout:
            predicted[index] = router.predict_expected_delta(features[index])
    result: dict[str, Any] = {
        "model": "R4.2_logistic_expected_delta",
        "fold_count": len(folds),
        "feature_names": list(names),
        "predicted_deltas": predicted,
        "mean_predicted_delta": mean(predicted),
        "pearson_r": _pearson(predicted, target),
        "positive_delta_auc": _positive_delta_auc(predicted, target),
    }
    if lambda_cost is not None:
        penalty = _check_finite(lambda_cost, "lambda_cost")
        triggered = [
            value > penalty * cost
            for value, cost in zip(predicted, cost_values, strict=True)
        ]
        result["lambda_cost"] = penalty
        result["metrics"] = routing_metrics(
            triggered, target, costs=cost_values, cost_penalty=penalty
        )
    return result


def pareto_curve(
    predicted_deltas: Sequence[float],
    deltas: Sequence[float],
    *,
    costs: Sequence[float] | None = None,
    lambdas: Sequence[float] | None = None,
) -> dict[str, Any]:
    predictions = [_check_finite(value, "predicted delta") for value in predicted_deltas]
    actual = [_check_finite(value, "delta") for value in deltas]
    if len(predictions) != len(actual):
        raise ValueError("predicted_deltas length must match deltas")
    if not predictions:
        raise ValueError("at least one observation is required")
    if costs is None:
        cost_values = [1.0] * len(predictions)
    else:
        if len(costs) != len(predictions):
            raise ValueError("costs length must match predictions")
        cost_values = [_check_finite(value, "cost") for value in costs]
        if any(value < 0 for value in cost_values):
            raise ValueError("costs must be non-negative")
    if lambdas is None:
        ratios = {0.0}
        positive = [
            prediction / cost
            for prediction, cost in zip(predictions, cost_values, strict=True)
            if prediction > 0 and cost > 0
        ]
        ratios.update(positive)
        lambda_values = sorted(ratios)
    else:
        lambda_values = sorted({_check_finite(value, "lambda") for value in lambdas})
        if any(value < 0 for value in lambda_values):
            raise ValueError("lambdas must be non-negative")

    points: list[dict[str, Any]] = []
    for penalty in lambda_values:
        triggered = [
            prediction > penalty * cost
            for prediction, cost in zip(predictions, cost_values, strict=True)
        ]
        metrics = routing_metrics(
            triggered, actual, costs=cost_values, cost_penalty=penalty
        )
        points.append({"lambda_cost": penalty, **metrics})

    frontier: list[dict[str, Any]] = []
    for point in points:
        dominated = any(
            other is not point
            and other["mean_cost"] <= point["mean_cost"] + 1e-15
            and other["mean_delta_lift"] >= point["mean_delta_lift"] - 1e-15
            and (
                other["mean_cost"] < point["mean_cost"] - 1e-15
                or other["mean_delta_lift"] > point["mean_delta_lift"] + 1e-15
                or other["lambda_cost"] < point["lambda_cost"] - 1e-15
            )
            for other in points
        )
        if not dominated:
            frontier.append(point)
    frontier.sort(key=lambda item: (item["mean_cost"], -item["mean_delta_lift"]))
    return {"points": points, "pareto_frontier": frontier}


def select_cost_lambda(
    predicted_deltas: Sequence[float],
    deltas: Sequence[float],
    *,
    costs: Sequence[float] | None = None,
    lambdas: Sequence[float] | None = None,
    max_trigger_rate: float | None = None,
) -> dict[str, Any]:
    curve = pareto_curve(
        predicted_deltas, deltas, costs=costs, lambdas=lambdas
    )
    points = curve["points"]
    if max_trigger_rate is None:
        best = max(
            points,
            key=lambda item: (
                item["net_value"],
                -item["mean_cost"],
                -item["trigger_rate"],
                item["lambda_cost"],
            ),
        )
        selection_rule = "maximize_grouped_cv_net_value"
    else:
        cap = _check_finite(max_trigger_rate, "max_trigger_rate")
        if not 0.0 <= cap <= 1.0:
            raise ValueError("max_trigger_rate must be within [0, 1]")
        eligible = [item for item in points if item["trigger_rate"] <= cap + 1e-12]
        if not eligible:
            raise ValueError("no Pareto point satisfies max_trigger_rate")
        best = max(
            eligible,
            key=lambda item: (
                item["mean_delta_lift"],
                -item["mean_cost"],
                -item["lambda_cost"],
            ),
        )
        selection_rule = (
            "maximize_grouped_cv_mean_delta_lift_subject_to_"
            f"trigger_rate_at_most_{cap:.6f}"
        )
    return {
        **best,
        "selection_rule": selection_rule,
        "curve": curve,
    }


def fit_frozen_policy(
    features: Sequence[Mapping[str, float]],
    deltas: Sequence[float],
    groups: Sequence[str],
    *,
    costs: Sequence[float] | None = None,
    feature_names: Sequence[str] = FEATURE_NAMES,
    n_splits: int = 5,
    seed: int = 20261218,
    regularization_c: float = 1.0,
    max_trigger_rate: float | None = 0.5,
) -> dict[str, Any]:
    """Fit and freeze R4.1/R4.2 policies using only supplied development rows."""

    names = tuple(feature_names)
    matrix = _validate_feature_rows(features, names)
    target, group_labels, cost_values = _validate_targets(
        deltas, groups, costs, len(matrix)
    )
    median_cost = median(cost_values) if cost_values else 1.0
    rule_cv = grouped_cross_validate_rule(
        features,
        target,
        group_labels,
        costs=cost_values,
        max_trigger_rate=max_trigger_rate,
        feature_names=names,
        n_splits=n_splits,
        seed=seed,
    )
    ablations = rule_feature_ablations(
        features,
        target,
        group_labels,
        costs=cost_values,
        max_trigger_rate=max_trigger_rate,
        feature_names=names,
        n_splits=n_splits,
        seed=seed,
    )
    rule_router = fit_rule_router(
        features,
        target,
        costs=cost_values,
        max_trigger_rate=max_trigger_rate,
        feature_names=names,
    )
    in_sample_rule_decisions = [
        rule_router.trigger(row, cost=cost)
        for row, cost in zip(features, cost_values, strict=True)
    ]

    logistic_cv = grouped_cross_validate_logistic(
        features,
        target,
        group_labels,
        feature_names=names,
        n_splits=n_splits,
        seed=seed,
        regularization_c=regularization_c,
        costs=cost_values,
    )
    decision_costs = [median_cost] * len(target)
    lambda_choice = select_cost_lambda(
        logistic_cv["predicted_deltas"],
        target,
        costs=decision_costs,
        max_trigger_rate=max_trigger_rate,
    )
    lambda_cost = float(lambda_choice["lambda_cost"])
    logistic_router = fit_logistic_router(
        features,
        target,
        feature_names=names,
        lambda_cost=lambda_cost,
        default_cost=median_cost,
        regularization_c=regularization_c,
    )
    in_sample_logistic_decisions = [
        logistic_router.trigger(row) for row in features
    ]
    oof_logistic_decisions = [
        prediction > lambda_cost * median_cost
        for prediction in logistic_cv["predicted_deltas"]
    ]
    actual_pareto = pareto_curve(
        logistic_cv["predicted_deltas"], target, costs=cost_values
    )
    oof_actual_metrics = routing_metrics(
        oof_logistic_decisions,
        target,
        costs=cost_values,
        cost_penalty=lambda_cost,
    )
    class_counts = {
        "negative": sum(value < -_ZERO_TOLERANCE for value in target),
        "zero": sum(abs(value) <= _ZERO_TOLERANCE for value in target),
        "positive": sum(value > _ZERO_TOLERANCE for value in target),
    }
    return {
        "schema_version": 1,
        "feature_order": list(names),
        "training": {
            "cases": len(target),
            "groups": len(set(group_labels)),
            "mean_delta_f1_r3_minus_r1": mean(target),
            "delta_class_counts": class_counts,
            "selector_cost_cny": {
                "source": "observed R3 selection-call cost on development rows",
                "mean": mean(cost_values),
                "median": median_cost,
                "min": min(cost_values),
                "max": max(cost_values),
            },
            "target_definition": "F1_R3 - F1_R1 on historical development rows",
            "operating_max_trigger_rate": max_trigger_rate,
            "lambda_selection_cost_basis": (
                "fixed ex-ante median observed R3 selector cost; actual per-query "
                "observed costs are used only for the ex-post Pareto curve"
            ),
            "cross_validation": {
                "method": "grouped by support-paragraph group",
                "folds": n_splits,
                "seed": seed,
            },
        },
        "rule_policy": {
            **rule_router.to_dict(),
            "grouped_cv": rule_cv["metrics"],
            "feature_ablations": ablations,
            "in_sample_metrics": routing_metrics(
                in_sample_rule_decisions, target, costs=cost_values
            ),
        },
        "logistic_policy": {
            **logistic_router.to_dict(),
            "grouped_cv": {
                "predictions_mean": logistic_cv["mean_predicted_delta"],
                "pearson_r": logistic_cv["pearson_r"],
                "positive_delta_auc": logistic_cv["positive_delta_auc"],
                "selected_lambda_cost": lambda_cost,
                "selection_rule": lambda_choice["selection_rule"],
                "selected_point": {
                    "lambda_cost": lambda_cost,
                    **oof_actual_metrics,
                },
                "metrics": oof_actual_metrics,
            },
            "pareto": actual_pareto,
            "in_sample_metrics": routing_metrics(
                in_sample_logistic_decisions,
                target,
                costs=cost_values,
                cost_penalty=lambda_cost,
            ),
        },
    }


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def _selector_costs_from_ledgers(paths: Sequence[Path]) -> dict[str, list[float]]:
    values: dict[str, list[float]] = {}
    for path in paths:
        for row in _read_jsonl(path):
            key = str(row.get("key", ""))
            if row.get("event") == "settle" and key.endswith("/R3/selection"):
                query_id = key.split("/")[1]
                values.setdefault(query_id, []).append(float(row["cost_cny"]))
    return values


def _historical_development_inputs(
    *,
    candidates_dir: Path,
    raw_data: Path,
    scores_dir: Path,
) -> tuple[
    list[dict[str, float]],
    list[float],
    list[str],
    list[float],
    dict[str, int],
]:
    from benchmarks.experiments.e4_rag_e2e.independent_confirmation_candidates import (
        load_unlabelled_cases,
        make_chunks,
    )

    candidate_files = ("frozen-200.json", "independent-120.json")
    score_scopes = ("frozen-200", "independent-120")
    queries, units_by_case = load_unlabelled_cases(raw_data.parent)
    features: list[dict[str, float]] = []
    deltas: list[float] = []
    groups: list[str] = []
    costs: list[float] = []
    query_ids: list[str] = []
    audit = {
        "candidate_cases": 0,
        "paired_cases_used": 0,
        "excluded_missing_r1_f1": 0,
        "excluded_missing_r3_f1": 0,
        "selector_cost_observed_cases": 0,
        "selector_cost_fallback_cases": 0,
    }

    for filename, scope_name in zip(candidate_files, score_scopes, strict=True):
        candidate_payload = json.loads(
            (candidates_dir / filename).read_text(encoding="utf-8")
        )
        score_rows = _read_jsonl(scores_dir / scope_name / "scores.jsonl")
        scores_by_query: dict[str, dict[str, dict[str, Any]]] = {}
        for row in score_rows:
            scores_by_query.setdefault(row["query_id"], {})[row["arm"]] = row
        for candidate in candidate_payload["candidates"]:
            audit["candidate_cases"] += 1
            query_id = candidate["query_id"]
            arms = scores_by_query[query_id]
            r1 = arms["R1"]["answer_f1"]
            r3 = arms["R3"]["answer_f1"]
            if r1 is None:
                audit["excluded_missing_r1_f1"] += 1
            if r3 is None:
                audit["excluded_missing_r3_f1"] += 1
            if r1 is None or r3 is None:
                continue
            case_id = candidate["case_id"]
            question = queries[case_id]["query"]
            chunks = {
                chunk["chunk_id"]: chunk for chunk in make_chunks(units_by_case[case_id])
            }
            ranking = candidate["arms"]["qwen3_rerank"]["rerank_ranking"]
            recovered = []
            for item in ranking:
                source_chunk = chunks.get(item["chunk_id"])
                if source_chunk is None:
                    raise ValueError(f"missing source chunk {item['chunk_id']} for {query_id}")
                recovered.append(
                    {
                        "chunk_id": item["chunk_id"],
                        "document_id": item["document_id"],
                        "body": source_chunk["body"],
                        "rerank_score": item["rerank_score"],
                    }
                )
            features.append(compute_router_features(question, recovered))
            deltas.append(float(r3) - float(r1))
            groups.append(str(candidate["group_id"]))
            query_ids.append(query_id)
            audit["paired_cases_used"] += 1

    ledger_paths = [
        scores_dir / scope_name / "ledger.jsonl" for scope_name in score_scopes
    ]
    costs_by_query = _selector_costs_from_ledgers(ledger_paths)
    observed = [
        cost
        for query_id in query_ids
        for cost in costs_by_query.get(query_id, [])
    ]
    fallback = median(observed) if observed else 1.0
    for query_id in query_ids:
        matches = costs_by_query.get(query_id) or []
        if matches:
            costs.append(mean(matches))
            audit["selector_cost_observed_cases"] += 1
        else:
            costs.append(fallback)
            audit["selector_cost_fallback_cases"] += 1
    return features, deltas, groups, costs, audit


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _canonical_sha256(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _summary_stats(values: Sequence[float]) -> dict[str, float]:
    if not values:
        raise ValueError("summary statistics require at least one value")
    ordered = sorted(float(value) for value in values)
    return {
        "min": ordered[0],
        "median": float(median(ordered)),
        "mean": mean(ordered),
        "max": ordered[-1],
    }


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def prepare_confirmation_routes(
    *,
    rankings_path: Path,
    policy_path: Path,
    raw_data_path: Path,
    routes_output: Path,
    evidence_output: Path,
) -> dict[str, Any]:
    """Apply a persisted policy to fresh rankings without reading gold fields."""

    from benchmarks.experiments.e4_rag_e2e.independent_confirmation_candidates import (
        load_unlabelled_cases,
        make_chunks,
    )

    rankings_path = Path(rankings_path)
    policy_path = Path(policy_path)
    raw_data_path = Path(raw_data_path)
    routes_output = Path(routes_output)
    evidence_output = Path(evidence_output)

    policy_bytes_sha = _sha256_file(policy_path)
    policy_payload = json.loads(policy_path.read_text(encoding="utf-8"))
    feature_order = policy_payload.get("feature_order")
    if feature_order != list(FEATURE_NAMES):
        raise ValueError("persisted policy feature_order does not match the six router features")
    if not isinstance(policy_payload.get("rule_policy"), Mapping) or not isinstance(
        policy_payload.get("logistic_policy"), Mapping
    ):
        raise ValueError("persisted policy is missing rule_policy or logistic_policy")
    rule_router = RuleRouter.from_dict(policy_payload["rule_policy"])
    logistic_router = LogisticRouter.from_dict(policy_payload["logistic_policy"])
    if rule_router.feature_names != FEATURE_NAMES:
        raise ValueError("persisted rule policy feature_names differ from feature_order")
    if logistic_router.feature_names != FEATURE_NAMES:
        raise ValueError("persisted logistic policy feature_names differ from feature_order")

    rankings_sha = _sha256_file(rankings_path)
    ranking_payload = json.loads(rankings_path.read_text(encoding="utf-8"))
    candidates = ranking_payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("fresh ranking artifact must contain a non-empty candidates list")
    declared_count = ranking_payload.get("candidate_count")
    if declared_count is not None and declared_count != len(candidates):
        raise ValueError("fresh ranking candidate_count does not match candidates")
    candidate_sha = ranking_payload.get("candidate_sha256")
    if not isinstance(candidate_sha, str) or not candidate_sha:
        raise ValueError("fresh ranking artifact is missing candidate_sha256")
    if _canonical_sha256(candidates) != candidate_sha:
        raise ValueError("fresh ranking candidate_sha256 does not match candidates")
    source_sha = ranking_payload.get("source_sha256")
    if not isinstance(source_sha, str) or not source_sha:
        raise ValueError("fresh ranking artifact is missing source_sha256")
    scope = ranking_payload.get("scope")
    if not isinstance(scope, str) or not scope:
        raise ValueError("fresh ranking artifact is missing scope")

    if raw_data_path.is_dir():
        raw_data_file = raw_data_path / "musique_ans_v1.0_dev.jsonl"
    else:
        raw_data_file = raw_data_path
    if not raw_data_file.is_file():
        raise FileNotFoundError(f"MuSiQue dev source file not found: {raw_data_file}")
    if raw_data_file.name != "musique_ans_v1.0_dev.jsonl":
        raise ValueError("raw data file must be named musique_ans_v1.0_dev.jsonl")
    if _sha256_file(raw_data_file) != source_sha:
        raise ValueError("raw data sha256 does not match fresh ranking source_sha256")

    queries, units_by_case = load_unlabelled_cases(raw_data_file.parent)
    seen_query_ids: set[str] = set()
    evidence_cases: list[dict[str, Any]] = []
    r41_arm: list[dict[str, Any]] = []
    r42_arm: list[dict[str, Any]] = []
    for index, candidate in enumerate(candidates):
        if not isinstance(candidate, Mapping):
            raise ValueError(f"candidate {index} must be an object")
        query_id = candidate.get("query_id")
        case_id = candidate.get("case_id")
        if not isinstance(query_id, str) or not query_id:
            raise ValueError(f"candidate {index} is missing query_id")
        if query_id in seen_query_ids:
            raise ValueError(f"duplicate query_id in fresh rankings: {query_id}")
        seen_query_ids.add(query_id)
        if not isinstance(case_id, str) or case_id not in queries:
            raise ValueError(f"candidate {index} lacks an unlabelled raw case for {query_id}")
        query_info = queries[case_id]
        if query_info["query_id"] != query_id:
            raise ValueError(f"candidate {index} case/query id mismatch for {query_id}")
        chunks = {
            chunk["chunk_id"]: chunk
            for chunk in make_chunks(units_by_case.get(case_id, []))
        }
        arms = candidate.get("arms")
        qwen_arm = arms.get("qwen3_rerank") if isinstance(arms, Mapping) else None
        ranking = qwen_arm.get("rerank_ranking") if isinstance(qwen_arm, Mapping) else None
        if not isinstance(ranking, list) or len(ranking) < 12:
            raise ValueError(f"candidate {query_id} needs at least 12 Qwen3 rankings")
        recovered: list[dict[str, Any]] = []
        for rank_index, item in enumerate(ranking):
            if not isinstance(item, Mapping):
                raise ValueError(f"{query_id} rank {rank_index} must be an object")
            chunk_id = item.get("chunk_id")
            document_id = item.get("document_id")
            source_chunk = chunks.get(chunk_id) if isinstance(chunk_id, str) else None
            if source_chunk is None:
                raise ValueError(f"{query_id} rank {rank_index} references unknown chunk")
            if document_id != source_chunk["document_id"]:
                raise ValueError(f"{query_id} rank {rank_index} document_id mismatch")
            score = _check_finite(
                item.get("rerank_score"), f"{query_id} rank {rank_index} rerank_score"
            )
            recovered.append(
                {
                    "chunk_id": chunk_id,
                    "document_id": document_id,
                    "body": source_chunk["body"],
                    "rerank_score": score,
                }
            )

        features = compute_router_features(query_info["query"], recovered)
        rule_score = rule_router.score(features)
        rule_decision = rule_router.trigger(features)
        expected_delta = logistic_router.predict_expected_delta(features)
        logistic_decision = logistic_router.trigger(features)
        r41_arm.append({"query_id": query_id, "decision": int(rule_decision)})
        r42_arm.append({"query_id": query_id, "decision": int(logistic_decision)})
        evidence_cases.append(
            {
                "query_id": query_id,
                "case_id": case_id,
                "features": features,
                "rule_score": rule_score,
                "rule_decision": int(rule_decision),
                "expected_delta": expected_delta,
                "logistic_decision": int(logistic_decision),
            }
        )

    policy_meta = {
        "operating_max_trigger_rate": policy_payload.get("training", {}).get(
            "operating_max_trigger_rate"
        ),
        "lambda_selection_cost_basis": policy_payload.get("training", {}).get(
            "lambda_selection_cost_basis"
        ),
        "rule_threshold": rule_router.threshold,
        "rule_cost_penalty": rule_router.cost_penalty,
        "rule_default_cost": rule_router.default_cost,
        "logistic_lambda_cost": logistic_router.lambda_cost,
        "logistic_default_cost": logistic_router.default_cost,
        "logistic_decision_threshold": (
            logistic_router.lambda_cost * logistic_router.default_cost
        ),
    }

    r41_triggered = sum(entry["decision"] for entry in r41_arm)
    r42_triggered = sum(entry["decision"] for entry in r42_arm)
    both_triggered = sum(
        left["decision"] and right["decision"]
        for left, right in zip(r41_arm, r42_arm, strict=True)
    )
    r41_only = sum(
        left["decision"] and not right["decision"]
        for left, right in zip(r41_arm, r42_arm, strict=True)
    )
    r42_only = sum(
        right["decision"] and not left["decision"]
        for left, right in zip(r41_arm, r42_arm, strict=True)
    )
    aggregates = {
        "cases": len(candidates),
        "R4.1": {
            "triggered_count": r41_triggered,
            "trigger_rate": r41_triggered / len(candidates),
            "rule_score": _summary_stats([case["rule_score"] for case in evidence_cases]),
        },
        "R4.2": {
            "triggered_count": r42_triggered,
            "trigger_rate": r42_triggered / len(candidates),
            "expected_delta": _summary_stats(
                [case["expected_delta"] for case in evidence_cases]
            ),
            "decision_threshold": policy_meta["logistic_decision_threshold"],
        },
        "agreement": {
            "both_triggered": both_triggered,
            "R4.1_only": r41_only,
            "R4.2_only": r42_only,
            "neither": len(candidates) - both_triggered - r41_only - r42_only,
        },
        "features": {
            name: _summary_stats([case["features"][name] for case in evidence_cases])
            for name in FEATURE_NAMES
        },
    }

    route_payload = {
        "schema": "p1-05-frozen-route-decisions-v1",
        "scope": scope,
        "candidate_sha256": candidate_sha,
        "source_sha256": source_sha,
        "feature_order": list(FEATURE_NAMES),
        "ranking_artifact_sha256": rankings_sha,
        "router_policy_sha256": policy_bytes_sha,
        "policy": policy_meta,
        "arms": {"R4.1": r41_arm, "R4.2": r42_arm},
    }
    evidence_payload = {
        "schema": "p1-05-confirmation-route-evidence-v1",
        "scope": scope,
        "candidate_sha256": candidate_sha,
        "source_sha256": source_sha,
        "feature_order": list(FEATURE_NAMES),
        "ranking_artifact_sha256": rankings_sha,
        "router_policy_sha256": policy_bytes_sha,
        "policy": policy_meta,
        "aggregates": aggregates,
        "cases": evidence_cases,
    }
    _write_json(routes_output, route_payload)
    _write_json(evidence_output, evidence_payload)
    summary = {
        "routes_output": str(routes_output),
        "routes_sha256": _sha256_file(routes_output),
        "evidence_output": str(evidence_output),
        "evidence_sha256": _sha256_file(evidence_output),
        "ranking_artifact_sha256": rankings_sha,
        "router_policy_sha256": policy_bytes_sha,
        "candidate_sha256": candidate_sha,
        "scope": scope,
        "aggregates": aggregates,
    }
    return {"routes": route_payload, "evidence": evidence_payload, "summary": summary}


def main(argv: Sequence[str] | None = None) -> dict[str, Any]:
    root = Path(__file__).resolve().parents[3]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--candidates-dir",
        type=Path,
        default=(
            root
            / "benchmarks/experiments/e4_rag_e2e/results/"
            "independent-confirmation-candidates-20261217"
        ),
    )
    parser.add_argument(
        "--raw-data",
        type=Path,
        default=(
            root
            / "data/external/rag-public-20261021/musique/extracted/data/"
            "musique_ans_v1.0_dev.jsonl"
        ),
    )
    parser.add_argument(
        "--scores-dir",
        type=Path,
        default=root / ".scratch/e4-formal-1214-20261217",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=root / ".scratch/p1-05-router-20261218/router_policy.json",
    )
    parser.add_argument(
        "--prepare-routes",
        action="store_true",
        help="apply the persisted policy to fresh rankings instead of fitting",
    )
    parser.add_argument(
        "--rankings",
        type=Path,
        default=(
            root
            / ".scratch/e45-confirmation-rankings-20261218/"
            "p1_05_confirmation_rankings.json"
        ),
    )
    parser.add_argument(
        "--policy",
        type=Path,
        default=root / ".scratch/p1-05-router-20261218/router_policy.json",
    )
    parser.add_argument(
        "--routes-output",
        type=Path,
        default=(
            root
            / ".scratch/e45-confirmation-routes-20261218/"
            "p1_05_confirmation_routes.json"
        ),
    )
    parser.add_argument(
        "--evidence-output",
        type=Path,
        default=(
            root
            / ".scratch/e45-confirmation-routes-20261218/"
            "p1_05_confirmation_route_evidence.json"
        ),
    )
    args = parser.parse_args(argv)
    if args.prepare_routes:
        result = prepare_confirmation_routes(
            rankings_path=args.rankings,
            policy_path=args.policy,
            raw_data_path=args.raw_data,
            routes_output=args.routes_output,
            evidence_output=args.evidence_output,
        )
        print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
        return result["summary"]
    features, deltas, groups, costs, audit = _historical_development_inputs(
        candidates_dir=args.candidates_dir,
        raw_data=args.raw_data,
        scores_dir=args.scores_dir,
    )
    policy = fit_frozen_policy(features, deltas, groups, costs=costs)
    policy["development_basis"] = {
        "scope": "historical_320_dev_only",
        "sources": [
            "frozen-200",
            "independent-120",
        ],
        "confirmation_used": False,
        "label_audit": audit,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(policy, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(policy["logistic_policy"]["grouped_cv"], ensure_ascii=False))
    return policy


if __name__ == "__main__":
    main()
