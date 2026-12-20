"""Wave 8 leak-free cost-aware Tier-3 routers (Router A & Router B) for 2WikiMultiHopQA.

Zero leakage: features use ONLY the query string, R1 retrieval/rerank candidates,
and (for Router B) the 16-token Flash tier prediction. Hop counts, question types,
supporting labels, answers, and F1 scores never enter inference features.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from benchmarks.experiments.e4_rag_e2e.p1_05_router import (
    FEATURE_NAMES as BASE_FEATURE_NAMES,
)
from benchmarks.experiments.e4_rag_e2e.p1_05_router import (
    compute_router_features,
)

FORBIDDEN_INPUT_KEYS = frozenset(
    {
        "hop",
        "hops",
        "hop_count",
        "type",
        "question_type",
        "supporting",
        "answer",
        "gold",
        "f1",
        "em",
    }
)

EXTRA_FEATURE_NAMES: tuple[str, ...] = (
    "query_word_count",
    "query_entity_count",
    "query_clause_depth",
    "query_comparative_cue",
    "top5_entity_coverage_gap",
    "rerank_score_std",
)

ROUTER_A_FEATURES: tuple[str, ...] = BASE_FEATURE_NAMES + EXTRA_FEATURE_NAMES
ROUTER_B_FEATURES: tuple[str, ...] = ROUTER_A_FEATURES + (
    "router_b_is_t1",
    "router_b_is_t2",
    "router_b_is_t3",
)

_WH_INITIAL = frozenset(
    {
        "who",
        "what",
        "which",
        "where",
        "when",
        "why",
        "how",
        "did",
        "was",
        "were",
        "is",
        "are",
        "do",
        "does",
    }
)
_CLAUSE_MARKERS = re.compile(
    r"\b(?:of|in|whose|who|which|where|that|both|same|earlier|later|"
    r"first|older|younger|more|less|and|or)\b|'s",
    re.IGNORECASE,
)
_COMP_MARKERS = re.compile(
    r"\b(?:both|same|earlier|later|first|older|younger|more|less|"
    r"different|longer|shorter|higher|lower|compare|either)\b",
    re.IGNORECASE,
)
_CAP_SPAN_RE = re.compile(r"\b[A-Z][a-zA-Z0-9\-']*(?:\s+[A-Z][a-zA-Z0-9\-']*)*\b")


def extract_tier3_features(
    question: str,
    ordered_rerank_candidates: Sequence[Mapping[str, Any]],
    *,
    router_b_tier: int | None = None,
) -> dict[str, float]:
    """Compute strictly leak-free retrieval + query-structure features."""
    if not isinstance(question, str) or not question.strip():
        raise ValueError("question must be a non-empty string")
    ranked = [
        {
            "chunk_id": str(p["chunk_id"]),
            "document_id": str(p["chunk_id"]).rsplit(":", 1)[0],
            "body": str(p["body"]),
            "score": float(p["rerank_score"]),
            "rerank_score": float(p["rerank_score"]),
        }
        for p in ordered_rerank_candidates
    ]
    if len(ranked) >= 12:
        base = compute_router_features(question, ranked)
    else:
        # 2WikiMultiHopQA has 10 candidate paragraphs per query; pad tail with the
        # lowest observed passage score only for top5_top12_gap compatibility.
        if len(ranked) < 5:
            raise ValueError("at least 5 ranked passages are required")
        tail = ranked[-1]
        padded = list(ranked) + [tail] * (12 - len(ranked))
        base = compute_router_features(question, padded)
    words = re.findall(r"[A-Za-z0-9]+", question)
    spans = _CAP_SPAN_RE.findall(question)
    entities = [
        s for i, s in enumerate(spans) if not (i == 0 and s.casefold() in _WH_INITIAL)
    ]
    clause_depth = len(_CLAUSE_MARKERS.findall(question))
    comp_cue = 1.0 if _COMP_MARKERS.search(question) else 0.0
    scores = [float(p["rerank_score"]) for p in ordered_rerank_candidates]
    mean_s = sum(scores) / len(scores) if scores else 0.0
    std_s = math.sqrt(sum((x - mean_s) ** 2 for x in scores) / len(scores)) if scores else 0.0

    feats: dict[str, float] = {
        **{k: float(base[k]) for k in BASE_FEATURE_NAMES},
        "query_word_count": float(len(words)),
        "query_entity_count": float(len(entities)),
        "query_clause_depth": float(clause_depth),
        "query_comparative_cue": comp_cue,
        "top5_entity_coverage_gap": max(0.0, 1.0 - float(base["query_entity_coverage"])),
        "rerank_score_std": std_s,
    }
    if router_b_tier is not None:
        feats["router_b_is_t1"] = 1.0 if router_b_tier == 1 else 0.0
        feats["router_b_is_t2"] = 1.0 if router_b_tier == 2 else 0.0
        feats["router_b_is_t3"] = 1.0 if router_b_tier == 3 else 0.0
    return feats


def _solve_linear_system(a: list[list[float]], b: list[float]) -> list[float]:
    """Deterministic Gaussian elimination with partial pivoting (pure Python, no numpy needed)."""
    n = len(b)
    mat = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(mat[r][col]))
        mat[col], mat[pivot] = mat[pivot], mat[col]
        diag = mat[col][col]
        if abs(diag) < 1e-12:
            diag = 1e-12
        for j in range(col, n + 1):
            mat[col][j] /= diag
        for r in range(n):
            if r == col:
                continue
            factor = mat[r][col]
            if factor != 0.0:
                for j in range(col, n + 1):
                    mat[r][j] -= factor * mat[col][j]
    return [mat[i][n] for i in range(n)]


def _fit_ridge(
    x_rows: Sequence[Sequence[float]],
    y: Sequence[float],
    alpha: float,
) -> tuple[float, list[float]]:
    d = len(x_rows[0])
    # Augment with intercept at index 0 (unpenalized)
    dim = d + 1
    xtx = [[0.0] * dim for _ in range(dim)]
    xty = [0.0] * dim
    for row, target in zip(x_rows, y, strict=True):
        v = [1.0, *row]
        for i in range(dim):
            xty[i] += v[i] * target
            vi = v[i]
            for j in range(dim):
                xtx[i][j] += vi * v[j]
    for i in range(1, dim):
        xtx[i][i] += alpha
    w = _solve_linear_system(xtx, xty)
    return w[0], w[1:]


@dataclass(frozen=True)
class CostAwareTier3Router:
    """Frozen cost-aware 3-tier utility router: argmax (E[dF1_a|x] - lambda * cost_a)."""

    name: str
    feature_names: tuple[str, ...]
    means: tuple[float, ...]
    scales: tuple[float, ...]
    b_r3: float
    w_r3: tuple[float, ...]
    b_r6b: float
    w_r6b: tuple[float, ...]
    lambda_cost: float
    reg_alpha: float
    ex_ante_costs: dict[str, float]
    direct_router_b: bool = False

    def _standardize(self, features: Mapping[str, float]) -> list[float]:
        return [
            (float(features[k]) - m) / s
            for k, m, s in zip(self.feature_names, self.means, self.scales, strict=True)
        ]

    def predict_arm(self, features: Mapping[str, float]) -> str:
        if self.direct_router_b:
            if features.get("router_b_is_t1", 0.0) >= 0.5:
                return "R1"
            if features.get("router_b_is_t3", 0.0) >= 0.5:
                return "R6b"
            return "R3"
        z = self._standardize(features)
        d_r3 = self.b_r3 + sum(w * x for w, x in zip(self.w_r3, z, strict=True))
        d_r6b = self.b_r6b + sum(w * x for w, x in zip(self.w_r6b, z, strict=True))
        u_r1 = -self.lambda_cost * self.ex_ante_costs["R1"]
        u_r3 = d_r3 - self.lambda_cost * self.ex_ante_costs["R3"]
        u_r6b = d_r6b - self.lambda_cost * self.ex_ante_costs["R6b"]
        best = max(("R1", u_r1), ("R3", u_r3), ("R6b", u_r6b), key=lambda kv: kv[1])
        return best[0]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "feature_names": list(self.feature_names),
            "means": list(self.means),
            "scales": list(self.scales),
            "b_r3": self.b_r3,
            "w_r3": list(self.w_r3),
            "b_r6b": self.b_r6b,
            "w_r6b": list(self.w_r6b),
            "lambda_cost": self.lambda_cost,
            "reg_alpha": self.reg_alpha,
            "ex_ante_costs": dict(self.ex_ante_costs),
            "direct_router_b": self.direct_router_b,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> CostAwareTier3Router:
        return cls(
            name=str(d["name"]),
            feature_names=tuple(d["feature_names"]),
            means=tuple(float(x) for x in d["means"]),
            scales=tuple(float(x) for x in d["scales"]),
            b_r3=float(d["b_r3"]),
            w_r3=tuple(float(x) for x in d["w_r3"]),
            b_r6b=float(d["b_r6b"]),
            w_r6b=tuple(float(x) for x in d["w_r6b"]),
            lambda_cost=float(d["lambda_cost"]),
            reg_alpha=float(d["reg_alpha"]),
            ex_ante_costs={k: float(v) for k, v in d["ex_ante_costs"].items()},
            direct_router_b=bool(d.get("direct_router_b", False)),
        )


def fit_cost_aware_router(
    rows: Sequence[Mapping[str, Any]],
    *,
    name: str,
    feature_names: tuple[str, ...],
    lambda_cost: float,
    reg_alpha: float = 10.0,
) -> CostAwareTier3Router:
    """Fit ridge delta-F1 predictors on DEV rows using only retrieval/query features."""
    n = len(rows)
    if n < 2:
        raise ValueError("need at least 2 rows to fit router")
    raw_x = [[float(r["features"][k]) for k in feature_names] for r in rows]
    means = tuple(sum(row[j] for row in raw_x) / n for j in range(len(feature_names)))
    scales = tuple(
        max(
            1e-6,
            math.sqrt(sum((row[j] - means[j]) ** 2 for row in raw_x) / n),
        )
        for j in range(len(feature_names))
    )
    z_x = [[(row[j] - means[j]) / scales[j] for j in range(len(feature_names))] for row in raw_x]
    y_r3 = [float(r["f1"]["R3"]) - float(r["f1"]["R1"]) for r in rows]
    y_r6b = [float(r["f1"]["R6b"]) - float(r["f1"]["R1"]) for r in rows]
    b_r3, w_r3 = _fit_ridge(z_x, y_r3, reg_alpha)
    b_r6b, w_r6b = _fit_ridge(z_x, y_r6b, reg_alpha)
    ex_ante = {
        arm: sum(float(r["e2e_cost"][arm]) for r in rows) / n for arm in ("R1", "R3", "R6b")
    }
    return CostAwareTier3Router(
        name=name,
        feature_names=feature_names,
        means=means,
        scales=scales,
        b_r3=b_r3,
        w_r3=tuple(w_r3),
        b_r6b=b_r6b,
        w_r6b=tuple(w_r6b),
        lambda_cost=lambda_cost,
        reg_alpha=reg_alpha,
        ex_ante_costs=ex_ante,
    )


def select_best_router_cv(
    dev_rows: Sequence[Mapping[str, Any]],
    *,
    name: str,
    feature_names: tuple[str, ...],
    extra_router_cost_key: str | None = None,
    n_folds: int = 5,
    alphas: Sequence[float] = (1.0, 5.0, 20.0, 50.0),
    lambdas: Sequence[float] = (0.0, 1.0, 2.5, 5.0, 10.0, 15.0, 20.0, 30.0, 45.0, 60.0),
) -> tuple[CostAwareTier3Router, dict[str, Any]]:
    """5-fold deterministic CV on DEV to select Pareto-undominated cost-aware Tier-3 router."""
    # Deterministic fold assignment by sorted group_id
    groups = sorted({str(r["group_id"]) for r in dev_rows})
    fold_of_group = {g: idx % n_folds for idx, g in enumerate(groups)}

    base_summary = {}
    for arm in ("R1", "R3", "R6b"):
        base_summary[arm] = {
            "f1": sum(float(r["f1"][arm]) for r in dev_rows) / len(dev_rows),
            "e2e_cost": sum(float(r["e2e_cost"][arm]) for r in dev_rows),
        }

    cv_grid: list[dict[str, Any]] = []
    for alpha in alphas:
        for lam in lambdas:
            preds: dict[str, str] = {}
            for fold in range(n_folds):
                train_sub = [r for r in dev_rows if fold_of_group[str(r["group_id"])] != fold]
                val_sub = [r for r in dev_rows if fold_of_group[str(r["group_id"])] == fold]
                model = fit_cost_aware_router(
                    train_sub,
                    name=name,
                    feature_names=feature_names,
                    lambda_cost=lam,
                    reg_alpha=alpha,
                )
                for r in val_sub:
                    preds[str(r["query_id"])] = model.predict_arm(r["features"])
            f1_mean = (
                sum(float(r["f1"][preds[str(r["query_id"])]]) for r in dev_rows) / len(dev_rows)
            )
            cost_sum = sum(
                float(r["e2e_cost"][preds[str(r["query_id"])]])
                + (float(r.get(extra_router_cost_key, 0.0)) if extra_router_cost_key else 0.0)
                for r in dev_rows
            )
            counts = defaultdict(int)
            for arm in preds.values():
                counts[arm] += 1
            r3_c, r3_f = base_summary["R3"]["e2e_cost"], base_summary["R3"]["f1"]
            dominated_by_r3 = r3_c <= cost_sum and r3_f >= f1_mean and (
                r3_c < cost_sum or r3_f > f1_mean
            )
            dominated_by_any = any(
                base_summary[a]["e2e_cost"] <= cost_sum
                and base_summary[a]["f1"] >= f1_mean
                and (base_summary[a]["e2e_cost"] < cost_sum or base_summary[a]["f1"] > f1_mean)
                for a in ("R1", "R3", "R6b")
            )
            # True 3-tier requires routing to at least 2 distinct arms (prefer all 3)
            distinct_arms = sum(1 for a in ("R1", "R3", "R6b") if counts[a] > 0)
            cv_grid.append(
                {
                    "reg_alpha": alpha,
                    "lambda_cost": lam,
                    "cv_f1": f1_mean,
                    "cv_e2e_cost_cny": cost_sum,
                    "route_counts": {a: counts[a] for a in ("R1", "R3", "R6b")},
                    "distinct_arms": distinct_arms,
                    "dominated_by_r3": dominated_by_r3,
                    "dominated_by_any_baseline": dominated_by_any,
                    "utility_f1_minus_lam_mean_cost": f1_mean - lam * (cost_sum / len(dev_rows)),
                }
            )

    # Selection priority on DEV CV:
    # 1. Undominated by any baseline (R1/R3/R6b) AND uses all 3 tiers (R1, R3, R6b > 0)
    # 2. Undominated by any baseline AND uses >= 2 tiers
    # 3. Highest CV F1 among 3-tier configs cheaper than R6b
    tier3_pareto = [
        g for g in cv_grid if not g["dominated_by_any_baseline"] and g["distinct_arms"] == 3
    ]
    tier2_pareto = [
        g for g in cv_grid if not g["dominated_by_any_baseline"] and g["distinct_arms"] >= 2
    ]
    pool = (
        tier3_pareto
        or tier2_pareto
        or [g for g in cv_grid if g["distinct_arms"] >= 2]
        or cv_grid
    )
    best = max(pool, key=lambda g: (g["cv_f1"], -g["cv_e2e_cost_cny"]))

    frozen = fit_cost_aware_router(
        dev_rows,
        name=name,
        feature_names=feature_names,
        lambda_cost=best["lambda_cost"],
        reg_alpha=best["reg_alpha"],
    )
    return frozen, {
        "selected_cv": best,
        "dev_baselines": base_summary,
        "pareto_3tier_candidates_count": len(tier3_pareto),
        "grid_size": len(cv_grid),
    }
