"""P1-05 (E4.5) live formal execution, aggregation and Pareto rendering.

Inputs
------
``--candidates``
    An E4-format ranking artifact. Candidate rows must expose
    ``arms.qwen3_rerank.rerank_ranking`` (at least 12 ranked chunks) and a
    non-empty ``group_id``. The artifact must bind ``candidate_sha256`` and
    ``source_sha256``; both are checked before any paid dispatch.

``--routes``
    Externally frozen R4.1/R4.2 decisions. The canonical shape is::

        {
          "schema": "p1-05-frozen-route-decisions-v1",
          "candidate_sha256": "...",
          "arms": {
            "R4.1": [{"query_id": "...", "decision": 0}, ...],
            "R4.2": [{"query_id": "...", "decision": 1}, ...]
          }
        }

    Each arm may also be a mapping of ``query_id -> 0/1`` or an object with a
    ``decisions`` list. Decisions are never fitted or recomputed here.

``--raw-data``
    MuSiQue-Ans DEV JSONL used to recover chunk text and score answers.

The runner executes four real arms (R1, R4.1, R4.2, R3) with shared generation
and selector settings. A 10-case pilot is mandatory before the confirmation
phase. By default the pilot uses the first 10 candidates in the frozen
confirmation order and reuses the same ledger keys during the formal phase, so
those calls are paid once. A separate disjoint pilot artifact (plus its own
frozen routes) may be supplied with ``--pilot-candidates`` and
``--pilot-routes``.

Outputs in ``--output-dir``: ``manifest.json``, ``ledger.jsonl``,
``pilot.json``, ``pilot_scores.jsonl``, ``scores.jsonl``, ``summary.json``,
``pareto.json``, ``pareto.svg``.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import math
import random
import re
import subprocess
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from typing import Any

import httpx

from benchmarks.experiments.e4_rag_e2e.answer_generation_pilot import _env
from benchmarks.experiments.e4_rag_e2e.formal_run import (
    Meter,
    _cost,
    _decode,
    _load_scoring_data,
    _selection,
    _selector_messages,
)
from benchmarks.experiments.e4_rag_e2e.p1_05_router import (
    FEATURE_NAMES,
    compute_router_features,
)
from benchmarks.experiments.e4_rag_e2e.prepared_dry_run import (
    _prepare_arm,
    _raw_source_index,
    _recover_ranked_source,
)
from benchmarks.experiments.e4_rag_e2e.protocol import GENERATION_CONFIG, SELECTOR_CONFIG
from benchmarks.public_rag.consumer_answer_metrics import answer_metrics
from benchmarks.public_rag.scenario_metrics import evidence_metrics
from packages.model_gateway.adapters.litellm.adapter import (
    _is_verified_aliyun_beijing_openai_endpoint,
)

EXPERIMENT = "P1-05"
SCHEMA = "p1-05-e45-run-v1"
SUMMARY_SCHEMA = "p1-05-e45-summary-v1"
ROUTE_SCHEMA = "p1-05-frozen-route-decisions-v1"
ROOT = Path(__file__).resolve().parents[3]
ARMS = ("R1", "R4.1", "R4.2", "R3")
ROUTED_ARMS = ("R4.1", "R4.2")
PAIRWISE = (
    ("R1", "R4.1"),
    ("R1", "R4.2"),
    ("R1", "R3"),
    ("R4.1", "R4.2"),
    ("R4.1", "R3"),
    ("R3", "R4.2"),
)
DEFAULT_MAX_CNY = Decimal("15")
SELECTED_MAX_CNY = Decimal("15")
PILOT_CASES = 10
DEFAULT_CONCURRENCY = 4
MAX_CONCURRENCY = 8
DEFAULT_TIMEOUT_SECONDS = 90.0
EXPECTED_MODEL = "deepseek-v4.1-flash-1214"
MIN_OUTPUT_TOKENS = 1024
RETRY_DELAYS = (2.0, 6.0, 15.0)
BOOTSTRAP_SAMPLES = 2000
BOOTSTRAP_SEED = 20261218
PRICING = {
    "currency": "CNY",
    "input_cny_per_million_tokens": "2",
    "output_cny_per_million_tokens": "8",
}
_CHUNK_CHARS = 900
_OVERLAP_CHARS = 150
_TOP_K = 5
_ARM_ALIASES = {
    "r41": "R4.1",
    "r42": "R4.2",
}
_DECISION_VALUE_KEYS = ("decision", "trigger", "use_selector")
_LARGE_ROUTE_KEYS = frozenset(
    {"arms", "routes", "decisions", "records", "rows", "results", "candidates", "queries"}
)
_PROVENANCE_BINDING_KEYS = (
    "candidate_sha256",
    "candidate_sha256_basis",
    "source_sha256",
    "scope",
    "scope_artifact",
    "scope_sha256",
    "scope_protocol",
    "r0_selection",
    "r1_selection",
)
_HEX_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_GIT_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


@dataclass(frozen=True)
class CandidateArtifact:
    path: Path
    scope: str
    candidates: list[dict[str, Any]]
    candidate_sha256: str
    artifact_sha256: str
    source_sha256: str
    metadata: dict[str, Any]
    groups: dict[str, str]


@dataclass(frozen=True)
class RouteArtifact:
    path: Path
    artifact_sha256: str
    decisions: dict[str, dict[str, bool]]
    metadata: dict[str, Any]


@dataclass(frozen=True)
class PreparedRun:
    output_dir: Path
    candidates: CandidateArtifact
    routes: RouteArtifact
    pilot_candidates: CandidateArtifact
    pilot_routes: RouteArtifact
    pilot_mode: str
    confirmation_case_ids: list[str]
    pilot_case_ids: list[str]
    confirmation_sources: dict[str, dict[str, Any]]
    confirmation_scoring: dict[str, dict[str, Any]]
    pilot_sources: dict[str, dict[str, Any]]
    pilot_scoring: dict[str, dict[str, Any]]
    raw_data_path: Path
    raw_data_sha256: str
    raw_data_bytes: int
    generation_config: dict[str, Any]
    selector_config: dict[str, Any]
    max_cny: Decimal
    concurrency: int
    timeout_seconds: float
    build_sha: str
    manifest: dict[str, Any]


def _sha256_file(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _canonical_sha256(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(payload.encode("utf-8")).hexdigest()


def _git_build_sha() -> str:
    try:
        value = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
        ).strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(
            "P1-05 formal execution requires a Git checkout with a resolvable HEAD build SHA"
        ) from exc
    if _GIT_SHA_RE.fullmatch(value) is None:
        raise RuntimeError(f"Git HEAD is not a valid build SHA: {value!r}")
    return value


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows = []
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path.name}:{line_number} is not valid JSON") from exc
            if not isinstance(row, dict):
                raise ValueError(f"{path.name}:{line_number} is not a JSON object")
            rows.append(row)
    return rows


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".partial")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def _write_jsonl(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".partial")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    temporary.replace(path)


def _validated_configs() -> tuple[dict[str, Any], dict[str, Any]]:
    generation = dict(GENERATION_CONFIG)
    selector = dict(SELECTOR_CONFIG)
    for label, config in (("generation", generation), ("selector", selector)):
        if config.get("model") != EXPECTED_MODEL:
            raise ValueError(f"{label} model must be {EXPECTED_MODEL}")
        if type(config.get("temperature")) is not int or config["temperature"] != 0:
            raise ValueError(f"{label} temperature must be integer 0")
        if config.get("enable_thinking") is not False:
            raise ValueError(f"{label} must disable provider thinking")
        max_tokens = config.get("max_tokens")
        if type(max_tokens) is not int or max_tokens < MIN_OUTPUT_TOKENS:
            raise ValueError(f"{label} max_tokens must be an integer >= {MIN_OUTPUT_TOKENS}")
    if generation != selector:
        raise ValueError("R3 selector and R4 selector/generation settings must stay identical")
    return generation, selector


def _merge_provenance_metadata(
    path: Path,
    metadata: Mapping[str, Any],
    provenance: Any,
) -> dict[str, Any]:
    if not isinstance(provenance, dict):
        raise ValueError("rankings provenance must be a JSON object")
    prov_meta = {key: value for key, value in provenance.items() if key != "candidates"}
    for key in ("candidate_sha256", "source_sha256"):
        value = prov_meta.get(key)
        if not isinstance(value, str) or _HEX_DIGEST_RE.fullmatch(value) is None:
            raise ValueError(f"rankings provenance must bind a 64-character {key}")
        if key in metadata and metadata[key] != value:
            raise ValueError(f"candidate provenance mismatch for {key}")
    for key in _PROVENANCE_BINDING_KEYS:
        if key not in metadata or key not in prov_meta:
            continue
        if metadata[key] != prov_meta[key]:
            raise ValueError(f"candidate provenance mismatch for {key}")

    for label, source in (("candidate", metadata), ("provenance", prov_meta)):
        protocol = source.get("protocol")
        if protocol is not None and (
            not isinstance(protocol, str) or not protocol.strip()
        ):
            raise ValueError(f"{label} protocol must be a non-empty string")

    candidate_models = metadata.get("models")
    provenance_methods = prov_meta.get("methods")
    if isinstance(candidate_models, Mapping) and isinstance(provenance_methods, Mapping):
        for variant, method in provenance_methods.items():
            candidate_model = candidate_models.get(variant)
            if not isinstance(method, Mapping) or not isinstance(candidate_model, Mapping):
                continue
            for key, expected in method.items():
                if key in candidate_model and candidate_model[key] != expected:
                    raise ValueError(
                        f"candidate provenance mismatch for models.{variant}.{key}"
                    )

    raw_rankings_sha = prov_meta.get("raw_rankings_file_sha256")
    if raw_rankings_sha is not None:
        if (
            not isinstance(raw_rankings_sha, str)
            or _HEX_DIGEST_RE.fullmatch(raw_rankings_sha) is None
        ):
            raise ValueError(
                "rankings provenance raw_rankings_file_sha256 must be a 64-character digest"
            )
        actual_sha = _sha256_file(path)
        if raw_rankings_sha != actual_sha:
            raise ValueError(
                "candidate provenance raw_rankings_file_sha256 does not match "
                "the candidate artifact"
            )
    elif "candidates" not in provenance:
        raise ValueError(
            "external rankings provenance must bind raw_rankings_file_sha256"
        )

    merged = dict(metadata)
    for key, value in prov_meta.items():
        merged.setdefault(key, value)
    return merged


def _candidate_from_payload(
    path: Path, candidates: Any, metadata: Mapping[str, Any]
) -> CandidateArtifact:
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("candidate artifact must contain a non-empty candidates array")
    if metadata.get("r1_selection") != "qwen3_rerank":
        raise ValueError("candidate artifact must use r1_selection='qwen3_rerank'")
    declared_sha = metadata.get("candidate_sha256")
    computed_sha = _canonical_sha256(candidates)
    if declared_sha != computed_sha:
        raise ValueError("candidate_sha256 does not match the canonical candidates array")
    candidate_count = metadata.get("candidate_count")
    if candidate_count is not None and candidate_count != len(candidates):
        raise ValueError("candidate_count does not match the candidates array")
    source_sha = metadata.get("source_sha256")
    if not isinstance(source_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", source_sha):
        raise ValueError("candidate artifact must bind a valid source_sha256")
    scope = metadata.get("scope")
    if not isinstance(scope, str) or not scope:
        scope = metadata.get("protocol")
    if not isinstance(scope, str) or not scope:
        scope = path.stem

    groups: dict[str, str] = {}
    for index, row in enumerate(candidates):
        if not isinstance(row, dict):
            raise ValueError(f"candidate {index} must be an object")
        query_id = row.get("query_id")
        if not isinstance(query_id, str) or not query_id:
            raise ValueError(f"candidate {index} is missing query_id")
        if query_id in groups:
            raise ValueError(f"duplicate query_id in candidate artifact: {query_id}")
        group_id = row.get("group_id")
        if not isinstance(group_id, str) or not group_id:
            raise ValueError(f"candidate {query_id} is missing a support-overlap group_id")
        arms = row.get("arms")
        qwen = arms.get("qwen3_rerank") if isinstance(arms, dict) else None
        ranking = qwen.get("rerank_ranking") if isinstance(qwen, dict) else None
        if not isinstance(ranking, list) or len(ranking) < 12:
            raise ValueError(f"candidate {query_id} needs at least 12 Qwen3 rerank rows")
        seen_chunks: set[str] = set()
        for rank, item in enumerate(ranking):
            if not isinstance(item, dict):
                raise ValueError(f"candidate {query_id} rank {rank} is not an object")
            chunk_id = item.get("chunk_id")
            document_id = item.get("document_id")
            score = item.get("rerank_score")
            if not isinstance(chunk_id, str) or not chunk_id:
                raise ValueError(f"candidate {query_id} rank {rank} is missing chunk_id")
            if not isinstance(document_id, str) or not document_id:
                raise ValueError(f"candidate {query_id} rank {rank} is missing document_id")
            if chunk_id in seen_chunks:
                raise ValueError(f"candidate {query_id} has duplicate ranked chunk {chunk_id}")
            if (
                type(score) not in (int, float)
                or type(score) is bool
                or not math.isfinite(float(score))
            ):
                raise ValueError(f"candidate {query_id} rank {rank} has invalid rerank_score")
            seen_chunks.add(chunk_id)
        groups[query_id] = group_id

    return CandidateArtifact(
        path=path,
        scope=scope,
        candidates=list(candidates),
        candidate_sha256=computed_sha,
        artifact_sha256=_sha256_file(path),
        source_sha256=source_sha,
        metadata={key: value for key, value in metadata.items() if key != "candidates"},
        groups=groups,
    )


def load_candidate_artifact(
    path: Path, provenance_path: Path | None = None
) -> CandidateArtifact:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"candidate artifact not found: {path}")
    provenance = (
        _read_json(Path(provenance_path)) if provenance_path is not None else None
    )
    if path.suffix.lower() == ".jsonl":
        if provenance_path is None:
            raise ValueError("JSONL candidate input requires --rankings-provenance")
        rows = _read_jsonl(path)
        if not isinstance(provenance, dict):
            raise ValueError("rankings provenance must be a JSON object")
        if isinstance(provenance.get("candidates"), list):
            if _canonical_sha256(rows) != _canonical_sha256(provenance["candidates"]):
                raise ValueError("JSONL candidates disagree with embedded provenance candidates")
            rows = provenance["candidates"]
        metadata = _merge_provenance_metadata(path, {}, provenance)
        return _candidate_from_payload(path, rows, metadata)

    data = _read_json(path)
    if isinstance(data, dict):
        metadata = dict(data)
        candidates = metadata.pop("candidates", None)
    elif isinstance(data, list):
        candidates = data
        metadata = {}
    else:
        raise ValueError("candidate artifact must be a JSON object or JSONL array")
    if candidates is None and provenance_path is not None:
        if isinstance(provenance, dict) and isinstance(provenance.get("candidates"), list):
            candidates = provenance["candidates"]
            metadata = {**provenance, **metadata}
    if provenance_path is not None:
        metadata = _merge_provenance_metadata(path, metadata, provenance)
    if candidates is None:
        raise ValueError("candidate artifact is missing its candidates array")
    return _candidate_from_payload(path, candidates, metadata)


def _arm_alias(key: str) -> str | None:
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    return _ARM_ALIASES.get(normalized)


def _parse_decision(value: Any, where: str) -> bool:
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise ValueError(f"{where} decision must be boolean or 0/1")


def _normalise_arm_decisions(
    raw: Any, expected_ids: set[str], arm: str
) -> dict[str, bool]:
    if isinstance(raw, dict):
        for key in ("decisions", "routes", "by_query_id", "values"):
            if key in raw:
                raw = raw[key]
                break
    if isinstance(raw, list):
        decisions: dict[str, bool] = {}
        for index, entry in enumerate(raw):
            if isinstance(entry, dict):
                query_id = entry.get("query_id", entry.get("id"))
                value: Any = None
                for key in _DECISION_VALUE_KEYS:
                    if key in entry:
                        value = entry[key]
                        break
                if value is None:
                    arm_key = next(
                        (key for key in entry if _arm_alias(str(key)) == arm), None
                    )
                    if arm_key is not None:
                        value = entry[arm_key]
            elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                query_id, value = entry
            else:
                raise ValueError(f"{arm} decision entry {index} is not valid")
            if not isinstance(query_id, str) or not query_id:
                raise ValueError(f"{arm} decision entry {index} is missing query_id")
            if query_id in decisions:
                raise ValueError(f"{arm} has duplicate decision for {query_id}")
            if value is None:
                raise ValueError(f"{arm} decision entry {query_id} is missing a decision")
            decisions[query_id] = _parse_decision(value, f"{arm}/{query_id}")
    elif isinstance(raw, dict):
        decisions = {
            query_id: _parse_decision(value, f"{arm}/{query_id}")
            for query_id, value in raw.items()
            if isinstance(query_id, str)
        }
        if len(decisions) != len(raw):
            raise ValueError(f"{arm} decision mapping has a non-string query_id")
    else:
        raise ValueError(f"{arm} decisions must be a list or query_id mapping")

    missing = expected_ids - decisions.keys()
    extra = decisions.keys() - expected_ids
    if missing or extra:
        raise ValueError(
            f"{arm} decisions must cover exactly the candidate query IDs "
            f"(missing={len(missing)}, extra={len(extra)})"
        )
    return decisions


def load_route_artifact(
    path: Path,
    *,
    expected_query_ids: Sequence[str],
    candidate_sha256: str | None = None,
    expected_scope: str | None = None,
) -> RouteArtifact:
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"route decisions artifact not found: {path}")
    data = _read_json(path)
    expected = set(expected_query_ids)
    metadata: dict[str, Any] = {}

    if isinstance(data, dict):
        if data.get("schema") not in (None, ROUTE_SCHEMA):
            raise ValueError(f"unsupported route schema: {data.get('schema')!r}")
        if candidate_sha256 and data.get("candidate_sha256") != candidate_sha256:
            raise ValueError("route candidate_sha256 disagrees with candidate artifact")
        if (
            "feature_order" in data
            and data.get("feature_order") != list(FEATURE_NAMES)
        ):
            raise ValueError("route feature_order disagrees with the six frozen features")
        if (
            expected_scope
            and data.get("scope") is not None
            and data["scope"] != expected_scope
        ):
            raise ValueError("route scope disagrees with candidate artifact")
        metadata = {
            key: value
            for key, value in data.items()
            if key not in _LARGE_ROUTE_KEYS and _arm_alias(str(key)) is None
        }
        if isinstance(data.get("arms"), dict):
            arms_blob = data["arms"]
        elif isinstance(data.get("routes"), dict):
            arms_blob = data["routes"]
        elif isinstance(data.get("decisions"), (list, dict)):
            decision_blob = data["decisions"]
            if isinstance(decision_blob, dict):
                arms_blob = decision_blob
            else:
                arms_blob = {"decisions": decision_blob}
        else:
            arms_blob = data
    elif isinstance(data, list):
        arms_blob = {"decisions": data}
    else:
        raise ValueError("route artifact must be a JSON object or list")

    arm_decisions: dict[str, Any] = {}
    if isinstance(arms_blob, dict):
        for key, value in arms_blob.items():
            arm = _arm_alias(str(key))
            if arm is not None:
                if arm in arm_decisions:
                    raise ValueError(f"duplicate route decisions for {arm}")
                arm_decisions[arm] = value

    if isinstance(arms_blob.get("decisions"), list) and not arm_decisions:
        rows = arms_blob["decisions"]
        grouped: dict[str, dict[str, bool]] = {arm: {} for arm in ROUTED_ARMS}
        for index, entry in enumerate(rows):
            if not isinstance(entry, dict):
                raise ValueError(f"route row {index} must be an object")
            query_id = entry.get("query_id", entry.get("id"))
            if not isinstance(query_id, str) or not query_id:
                raise ValueError(f"route row {index} is missing query_id")
            for key, value in entry.items():
                arm = _arm_alias(str(key))
                if arm is None:
                    continue
                if query_id in grouped[arm]:
                    raise ValueError(f"{arm} has duplicate decision for {query_id}")
                grouped[arm][query_id] = _parse_decision(value, f"{arm}/{query_id}")
        arm_decisions = grouped

    if set(arm_decisions) != set(ROUTED_ARMS):
        missing_arms = sorted(set(ROUTED_ARMS) - set(arm_decisions))
        raise ValueError(f"route artifact must provide R4.1 and R4.2 decisions: {missing_arms}")

    decisions = {
        arm: _normalise_arm_decisions(arm_decisions[arm], expected, arm)
        for arm in ROUTED_ARMS
    }
    return RouteArtifact(
        path=path,
        artifact_sha256=_sha256_file(path),
        decisions=decisions,
        metadata=metadata,
    )


def _subset_route_artifact(
    source: RouteArtifact, query_ids: Sequence[str]
) -> RouteArtifact:
    wanted = set(query_ids)
    return RouteArtifact(
        path=source.path,
        artifact_sha256=source.artifact_sha256,
        decisions={
            arm: {query_id: source.decisions[arm][query_id] for query_id in query_ids}
            for arm in ROUTED_ARMS
        },
        metadata={**source.metadata, "projected_subset_query_ids": sorted(wanted)},
    )


def _parse_max_cny(value: Any) -> Decimal:
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("max_cny must be a finite decimal") from exc
    if not amount.is_finite() or amount <= 0:
        raise ValueError("max_cny must be a positive finite decimal")
    if amount > SELECTED_MAX_CNY:
        raise ValueError(
            f"max_cny may not exceed the authorized P1-05 ceiling of {SELECTED_MAX_CNY}"
        )
    return amount


def _route_trigger_counts(
    query_ids: Sequence[str], decisions: Mapping[str, Mapping[str, bool]]
) -> dict[str, int]:
    return {
        arm: sum(1 for query_id in query_ids if decisions[arm][query_id])
        for arm in ROUTED_ARMS
    }


def _validate_route_binding(
    route: RouteArtifact, candidate: CandidateArtifact, *, label: str
) -> None:
    metadata = route.metadata
    ranking_sha = metadata.get("ranking_artifact_sha256")
    if ranking_sha is not None and ranking_sha != candidate.artifact_sha256:
        raise ValueError(
            f"{label} route ranking_artifact_sha256 disagrees with the candidate artifact"
        )
    source_sha = metadata.get("source_sha256")
    if source_sha is not None and source_sha != candidate.source_sha256:
        raise ValueError(f"{label} route source_sha256 disagrees with the candidate artifact")
    if (
        "feature_order" in metadata
        and metadata["feature_order"] != list(FEATURE_NAMES)
    ):
        raise ValueError(f"{label} route feature_order disagrees with frozen features")


def load_prepared_run(
    *,
    candidates_path: Path,
    routes_path: Path,
    raw_data_path: Path,
    output_dir: Path,
    rankings_provenance_path: Path | None = None,
    pilot_candidates_path: Path | None = None,
    pilot_routes_path: Path | None = None,
    max_cny: Decimal | str = DEFAULT_MAX_CNY,
    concurrency: int = DEFAULT_CONCURRENCY,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> PreparedRun:
    candidates_path = Path(candidates_path)
    routes_path = Path(routes_path)
    raw_data_path = Path(raw_data_path)
    output_dir = Path(output_dir)
    amount = _parse_max_cny(max_cny)
    if type(concurrency) is not int or not 1 <= concurrency <= MAX_CONCURRENCY:
        raise ValueError(f"concurrency must be an integer between 1 and {MAX_CONCURRENCY}")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(float(timeout_seconds))
        or float(timeout_seconds) <= 0
    ):
        raise ValueError("timeout_seconds must be positive and finite")
    timeout_seconds = float(timeout_seconds)
    build_sha = _git_build_sha()
    generation_config, selector_config = _validated_configs()

    candidates = load_candidate_artifact(
        candidates_path, provenance_path=rankings_provenance_path
    )
    confirmation_ids = [row["query_id"] for row in candidates.candidates]
    routes = load_route_artifact(
        routes_path,
        expected_query_ids=confirmation_ids,
        candidate_sha256=candidates.candidate_sha256,
        expected_scope=candidates.scope,
    )
    _validate_route_binding(routes, candidates, label="confirmation")

    if pilot_candidates_path is not None:
        if pilot_routes_path is None:
            raise ValueError("--pilot-candidates requires --pilot-routes")
        pilot_mode = "disjoint"
        pilot_candidates = load_candidate_artifact(Path(pilot_candidates_path))
        if len(pilot_candidates.candidates) != PILOT_CASES:
            raise ValueError(f"disjoint pilot artifact must contain exactly {PILOT_CASES} cases")
        pilot_ids = [row["query_id"] for row in pilot_candidates.candidates]
        overlap = set(pilot_ids) & set(confirmation_ids)
        if overlap:
            raise ValueError("disjoint pilot cases must not overlap the confirmation set")
        pilot_routes = load_route_artifact(
            Path(pilot_routes_path),
            expected_query_ids=pilot_ids,
            candidate_sha256=pilot_candidates.candidate_sha256,
            expected_scope=pilot_candidates.scope,
        )
        _validate_route_binding(pilot_routes, pilot_candidates, label="pilot")
    else:
        if pilot_routes_path is not None:
            raise ValueError("--pilot-routes requires --pilot-candidates")
        if len(candidates.candidates) < PILOT_CASES:
            raise ValueError(f"confirmation artifact needs at least {PILOT_CASES} cases")
        pilot_mode = "confirmation_prefix"
        pilot_ids = confirmation_ids[:PILOT_CASES]
        pilot_candidates = CandidateArtifact(
            path=candidates.path,
            scope=candidates.scope,
            candidates=candidates.candidates[:PILOT_CASES],
            candidate_sha256=candidates.candidate_sha256,
            artifact_sha256=candidates.artifact_sha256,
            source_sha256=candidates.source_sha256,
            metadata=candidates.metadata,
            groups={query_id: candidates.groups[query_id] for query_id in pilot_ids},
        )
        pilot_routes = _subset_route_artifact(routes, pilot_ids)
        _validate_route_binding(pilot_routes, pilot_candidates, label="pilot")

    all_query_ids = set(confirmation_ids) | set(pilot_ids)
    sources, raw_sha, raw_bytes = _raw_source_index(
        raw_data_path,
        query_ids=all_query_ids,
        chunk_chars=_CHUNK_CHARS,
        overlap_chars=_OVERLAP_CHARS,
    )
    if candidates.source_sha256 != raw_sha:
        raise ValueError("candidate artifact source_sha256 does not match raw MuSiQue data")
    if pilot_candidates.source_sha256 != raw_sha:
        raise ValueError("pilot candidate source_sha256 does not match raw MuSiQue data")
    scoring = _load_scoring_data(raw_data_path, all_query_ids)

    confirmation_sources = {query_id: sources[query_id] for query_id in confirmation_ids}
    confirmation_scoring = {query_id: scoring[query_id] for query_id in confirmation_ids}
    pilot_sources = {query_id: sources[query_id] for query_id in pilot_ids}
    pilot_scoring = {query_id: scoring[query_id] for query_id in pilot_ids}

    pilot_block = {
        "mode": pilot_mode,
        "cases": len(pilot_ids),
        "query_ids": list(pilot_ids),
        "candidate_artifact_sha256": pilot_candidates.artifact_sha256,
        "candidate_sha256": pilot_candidates.candidate_sha256,
        "route_artifact_sha256": pilot_routes.artifact_sha256,
        "route_trigger_counts": _route_trigger_counts(pilot_ids, pilot_routes.decisions),
    }
    manifest = {
        "schema": SCHEMA,
        "experiment": EXPERIMENT,
        "build_sha": build_sha,
        "scope": candidates.scope,
        "cases": len(confirmation_ids),
        "groups": len(set(candidates.groups.values())),
        "arms": list(ARMS),
        "candidate_artifact_sha256": candidates.artifact_sha256,
        "candidate_sha256": candidates.candidate_sha256,
        "candidate_protocol": candidates.metadata.get("protocol"),
        "candidate_status": candidates.metadata.get("status"),
        "source_sha256": candidates.source_sha256,
        "raw_data_sha256": raw_sha,
        "raw_data_bytes": raw_bytes,
        "route_artifact_sha256": routes.artifact_sha256,
        "route_metadata": routes.metadata,
        "route_trigger_counts": _route_trigger_counts(confirmation_ids, routes.decisions),
        "generation": generation_config,
        "selector": selector_config,
        "pricing": dict(PRICING),
        "max_cny": str(amount),
        "timeout_seconds": timeout_seconds,
        "pilot": pilot_block,
        "retry": {
            "max_retries": len(RETRY_DELAYS),
            "delay_seconds": list(RETRY_DELAYS),
            "reserve_before_every_attempt": True,
        },
        "concurrency": concurrency,
        "bootstrap": {
            "samples": BOOTSTRAP_SAMPLES,
            "seed": BOOTSTRAP_SEED,
            "method": "support_overlap_group_cluster_bootstrap_percentile",
        },
    }
    return PreparedRun(
        output_dir=output_dir,
        candidates=candidates,
        routes=routes,
        pilot_candidates=pilot_candidates,
        pilot_routes=pilot_routes,
        pilot_mode=pilot_mode,
        confirmation_case_ids=confirmation_ids,
        pilot_case_ids=list(pilot_ids),
        confirmation_sources=confirmation_sources,
        confirmation_scoring=confirmation_scoring,
        pilot_sources=pilot_sources,
        pilot_scoring=pilot_scoring,
        raw_data_path=raw_data_path,
        raw_data_sha256=raw_sha,
        raw_data_bytes=raw_bytes,
        generation_config=generation_config,
        selector_config=selector_config,
        max_cny=amount,
        concurrency=concurrency,
        timeout_seconds=timeout_seconds,
        build_sha=build_sha,
        manifest=manifest,
    )


def _call_plan(
    query_ids: Sequence[str], decisions: Mapping[str, Mapping[str, bool]]
) -> dict[str, int]:
    cases = len(query_ids)
    triggered = sum(
        1
        for query_id in query_ids
        for arm in ROUTED_ARMS
        if decisions[arm][query_id]
    )
    answer_calls = cases * len(ARMS)
    selector_calls = cases + triggered
    return {
        "cases": cases,
        "answer_calls": answer_calls,
        "selector_calls": selector_calls,
        "total_calls": answer_calls + selector_calls,
    }


def preflight_summary(prepared: PreparedRun) -> dict[str, Any]:
    manifest_path = prepared.output_dir / "manifest.json"
    if manifest_path.exists():
        existing = _read_json(manifest_path)
        if existing != prepared.manifest:
            raise ValueError("existing manifest differs from current inputs or configuration")
        manifest_state = "existing_matches"
    else:
        manifest_state = "not_yet_written"

    confirmation_calls = _call_plan(
        prepared.confirmation_case_ids, prepared.routes.decisions
    )
    pilot_calls = _call_plan(prepared.pilot_case_ids, prepared.pilot_routes.decisions)
    if prepared.pilot_mode == "confirmation_prefix":
        post_pilot_calls = confirmation_calls["total_calls"] - pilot_calls["total_calls"]
    else:
        post_pilot_calls = confirmation_calls["total_calls"]
    return {
        "status": "PREFLIGHT_OK",
        "experiment": EXPERIMENT,
        "build_sha": prepared.build_sha,
        "scope": prepared.candidates.scope,
        "cases": len(prepared.confirmation_case_ids),
        "groups": prepared.manifest["groups"],
        "candidate_sha256": prepared.candidates.candidate_sha256,
        "candidate_artifact_sha256": prepared.candidates.artifact_sha256,
        "route_artifact_sha256": prepared.routes.artifact_sha256,
        "raw_data_sha256": prepared.raw_data_sha256,
        "routes": prepared.manifest["route_trigger_counts"],
        "model": prepared.generation_config,
        "selector": prepared.selector_config,
        "pilot": {
            **prepared.manifest["pilot"],
            "planned_calls": pilot_calls,
        },
        "confirmation_planned_calls": confirmation_calls,
        "post_pilot_planned_calls": post_pilot_calls,
        "spend_policy": {
            "max_cny": str(prepared.max_cny),
            "reserve_before_every_attempt": True,
            "retry_delays_seconds": list(RETRY_DELAYS),
            "max_retries": len(RETRY_DELAYS),
            "concurrency": prepared.concurrency,
            "timeout_seconds": prepared.timeout_seconds,
        },
        "output_dir": str(prepared.output_dir),
        "manifest_state": manifest_state,
        "paid_api_calls": 0,
    }


class P1Meter(Meter):
    """E4 durable meter extended with per-attempt reservations and bounded retries.

    Every physical HTTP attempt receives its own ``reserve`` record before the
    request is sent. Failed retryable attempts are settled conservatively at
    their reservation bound so the next retry reserves additional budget and a
    restart can never lose track of occupied spend.
    """

    def __init__(
        self,
        ledger: Any,
        previous_rows: Sequence[Mapping[str, Any]],
        *,
        ceiling: Decimal,
        retry_delays: Sequence[float] = RETRY_DELAYS,
        sleep: Any = asyncio.sleep,
    ) -> None:
        delays = tuple(float(delay) for delay in retry_delays)
        if any(delay < 0 or not math.isfinite(delay) for delay in delays):
            raise ValueError("retry delays must be finite and non-negative")
        self.retry_delays = delays
        self.max_attempts = 1 + len(delays)
        self.sleep = sleep
        prior = [dict(row) for row in previous_rows]
        super().__init__(ledger, prior, ceiling=ceiling)
        self._logical_events: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self._attempt_numbers: dict[str, set[int]] = defaultdict(set)
        for row in prior:
            logical = row.get("logical_key")
            if not isinstance(logical, str):
                continue
            if row.get("fatal") is True:
                raise RuntimeError(f"P1-05 halted after a fatal provider response for {logical}")
            if row.get("event") not in {"settle", "locked_no_retry"}:
                continue
            self._logical_events[logical].append(row)
            attempt = row.get("attempt")
            if type(attempt) is int:
                self._attempt_numbers[logical].add(attempt)

    def _logical_receipt(self, row: Mapping[str, Any]) -> dict[str, Any]:
        logical = row["logical_key"]
        events = self._logical_events[logical]
        total = sum((Decimal(event["cost_cny"]) for event in events), Decimal(0))
        latencies = [
            float(event["latency_ms"])
            for event in events
            if event.get("latency_ms") is not None
        ]
        receipt = dict(row)
        receipt["total_charge_cny"] = str(total)
        receipt["attempt_count"] = len(self._attempt_numbers[logical])
        receipt["total_latency_ms"] = round(sum(latencies), 2) if latencies else None
        return receipt

    def _terminal_event(self, key: str) -> dict[str, Any] | None:
        events = self._logical_events.get(key)
        if not events:
            return None
        settled = [event for event in events if event.get("event") == "settle"]
        if settled:
            if len(settled) > 1:
                raise RuntimeError(f"multiple settled attempts recorded for {key}")
            return settled[0]
        last = events[-1]
        if last.get("event") != "locked_no_retry":
            return None
        terminal = last.get("terminal")
        if terminal is True:
            return last
        if terminal is False:
            return None
        status = str(last.get("status", ""))
        attempts = self._attempt_numbers.get(key, set())
        if status.startswith("HTTP_400") or len(attempts) >= self.max_attempts:
            return last
        return None

    def _finalize_attempt(
        self,
        attempt_key: str,
        row: dict[str, Any],
        *,
        charge: Decimal,
        fatal: bool = False,
    ) -> None:
        self._record(row)
        self.outstanding.pop(attempt_key, None)
        self.spent += charge
        if row["event"] == "locked_no_retry":
            self.locked += charge
        self.receipts[attempt_key] = row
        logical = row["logical_key"]
        self._logical_events[logical].append(row)
        self._attempt_numbers[logical].add(row["attempt"])
        if fatal:
            self.stopped = True

    async def call(
        self,
        client: httpx.AsyncClient,
        key: str,
        messages: list[dict[str, Any]],
        config: dict[str, Any],
    ) -> dict[str, Any]:
        if self.stopped:
            raise RuntimeError("P1-05 dispatch is suspended pending billing reconciliation.")
        if key in self.receipts and key not in self._logical_events:
            return self.receipts[key]
        terminal = self._terminal_event(key)
        if terminal is not None:
            return self._logical_receipt(terminal)

        input_bound = len(json.dumps(messages, ensure_ascii=True).encode()) + 2048
        bound = _cost(input_bound, config["max_tokens"])
        used_attempts = self._attempt_numbers.get(key, set())

        for attempt in range(self.max_attempts):
            if attempt in used_attempts:
                continue
            if self.stopped:
                raise RuntimeError("P1-05 dispatch is suspended pending billing reconciliation.")
            outstanding = sum(self.outstanding.values(), Decimal(0))
            if self.spent + outstanding + bound > self.ceiling:
                raise RuntimeError(
                    f"P1-05 has insufficient unspent budget for {key} attempt {attempt}: "
                    f"need {bound}, occupied {self.spent + outstanding}, ceiling {self.ceiling}."
                )

            attempt_key = f"{key}#attempt={attempt}"
            self._record(
                {
                    "event": "reserve",
                    "key": attempt_key,
                    "logical_key": key,
                    "attempt": attempt,
                    "amount": str(bound),
                }
            )
            self.outstanding[attempt_key] = bound
            started = perf_counter()
            is_last = attempt == self.max_attempts - 1

            try:
                response = await client.post(
                    "chat/completions", json={**config, "messages": messages}
                )
            except httpx.RequestError as exc:
                row = {
                    "event": "locked_no_retry",
                    "key": attempt_key,
                    "logical_key": key,
                    "attempt": attempt,
                    "status": "ERROR_UNKNOWN_NETWORK" if is_last else "RETRYABLE_NETWORK_ERROR",
                    "terminal": is_last,
                    "retryable": True,
                    "cost_cny": str(bound),
                    "finish_reason": None,
                    "content": "",
                    "latency_ms": round((perf_counter() - started) * 1000, 2),
                    "error_class": type(exc).__name__,
                }
                self._finalize_attempt(attempt_key, row, charge=bound)
                if is_last:
                    return self._logical_receipt(row)
                await self.sleep(self.retry_delays[attempt])
                continue

            latency_ms = round((perf_counter() - started) * 1000, 2)
            status_code = response.status_code

            if status_code == 400:
                row = {
                    "event": "locked_no_retry",
                    "key": attempt_key,
                    "logical_key": key,
                    "attempt": attempt,
                    "status": "HTTP_400_USAGE_UNCONFIRMED",
                    "terminal": True,
                    "retryable": False,
                    "cost_cny": str(bound),
                    "finish_reason": None,
                    "content": "",
                    "latency_ms": latency_ms,
                }
                self._finalize_attempt(attempt_key, row, charge=bound)
                return self._logical_receipt(row)

            if status_code in {408, 429} or 500 <= status_code <= 599:
                row = {
                    "event": "locked_no_retry",
                    "key": attempt_key,
                    "logical_key": key,
                    "attempt": attempt,
                    "status": (
                        f"ERROR_UNKNOWN_HTTP_{status_code}"
                        if is_last
                        else f"RETRYABLE_HTTP_{status_code}"
                    ),
                    "terminal": is_last,
                    "retryable": True,
                    "cost_cny": str(bound),
                    "finish_reason": None,
                    "content": "",
                    "latency_ms": latency_ms,
                }
                self._finalize_attempt(attempt_key, row, charge=bound)
                if is_last:
                    return self._logical_receipt(row)
                await self.sleep(self.retry_delays[attempt])
                continue

            if not 200 <= status_code < 300:
                row = {
                    "event": "locked_no_retry",
                    "key": attempt_key,
                    "logical_key": key,
                    "attempt": attempt,
                    "status": f"HTTP_{status_code}_FATAL",
                    "terminal": True,
                    "retryable": False,
                    "fatal": True,
                    "safe_to_resume": False,
                    "cost_cny": str(bound),
                    "finish_reason": None,
                    "content": "",
                    "latency_ms": latency_ms,
                }
                self._finalize_attempt(attempt_key, row, charge=bound, fatal=True)
                raise RuntimeError(f"P1-05 received non-retryable HTTP {status_code}.")

            try:
                payload = response.json()
                choice = payload["choices"][0]
                usage = payload["usage"]
                prompt_tokens = usage["prompt_tokens"]
                completion_tokens = usage["completion_tokens"]
                if (
                    type(prompt_tokens) is not int
                    or type(completion_tokens) is not int
                    or min(prompt_tokens, completion_tokens) < 0
                ):
                    raise ValueError("provider usage must be non-negative integers")
                content = choice["message"].get("content") or ""
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                row = {
                    "event": "locked_no_retry",
                    "key": attempt_key,
                    "logical_key": key,
                    "attempt": attempt,
                    "status": "MALFORMED_SUCCESS_RESPONSE",
                    "terminal": True,
                    "retryable": False,
                    "fatal": True,
                    "safe_to_resume": False,
                    "cost_cny": str(bound),
                    "finish_reason": None,
                    "content": "",
                    "latency_ms": latency_ms,
                }
                self._finalize_attempt(attempt_key, row, charge=bound, fatal=True)
                raise RuntimeError("P1-05 provider returned a malformed success response") from exc

            estimate = _cost(prompt_tokens, completion_tokens)
            safe = estimate <= bound and payload.get("model") == config["model"]
            row = {
                "event": "settle",
                "key": attempt_key,
                "logical_key": key,
                "attempt": attempt,
                "status": "OK" if safe else "MODEL_OR_BILLING_MISMATCH",
                "cost_cny": str(estimate),
                "input_tokens": prompt_tokens,
                "output_tokens": completion_tokens,
                "served_model": payload.get("model"),
                "finish_reason": choice.get("finish_reason"),
                "content": content,
                "reasoning_content": choice["message"].get("reasoning_content"),
                "safe_to_resume": safe,
                "latency_ms": latency_ms,
            }
            self._finalize_attempt(attempt_key, row, charge=estimate, fatal=not safe)
            if not safe:
                raise RuntimeError(
                    "Provider response departed from the frozen P1-05 billing or model plan."
                )
            return self._logical_receipt(row)

        terminal = self._terminal_event(key)
        if terminal is not None:
            return self._logical_receipt(terminal)
        raise RuntimeError(f"P1-05 exhausted retries without a terminal receipt for {key}")


def _usage_tokens(receipt: Mapping[str, Any] | None) -> tuple[int | None, int | None]:
    if receipt is None:
        return 0, 0
    if receipt.get("event") != "settle":
        return None, None
    prompt = receipt.get("input_tokens")
    completion = receipt.get("output_tokens")
    if type(prompt) is int and type(completion) is int:
        return prompt, completion
    return None, None


async def _execute_case(
    *,
    client: httpx.AsyncClient,
    meter: P1Meter,
    candidate: Mapping[str, Any],
    source: Mapping[str, Any],
    gold: Mapping[str, Any],
    routes: Mapping[str, Mapping[str, bool]],
    scope: str,
    generation_config: Mapping[str, Any],
    selector_config: Mapping[str, Any],
) -> list[dict[str, Any]]:
    query_id = candidate["query_id"]
    question = source["question"]
    units = source["units"]
    chunks_by_id = {chunk["chunk_id"]: chunk for chunk in source["chunks"]}
    ranking_rows = candidate["arms"]["qwen3_rerank"]["rerank_ranking"]
    reranked, _ = _recover_ranked_source(
        ranking_rows, [], raw_chunks=chunks_by_id, raw_units=units
    )
    if not reranked or len(reranked) != len(ranking_rows):
        raise ValueError(f"could not recover the Qwen3 candidate ranking for {query_id}")
    recovered_by_chunk = {chunk["chunk_id"]: chunk for chunk in reranked}
    for rank, item in enumerate(ranking_rows):
        recovered = recovered_by_chunk.get(item["chunk_id"])
        if recovered is None or recovered["document_id"] != item["document_id"]:
            raise ValueError(
                f"Qwen3 candidate rank {rank} document mismatch for {query_id}"
            )
    features = compute_router_features(question, reranked)
    if tuple(features) != FEATURE_NAMES:
        raise RuntimeError("router feature order departed from the frozen six features")

    rows: list[dict[str, Any]] = []
    for arm in ARMS:
        if arm == "R1":
            extra_llm = False
            route_policy = "never"
        elif arm == "R3":
            extra_llm = True
            route_policy = "always"
        else:
            extra_llm = bool(routes[arm][query_id])
            route_policy = arm

        selector_receipt = None
        selector_valid: bool | None = None
        if extra_llm:
            selector_receipt = await meter.call(
                client,
                f"{scope}/{query_id}/{arm}/selector",
                _selector_messages(question, reranked),
                dict(selector_config),
            )
            selector_content = (
                selector_receipt.get("content", "")
                if selector_receipt.get("event") == "settle"
                and selector_receipt.get("finish_reason") == "stop"
                else ""
            )
            selected, selector_valid = _selection(selector_content, reranked)
        else:
            selected = reranked[:_TOP_K]

        ordered = [
            dict(item, rerank_score=float(-index)) for index, item in enumerate(selected)
        ]
        prepared = await _prepare_arm(query=question, ranked=ordered, units=units)
        answer = await meter.call(
            client,
            f"{scope}/{query_id}/{arm}/answer",
            prepared["messages"],
            dict(generation_config),
        )

        answer_settled = answer.get("event") == "settle"
        answer_finish = answer.get("finish_reason")
        answer_content = (
            answer.get("content", "") if answer_settled and answer_finish == "stop" else ""
        )
        parsed = _decode(answer_content) if answer_settled and answer_finish == "stop" else {}
        valid_json = isinstance(parsed.get("answer"), str) and type(
            parsed.get("unanswerable")
        ) is bool
        if answer_settled:
            prediction = parsed["answer"] if valid_json and not parsed["unanswerable"] else ""
            metrics = answer_metrics(prediction, gold["answers"])
            answer_em = float(metrics["exact_match"])
            answer_f1 = float(metrics["token_f1"])
        else:
            answer_em = None
            answer_f1 = None

        document_ids = [
            chunks_by_id[chunk_id]["document_id"]
            for chunk_id in prepared["admitted_chunk_ids"]
        ]
        evidence = evidence_metrics(
            [gold["documents"]], list(dict.fromkeys(document_ids))
        )

        answer_prompt, answer_completion = _usage_tokens(answer)
        selector_prompt, selector_completion = _usage_tokens(selector_receipt)
        usage_complete = (
            answer_prompt is not None
            and answer_completion is not None
            and selector_prompt is not None
            and selector_completion is not None
        )
        prompt_tokens = (
            answer_prompt + selector_prompt if usage_complete else None
        )
        completion_tokens = (
            answer_completion + selector_completion if usage_complete else None
        )
        known_prompt_parts = []
        known_completion_parts = []
        if answer_prompt is not None and answer_completion is not None:
            known_prompt_parts.append(answer_prompt)
            known_completion_parts.append(answer_completion)
        if extra_llm and selector_prompt is not None and selector_completion is not None:
            known_prompt_parts.append(selector_prompt)
            known_completion_parts.append(selector_completion)
        known_prompt_tokens = sum(known_prompt_parts) if known_prompt_parts else None
        known_completion_tokens = (
            sum(known_completion_parts) if known_completion_parts else None
        )
        if usage_complete:
            usage_status = "COMPLETE"
        elif known_prompt_tokens is not None or known_completion_tokens is not None:
            usage_status = "PARTIAL"
        else:
            usage_status = "UNAVAILABLE"

        selector_settled = selector_receipt is None or selector_receipt.get("event") == "settle"
        if not answer_settled:
            row_status = "MISSING_ANSWER"
        elif not selector_settled:
            row_status = "ANSWER_ONLY_SELECTOR_ERROR"
        else:
            row_status = "OK"

        answer_cost = Decimal(answer.get("total_charge_cny", answer["cost_cny"]))
        selector_cost = (
            Decimal(selector_receipt.get("total_charge_cny", selector_receipt["cost_cny"]))
            if selector_receipt is not None
            else Decimal(0)
        )
        total_cost = answer_cost + selector_cost
        answer_latency = answer.get("total_latency_ms", answer.get("latency_ms"))
        selector_latency = (
            selector_receipt.get("total_latency_ms", selector_receipt.get("latency_ms"))
            if selector_receipt is not None
            else None
        )
        total_latency = (
            round(
                float(answer_latency)
                + (float(selector_latency) if selector_latency is not None else 0.0),
                2,
            )
            if answer_latency is not None
            else None
        )

        rows.append(
            {
                "arm": arm,
                "query_id": query_id,
                "group_id": candidate["group_id"],
                "features": features,
                "route_policy": route_policy,
                "route_decision": extra_llm,
                "extra_llm": extra_llm,
                "selector_valid": selector_valid,
                "status": row_status,
                "valid_json": valid_json,
                "truncated": answer_finish == "length",
                "answer_em": answer_em,
                "answer_f1": answer_f1,
                "visible_evidence_recall": float(evidence["best_evidence_recall"]),
                "complete_evidence_coverage": float(evidence["complete_evidence_set"]),
                "latency_ms": total_latency,
                "answer_latency_ms": answer_latency,
                "selector_latency_ms": selector_latency,
                "cost_cny": str(total_cost),
                "answer_cost_cny": str(answer_cost),
                "selector_cost_cny": str(selector_cost),
                "answer_status": answer.get("status") or answer.get("event"),
                "selector_status": (
                    selector_receipt.get("status") or selector_receipt.get("event")
                    if selector_receipt is not None
                    else None
                ),
                "answer_attempt_count": int(answer.get("attempt_count", 1)),
                "selector_attempt_count": (
                    int(selector_receipt.get("attempt_count", 1))
                    if selector_receipt is not None
                    else 0
                ),
                "answer_finish_reason": answer_finish,
                "selector_finish_reason": (
                    selector_receipt.get("finish_reason")
                    if selector_receipt is not None
                    else None
                ),
                "answer_prompt_tokens": answer_prompt,
                "answer_completion_tokens": answer_completion,
                "selector_prompt_tokens": selector_prompt,
                "selector_completion_tokens": selector_completion,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "known_prompt_tokens": known_prompt_tokens,
                "known_completion_tokens": known_completion_tokens,
                "usage_status": usage_status,
                "usage_complete": usage_complete,
            }
        )
    return rows


async def _run_cases(
    cases: Sequence[Mapping[str, Any]],
    *,
    client: httpx.AsyncClient,
    meter: P1Meter,
    scope: str,
    routes: Mapping[str, Mapping[str, bool]],
    sources: Mapping[str, Mapping[str, Any]],
    scoring: Mapping[str, Mapping[str, Any]],
    generation_config: Mapping[str, Any],
    selector_config: Mapping[str, Any],
    concurrency: int,
    phase: str,
    output_dir: Path,
    build_sha: str,
) -> list[dict[str, Any]]:
    ordered_query_ids = [case["query_id"] for case in cases]
    planned_keys = [
        (query_id, arm) for query_id in ordered_query_ids for arm in ARMS
    ]
    planned_key_set = set(planned_keys)
    partial_path = output_dir / f"{phase}_partial_scores.jsonl"
    completed_rows: dict[tuple[str, str], dict[str, Any]] = {}
    if partial_path.exists():
        for row in _read_jsonl(partial_path):
            key = (row.get("query_id"), row.get("arm"))
            if key in planned_key_set and key not in completed_rows:
                completed_rows[key] = row

    def durable_rows() -> list[dict[str, Any]]:
        return [completed_rows[key] for key in planned_keys if key in completed_rows]

    def write_progress() -> None:
        rows_now = durable_rows()
        completed_cases = sum(
            all((query_id, arm) in completed_rows for arm in ARMS)
            for query_id in ordered_query_ids
        )
        outstanding = sum(meter.outstanding.values(), Decimal(0))
        known_prompt = sum(
            int(row["known_prompt_tokens"])
            for row in rows_now
            if row.get("known_prompt_tokens") is not None
        )
        known_completion = sum(
            int(row["known_completion_tokens"])
            for row in rows_now
            if row.get("known_completion_tokens") is not None
        )
        _write_json(
            output_dir / "progress.json",
            {
                "phase": phase,
                "build_sha": build_sha,
                "completed_cases": completed_cases,
                "planned_cases": len(cases),
                "completed_arm_rows": len(rows_now),
                "planned_arm_rows": len(planned_keys),
                "durable_result_path": partial_path.name,
                "finalized_cost_cny": str(meter.spent),
                "occupied_cost_cny": str(meter.spent + outstanding),
                "confirmed_usage_cost_cny": str(meter.spent - meter.locked),
                "locked_unconfirmed_cost_cny": str(meter.locked),
                "known_prompt_tokens": known_prompt,
                "known_completion_tokens": known_completion,
                "ceiling_cny": str(meter.ceiling),
            },
        )

    total = len(cases)
    for offset in range(0, total, concurrency):
        batch = cases[offset : offset + concurrency]
        tasks = [
            asyncio.create_task(
                _execute_case(
                    client=client,
                    meter=meter,
                    candidate=case,
                    source=sources[case["query_id"]],
                    gold=scoring[case["query_id"]],
                    routes=routes,
                    scope=scope,
                    generation_config=generation_config,
                    selector_config=selector_config,
                )
            )
            for case in batch
        ]
        first_error: Exception | None = None
        for future in asyncio.as_completed(tasks):
            try:
                outcome = await future
            except Exception as exc:
                if first_error is None:
                    first_error = exc
                continue
            for row in outcome:
                completed_rows[(row["query_id"], row["arm"])] = row
            _write_jsonl(partial_path, durable_rows())
            write_progress()
        if first_error is not None:
            _write_jsonl(partial_path, durable_rows())
            write_progress()
            raise first_error
    final_rows = durable_rows()
    if len(final_rows) != len(planned_keys):
        missing = set(planned_keys) - set(completed_rows)
        raise RuntimeError(
            f"{phase} finished with {len(missing)} missing (query_id, arm) result rows"
        )
    write_progress()
    return final_rows


def _ledger_totals(path: Path) -> dict[str, Any]:
    events = _read_jsonl(path)
    reserve = [row for row in events if row.get("event") == "reserve"]
    settled = [row for row in events if row.get("event") == "settle"]
    locked = [row for row in events if row.get("event") == "locked_no_retry"]
    terminal_keys = {
        row.get("key") for row in events if row.get("event") in {"settle", "locked_no_retry"}
    }
    pending = [
        row
        for row in reserve
        if row.get("key") not in terminal_keys
    ]
    settled_cost = sum((Decimal(row["cost_cny"]) for row in settled), Decimal(0))
    locked_cost = sum((Decimal(row["cost_cny"]) for row in locked), Decimal(0))
    pending_cost = sum(
        (Decimal(row.get("amount", "0")) for row in pending), Decimal(0)
    )
    return {
        "reserve_events": len(reserve),
        "settle_events": len(settled),
        "locked_events": len(locked),
        "pending_reserve_events": len(pending),
        "pending_reserved_cny": str(pending_cost),
        "confirmed_usage_cost_cny": str(settled_cost),
        "locked_unconfirmed_cost_cny": str(locked_cost),
        "total_occupied_cny": str(settled_cost + locked_cost),
    }


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _nearest_rank(values: Sequence[float], quantile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(quantile * len(ordered)) - 1)
    return ordered[index]


def _cluster_mean_ci(
    records: Sequence[Mapping[str, Any]],
    key: str,
    *,
    samples: int,
    seed: int,
) -> list[float] | None:
    grouped: dict[str, list[float]] = defaultdict(list)
    for row in records:
        value = row.get(key)
        grouped[row["group_id"]].append(0.0 if value is None else float(value))
    if not grouped:
        return None
    group_ids = sorted(grouped)
    summaries = [
        (sum(grouped[group_id]), len(grouped[group_id])) for group_id in group_ids
    ]
    generator = random.Random(seed)
    draws: list[float] = []
    for _ in range(samples):
        total = 0.0
        count = 0
        for _ in range(len(summaries)):
            group_sum, group_count = summaries[generator.randrange(len(summaries))]
            total += group_sum
            count += group_count
        draws.append(total / count)
    draws.sort()
    return [
        draws[math.ceil(0.025 * samples) - 1],
        draws[math.ceil(0.975 * samples) - 1],
    ]


def _arm_metrics(
    arm: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    samples: int,
    seed: int,
) -> dict[str, Any]:
    chosen = [row for row in rows if row["arm"] == arm]
    count = len(chosen)
    if not count:
        return {"cases": 0}
    f1_values = [row.get("answer_f1") for row in chosen]
    em_values = [row.get("answer_em") for row in chosen]
    available_f1 = [float(value) for value in f1_values if value is not None]
    available_em = [float(value) for value in em_values if value is not None]
    f1_macro = sum(available_f1) / count
    em_macro = sum(available_em) / count
    latencies = [float(row["latency_ms"]) for row in chosen if row.get("latency_ms") is not None]
    costs = [Decimal(row["cost_cny"]) for row in chosen]
    total_cost = sum(costs, Decimal(0))
    evidence_recall = [
        float(row["visible_evidence_recall"])
        for row in chosen
        if row.get("visible_evidence_recall") is not None
    ]
    evidence_coverage = [
        float(row["complete_evidence_coverage"])
        for row in chosen
        if row.get("complete_evidence_coverage") is not None
    ]
    truncations = sum(row.get("answer_finish_reason") == "length" for row in chosen)
    fallbacks = sum(row.get("selector_valid") is False for row in chosen)
    answer_unknown_usage = sum(
        row.get("answer_prompt_tokens") is None for row in chosen
    )
    selector_unknown_usage = sum(
        bool(row.get("extra_llm")) and row.get("selector_prompt_tokens") is None
        for row in chosen
    )
    total_attempts = sum(
        int(row.get("answer_attempt_count", 0))
        + int(row.get("selector_attempt_count", 0))
        for row in chosen
    )
    rows_with_retries = sum(
        int(row.get("answer_attempt_count", 0)) > 1
        or int(row.get("selector_attempt_count", 0)) > 1
        for row in chosen
    )
    statuses = Counter(str(row.get("status")) for row in chosen)
    return {
        "cases": count,
        "available_answers": len(available_f1),
        "missing_answers": count - len(available_f1),
        "answer_em": em_macro,
        "answer_f1": f1_macro,
        "answer_em_answered": _mean(available_em),
        "answer_f1_answered": _mean(available_f1),
        "answer_em_grouped_bootstrap_ci_95": _cluster_mean_ci(
            chosen, "answer_em", samples=samples, seed=seed
        ),
        "answer_f1_grouped_bootstrap_ci_95": _cluster_mean_ci(
            chosen, "answer_f1", samples=samples, seed=seed
        ),
        "valid_json_rate": sum(bool(row.get("valid_json")) for row in chosen) / count,
        "visible_evidence_recall": _mean(evidence_recall),
        "complete_evidence_coverage": _mean(evidence_coverage),
        "extra_llm_call_share": sum(bool(row.get("extra_llm")) for row in chosen) / count,
        "truncated_responses": truncations,
        "selector_fallbacks": fallbacks,
        "p50_latency_ms": _nearest_rank(latencies, 0.50),
        "p95_latency_ms": _nearest_rank(latencies, 0.95),
        "mean_latency_ms": _mean(latencies),
        "total_cost_cny": str(total_cost),
        "cost_per_item_cny": str(total_cost / Decimal(count)),
        "answer_prompt_tokens": sum(
            int(row["answer_prompt_tokens"])
            for row in chosen
            if row.get("answer_prompt_tokens") is not None
        ),
        "answer_completion_tokens": sum(
            int(row["answer_completion_tokens"])
            for row in chosen
            if row.get("answer_completion_tokens") is not None
        ),
        "selector_prompt_tokens": sum(
            int(row["selector_prompt_tokens"])
            for row in chosen
            if row.get("selector_prompt_tokens") is not None
        ),
        "selector_completion_tokens": sum(
            int(row["selector_completion_tokens"])
            for row in chosen
            if row.get("selector_completion_tokens") is not None
        ),
        "known_prompt_tokens": sum(
            int(row["known_prompt_tokens"])
            for row in chosen
            if row.get("known_prompt_tokens") is not None
        ),
        "known_completion_tokens": sum(
            int(row["known_completion_tokens"])
            for row in chosen
            if row.get("known_completion_tokens") is not None
        ),
        "usage_complete_cases": sum(
            row.get("usage_status", "COMPLETE" if row.get("usage_complete") else None)
            == "COMPLETE"
            for row in chosen
        ),
        "usage_partial_cases": sum(
            row.get("usage_status") == "PARTIAL" for row in chosen
        ),
        "usage_unavailable_cases": sum(
            row.get("usage_status") == "UNAVAILABLE" for row in chosen
        ),
        "total_physical_attempts": total_attempts,
        "rows_with_retries": rows_with_retries,
        "unknown_answer_usage_cases": answer_unknown_usage,
        "unknown_selector_usage_calls": selector_unknown_usage,
        "status_counts": dict(sorted(statuses.items())),
    }


def _compare_arms(
    rows: Sequence[Mapping[str, Any]],
    baseline: str,
    treatment: str,
    *,
    samples: int,
    seed: int,
) -> dict[str, Any]:
    lookup = {(row["query_id"], row["arm"]): row for row in rows}
    query_ids = sorted({row["query_id"] for row in rows})
    pairs: list[tuple[str, float, float, float, float]] = []
    for query_id in query_ids:
        left = lookup.get((query_id, baseline))
        right = lookup.get((query_id, treatment))
        if left is None or right is None:
            continue
        baseline_f1 = 0.0 if left.get("answer_f1") is None else float(left["answer_f1"])
        treatment_f1 = 0.0 if right.get("answer_f1") is None else float(right["answer_f1"])
        baseline_em = 0.0 if left.get("answer_em") is None else float(left["answer_em"])
        treatment_em = 0.0 if right.get("answer_em") is None else float(right["answer_em"])
        pairs.append(
            (
                right["group_id"],
                treatment_f1 - baseline_f1,
                treatment_em - baseline_em,
                baseline_f1,
                treatment_f1,
            )
        )
    if not pairs:
        return {"comparison": f"{treatment} - {baseline}", "paired_cases": 0}

    f1_deltas = [pair[1] for pair in pairs]
    em_deltas = [pair[2] for pair in pairs]
    tolerance = 1e-12
    wins = sum(delta > tolerance for delta in f1_deltas)
    losses = sum(delta < -tolerance for delta in f1_deltas)
    ties = len(f1_deltas) - wins - losses
    em_wins = sum(delta > tolerance for delta in em_deltas)
    em_losses = sum(delta < -tolerance for delta in em_deltas)
    em_ties = len(em_deltas) - em_wins - em_losses

    grouped: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for group_id, delta_f1, delta_em, _, _ in pairs:
        grouped[group_id].append((delta_f1, delta_em))
    group_ids = sorted(grouped)
    summaries = [
        (
            sum(item[0] for item in grouped[group_id]),
            sum(item[1] for item in grouped[group_id]),
            len(grouped[group_id]),
        )
        for group_id in group_ids
    ]
    generator = random.Random(seed)
    f1_draws: list[float] = []
    em_draws: list[float] = []
    for _ in range(samples):
        sum_f1 = 0.0
        sum_em = 0.0
        count = 0
        for _ in range(len(summaries)):
            group_f1, group_em, group_count = summaries[generator.randrange(len(summaries))]
            sum_f1 += group_f1
            sum_em += group_em
            count += group_count
        f1_draws.append(sum_f1 / count)
        em_draws.append(sum_em / count)
    f1_draws.sort()
    em_draws.sort()
    low_index = math.ceil(0.025 * samples) - 1
    high_index = math.ceil(0.975 * samples) - 1
    return {
        "comparison": f"{treatment} - {baseline}",
        "baseline": baseline,
        "treatment": treatment,
        "metric": "answer_f1",
        "delta": _mean(f1_deltas),
        "grouped_bootstrap_ci_95": [f1_draws[low_index], f1_draws[high_index]],
        "wins": wins,
        "losses": losses,
        "ties": ties,
        "paired_cases": len(pairs),
        "source_groups": len(summaries),
        "missing_pairs": len(query_ids) - len(pairs),
        "answer_em_delta": _mean(em_deltas),
        "answer_em_grouped_bootstrap_ci_95": [em_draws[low_index], em_draws[high_index]],
        "answer_em_wins": em_wins,
        "answer_em_losses": em_losses,
        "answer_em_ties": em_ties,
        "bootstrap_samples": samples,
        "bootstrap_seed": seed,
    }


def build_pareto(arm_metrics: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    points: list[dict[str, Any]] = []
    for arm in ARMS:
        metrics = arm_metrics.get(arm)
        if not metrics or not metrics.get("cases") or metrics.get("answer_f1") is None:
            continue
        points.append(
            {
                "arm": arm,
                "mean_f1": float(metrics["answer_f1"]),
                "mean_em": float(metrics["answer_em"]),
                "cost_per_item_cny": str(Decimal(metrics["cost_per_item_cny"])),
                "total_cost_cny": str(Decimal(metrics["total_cost_cny"])),
                "p50_latency_ms": metrics.get("p50_latency_ms"),
                "p95_latency_ms": metrics.get("p95_latency_ms"),
                "extra_llm_call_share": metrics.get("extra_llm_call_share"),
                "answer_f1_ci_95": metrics.get("answer_f1_grouped_bootstrap_ci_95"),
                "pareto_optimal": False,
                "dominated_by": [],
            }
        )
    for point in points:
        dominators = []
        point_cost = Decimal(point["cost_per_item_cny"])
        point_f1 = float(point["mean_f1"])
        for other in points:
            if other["arm"] == point["arm"]:
                continue
            other_cost = Decimal(other["cost_per_item_cny"])
            other_f1 = float(other["mean_f1"])
            non_worse = (
                other_cost <= point_cost and other_f1 >= point_f1 - 1e-12
            )
            strictly_better = (
                other_cost < point_cost or other_f1 > point_f1 + 1e-12
            )
            if non_worse and strictly_better:
                dominators.append(other["arm"])
        point["dominated_by"] = sorted(dominators)
        point["pareto_optimal"] = not dominators
    frontier = sorted(
        [point for point in points if point["pareto_optimal"]],
        key=lambda item: (Decimal(item["cost_per_item_cny"]), -float(item["mean_f1"])),
    )
    return {
        "quality_metric": "answer_f1",
        "cost_metric": "cost_per_item_cny",
        "points": points,
        "frontier": frontier,
        "svg": "pareto.svg",
    }


def render_pareto_svg(pareto: Mapping[str, Any]) -> str:
    width, height = 720, 440
    left, right, top, bottom = 78, 28, 52, 72
    plot_width = width - left - right
    plot_height = height - top - bottom
    points = list(pareto.get("points", []))
    frontier_arms = {point["arm"] for point in pareto.get("frontier", [])}
    max_cost = max((float(Decimal(point["cost_per_item_cny"])) for point in points), default=0.0)
    x_max = max_cost * 1.18 if max_cost > 0 else 1.0
    y_min, y_max = 0.0, 1.0

    def x_coord(cost: float) -> float:
        return left + (cost / x_max) * plot_width if x_max else left

    def y_coord(f1: float) -> float:
        return top + (1.0 - (f1 - y_min) / (y_max - y_min)) * plot_height

    elements: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" '
        'aria-label="P1-05 quality versus cost Pareto frontier">',
        "<style>",
        "text{font-family:Arial,Helvetica,sans-serif;fill:#1f2937}",
        ".title{font-size:18px;font-weight:700}",
        ".axis-label{font-size:13px;font-weight:600}",
        ".tick{font-size:11px;fill:#4b5563}",
        ".point-label{font-size:12px;font-weight:600}",
        ".note{font-size:11px;fill:#6b7280}",
        "</style>",
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>',
        '<text class="title" x="24" y="30">P1-05 E4.5: quality-cost Pareto frontier</text>',
    ]

    for step in range(6):
        fraction = step / 5
        y = top + (1 - fraction) * plot_height
        value = y_min + fraction * (y_max - y_min)
        elements.append(
            f'<line x1="{left}" y1="{y:.2f}" x2="{left + plot_width}" y2="{y:.2f}" '
            'stroke="#e5e7eb" stroke-width="1"/>'
        )
        elements.append(
            f'<text class="tick" x="{left - 10}" y="{y + 4:.2f}" text-anchor="end">'
            f"{value:.2f}</text>"
        )
        x = left + fraction * plot_width
        cost_value = fraction * x_max
        elements.append(
            f'<line x1="{x:.2f}" y1="{top}" x2="{x:.2f}" y2="{top + plot_height}" '
            'stroke="#eef2f7" stroke-width="1"/>'
        )
        elements.append(
            f'<text class="tick" x="{x:.2f}" y="{top + plot_height + 18}" text-anchor="middle">'
            f"{cost_value:.5f}</text>"
        )

    elements.extend(
        [
            f'<line x1="{left}" y1="{top + plot_height}" x2="{left + plot_width}" '
            f'y2="{top + plot_height}" stroke="#374151" stroke-width="1.5"/>',
            f'<line x1="{left}" y1="{top}" x2="{left}" y2="{top + plot_height}" '
            'stroke="#374151" stroke-width="1.5"/>',
            f'<text class="axis-label" x="{left + plot_width / 2:.2f}" y="{height - 22}" '
            'text-anchor="middle">Mean cost per case (CNY)</text>',
            f'<text class="axis-label" transform="translate(18,{top + plot_height / 2:.2f}) '
            'rotate(-90)" text-anchor="middle">Mean Answer F1</text>',
        ]
    )

    frontier_points = [
        (x_coord(float(Decimal(point["cost_per_item_cny"]))), y_coord(float(point["mean_f1"])))
        for point in pareto.get("frontier", [])
    ]
    if frontier_points:
        polyline = " ".join(f"{x:.2f},{y:.2f}" for x, y in frontier_points)
        elements.append(
            f'<polyline points="{polyline}" fill="none" stroke="#1d4ed8" '
            'stroke-width="2.4" stroke-linejoin="round"/>'
        )

    for point in points:
        cost = float(Decimal(point["cost_per_item_cny"]))
        f1 = float(point["mean_f1"])
        x, y = x_coord(cost), y_coord(f1)
        optimal = point["arm"] in frontier_arms
        fill = "#1d4ed8" if optimal else "#ffffff"
        stroke = "#1d4ed8" if optimal else "#6b7280"
        radius = 6 if optimal else 5
        elements.append(
            f'<circle cx="{x:.2f}" cy="{y:.2f}" r="{radius}" fill="{fill}" '
            f'stroke="{stroke}" stroke-width="2"/>'
        )
        label = f"{point['arm']} · F1 {f1:.4f} · ¥{cost:.6f}"
        elements.append(
            f'<text class="point-label" x="{x + 9:.2f}" y="{y - 8:.2f}">'
            f"{html.escape(label)}</text>"
        )

    elements.extend(
        [
            f'<text class="note" x="{left}" y="{height - 6}">'
            "Solid line: Pareto frontier · filled points: optimal · hollow points: dominated"
            "</text>",
            "</svg>",
        ]
    )
    return "\n".join(elements) + "\n"


def aggregate_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    samples: int = BOOTSTRAP_SAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, Any]:
    if not rows:
        raise ValueError("cannot aggregate an empty result set")
    arm_metrics = {
        arm: _arm_metrics(arm, rows, samples=samples, seed=seed) for arm in ARMS
    }
    comparisons = {}
    for baseline, treatment in PAIRWISE:
        comparisons[f"{treatment} - {baseline}"] = _compare_arms(
            rows, baseline, treatment, samples=samples, seed=seed
        )
    return {
        "metrics": arm_metrics,
        "paired_comparisons": comparisons,
        "pareto": build_pareto(arm_metrics),
    }


def _verify_manifest(prepared: PreparedRun, *, create: bool) -> dict[str, Any]:
    manifest_path = prepared.output_dir / "manifest.json"
    if manifest_path.exists():
        existing = _read_json(manifest_path)
        if existing != prepared.manifest:
            raise ValueError("existing manifest differs from current inputs or configuration")
        return existing
    if not create:
        raise FileNotFoundError(
            f"manifest not found at {manifest_path}; run the pilot phase first"
        )
    _write_json(manifest_path, prepared.manifest)
    return prepared.manifest


def _validate_pilot_artifact(pilot: Mapping[str, Any], prepared: PreparedRun) -> None:
    if pilot.get("build_sha") != prepared.build_sha:
        raise ValueError("pilot artifact build SHA differs from manifest")
    if pilot.get("pilot_mode") != prepared.pilot_mode:
        raise ValueError("pilot artifact mode differs from manifest")
    if pilot.get("case_ids") != prepared.pilot_case_ids:
        raise ValueError("pilot artifact case IDs differ from the predeclared pilot")
    if pilot.get("cases") != len(prepared.pilot_case_ids):
        raise ValueError("pilot artifact case count differs from manifest")


def _pilot_projection(
    *,
    pilot_cost: Decimal,
    pilot_cases: int,
    confirmation_cases: int,
    mode: str,
    max_cny: Decimal,
) -> dict[str, Any]:
    average_case_cost = pilot_cost / Decimal(pilot_cases)
    projected_confirmation = average_case_cost * Decimal(confirmation_cases)
    if mode == "confirmation_prefix":
        projected_total = projected_confirmation
    else:
        projected_total = pilot_cost + projected_confirmation
    return {
        "method": "linear_scale_from_10_case_pilot",
        "average_pilot_case_cost_cny": str(average_case_cost),
        "projected_confirmation_cost_cny": str(projected_confirmation),
        "projected_total_cost_cny": str(projected_total),
        "max_cny": str(max_cny),
        "within_budget": projected_total <= max_cny,
        "remaining_budget_after_pilot_cny": str(max_cny - pilot_cost),
        "projected_budget_after_confirmation_cny": str(max_cny - projected_total),
        "pilot_counted_once_in_confirmation": mode == "confirmation_prefix",
    }


def _new_meter(
    ledger_stream: Any,
    previous_rows: Sequence[Mapping[str, Any]],
    prepared: PreparedRun,
    *,
    retry_delays: Sequence[float],
    sleep: Any,
) -> P1Meter:
    meter = P1Meter(
        ledger_stream,
        previous_rows,
        ceiling=prepared.max_cny,
        retry_delays=retry_delays,
        sleep=sleep,
    )
    if meter.spent > prepared.max_cny:
        raise RuntimeError(
            f"existing ledger occupied {meter.spent} CNY above ceiling {prepared.max_cny}"
        )
    return meter


async def run_pilot(
    prepared: PreparedRun,
    client: httpx.AsyncClient,
    *,
    retry_delays: Sequence[float] = RETRY_DELAYS,
    sleep: Any = asyncio.sleep,
) -> dict[str, Any]:
    _verify_manifest(prepared, create=True)
    pilot_path = prepared.output_dir / "pilot.json"
    if pilot_path.exists():
        pilot = _read_json(pilot_path)
        _validate_pilot_artifact(pilot, prepared)
        return pilot

    prepared.output_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = prepared.output_dir / "ledger.jsonl"
    previous = _read_jsonl(ledger_path)
    with ledger_path.open("a", encoding="utf-8") as stream:
        meter = _new_meter(
            stream, previous, prepared, retry_delays=retry_delays, sleep=sleep
        )
        rows = await _run_cases(
            prepared.pilot_candidates.candidates,
            client=client,
            meter=meter,
            scope=prepared.pilot_candidates.scope,
            routes=prepared.pilot_routes.decisions,
            sources=prepared.pilot_sources,
            scoring=prepared.pilot_scoring,
            generation_config=prepared.generation_config,
            selector_config=prepared.selector_config,
            concurrency=prepared.concurrency,
            phase="pilot",
            output_dir=prepared.output_dir,
            build_sha=prepared.build_sha,
        )
        pilot_cost = sum((Decimal(row["cost_cny"]) for row in rows), Decimal(0))
        ledger_after = _ledger_totals(ledger_path)
        ledger_total = Decimal(ledger_after["total_occupied_cny"])
        if pilot_cost != ledger_total or meter.spent != ledger_total:
            raise RuntimeError(
                "pilot row costs do not reconcile with the durable ledger: "
                f"rows={pilot_cost}, ledger={ledger_total}, meter={meter.spent}"
            )

    aggregate = aggregate_rows(rows)
    projection = _pilot_projection(
        pilot_cost=pilot_cost,
        pilot_cases=len(prepared.pilot_case_ids),
        confirmation_cases=len(prepared.confirmation_case_ids),
        mode=prepared.pilot_mode,
        max_cny=prepared.max_cny,
    )
    pilot = {
        "schema": "p1-05-e45-pilot-v1",
        "status": "SUCCEEDED" if projection["within_budget"] else "PROJECTED_OVER_BUDGET",
        "experiment": EXPERIMENT,
        "build_sha": prepared.build_sha,
        "scope": prepared.candidates.scope,
        "pilot_mode": prepared.pilot_mode,
        "concurrency": prepared.concurrency,
        "timeout_seconds": prepared.timeout_seconds,
        "cases": len(prepared.pilot_case_ids),
        "case_ids": list(prepared.pilot_case_ids),
        "cost_cny": str(pilot_cost),
        "ledger_after_pilot": ledger_after,
        **projection,
        "metrics": aggregate["metrics"],
        "paid_api_calls": ledger_after["reserve_events"],
        "partial_results": "pilot_partial_scores.jsonl",
    }
    _write_jsonl(prepared.output_dir / "pilot_scores.jsonl", rows)
    _write_json(pilot_path, pilot)
    return pilot


def _validate_confirmation_rows(
    rows: Sequence[Mapping[str, Any]], prepared: PreparedRun
) -> None:
    expected = {
        (query_id, arm)
        for query_id in prepared.confirmation_case_ids
        for arm in ARMS
    }
    actual = {(row["query_id"], row["arm"]) for row in rows}
    if len(rows) != len(expected) or actual != expected:
        raise ValueError(
            "confirmation rows must cover each query_id and arm exactly once: "
            f"rows={len(rows)}, expected={len(expected)}"
        )
    for row in rows:
        query_id = row["query_id"]
        if row["group_id"] != prepared.candidates.groups[query_id]:
            raise ValueError(f"group_id drift for {query_id}")


def _build_summary(
    *,
    prepared: PreparedRun,
    rows: Sequence[Mapping[str, Any]],
    pilot: Mapping[str, Any],
    ledger: Mapping[str, Any],
) -> dict[str, Any]:
    _validate_confirmation_rows(rows, prepared)
    aggregate = aggregate_rows(rows)
    confirmation_cost = sum((Decimal(row["cost_cny"]) for row in rows), Decimal(0))
    pilot_cost = Decimal(pilot["cost_cny"])
    known_prompt_tokens = sum(
        int(row["known_prompt_tokens"])
        for row in rows
        if row.get("known_prompt_tokens") is not None
    )
    known_completion_tokens = sum(
        int(row["known_completion_tokens"])
        for row in rows
        if row.get("known_completion_tokens") is not None
    )
    usage_complete_rows = sum(
        row.get("usage_status") == "COMPLETE"
        or (row.get("usage_status") is None and bool(row.get("usage_complete")))
        for row in rows
    )
    usage_partial_rows = sum(row.get("usage_status") == "PARTIAL" for row in rows)
    usage_unavailable_rows = sum(
        row.get("usage_status") == "UNAVAILABLE" for row in rows
    )
    ledger_total = Decimal(ledger["total_occupied_cny"])
    counted_once = prepared.pilot_mode == "confirmation_prefix"
    expected_ledger = confirmation_cost if counted_once else pilot_cost + confirmation_cost
    if ledger_total != expected_ledger:
        raise RuntimeError(
            "result costs do not reconcile with the durable ledger: "
            f"ledger={ledger_total}, confirmation_rows={confirmation_cost}, "
            f"pilot={pilot_cost}, mode={prepared.pilot_mode}"
        )
    return {
        "schema": SUMMARY_SCHEMA,
        "status": "SUCCEEDED",
        "experiment": EXPERIMENT,
        "build_sha": prepared.build_sha,
        "scope": prepared.candidates.scope,
        "cases": len(prepared.confirmation_case_ids),
        "groups": prepared.manifest["groups"],
        "arms": list(ARMS),
        "concurrency": prepared.concurrency,
        "timeout_seconds": prepared.timeout_seconds,
        "model": prepared.generation_config,
        "selector": prepared.selector_config,
        "max_cny": str(prepared.max_cny),
        "pilot": dict(pilot),
        "bootstrap": {
            "method": "support_overlap_group_cluster_bootstrap_percentile",
            "samples": BOOTSTRAP_SAMPLES,
            "seed": BOOTSTRAP_SEED,
        },
        "metrics": aggregate["metrics"],
        "paired_comparisons": aggregate["paired_comparisons"],
        "pareto": aggregate["pareto"],
        "cost": {
            **ledger,
            "pilot_cost_cny": str(pilot_cost),
            "confirmation_rows_cost_cny": str(confirmation_cost),
            "pilot_counted_once_in_confirmation": counted_once,
            "known_prompt_tokens": known_prompt_tokens,
            "known_completion_tokens": known_completion_tokens,
            "usage_complete_rows": usage_complete_rows,
            "usage_partial_rows": usage_partial_rows,
            "usage_unavailable_rows": usage_unavailable_rows,
            "reconciliation_matches": True,
        },
        "artifacts": {
            "manifest": "manifest.json",
            "ledger": "ledger.jsonl",
            "pilot": "pilot.json",
            "pilot_partial_scores": "pilot_partial_scores.jsonl",
            "pilot_scores": "pilot_scores.jsonl",
            "confirmation_partial_scores": "confirmation_partial_scores.jsonl",
            "scores": "scores.jsonl",
            "summary": "summary.json",
            "pareto_data": "pareto.json",
            "pareto_svg": "pareto.svg",
        },
    }


def _write_analysis(prepared: PreparedRun, summary: Mapping[str, Any]) -> None:
    pareto = summary["pareto"]
    _write_json(prepared.output_dir / "pareto.json", pareto)
    (prepared.output_dir / "pareto.svg").write_text(
        render_pareto_svg(pareto), encoding="utf-8"
    )
    _write_json(prepared.output_dir / "summary.json", summary)


async def run_formal(
    prepared: PreparedRun,
    client: httpx.AsyncClient,
    *,
    retry_delays: Sequence[float] = RETRY_DELAYS,
    sleep: Any = asyncio.sleep,
) -> dict[str, Any]:
    _verify_manifest(prepared, create=False)
    pilot_path = prepared.output_dir / "pilot.json"
    if not pilot_path.exists():
        raise FileNotFoundError("pilot.json is required before the formal confirmation run")
    pilot = _read_json(pilot_path)
    _validate_pilot_artifact(pilot, prepared)
    if pilot.get("within_budget") is not True:
        raise RuntimeError(
            "10-case pilot projected cost exceeds the configured ceiling; refusing formal dispatch"
        )
    summary_path = prepared.output_dir / "summary.json"
    if summary_path.exists():
        existing = _read_json(summary_path)
        if existing.get("status") == "SUCCEEDED":
            return existing
        raise RuntimeError("existing summary.json is not a completed SUCCEEDED run")

    ledger_path = prepared.output_dir / "ledger.jsonl"
    previous = _read_jsonl(ledger_path)
    with ledger_path.open("a", encoding="utf-8") as stream:
        meter = _new_meter(
            stream, previous, prepared, retry_delays=retry_delays, sleep=sleep
        )
        rows = await _run_cases(
            prepared.candidates.candidates,
            client=client,
            meter=meter,
            scope=prepared.candidates.scope,
            routes=prepared.routes.decisions,
            sources=prepared.confirmation_sources,
            scoring=prepared.confirmation_scoring,
            generation_config=prepared.generation_config,
            selector_config=prepared.selector_config,
            concurrency=prepared.concurrency,
            phase="confirmation",
            output_dir=prepared.output_dir,
            build_sha=prepared.build_sha,
        )
        ledger_after = _ledger_totals(ledger_path)
        if Decimal(ledger_after["total_occupied_cny"]) != meter.spent:
            raise RuntimeError("ledger totals disagree with in-memory meter state")

    summary = _build_summary(
        prepared=prepared, rows=rows, pilot=pilot, ledger=ledger_after
    )
    _write_jsonl(prepared.output_dir / "scores.jsonl", rows)
    _write_analysis(prepared, summary)
    return summary


def run_analysis(prepared: PreparedRun) -> dict[str, Any]:
    _verify_manifest(prepared, create=False)
    pilot_path = prepared.output_dir / "pilot.json"
    if not pilot_path.exists():
        raise FileNotFoundError("pilot.json is required for analysis")
    pilot = _read_json(pilot_path)
    _validate_pilot_artifact(pilot, prepared)
    scores_path = prepared.output_dir / "scores.jsonl"
    if not scores_path.exists():
        raise FileNotFoundError("scores.jsonl is required for analysis")
    rows = _read_jsonl(scores_path)
    ledger_path = prepared.output_dir / "ledger.jsonl"
    if not ledger_path.exists():
        raise FileNotFoundError("ledger.jsonl is required for analysis")
    ledger = _ledger_totals(ledger_path)
    summary = _build_summary(
        prepared=prepared, rows=rows, pilot=pilot, ledger=ledger
    )
    _write_analysis(prepared, summary)
    return summary


def _build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--phase",
        choices=("preflight", "pilot", "formal", "all", "analyze"),
        default="pilot",
        help="Execution phase. Paid calls happen only in pilot/formal/all.",
    )
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--routes", type=Path, required=True)
    parser.add_argument("--raw-data", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--rankings-provenance", type=Path)
    parser.add_argument("--pilot-candidates", type=Path)
    parser.add_argument("--pilot-routes", type=Path)
    parser.add_argument("--max-cny", default=str(DEFAULT_MAX_CNY))
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    parser.add_argument("--timeout-seconds", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    return parser


async def amain(
    argv: Sequence[str] | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    args = _build_argument_parser().parse_args(argv)
    if not math.isfinite(args.timeout_seconds) or args.timeout_seconds <= 0:
        raise ValueError("--timeout-seconds must be positive and finite")
    prepared = load_prepared_run(
        candidates_path=args.candidates,
        routes_path=args.routes,
        raw_data_path=args.raw_data,
        output_dir=args.output_dir,
        rankings_provenance_path=args.rankings_provenance,
        pilot_candidates_path=args.pilot_candidates,
        pilot_routes_path=args.pilot_routes,
        max_cny=args.max_cny,
        concurrency=args.concurrency,
        timeout_seconds=args.timeout_seconds,
    )
    if args.phase == "preflight":
        return preflight_summary(prepared)
    if args.phase == "analyze":
        return run_analysis(prepared)

    owned_client = client is None
    if owned_client:
        env = _env()
        base_url = env["AGENTHUB_RAG_BASE_URL"]
        if not _is_verified_aliyun_beijing_openai_endpoint(base_url):
            raise ValueError("P1-05 requires the configured Bailian Beijing endpoint")
        client = httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            timeout=args.timeout_seconds,
            follow_redirects=False,
            transport=httpx.AsyncHTTPTransport(retries=0),
            headers={"Authorization": "Bearer " + env["AGENTHUB_RAG_API_KEY"]},
        )
    try:
        if args.phase in {"pilot", "all"}:
            pilot = await run_pilot(prepared, client)
            if not pilot["within_budget"]:
                if args.phase == "all":
                    raise RuntimeError(
                        "10-case pilot projected cost exceeds the configured ceiling; "
                        "formal dispatch refused"
                    )
                return pilot
            if args.phase == "pilot":
                return pilot
        if args.phase in {"formal", "all"}:
            return await run_formal(prepared, client)
        raise AssertionError("unreachable phase")
    finally:
        if owned_client and client is not None:
            await client.aclose()


def main() -> None:
    summary = asyncio.run(amain())
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if summary.get("status") == "PROJECTED_OVER_BUDGET":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
