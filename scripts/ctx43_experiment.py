"""Native paired PostgreSQL publication for ctx43–ctx50. No provider or paper I/O on import.

The caller owns the outer transaction, private reviewed packet, spend controls
and explicit driver. Use an isolated worker pool: a generic prefix worker cannot
reconstruct the private task or score its effect.
"""

from __future__ import annotations

import json
from collections import Counter
from copy import deepcopy
from inspect import signature
from pathlib import Path
from re import fullmatch
from typing import Literal
from uuid import UUID

from scripts.ctx43_cases import validate_cases
from scripts.ctx43_gateway import MODEL
from scripts.ctx43_panel import development
from scripts.ctx43_protocol import ARMS, METHOD, allocate, prefix, preflight
from scripts.ctx43_trial import RESERVE
from scripts.ctx43_wire import prepare
from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.frozen import verified_agent_spec
from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.evaluation.datasets import (
    EvaluationDatasetService,
    dataset_content_hash,
    validate_dataset_items,
)
from packages.evaluation.datasets.families import normalized_identity
from packages.evaluation.experiments import ExperimentService
from packages.evaluation.history.holdout import (
    FORMAL_HOLDOUT_RELEASE_CYCLE,
    EvaluationHoldoutBudget,
)
from packages.evaluation.models import (
    EvaluationDatasetItem,
    EvaluationDatasetVersion,
    EvaluationExperiment,
    EvaluationExperimentCaseResult,
    EvaluationExperimentRun,
    EvaluationExperimentVariant,
)
from packages.evaluation.paired_order import PAIRED_WAVES_V1, REPETITIONS, order_slots
from packages.evaluation.policy.policy import policy_version_hash
from packages.evaluation.policy.service import EvaluationPolicyService
from packages.evaluation.reproducibility import case_execution_key
from packages.evaluation.runner import ExperimentRunner
from packages.model_gateway.contracts import ModelRequest
from packages.model_gateway.errors import ModelGatewayError
from packages.model_gateway.provider_policy import resolve_options, sampling_options
from packages.model_gateway.repositories import ProviderRoute
from scripts import ctx43_protocol as protocol
from scripts.eval41_experiment import _publication, _verify_exposure

_SOURCE = "ctx43"
_EVIDENCE = "ctx44-evidence-v1"
_LINKED = "ctx45-evidence-v1"
_RESOLVED = "ctx46-evidence-v1"
_ADAPTIVE = "ctx47-evidence-v1"
_COMPOSED = "ctx48-evidence-v1"
_PATHWISE = "ctx49-evidence-v1"
_FACTS = "ctx50-evidence-v1"
_Evidence = bool | Literal["ctx45", "ctx46", "ctx47", "ctx48", "ctx49", "ctx50"]
_SUPPLEMENT = "ctx43-wide-supplement-v1"
_DOMAINS = ("education", "ledger", "memory", "refund", "research")
_LABELS = ("baseline", "candidate")
_PURPOSE = {"DEV": "DEVELOPMENT", "HOLDOUT": "HOLDOUT_VALIDATION"}
_SANDBOX = {"mode": "SANDBOX", "effect_allowlist": ["READ", "WRITE"]}
_ROW = (
    "case_key",
    "category",
    "ordinal",
    "split",
    "input",
    "expected",
    "source_provenance",
    "tags",
)


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def _hash(value) -> bool:
    return type(value) is str and fullmatch("[0-9a-f]{64}", value) is not None


def _identities(case: dict) -> tuple[str, str]:
    family = digest(normalized_identity(case["family"]))
    history = [[e["kind"], normalized_identity(e["text"])] for e in case["events"]]
    return family, digest(history)


def _evidence_protocol(evidence=True):
    if evidence == "ctx50":
        from scripts import ctx50_protocol

        return ctx50_protocol
    if evidence == "ctx49":
        from scripts import ctx49_protocol

        return ctx49_protocol
    if evidence == "ctx48":
        from scripts import ctx48_protocol

        return ctx48_protocol
    if evidence == "ctx47":
        from scripts import ctx47_protocol

        return ctx47_protocol
    if evidence == "ctx46":
        from scripts import ctx46_protocol

        return ctx46_protocol
    if evidence == "ctx45":
        from scripts import ctx45_protocol

        return ctx45_protocol

    from scripts import ctx44_protocol

    return ctx44_protocol


def _resolved_prompts(evidence="ctx46"):
    from scripts.ctx43_trial import PROMPT

    _require(evidence in ("ctx46", "ctx47", "ctx48", "ctx49", "ctx50"), "Unexpected resolved study")
    module = _evidence_protocol(evidence)
    if evidence == "ctx48":
        from scripts.ctx48_reasoning import PROMPT as proposed

        baseline = _resolved_prompts("ctx47")["candidate"]
        _require(
            baseline != proposed
            and module.PROMPT == baseline
            and module.CANDIDATE_PROMPT == proposed
            and module.METHOD.get("prompt") == digest(baseline)
            and module.METHOD.get("candidate_prompt") == digest(proposed),
            "Invalid ctx48 method prompt binding",
        )
        return dict(baseline=baseline, candidate=proposed)
    if evidence in ("ctx47", "ctx49", "ctx50"):
        from scripts.ctx48_ablation import STRICT_PROMPT

        shared = (
            STRICT_PROMPT if evidence in ("ctx49", "ctx50") else _resolved_prompts()["candidate"]
        )
        _require(
            module.PROMPT == getattr(module, "CANDIDATE_PROMPT", None) == shared
            and module.METHOD.get("prompt") == digest(shared)
            and module.METHOD.get("candidate_prompt") == digest(shared),
            "Invalid ctx47 method prompt binding",
        )
        return dict.fromkeys(_LABELS, shared)

    candidate = getattr(module, "CANDIDATE_PROMPT", None)
    _require(
        module.PROMPT == PROMPT
        and type(candidate) is str
        and candidate.strip()
        and candidate != PROMPT
        and module.METHOD.get("prompt") == digest(PROMPT)
        and module.METHOD.get("candidate_prompt") == digest(candidate),
        "Invalid ctx46 method prompt binding",
    )
    return {"baseline": PROMPT, "candidate": candidate}


def _evidence_prompt(spec, label, evidence=True):
    from scripts.ctx43_trial import PROMPT

    if evidence in ("ctx46", "ctx47", "ctx48", "ctx49", "ctx50"):
        _require(
            label in _LABELS and spec.system_prompt == _resolved_prompts(evidence)[label],
            "Evidence system prompt differs from the frozen arm",
        )
        return

    if evidence == "ctx45":
        module = _evidence_protocol(evidence)
        _require(
            label in _LABELS
            and module.PROMPT == PROMPT
            and module.METHOD.get("prompt") == digest(PROMPT)
            and module.METHOD.get("candidate_prompt") == digest(PROMPT)
            and spec.system_prompt == PROMPT,
            "Evidence system prompt differs from the frozen arm",
        )
        return

    from scripts.ctx44_witness import FOCUS_PROMPT

    method = _evidence_protocol().METHOD
    _require(
        method.get("prompt") == digest(PROMPT)
        and method.get("candidate_prompt") == digest(FOCUS_PROMPT)
        and PROMPT != FOCUS_PROMPT
        and spec.system_prompt == {"baseline": PROMPT, "candidate": FOCUS_PROMPT}[label],
        "Evidence system prompt differs from the frozen arm",
    )


def _valid_evidence(value):
    return type(value) is bool or (
        type(value) is str and value in ("ctx45", "ctx46", "ctx47", "ctx48", "ctx49", "ctx50")
    )


def _study_name(evidence):
    if evidence == "ctx50":
        return _FACTS
    if evidence == "ctx49":
        return _PATHWISE
    if evidence == "ctx48":
        return _COMPOSED
    if evidence == "ctx47":
        return _ADAPTIVE
    if evidence == "ctx46":
        return _RESOLVED
    return _LINKED if evidence == "ctx45" else _EVIDENCE


def _domains(split, evidence):
    if split == "HOLDOUT" and evidence in ("ctx49", "ctx50"):
        return _evidence_protocol(evidence).DOMAINS
    return _DOMAINS


def _families_per_domain(split, evidence):
    if split == "DEV":
        return 2
    if evidence in ("ctx47", "ctx48", "ctx49", "ctx50"):
        if evidence == "ctx50":
            return 4
        return 12 if evidence == "ctx49" else 16
    if evidence == "ctx46":
        return 22
    return 20 if evidence == "ctx45" else 10


def _selection(supplementary, evidence):
    _require(
        type(supplementary) is bool
        and _valid_evidence(evidence)
        and not (supplementary and evidence),
        "Invalid study selection",
    )


def _arms(supplementary, evidence=False):
    _selection(supplementary, evidence)
    if evidence:
        module = _evidence_protocol(evidence)
        arms = module.ARMS
        if evidence in ("ctx47", "ctx48", "ctx49", "ctx50"):
            expected = {
                "ctx47": {"baseline": "resolved", "candidate": "adaptive"},
                "ctx48": {"baseline": "matched", "candidate": "composed"},
                "ctx49": {"baseline": "explicit", "candidate": "pathwise"},
                "ctx50": {"baseline": "pathwise", "candidate": "factbound"},
            }[evidence]
            _require(
                arms == {1536: expected}
                and type(next(iter(arms))) is int
                and tuple(arms[1536]) == _LABELS
                and module.METHOD.get("version") == f"{evidence}-1"
                and module.METHOD.get("arms") == {"1536": expected}
                and type(module.METHOD.get("families_per_domain")) is int
                and module.METHOD["families_per_domain"]
                == _families_per_domain("HOLDOUT", evidence)
                and REPETITIONS == 3,
                "Unexpected evidence strategies or invalid ctx47 method",
            )
            _resolved_prompts(evidence)
            return {1536: expected}
        if evidence == "ctx46":
            expected = {"baseline": "linked", "candidate": "resolved"}
            _require(
                arms == {1536: expected}
                and module.METHOD.get("version") == "ctx46-1"
                and module.METHOD.get("arms") == {"1536": expected}
                and module.METHOD.get("families_per_domain") == 22,
                "Unexpected evidence strategies or invalid ctx46 method",
            )
            return {1536: expected}
        candidate = "linked" if evidence == "ctx45" else "witness"
        _require(
            arms == {1536: {"baseline": "state", "candidate": candidate}}
            and (evidence != "ctx45" or module.METHOD.get("version") == "ctx45-1")
            and module.METHOD.get("arms") == {"1536": arms[1536]},
            "Unexpected evidence strategies",
        )
        return arms
    if not supplementary:
        return ARMS
    arms = protocol.SUPPLEMENT_ARMS
    _require(
        arms == {4096: {"baseline": "full", "candidate": "selective"}},
        "Unexpected supplemental strategies",
    )
    return arms


def _row(
    case: dict, ordinal: int, split: str, layout: dict, *, supplementary=False, evidence=False
) -> dict:
    window, seed = layout["window"], layout["seed"]
    _require(
        set(layout) == {"seed", "noise", "position", "window"}
        and type(window) is int
        and window in _arms(supplementary, evidence)
        and type(seed) is int,
        "Invalid history assignment",
    )
    events = prefix(case, position=layout["position"], noise=layout["noise"], seed=seed)
    public, _ = prepare(case, events, seed=seed, stable_layout=True)
    family, history = _identities(case)
    extra = {}
    if supplementary or evidence:
        extra = {
            "study": _study_name(evidence) if evidence else _SUPPLEMENT,
            "domain_hash": digest(normalized_identity(case["domain"])),
            "side": case["side"],
        }
    return {
        "case_key": f"ctx43-{ordinal}",
        "category": "PREFIX_REGRESSION",
        "ordinal": ordinal,
        "split": split,
        "input": {
            "prefix_messages": [{"role": "user", "content": public["question"]}],
            "prefix_observations": public["events"],
            "state_snapshot": {"object": public["object"]},
        },
        "expected": {"acceptable_actions": [case["gold"]["action"]]},
        "tags": [_SOURCE, "synthetic"],
        "source_provenance": {
            "source_kind": _SOURCE,
            "source_id": digest(case),
            "family_id": family,
            "source_group_id": family,
            "prompt_hash": history,
            "layout": dict(layout),
            "snapshot_hash": digest(events),
            **extra,
        },
    }


def _supplement_pairs(rows):
    """Recheck the five paired domains from persisted provenance without private cases."""
    domains = {}
    families = set()
    for row in rows:
        source = row["source_provenance"]
        domain = source.get("domain_hash")
        family = source["family_id"]
        side = source.get("side")
        layout = source["layout"]
        _require(
            source.get("study") == _SUPPLEMENT
            and _hash(domain)
            and _hash(family)
            and family == source["source_group_id"]
            and side in ("a", "b")
            and type(layout.get("window")) is int
            and layout["window"] == 4096,
            "Invalid supplementary source",
        )
        previous, assignment, sides = domains.setdefault(domain, (family, layout, set()))
        _require(
            previous == family and assignment == layout and side not in sides,
            "Unpaired supplementary source",
        )
        sides.add(side)
        families.add(family)
    _require(
        len(rows) == 10 and len(families) == 5 and set(domains) == {digest(d) for d in _DOMAINS},
        "Expected one pair per supplementary domain",
    )


def _evidence_pairs(rows, split, evidence=True):
    """Validate both sides and their shared assignment using only published rows."""
    per_domain = _families_per_domain(split, evidence)
    families = {}
    counts = Counter()
    for row in rows:
        source = row["source_provenance"]
        family = source["family_id"]
        domain, side = source.get("domain_hash"), source.get("side")
        layout = source["layout"]
        _require(
            source.get("study") == _study_name(evidence)
            and _hash(domain)
            and _hash(family)
            and family == source["source_group_id"]
            and side in ("a", "b")
            and set(layout) == {"seed", "noise", "position", "window"}
            and type(layout["window"]) is int
            and layout["window"] == 1536
            and type(layout["seed"]) is int
            and type(layout["noise"]) is int
            and 3 <= layout["noise"] <= 14
            and layout["position"] in ("front", "middle", "back"),
            "Invalid evidence source",
        )
        if family not in families:
            counts[domain] += 1
            families[family] = (domain, layout, set())
        prior, assignment, sides = families[family]
        _require(
            prior == domain and assignment == layout and side not in sides,
            "Unpaired evidence source",
        )
        sides.add(side)
    _require(
        counts == {digest(d): per_domain for d in _domains(split, evidence)}
        and len(rows) == 2 * len(families),
        "Unbalanced evidence families",
    )


def _items(cases: list[dict], split: str, *, supplementary=False, evidence=False) -> list[dict]:
    cases = deepcopy(cases)
    _selection(supplementary, evidence)
    _require(split in _PURPOSE, "Invalid split or study")
    if evidence:
        size = 2 * len(_domains(split, evidence)) * _families_per_domain(split, evidence)
        _require(len(cases) == size, "Invalid evidence size")
        validate_cases(cases)
    elif supplementary:
        _require(len(cases) == 10, "Supplement requires ten new histories")
        validate_cases(cases)
        counts = Counter(normalized_identity(row["domain"]) for row in cases)
        _require(counts == dict.fromkeys(_DOMAINS, 2), "Expected five paired domains")
    elif split == "HOLDOUT":
        _require(len(cases) == 80, "Formal publication requires the full packet")
    if evidence:
        layouts = _evidence_protocol(evidence).allocate(cases)
    else:
        layouts = protocol.supplement_layout(cases) if supplementary else allocate(cases)
    if split == "HOLDOUT":
        # Published DEV may be a local artifact even in a fresh PostgreSQL database.
        seen = {key for row in development() for key in _identities(row)}
        if evidence:
            root = Path(__file__).resolve().parents[1]
            dev = root / "benchmarks/evaluation/context_conflicts_v2.json"
            public = json.loads(dev.read_text(encoding="utf-8"))
            validate_cases(public)
            seen.update(key for row in public for key in _identities(row))
        _require(
            all(seen.isdisjoint(_identities(row)) for row in cases),
            "Overlap with reviewed development data",
        )
    rows = validate_dataset_items(
        [
            _row(
                case,
                i,
                split,
                layouts[case["family"]],
                supplementary=supplementary,
                evidence=evidence,
            )
            for i, case in enumerate(cases)
        ]
    )
    if evidence:
        _evidence_pairs(rows, split, evidence)
    elif supplementary:
        _supplement_pairs(rows)
    return rows


async def _disjoint(work, workspace_id, rows):
    # The native cap is per version. Serialize duplicate publication across versions.
    await work.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"{_SOURCE}:{workspace_id}"},
    )
    item = EvaluationDatasetItem
    source = item.source_provenance
    keys = [row["source_provenance"] for row in rows]
    stmt = select(item.id).where(
        item.workspace_id == workspace_id,
        source["source_kind"].astext == _SOURCE,
        or_(
            source["family_id"].astext.in_([k["family_id"] for k in keys]),
            source["prompt_hash"].astext.in_([k["prompt_hash"] for k in keys]),
        ),
    )
    if rows[0]["split"] == "DEV":
        stmt = stmt.where(item.split == "HOLDOUT")
    _require(await work.scalar(stmt.limit(1)) is None, "Prior family or history overlap")


def _budget(split, concurrency, *, supplementary=False):
    _require(type(supplementary) is bool, "Invalid study selection")
    _require(type(concurrency) is int and 1 <= concurrency <= 32, "Invalid concurrency")
    policy = dict(max_concurrency=concurrency, case_timeout_seconds=180)
    if supplementary:
        _require(concurrency == 2, "Supplement requires concurrency two")
    else:
        policy["case_order"] = PAIRED_WAVES_V1
    if split == "HOLDOUT":
        policy["holdout_max_exposures"] = 1
    return policy


def _metadata(
    split, evidence_level, method_hash, review_hash, *, supplementary=False, evidence=False
):
    _selection(supplementary, evidence)
    _require(
        split in _PURPOSE and _hash(method_hash),
        "Invalid split, study or method digest",
    )
    if split == "HOLDOUT":
        _require(evidence_level == "REAL_PROVIDER" and _hash(review_hash), "Formal review required")
        if supplementary or evidence:
            _require(review_hash != method_hash, "Separate study review required")
    else:
        _require(
            evidence_level in ("CONTROLLED_SIMULATION", "REAL_PROVIDER") and review_hash is None,
            "Invalid DEV evidence",
        )
    if evidence in ("ctx47", "ctx48", "ctx49", "ctx50"):
        _arms(supplementary, evidence)
    method = protocol.SUPPLEMENT_METHOD if supplementary else METHOD
    return dict(
        protocol=_study_name(evidence) if evidence else (_SUPPLEMENT if supplementary else _SOURCE),
        method_hash=method_hash,
        review_hash=review_hash,
        protocol_hash=digest(_evidence_protocol(evidence).METHOD if evidence else method),
        scorer="ctx43_trial",
        layout_version=1,
    )


def _check_run(run, split, *, supplementary=False):
    _require(
        split in _PURPOSE
        and run.split == split
        and run.purpose == _PURPOSE[split]
        and run.external_execution is None
        and type(run.repetitions) is int
        and run.repetitions == (1 if supplementary else REPETITIONS)
        and digest(run.budget_policy)
        == digest(
            _budget(split, run.budget_policy["max_concurrency"], supplementary=supplementary)
        ),
        "Unexpected native run or split",
    )


def _assignment(label, *, supplementary=False, evidence=False):
    # Native variant_hash does not include label/ordinal. Distinguish arms even
    # when they share the exact same published model and immutable AgentVersion.
    return {str(window): arms[label] for window, arms in _arms(supplementary, evidence).items()}


def _check_variant(run, variant, method_hash, *, supplementary=False, evidence=False):
    metadata = variant.variant_metadata
    expected = _metadata(
        run.split,
        run.evidence_level,
        method_hash,
        metadata.get("review_hash"),
        supplementary=supplementary,
        evidence=evidence,
    )
    _require(
        variant.workspace_id == run.workspace_id
        and variant.experiment_id == run.experiment_id
        and variant.ordinal in (0, 1)
        and variant.label == _LABELS[variant.ordinal]
        and metadata.get("assignment")
        == _assignment(variant.label, supplementary=supplementary, evidence=evidence)
        and _hash(metadata.get("contracts_hash"))
        and not variant.effective_knowledge_snapshots
        and not variant.effective_wiki_publications
        and all(k in metadata and metadata[k] == v for k, v in expected.items()),
        "Unexpected ctx43 variant" if not evidence else "Unexpected evidence variant",
    )


def _studies(variants, requested, evidence):
    protocols = {v.variant_metadata.get("protocol") for v in variants}
    _require(
        protocols
        in (
            {_SOURCE},
            {_SUPPLEMENT},
            {_EVIDENCE},
            {_LINKED},
            {_RESOLVED},
            {_ADAPTIVE},
            {_COMPOSED},
            {_PATHWISE},
            {_FACTS},
        ),
        "Mixed or unknown study bindings",
    )
    supplementary = protocols == {_SUPPLEMENT}
    _require(requested is None or requested is supplementary, "Study selection mismatch")
    selected = {
        _LINKED: "ctx45",
        _RESOLVED: "ctx46",
        _ADAPTIVE: "ctx47",
        _COMPOSED: "ctx48",
        _PATHWISE: "ctx49",
        _FACTS: "ctx50",
        _EVIDENCE: True,
    }.get(next(iter(protocols)), False)
    _require(
        evidence is None or (_valid_evidence(evidence) and evidence == selected),
        "Evidence study selection mismatch",
    )
    return supplementary, selected


def _study(variants, requested):
    return _studies(variants, requested, False)[0]


def _supplement_model(spec):
    """Validate the resolved nonsecret route offline before exposure and on readback."""
    plan = spec.model_plan
    primary = plan.primary
    caps = primary.capabilities
    _require(
        primary.provider == "openai-compatible"
        and primary.model == MODEL == "deepseek-v4.1-flash-1214"
        and primary.temperature == 0
        and primary.max_tokens == RESERVE == 160
        and not plan.fallbacks
        and plan.retry_policy.max_attempts == 1
        and primary.provider_egress is not None
        and caps.reasoning_mode == "off"
        and (not caps.context_metadata or caps.context_metadata.resolved_model == primary.model),
        "Supplement requires the frozen non-thinking 1214 route at temperature zero and cap 160",
    )
    endpoint = ProviderRoute(primary.provider, primary.provider_egress.base_url)
    try:
        options = resolve_options(primary, endpoint, ModelRequest(messages=()), stream=True)
        sampling = sampling_options(primary, endpoint, options)
    except ModelGatewayError:
        raise ValueError("Unsupported frozen supplementary route") from None
    _require(
        options == {"enable_thinking": False}
        and sampling == {"max_tokens": 160, "temperature": 0.0},
        "Unverified supplementary sampling policy",
    )


def trial_kwargs(
    case: dict,
    *,
    run,
    variant,
    item,
    case_identity,
    method_hash: str,
    supplementary: bool | None = None,
    evidence: _Evidence | None = None,
) -> dict:
    """Verify the private sidecar and full reconstructed prefix before dispatch."""
    supplementary, evidence = _studies([variant], supplementary, evidence)
    _check_run(run, run.split, supplementary=supplementary)
    _check_variant(run, variant, method_hash, supplementary=supplementary, evidence=evidence)
    slot = case_identity
    _require(
        slot.workspace_id == run.workspace_id == item.workspace_id
        and slot.run_id == run.id
        and slot.variant_id == variant.id
        and slot.item_id == item.id
        and slot.owner == run.lease_owner
        and slot.generation == run.lease_generation
        and type(slot.repetition_index) is int
        and 0 <= slot.repetition_index < run.repetitions
        and item.dataset_version_id == run.dataset_version_id
        and run.status == "RUNNING",
        "Case outside active native run",
    )
    layout = item.source_provenance["layout"]
    expected = _row(
        case, item.ordinal, run.split, layout, supplementary=supplementary, evidence=evidence
    )
    _require(
        digest(expected) == digest({k: getattr(item, k) for k in _ROW}),
        "Private case or embedded history mismatch",
    )
    return {**layout, "strategy": _arms(supplementary, evidence)[layout["window"]][variant.label]}


def _contracts_hash(contracts, rows, evidence):
    if evidence == "ctx48":
        from scripts.ctx48_protocol import prompt_delta

        size_delta = prompt_delta()
    _require(
        (
            evidence not in ("ctx47", "ctx48", "ctx49", "ctx50")
            or (type(contracts) is list and bool(rows))
        )
        and len(contracts) == 2 * len(rows)
        and all(
            (
                evidence not in ("ctx47", "ctx48", "ctx49", "ctx50")
                or (type(c) is dict and {"arm", "prefix", "window", "wire"} <= c.keys())
            )
            and c["arm"] == _LABELS[i % 2]
            and c["prefix"] == rows[i // 2]["source_provenance"]["snapshot_hash"]
            and c["window"] == rows[i // 2]["source_provenance"]["layout"]["window"]
            and _hash(c["wire"])
            and (
                evidence not in ("ctx47", "ctx48", "ctx49", "ctx50")
                or (
                    type(c["window"]) is int
                    and type(c.get("size")) is int
                    and 0 < c["size"] <= 6000
                    and (evidence == "ctx48" or i % 2 == 0 or c["size"] >= contracts[i - 1]["size"])
                )
            )
            and (not evidence or _hash(c.get("context")))
            and (
                evidence not in ("ctx49", "ctx50")
                or i % 2 == 0
                or (
                    (c["context"] == contracts[i - 1]["context"])
                    == (c["wire"] == contracts[i - 1]["wire"])
                    == (c["size"] == contracts[i - 1]["size"])
                )
            )
            and (
                evidence != "ctx48"
                or i % 2 == 0
                or (
                    c["context"] == contracts[i - 1]["context"]
                    and c["wire"] != contracts[i - 1]["wire"]
                    and c["size"] - contracts[i - 1]["size"] == size_delta
                )
            )
            for i, c in enumerate(contracts)
        ),
        "Unmatched preflight contracts",
    )
    return digest(contracts)


async def create_run(
    session: AsyncSession,
    context: WorkspaceExecutionContext,
    cases: list[dict],
    *,
    baseline_version_id: UUID,
    candidate_version_id: UUID,
    pricing_snapshot_id: UUID,
    build_sha: str,
    method_hash: str,
    split: str = "DEV",
    evidence_level: str = "CONTROLLED_SIMULATION",
    review_hash: str | None = None,
    max_concurrency: int | None = None,
    supplementary: bool = False,
    evidence: _Evidence = False,
    qualification: dict | None = None,
    ballots: list[dict] | None = None,
) -> UUID:
    """Publish and flush one run. Caller commits the outer PG transaction before dispatch."""
    versions = (baseline_version_id, candidate_version_id)
    if evidence == "ctx48":
        _require(versions[0] != versions[1], "Distinct instruction versions required")
    if evidence in ("ctx48", "ctx49", "ctx50") and split == "HOLDOUT":
        from scripts.ctx48_attestation import attest
        from scripts.ctx48_quality import qualify_holdout

        _require(
            qualify_holdout(cases, qualification) == review_hash, "Review does not match cases"
        )
        _require(
            attest(cases, ballots) == qualification.get("primary_material"),
            "Missing verified ballots",
        )
    else:
        _require(qualification is None and ballots is None, "Unexpected review manifest")
    if evidence in ("ctx47", "ctx49", "ctx50"):
        _require(versions[0] == versions[1], "ctx47 requires one shared AgentVersion")
    _require(
        all(isinstance(v, UUID) for v in (*versions, pricing_snapshot_id))
        and type(build_sha) is str
        and fullmatch("[0-9a-f]{40}", build_sha) is not None,
        "Invalid version, price or build",
    )
    metadata = _metadata(
        split,
        evidence_level,
        method_hash,
        review_hash,
        supplementary=supplementary,
        evidence=evidence,
    )
    if max_concurrency is None:
        max_concurrency = 2 if supplementary else 1
    budget = _budget(split, max_concurrency, supplementary=supplementary)
    cases = deepcopy(cases)
    rows = _items(cases, split, supplementary=supplementary, evidence=evidence)
    if evidence in ("ctx47", "ctx48", "ctx49", "ctx50"):
        _evidence_protocol(evidence).check_write_keys(cases)
    content = dataset_content_hash(rows)
    check = protocol.supplement_preflight if supplementary else preflight
    if evidence:
        check = _evidence_protocol(evidence).preflight
    contracts = await check(cases)
    metadata["contracts_hash"] = _contracts_hash(contracts, rows, evidence)
    name = f"{metadata['protocol']}-{split}-{content}"
    async with _publication(session, context) as (work, live):
        workspace = UUID(live.workspace_id)
        service = ExperimentService()
        service._require_read(live)
        await _disjoint(work, workspace, rows)
        # Keep the same workspace lock and source namespace as the main study.
        if (supplementary or evidence) and split == "HOLDOUT":
            arm = EvaluationExperimentVariant
            meta = arm.variant_metadata
            prior = select(arm.id).where(
                arm.workspace_id == workspace,
                meta["protocol"].astext.in_(
                    (
                        _SOURCE,
                        _SUPPLEMENT,
                        _EVIDENCE,
                        _LINKED,
                        _RESOLVED,
                        _ADAPTIVE,
                        _COMPOSED,
                        _PATHWISE,
                        _FACTS,
                    )
                ),
                meta["review_hash"].astext.is_not(None),
                or_(
                    meta["review_hash"].astext == review_hash,
                    meta["method_hash"].astext == method_hash,
                ),
            )
            _require(
                await work.scalar(prior.limit(1)) is None,
                "Study requires an independent method and review",
            )
        models = set()
        for label, version_id in zip(_LABELS, versions, strict=True):
            version = await service._load_agent_version(work, workspace, version_id)
            spec = verified_agent_spec(version)
            if evidence:
                _evidence_prompt(spec, label, evidence)
            _require(
                not spec.knowledge_bindings and spec.wiki_binding is None,
                "Only embedded history is allowed",
            )
            if evidence or (supplementary and evidence_level == "REAL_PROVIDER"):
                _supplement_model(spec)
            if evidence_level == "REAL_PROVIDER":
                plan = spec.model_plan
                _require(
                    plan.primary.provider == "openai-compatible"
                    and plan.primary.model == MODEL
                    and plan.primary.max_tokens >= RESERVE
                    and not plan.fallbacks
                    and plan.retry_policy.max_attempts == 1,
                    "Published model does not match the single-attempt trial route",
                )
            models.add(digest(version.resolved_spec["model"]))
        _require(len(models) == 1, "Both arms require one frozen model configuration")
        datasets = EvaluationDatasetService()
        dataset = await datasets.create_dataset(work, context=live, name=name)
        draft = await datasets.create_version(work, context=live, dataset_id=dataset.id, items=rows)
        published = await datasets.publish_version(
            work, context=live, dataset_id=dataset.id, version_id=draft.id, strict=True
        )
        policies = EvaluationPolicyService(work)
        policy = await policies.create_draft(
            workspace_id=workspace,
            created_by=UUID(live.user_id),
            name=f"{_SOURCE}-{published.id}",
            **_SANDBOX,
        )
        policy = await policies.publish(workspace_id=workspace, version_id=policy.id)
        exp = await service.create_experiment(
            work,
            context=live,
            name=name,
            description=None,
            dataset_version_id=published.id,
            split=split,
            purpose=_PURPOSE[split],
            repetitions=1 if supplementary else REPETITIONS,
            evidence_level=evidence_level,
            budget_policy=dict(budget),
            execution_policy_version_id=policy.id,
        )
        _require(exp.build_sha == build_sha, "Worker and reviewed build differ")
        variant_ids = []
        for i, version_id in enumerate(versions):
            variant = await service.add_variant(
                work,
                context=live,
                experiment_id=exp.id,
                label=_LABELS[i],
                ordinal=i,
                agent_version_id=version_id,
                pricing_snapshot_id=pricing_snapshot_id,
                variant_metadata={
                    **metadata,
                    "assignment": _assignment(
                        _LABELS[i], supplementary=supplementary, evidence=evidence
                    ),
                },
            )
            variant_ids.append(variant.id)
        frozen = await service.finalize_experiment(work, context=live, experiment_id=exp.id)
        run, exposure = await service.create_run(
            work, context=live, experiment_id=frozen.id, commit=False
        )
        _require(
            run.status == "QUEUED"
            and run.dataset_version_id == published.id
            and run.dataset_hash == content
            and run.git_commit == build_sha
            and run.execution_policy_version_id == policy.id
            and run.evidence_level == evidence_level
            and run.budget_policy == budget
            and exposure == (1 if split == "HOLDOUT" else None),
            "Queued run differs from publication",
        )
        variants = await service.verify_release_variants(
            work, context=live, run=run, variant_ids=tuple(variant_ids)
        )
        for variant, expected_id in zip(variants, versions, strict=True):
            _require(
                variant.agent_version_id == expected_id
                and variant.pricing_snapshot_id == pricing_snapshot_id
                and variant.variant_metadata.get("contracts_hash") == metadata["contracts_hash"]
                and variant.variant_metadata.get("review_hash") == review_hash,
                "Unexpected release binding",
            )
        await _audit(work, run, split, method_hash, supplementary=supplementary, evidence=evidence)
        return run.id


def _slot_report(run, variants, items, slots, *, supplementary=False):
    if supplementary:
        _require(
            len(items) == 10 and len(variants) == 2 and run.repetitions == 1,
            "Invalid supplementary plan",
        )
        plan = {(variant.id, item.id, 0) for item in items for variant in variants}
    else:
        plan = {(variants[v].id, items[i].id, r) for i, v, r in order_slots(len(items))}
    remaining = plan.copy()
    counts = Counter()
    for variant, item, repetition, key, status in slots:
        identity = (variant, item, repetition)
        _require(
            identity in remaining
            and key == case_execution_key(run.id, *identity)
            and status in ("PENDING", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"),
            "Invalid or duplicate execution slot",
        )
        remaining.remove(identity)
        counts[status] += 1
    _require(not remaining or (run.status == "QUEUED" and not slots), "Incomplete native plan")
    if run.status == "SUCCEEDED":
        _require(counts["SUCCEEDED"] == len(plan), "Incomplete native success")
    if run.status == "QUEUED":
        _require(counts["PENDING"] == len(slots), "Nonpending slot before dispatch")
    return dict(
        planned=len(plan),
        slots=len(slots),
        succeeded=counts["SUCCEEDED"],
        failed=counts["FAILED"],
        cancelled=counts["CANCELLED"],
        pending=counts["PENDING"],
        running=counts["RUNNING"],
    )


def _shared_version(variants):
    left, right = variants
    _require(
        left.agent_version_id == right.agent_version_id
        and left.resolved_spec_hash == right.resolved_spec_hash,
        "ctx47 requires one shared AgentVersion",
    )


async def _audit(work, run, split, method_hash, *, supplementary=None, evidence=None):
    _require(run.split == split and split in _PURPOSE, "Split mismatch")
    workspace = run.workspace_id
    arm = EvaluationExperimentVariant
    variants = list(
        await work.scalars(
            select(arm)
            .where(arm.workspace_id == workspace, arm.experiment_id == run.experiment_id)
            .order_by(arm.ordinal)
        )
    )
    _require(tuple(v.label for v in variants) == _LABELS, "Expected two ordered variants")
    supplementary, evidence = _studies(variants, supplementary, evidence)
    _check_run(run, split, supplementary=supplementary)
    if evidence in ("ctx47", "ctx49", "ctx50"):
        _shared_version(variants)
    if evidence == "ctx48":
        _require(
            variants[0].agent_version_id != variants[1].agent_version_id
            and variants[0].resolved_spec_hash != variants[1].resolved_spec_hash,
            "Expected two distinct instructions",
        )
    experiment = await work.scalar(
        select(EvaluationExperiment).where(
            EvaluationExperiment.workspace_id == workspace,
            EvaluationExperiment.id == run.experiment_id,
        )
    )
    dataset = await work.scalar(
        select(EvaluationDatasetVersion).where(
            EvaluationDatasetVersion.workspace_id == workspace,
            EvaluationDatasetVersion.id == run.dataset_version_id,
        )
    )
    _require(
        dataset is not None
        and experiment is not None
        and experiment.id == run.experiment_id
        and dataset.workspace_id == experiment.workspace_id == workspace
        and dataset.status == "PUBLISHED"
        and experiment.status == "READY"
        and dataset.id == experiment.dataset_version_id == run.dataset_version_id
        and dataset.schema_version == experiment.dataset_schema_version == 1
        and dataset.content_hash == run.dataset_hash == experiment.dataset_content_hash
        and experiment.spec_hash == run.experiment_spec_hash == digest(experiment.spec_json)
        and experiment.build_sha == run.git_commit
        and experiment.split == split
        and experiment.purpose == run.purpose
        and experiment.repetitions == run.repetitions
        and experiment.holdout_exposure_index == (1 if split == "HOLDOUT" else None)
        and experiment.spec_json["runtime"]["execution_policy"]
        == {
            "mode": "SANDBOX",
            "version_id": str(run.execution_policy_version_id),
            "policy_hash": policy_version_hash(_SANDBOX),
        },
        "Invalid frozen trial or dataset binding",
    )
    service = ExperimentService()
    models = set()
    for variant in variants:
        _check_variant(run, variant, method_hash, supplementary=supplementary, evidence=evidence)
        if evidence or (supplementary and run.evidence_level == "REAL_PROVIDER"):
            version = await service._load_agent_version(work, workspace, variant.agent_version_id)
            _require(
                version.resolved_spec_hash == variant.resolved_spec_hash, "Agent binding changed"
            )
            spec = verified_agent_spec(version)
            if evidence:
                _evidence_prompt(spec, variant.label, evidence)
                models.add(digest(version.resolved_spec["model"]))
            _supplement_model(spec)
    _require(not evidence or len(models) == 1, "Mixed evidence models")
    _require(
        len({v.pricing_snapshot_id for v in variants}) == 1
        and len({v.variant_metadata["contracts_hash"] for v in variants}) == 1
        and len({v.variant_metadata.get("review_hash") for v in variants}) == 1,
        "Mixed releases",
    )
    await service.verify_ready_bindings(work, experiment, variants=variants, run=run)
    await _verify_exposure(work, run)
    budget = EvaluationHoldoutBudget
    counters = (
        await work.execute(
            select(budget.max_exposures, budget.used_exposures).where(
                budget.workspace_id == workspace,
                budget.dataset_version_id == dataset.id,
                budget.release_cycle == FORMAL_HOLDOUT_RELEASE_CYCLE,
            )
        )
    ).all()
    _require(counters == ([(1, 1)] if split == "HOLDOUT" else []), "Invalid exposure budget")
    item = EvaluationDatasetItem
    items = list(
        await work.scalars(
            select(item)
            .where(item.workspace_id == workspace, item.dataset_version_id == dataset.id)
            .order_by(item.ordinal)
        )
    )
    rows = [{k: getattr(row, k) for k in _ROW} for row in items]
    if evidence:
        _evidence_pairs(rows, split, evidence)
    elif supplementary:
        _supplement_pairs(rows)
    else:
        _require(
            all("study" not in x.source_provenance for x in items),
            "Supplementary rows in main publication",
        )
    _require(
        bool(items)
        and (split == "DEV" or evidence or len(items) == (10 if supplementary else 80))
        and all(
            x.workspace_id == workspace
            and x.dataset_version_id == dataset.id
            and x.split == split
            and x.category == "PREFIX_REGRESSION"
            and x.ordinal == i
            and x.source_provenance["source_kind"] == _SOURCE
            for i, x in enumerate(items)
        )
        and dataset_content_hash(rows) == run.dataset_hash,
        "Persisted history differs from publication",
    )
    slot = EvaluationExperimentCaseResult
    slots = (
        await work.execute(
            select(
                slot.experiment_variant_id,
                slot.dataset_item_id,
                slot.repetition_index,
                slot.case_execution_key,
                slot.status,
            ).where(slot.workspace_id == workspace, slot.experiment_run_id == run.id)
        )
    ).all()
    binding = {}
    if evidence in ("ctx47", "ctx48", "ctx49", "ctx50"):
        binding = dict(
            workspace_id=str(workspace),
            build_sha=run.git_commit,
            dataset_version_id=str(run.dataset_version_id),
            agent_version_id=str(variants[0].agent_version_id),
            review_hash=variants[0].variant_metadata["review_hash"],
            method_hash=method_hash,
            split=split,
            evidence_level=run.evidence_level,
        )
    if evidence == "ctx48":
        binding["candidate_version_id"] = str(variants[1].agent_version_id)
    return dict(
        **binding,
        run_id=str(run.id),
        status=str(run.status),
        dataset_hash=run.dataset_hash,
        spec_hash=run.experiment_spec_hash,
        contracts_hash=variants[0].variant_metadata["contracts_hash"],
        exposures=len(counters),
        **({"supplementary": True} if supplementary else {}),
        **({"evidence": evidence} if evidence else {}),
        **_slot_report(run, variants, items, slots, supplementary=supplementary),
    )


async def verify_run(
    session: AsyncSession,
    context: WorkspaceExecutionContext,
    *,
    run_id: UUID,
    method_hash: str,
    split: str = "DEV",
    supplementary: bool | None = None,
    evidence: _Evidence | None = None,
) -> dict:
    """Read committed bindings and slots without accessing observations or sidecars."""
    async with _publication(session, context) as (work, live):
        service = ExperimentService()
        run, _ = await service.get_run(work, context=live, run_id=run_id)
        _require(
            run.workspace_id == UUID(live.workspace_id) and run.id == run_id,
            "Run outside the requesting workspace",
        )
        _require(run.split == split and split in _PURPOSE, "Split mismatch")
        variants = await service.list_variants(work, context=live, experiment_id=run.experiment_id)
        _require(len(variants) == 2, "Invalid variant count")
        supplementary, evidence = _studies(variants, supplementary, evidence)
        _check_run(run, split, supplementary=supplementary)
        await service.verify_release_variants(
            work, context=live, run=run, variant_ids=tuple(v.id for v in variants)
        )
        return await _audit(
            work, run, split, method_hash, supplementary=supplementary, evidence=evidence
        )


async def execute(
    factory,
    *,
    run_id: UUID,
    driver,
    owner: str,
    settings,
    method_hash: str,
    split: str = "DEV",
    supplementary: bool = False,
    evidence: _Evidence | None = None,
    context: WorkspaceExecutionContext | None = None,
    approved: dict | None = None,
) -> None:
    """Dispatch a committed QUEUED run once. Recovery requires separate reconciliation."""
    _require(
        type(supplementary) is bool
        and bool(driver)
        and getattr(driver, "supplementary", False) is supplementary
        and callable(getattr(driver, "prepare", None))
        and "case_identity" in signature(driver.prepare).parameters
        and type(owner) is str
        and bool(owner.strip()),
        "An explicit fenced case driver and owner are required",
    )
    trusted = evidence in ("ctx47", "ctx48", "ctx49", "ctx50")
    if trusted:
        _require(
            not supplementary and context is not None and type(approved) is dict,
            "ctx47 requires workspace context and an approved report",
        )
        workspace = UUID(context.workspace_id)
        expected = approved.copy()
        _require(
            expected.get("run_id") == str(run_id)
            and expected.get("workspace_id") == str(workspace)
            and expected.get("status") == "QUEUED"
            and expected.get("evidence") == evidence
            and getattr(driver, "evidence", None) == evidence
            and getattr(settings, "evaluation_sandbox_workspace_ids", None)
            == frozenset({workspace}),
            "Invalid ctx47 approved run or dedicated sandbox",
        )
    else:
        _require(
            context is None
            and approved is None
            and getattr(driver, "evidence", None) not in ("ctx47", "ctx48", "ctx49", "ctx50"),
            "Explicit ctx47 evidence required",
        )
    async with factory() as work:
        if trusted:
            # Re-enter live tenant authorization on a fresh session before lease acquisition.
            report = await verify_run(
                work,
                context,
                run_id=run_id,
                method_hash=method_hash,
                split=split,
                supplementary=False,
                evidence=evidence,
            )
            _require(
                report == expected
                and all(type(value) is type(expected[key]) for key, value in report.items()),
                "ctx47 report differs from approved publication",
            )
        else:
            run = await work.get(EvaluationExperimentRun, run_id)
            _require(run is not None and run.status == "QUEUED", "Expected a fresh queued run")
            report = await _audit(
                work, run, split, method_hash, supplementary=supplementary, evidence=evidence
            )
            _require(
                report.get("evidence") not in ("ctx47", "ctx48", "ctx49", "ctx50"),
                "Explicit ctx47 evidence required",
            )
        contracts = getattr(driver, "contracts", None)
        selected = report.get("evidence", False)
        declared = getattr(driver, "evidence", False)
        _require(_valid_evidence(declared) and declared == selected, "Driver study mismatch")
        if selected or split == "HOLDOUT" or contracts is not None:
            _require(
                contracts is not None
                and getattr(driver, "method_hash", None) == method_hash
                and digest(contracts) == report["contracts_hash"],
                "Driver differs from frozen method or wire contracts",
            )
    if trusted:
        _require(
            getattr(settings, "evaluation_sandbox_workspace_ids", None) == frozenset({workspace}),
            "Dedicated sandbox changed",
        )
    await ExperimentRunner(factory, driver=driver).execute(
        run_id=run_id, owner=owner, settings=settings
    )
