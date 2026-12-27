"""Parsing and validation for immutable AgentVersion runtime projections."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

from packages.agent_runtime.context_allocation import fixed_input_limit, new_publish_budget
from packages.agent_runtime.context_policy import validate_frozen_context_policy
from packages.agent_runtime.runtime_config import (
    DEFAULT_CONTEXT_BUDGET,
    DEFAULT_MEMORY_CONFIG,
    MEMORY_EXTRACTOR_VERSION,
    active_memory_tags,
    extractor_profile_id,
    normalize_runtime_opt_ins,
)
from packages.agent_runtime.spec_fields import (
    SUMMARY_FIELDS,
    pinned_snapshot_fields,
    prompt_fields,
    retry_policy,
    runtime_limits,
    validate_per_hop,
)
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.memory.selection_policy import SUPPORTED_MEMORY_SELECTION_POLICIES
from packages.model_gateway.capabilities import capabilities_from_mapping
from packages.model_gateway.contracts import (
    PROVIDER_EGRESS_POLICY_VERSION,
    ProviderEgress,
    ResolvedModelExecutionPlan,
    ResolvedModelExecutionProfile,
    RetryPolicy,
)
from packages.model_gateway.errors import ModelGatewayError
from packages.model_gateway.profile_timeout import model_timeout_seconds
from packages.model_gateway.provider_policy import validate_profile_policy
from packages.model_gateway.repositories import ProviderRoute

_DEFAULT_CONTEXT_BUDGET = DEFAULT_CONTEXT_BUDGET
_DEFAULT_MEMORY = DEFAULT_MEMORY_CONFIG
SUPPORTED_SPEC_SCHEMA_VERSIONS = frozenset({1, 2, 3, 4, 5})
SUMMARY_REQUEST_STRATEGY_VERSION = "summary_request_strategy_v1"
SUMMARY_NON_THINKING_STRATEGY_VERSION = "summary_request_strategy_v2"
SUMMARY_NON_THINKING_MODE = "non_thinking"
SUMMARY_NON_THINKING_PROVIDER = "openai-compatible"
SUMMARY_NON_THINKING_MODEL = "deepseek-v4.1-flash-1017"
SUMMARY_NON_THINKING_ROUTE_ALLOWLIST = "aliyun_beijing_openai_compatible_v1"
SUMMARY_NON_THINKING_COUNTER_ID = "deepseek_v41_text_v1"
SUMMARY_NON_THINKING_COUNTER_REVISION = "9f9818127fdfbb60feba204799d617a874b32a86"
SUMMARY_NON_THINKING_COUNTER_RUNTIME_VERSION = "0.22.2"
SUMMARY_NON_THINKING_TOKENIZER_SHA256 = (
    "c90dfa01249db1be4245780a052ede752e1361c612ac6d08e2bdada7d599476b"
)
_SUMMARY_POLICY_KEYS = frozenset(SUMMARY_FIELDS)
_SUMMARY_NON_THINKING_KEYS = frozenset(
    {
        "request_strategy_version",
        "request_mode",
        "request_route_allowlist",
        "request_counter_id",
        "request_counter_revision",
        "request_counter_runtime_version",
        "request_counter_sha256",
        "request_counter_thinking",
    }
)
_SUMMARY_NON_THINKING_VALUES = {
    "request_strategy_version": SUMMARY_NON_THINKING_STRATEGY_VERSION,
    "request_mode": SUMMARY_NON_THINKING_MODE,
    "request_route_allowlist": SUMMARY_NON_THINKING_ROUTE_ALLOWLIST,
    "request_counter_id": SUMMARY_NON_THINKING_COUNTER_ID,
    "request_counter_revision": SUMMARY_NON_THINKING_COUNTER_REVISION,
    "request_counter_runtime_version": SUMMARY_NON_THINKING_COUNTER_RUNTIME_VERSION,
    "request_counter_sha256": SUMMARY_NON_THINKING_TOKENIZER_SHA256,
    "request_counter_thinking": False,
}


@dataclass(frozen=True, slots=True)
class FrozenKnowledgeBinding:
    knowledge_base_id: UUID | None
    binding_mode: str
    snapshot_id: UUID | None = None
    snapshot_hash: str | None = None


@dataclass(frozen=True, slots=True)
class FrozenWikiBinding:
    """The Wiki publication a version was published against.

    ``binding_mode`` records the original intent (PINNED or LATEST); the
    publication id and hash are the publish-time resolution itself, frozen
    once and never re-resolved when the version is read again.
    """

    knowledge_base_id: UUID
    binding_mode: str
    wiki_publication_id: UUID
    publication_hash: str


@dataclass(frozen=True, slots=True)
class FrozenMemoryExtractor:
    model_plan: ResolvedModelExecutionPlan
    runtime: dict[str, Any]


@dataclass(frozen=True, slots=True)
class FrozenAgentSpec:
    model_plan: ResolvedModelExecutionPlan
    system_prompt: str
    prompt_version: int
    runtime: dict[str, Any]
    knowledge_bindings: tuple[FrozenKnowledgeBinding, ...] = ()
    wiki_binding: FrozenWikiBinding | None = None
    worker_model_plan: ResolvedModelExecutionPlan | None = None
    worker_context_policy: dict[str, Any] | None = None
    worker_context_budget: dict[str, int] | None = None
    memory_extractor: FrozenMemoryExtractor | None = None


if TYPE_CHECKING:
    from packages.agent_runtime.models import AgentVersion


def verified_agent_spec(version: AgentVersion) -> FrozenAgentSpec:
    raw = version.resolved_spec
    if (
        not isinstance(raw, Mapping)
        or version.spec_schema_version != raw.get("spec_schema_version")
        or version.resolved_spec_hash != canonical_json_hash(raw)
    ):
        raise AgentHubError(
            "AGENT_VERSION_INTEGRITY_ERROR", "The published agent version is invalid.", 409
        )
    return parse_frozen_agent_spec(raw, workspace_id=version.workspace_id)


def parse_frozen_agent_spec(
    resolved_spec: Mapping[str, Any], *, workspace_id: UUID
) -> FrozenAgentSpec:
    if not isinstance(resolved_spec, Mapping):
        raise _invalid_binding()
    schema_version = resolved_spec.get("spec_schema_version")
    if (
        isinstance(schema_version, bool)
        or not isinstance(schema_version, int)
        or schema_version not in SUPPORTED_SPEC_SCHEMA_VERSIONS
    ):
        raise _invalid_binding()
    model = resolved_spec.get("model")
    prompt = resolved_spec.get("prompt")
    if not isinstance(model, Mapping) or not isinstance(prompt, Mapping):
        raise _invalid_binding()
    primary = _parse_profile(model, workspace_id=workspace_id, primary=True)
    fallback_values = model.get("fallback_profiles", [])
    if not isinstance(fallback_values, list):
        raise _invalid_binding()
    fallbacks = tuple(
        _parse_profile(item, workspace_id=workspace_id, primary=False) for item in fallback_values
    )
    if "fallback_chain" in model and model["fallback_chain"] != [str(p.id) for p in fallbacks]:
        raise _invalid_binding()
    try:
        retry = retry_policy(model.get("retry_policy", {}))
        system_prompt, prompt_version = prompt_fields(prompt)
    except ValueError:
        raise _invalid_binding() from None
    retrieval = resolved_spec.get("retrieval", {})
    if not isinstance(retrieval, Mapping):
        raise _invalid_binding()
    knowledge_bindings = _parse_knowledge_bindings(retrieval, schema_version)
    wiki_binding = _parse_wiki_binding(resolved_spec)
    runtime_value = resolved_spec.get("runtime", {})
    if not isinstance(runtime_value, Mapping):
        raise _invalid_binding()
    try:
        validate_per_hop(retrieval)
        runtime: dict[str, Any] = normalize_runtime_opt_ins(runtime_value)
        runtime.update(runtime_limits(runtime_value))
    except ValueError:
        raise _invalid_binding() from None
    context_budget_value = runtime_value.get("context_budget", _DEFAULT_CONTEXT_BUDGET)
    if not isinstance(context_budget_value, Mapping):
        raise _invalid_binding()
    if not set(context_budget_value).issubset(_DEFAULT_CONTEXT_BUDGET):
        raise _invalid_binding()
    context_budget: dict[str, int] = {}
    for key, default in _DEFAULT_CONTEXT_BUDGET.items():
        value = context_budget_value.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise _invalid_binding()
        context_budget[key] = value
    runtime["context_budget"] = context_budget
    # Absent means every flag is false, which is exactly what every version
    # published before memory existed meant. Unknown keys are rejected rather
    # than ignored: a flag this build does not understand is a flag it cannot
    # honour, and silently running without it would be the wrong answer to give
    # a spec that asked for it.
    memory_value = runtime_value.get("memory", _DEFAULT_MEMORY)
    if not isinstance(memory_value, Mapping):
        raise _invalid_binding()
    allowed_memory_keys = set(_DEFAULT_MEMORY) | {
        "extractor_model_profile_id",
        "max_memory_tokens",
        "selection_policy",
        "scope",
        "active_scope_tags",
    }
    profiled = "allocation_profile" in runtime
    if schema_version in {3, 4, 5} or profiled:
        allowed_memory_keys.add("max_memory_tokens_source")
    if not set(memory_value).issubset(allowed_memory_keys):
        raise _invalid_binding()
    memory: dict[str, Any] = {}
    for key, default in _DEFAULT_MEMORY.items():
        value = memory_value.get(key, default)
        if not isinstance(value, bool):
            raise _invalid_binding()
        memory[key] = value
    if "extractor_model_profile_id" in memory_value:
        try:
            memory["extractor_model_profile_id"] = extractor_profile_id(
                memory_value["extractor_model_profile_id"], enabled=memory["long_term_memory"]
            )
        except ValueError:
            raise _invalid_binding() from None
    if "scope" in memory_value:
        if memory_value["scope"] not in ("USER", "AGENT") or not memory["long_term_memory"]:
            raise _invalid_binding()
        memory["scope"] = memory_value["scope"]
    max_memory_tokens = memory_value.get("max_memory_tokens")
    if max_memory_tokens is not None and (
        isinstance(max_memory_tokens, bool)
        or not isinstance(max_memory_tokens, int)
        or max_memory_tokens < 1
    ):
        raise _invalid_binding()
    if max_memory_tokens is not None and not memory["long_term_memory"]:
        raise _invalid_binding()
    if max_memory_tokens is not None:
        memory["max_memory_tokens"] = max_memory_tokens
    memory_source = memory_value.get("max_memory_tokens_source")
    if (schema_version in {3, 4, 5} or profiled) and memory["long_term_memory"]:
        if (
            not isinstance(memory_source, str)
            or memory_source not in {"UNSET", "DEFAULT", "CUSTOM"}
            or max_memory_tokens is None
        ):
            raise _invalid_binding()
        memory["max_memory_tokens_source"] = memory_source
    elif memory_source is not None:
        raise _invalid_binding()
    if "active_scope_tags" in memory_value:
        try:
            memory["active_scope_tags"] = active_memory_tags(
                memory_value["active_scope_tags"], enabled=memory["long_term_memory"]
            )
        except ValueError as exc:
            raise _invalid_binding() from exc
    if "selection_policy" in memory_value:
        selection_policy = memory_value["selection_policy"]
        if (
            not memory["long_term_memory"]
            or not isinstance(selection_policy, str)
            or selection_policy not in SUPPORTED_MEMORY_SELECTION_POLICIES
        ):
            raise _invalid_binding()
        memory["selection_policy"] = selection_policy
    runtime["memory"] = memory
    policy_value = runtime_value.get("context_policy")
    if schema_version in {3, 4, 5} or profiled:
        sources = runtime_value.get("context_budget_sources")
        if (
            not isinstance(sources, Mapping)
            or set(sources) != set(_DEFAULT_CONTEXT_BUDGET)
            or any(
                not isinstance(source, str) or source not in {"UNSET", "DEFAULT", "CUSTOM"}
                for source in sources.values()
            )
        ):
            raise _invalid_binding()
        runtime["context_budget_sources"] = dict(sources)
    if schema_version in {3, 4, 5}:
        try:
            runtime["context_policy"] = validate_frozen_context_policy(
                policy_value,
                [model, *fallback_values],
                reserved_output_tokens=context_budget["reserved_output_tokens"],
            )
        except (TypeError, ValueError):
            raise _invalid_binding() from None
    elif policy_value is not None:
        raise _invalid_binding()
    if "analysis_answer_policy" in runtime_value:
        if runtime_value["analysis_answer_policy"] not in (
            "grounded_table_v1",
            "grounded_table_v2",
        ):
            raise _invalid_binding()
        runtime["analysis_answer_policy"] = runtime_value["analysis_answer_policy"]
    if "support_answer_policy" in runtime_value:
        if runtime_value["support_answer_policy"] != "support_facts_v1":
            raise _invalid_binding()
        runtime["support_answer_policy"] = runtime_value["support_answer_policy"]
    history_policy = runtime_value.get("history_policy")
    if schema_version in {4, 5}:
        if history_policy != "deterministic_history_v1":
            raise _invalid_binding()
        runtime["history_policy"] = history_policy
    elif history_policy is not None:
        raise _invalid_binding()
    summary_policy = runtime_value.get("summary_policy")
    if schema_version == 5:
        runtime["summary_policy"] = _parse_summary_policy(summary_policy, primary=primary)
    elif summary_policy is not None:
        raise _invalid_binding()
    delegation = runtime.get("subagents") or runtime.get("research_subagents", {})
    worker_id = delegation.get("worker_model_profile_id")
    worker_plan = None
    worker_policy = None
    if worker_id:
        worker = resolved_spec.get("worker_model")
        if not isinstance(worker, Mapping) or worker.get("profile_id") != worker_id:
            raise _invalid_binding()
        profiles = worker.get("fallback_profiles")
        if not isinstance(profiles, list) or worker.get("retry_policy") != {"max_attempts": 1}:
            raise _invalid_binding()
        worker_plan = ResolvedModelExecutionPlan(
            primary=_parse_profile(worker, workspace_id=workspace_id, primary=True),
            fallbacks=tuple(
                _parse_profile(item, workspace_id=workspace_id, primary=False) for item in profiles
            ),
            retry_policy=RetryPolicy(max_attempts=1),
        )
        if not all(item.capabilities.tool_calling for item in worker_plan.chain) or worker.get(
            "fallback_chain"
        ) != [str(item.id) for item in worker_plan.fallbacks]:
            raise _invalid_binding()
        if "context_policy" in runtime:
            try:
                worker_policy = validate_frozen_context_policy(
                    resolved_spec.get("worker_context_policy"),
                    [worker, *profiles],
                    reserved_output_tokens=context_budget["reserved_output_tokens"],
                )
            except (TypeError, ValueError):
                raise _invalid_binding() from None
    elif "worker_model" in resolved_spec:
        raise _invalid_binding()
    if worker_policy is None and "worker_context_policy" in resolved_spec:
        raise _invalid_binding()
    worker_budget = None
    if profiled:
        # Validate derived fields against the frozen chain, without consulting
        # live model metadata or silently repairing a corrupted snapshot.
        def expected_budget(chain, policy, recall):
            expected = dict(context_budget)
            try:
                limit = (
                    policy["input_limit_tokens"]
                    if policy
                    else fixed_input_limit(chain, expected["reserved_output_tokens"])
                )
                new_publish_budget(
                    expected,
                    runtime["context_budget_sources"],
                    limit,
                    runtime["allocation_profile"],
                    recall,
                )
            except ValueError:
                raise _invalid_binding() from None
            return expected

        recall = dict(memory)
        expected = expected_budget([primary, *fallbacks], runtime.get("context_policy"), recall)
        if expected != context_budget or recall != memory:
            raise _invalid_binding()
        if worker_plan:
            worker_budget = expected_budget(worker_plan.chain, worker_policy, None)
            supplied = resolved_spec.get("worker_context_budget")
            if (
                not isinstance(supplied, Mapping)
                or any(type(value) is not int for value in supplied.values())
                or supplied != worker_budget
            ):
                raise _invalid_binding()
    if worker_budget is None and "worker_context_budget" in resolved_spec:
        raise _invalid_binding()
    extractor = None
    if "extractor_model_profile_id" in memory:
        extractor = _parse_extractor(resolved_spec.get("memory_extractor"), runtime, workspace_id)
        if profiled and extractor.runtime["context_budget"] != expected_budget(
            extractor.model_plan.chain, extractor.runtime.get("context_policy"), None
        ):
            raise _invalid_binding()
    elif "memory_extractor" in resolved_spec:
        raise _invalid_binding()
    return FrozenAgentSpec(
        memory_extractor=extractor,
        worker_context_budget=worker_budget,
        worker_model_plan=worker_plan,
        worker_context_policy=worker_policy,
        model_plan=ResolvedModelExecutionPlan(
            primary=primary,
            fallbacks=fallbacks,
            retry_policy=retry,
        ),
        system_prompt=system_prompt,
        prompt_version=prompt_version,
        runtime=runtime,
        knowledge_bindings=knowledge_bindings,
        wiki_binding=wiki_binding,
    )


def _parse_knowledge_bindings(
    retrieval: Mapping[str, Any], schema_version: int
) -> tuple[FrozenKnowledgeBinding, ...]:
    if schema_version == 1:
        # v1 only published pinned refs. Experiment freeze reads knowledge_bindings
        # directly, so a second binding list could select a different source.
        if (
            "knowledge_bindings" in retrieval
            or retrieval.get("knowledge_binding_mode", "PINNED") != "PINNED"
        ):
            raise _invalid_binding()
        values = retrieval.get("knowledge_snapshots", [])
        if not isinstance(values, list):
            raise _invalid_binding()
        bindings: list[FrozenKnowledgeBinding] = []
        for value in values:
            if not isinstance(value, Mapping) or not value.get("snapshot_hash"):
                raise _invalid_binding()
            try:
                snapshot_id = UUID(str(value["snapshot_id"]))
            except (KeyError, TypeError, ValueError):
                raise _invalid_binding() from None
            bindings.append(
                FrozenKnowledgeBinding(
                    knowledge_base_id=None,
                    binding_mode="PINNED",
                    snapshot_id=snapshot_id,
                    snapshot_hash=str(value["snapshot_hash"]),
                )
            )
        if "knowledge_snapshot_ids" in retrieval and retrieval["knowledge_snapshot_ids"] != [
            item["snapshot_id"] for item in values
        ]:
            raise _invalid_binding()
        return tuple(bindings)

    values = retrieval.get("knowledge_bindings")
    if not isinstance(values, list):
        raise _invalid_binding()
    bindings: list[FrozenKnowledgeBinding] = []
    for value in values:
        if not isinstance(value, Mapping):
            raise _invalid_binding()
        try:
            knowledge_base_id = UUID(str(value["knowledge_base_id"]))
            binding_mode = str(value["binding_mode"])
        except (KeyError, TypeError, ValueError):
            raise _invalid_binding() from None
        if binding_mode == "LATEST":
            if value.get("snapshot_id") is not None or value.get("snapshot_hash") is not None:
                raise _invalid_binding()
            bindings.append(FrozenKnowledgeBinding(knowledge_base_id, binding_mode))
            continue
        if (
            binding_mode != "PINNED"
            or not value.get("snapshot_id")
            or not value.get("snapshot_hash")
        ):
            raise _invalid_binding()
        try:
            snapshot_id = UUID(str(value["snapshot_id"]))
        except (TypeError, ValueError):
            raise _invalid_binding() from None
        bindings.append(
            FrozenKnowledgeBinding(
                knowledge_base_id,
                binding_mode,
                snapshot_id,
                str(value["snapshot_hash"]),
            )
        )
    # Some historical specs omit the mirrors. When present they must describe
    # the same pinned snapshots that the Run will load, in the same order.
    for key, expected in pinned_snapshot_fields(values).items():
        if key in retrieval and retrieval[key] != expected:
            raise _invalid_binding()
    return tuple(bindings)


def _parse_summary_policy(
    value: Any,
    *,
    primary: ResolvedModelExecutionProfile | None = None,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise _invalid_binding()
    keys = frozenset(value)
    if keys not in {_SUMMARY_POLICY_KEYS, _SUMMARY_POLICY_KEYS | _SUMMARY_NON_THINKING_KEYS}:
        raise _invalid_binding()
    for key, expected in SUMMARY_FIELDS.items():
        actual = value[key]
        if (
            isinstance(actual, bool)
            and not isinstance(expected, bool)
            or type(actual) is not type(expected)
            or actual != expected
        ):
            raise _invalid_binding()
    result = dict(SUMMARY_FIELDS)
    if keys == _SUMMARY_POLICY_KEYS:
        return result
    if (
        primary is None
        or primary.provider != SUMMARY_NON_THINKING_PROVIDER
        or primary.model != SUMMARY_NON_THINKING_MODEL
    ):
        raise _invalid_binding()
    for key, expected in _SUMMARY_NON_THINKING_VALUES.items():
        actual = value[key]
        if (
            isinstance(actual, bool)
            and not isinstance(expected, bool)
            or type(actual) is not type(expected)
            or actual != expected
        ):
            raise _invalid_binding()
    result.update(_SUMMARY_NON_THINKING_VALUES)
    return result


def frozen_summary_request_identity(policy: Any) -> dict[str, Any]:
    """Return the server-owned strategy identity for a parsed summary policy."""
    if not isinstance(policy, Mapping):
        raise _invalid_binding()
    candidate_fields = frozenset(policy).intersection(_SUMMARY_NON_THINKING_KEYS)
    default_fields = frozenset({"request_strategy_version", "request_mode"})
    if not candidate_fields or candidate_fields == default_fields:
        if candidate_fields and (
            policy.get("request_strategy_version") != SUMMARY_REQUEST_STRATEGY_VERSION
            or policy.get("request_mode") != "provider_default"
        ):
            raise _invalid_binding()
        return {
            "request_strategy_version": SUMMARY_REQUEST_STRATEGY_VERSION,
            "request_mode": "provider_default",
        }
    if candidate_fields != _SUMMARY_NON_THINKING_KEYS or any(
        policy.get(key) != value or type(policy.get(key)) is not type(value)
        for key, value in _SUMMARY_NON_THINKING_VALUES.items()
    ):
        raise _invalid_binding()
    return dict(_SUMMARY_NON_THINKING_VALUES)


def _parse_wiki_binding(resolved_spec: Mapping[str, Any]) -> FrozenWikiBinding | None:
    value = resolved_spec.get("wiki_binding")
    if value is None:
        return None
    if (
        not isinstance(value, Mapping)
        or type(value.get("schema_version")) is not int
        or value["schema_version"] != 1
    ):
        raise _invalid_binding()
    binding_mode = value.get("binding_mode")
    # A published spec always freezes the resolved publication, whatever the
    # original intent was: an unresolved LATEST section would be a binding the
    # runtime cannot honour, so it is rejected rather than silently skipped.
    if binding_mode not in {"PINNED", "LATEST"} or not value.get("publication_hash"):
        raise _invalid_binding()
    try:
        knowledge_base_id = UUID(str(value["knowledge_base_id"]))
        wiki_publication_id = UUID(str(value["wiki_publication_id"]))
    except (KeyError, TypeError, ValueError):
        raise _invalid_binding() from None
    return FrozenWikiBinding(
        knowledge_base_id=knowledge_base_id,
        binding_mode=str(binding_mode),
        wiki_publication_id=wiki_publication_id,
        publication_hash=str(value["publication_hash"]),
    )


def _parse_extractor(
    value: Any, runtime: dict[str, Any], workspace_id: UUID
) -> FrozenMemoryExtractor:
    keys = {"version", "model", "context_budget"}
    if "context_policy" in runtime:
        keys.add("context_policy")
    if (
        not isinstance(value, Mapping)
        or set(value) != keys
        or value["version"] != MEMORY_EXTRACTOR_VERSION
    ):
        raise _invalid_binding()
    model = value["model"]
    budget = value["context_budget"]
    if (
        not isinstance(model, Mapping)
        or model.get("profile_id") != runtime["memory"]["extractor_model_profile_id"]
        or model.get("retry_policy") != {"max_attempts": 1}
        or type(model["retry_policy"]["max_attempts"]) is not int
        or not isinstance(model.get("fallback_profiles"), list)
        or not isinstance(budget, Mapping)
        or set(budget) != set(_DEFAULT_CONTEXT_BUDGET)
        or any(type(n) is not int or n <= 0 for n in budget.values())
        or budget["reserved_output_tokens"] != runtime["context_budget"]["reserved_output_tokens"]
    ):
        raise _invalid_binding()
    profiles = model["fallback_profiles"]
    plan = ResolvedModelExecutionPlan(
        primary=_parse_profile(model, workspace_id=workspace_id, primary=True),
        fallbacks=tuple(
            _parse_profile(p, workspace_id=workspace_id, primary=False) for p in profiles
        ),
        retry_policy=RetryPolicy(max_attempts=1),
    )
    if (
        model.get("fallback_chain") != [str(p.id) for p in plan.fallbacks]
        or len({p.id for p in plan.chain}) != len(plan.chain)
        or any(
            p.capabilities.max_context_tokens is not None
            and max(budget.values()) >= p.capabilities.max_context_tokens
            for p in plan.chain
        )
    ):
        raise _invalid_binding()
    # Only the extractor's context contract is inherited. There are no agent
    # tools, history or independent recall calls inside the extraction prompt.
    config: dict[str, Any] = {"context_budget": dict(budget)}
    if "allocation_profile" in runtime:
        config["allocation_profile"] = runtime["allocation_profile"]
    try:
        if "context_policy" in runtime:
            config["context_policy"] = validate_frozen_context_policy(
                value["context_policy"],
                [model, *profiles],
                reserved_output_tokens=budget["reserved_output_tokens"],
            )
        else:
            fixed_input_limit(plan.chain, budget["reserved_output_tokens"])
    except (TypeError, ValueError):
        raise _invalid_binding() from None
    return FrozenMemoryExtractor(plan, config)


def _parse_profile(
    value: Any, *, workspace_id: UUID, primary: bool
) -> ResolvedModelExecutionProfile:
    if not isinstance(value, Mapping):
        raise _invalid_binding()
    required = {
        "profile_id",
        "credential_ref",
        "provider",
        "model",
        "temperature",
        "max_tokens",
        "timeout_seconds",
        "capabilities",
    }
    if not required.issubset(value):
        raise _invalid_binding()
    try:
        profile_id = UUID(str(value["profile_id"]))
        credential_ref = UUID(str(value["credential_ref"]))
        # Only publication chooses a concrete adapter. Never backfill legacy
        # snapshots from a live registry, including during evaluation replay.
        capabilities = capabilities_from_mapping(value["capabilities"])
        temperature = Decimal(str(value["temperature"]))
        timeout_seconds = model_timeout_seconds(value["timeout_seconds"])
        max_tokens = value["max_tokens"]
        provider = value["provider"]
        model = value["model"]
        provider_egress = None
        # Presence of this mapping selects a versioned egress policy even when
        # its base_url is null. Policy v1 resolves null from fixed builtins for
        # the frozen provider; absence remains the pre-policy legacy state.
        if "provider_egress" in value:
            raw_provider_egress = value["provider_egress"]
            if (
                not isinstance(raw_provider_egress, Mapping)
                or set(raw_provider_egress) != {"policy_version", "base_url"}
                or raw_provider_egress.get("policy_version") != PROVIDER_EGRESS_POLICY_VERSION
            ):
                raise ValueError
            provider_egress = ProviderEgress(
                policy_version=raw_provider_egress["policy_version"],
                base_url=raw_provider_egress["base_url"],
            )
        if (
            not isinstance(provider, str)
            or not provider
            or not isinstance(model, str)
            or not model
            or isinstance(max_tokens, bool)
            or not isinstance(max_tokens, int)
            or max_tokens <= 0
            or temperature < 0
        ):
            raise ValueError
    except (ArithmeticError, KeyError, TypeError, ValueError):
        raise _invalid_binding() from None
    profile = ResolvedModelExecutionProfile(
        id=profile_id,
        workspace_id=workspace_id,
        provider_credential_id=credential_ref,
        provider=provider,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        timeout_seconds=timeout_seconds,
        capabilities=capabilities,
        provider_egress=provider_egress,
    )
    # Old bindings predate route policy. Recheck new declarations solely
    # against the snapshot, never a live credential or deployment default.
    if (
        capabilities.gateway_adapter is not None
        or capabilities.reasoning_mode is not None
        or capabilities.reasoning_modes
        or capabilities.max_output_tokens is not None
    ):
        route = ProviderRoute(provider, provider_egress.base_url if provider_egress else None)
        try:
            validate_profile_policy(profile, route)
        except ModelGatewayError:
            raise _invalid_binding() from None
    return profile


def _invalid_binding() -> AgentHubError:
    return AgentHubError(
        "AGENT_VERSION_MODEL_BINDING_INVALID",
        "The published model binding is invalid.",
        422,
    )


__all__ = [
    "FrozenAgentSpec",
    "FrozenMemoryExtractor",
    "FrozenKnowledgeBinding",
    "FrozenWikiBinding",
    "SUMMARY_NON_THINKING_COUNTER_ID",
    "SUMMARY_NON_THINKING_COUNTER_REVISION",
    "SUMMARY_NON_THINKING_COUNTER_RUNTIME_VERSION",
    "SUMMARY_NON_THINKING_MODE",
    "SUMMARY_NON_THINKING_MODEL",
    "SUMMARY_NON_THINKING_PROVIDER",
    "SUMMARY_NON_THINKING_ROUTE_ALLOWLIST",
    "SUMMARY_NON_THINKING_STRATEGY_VERSION",
    "SUMMARY_NON_THINKING_TOKENIZER_SHA256",
    "SUMMARY_REQUEST_STRATEGY_VERSION",
    "SUPPORTED_SPEC_SCHEMA_VERSIONS",
    "frozen_summary_request_identity",
    "parse_frozen_agent_spec",
    "verified_agent_spec",
]
