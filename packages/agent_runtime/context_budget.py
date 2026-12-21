"""Provider-neutral context admission for the Agent runtime.

The policy in this module deliberately operates on already frozen model
profiles and provider-neutral model contracts.  It does not know how a
provider tokenizes text, how tools are implemented, or how conversation
messages were produced.  Callers therefore have to provide the category and
exchange-group metadata explicitly.

The default estimator is an offline, language-aware approximation. It is not
a provider tokenizer or a proven upper bound: an admitted request can exceed
its declared window when the provider counts more tokens. The policy accepts
an injected estimator so tests and future adapters can use a verified
provider-specific counter without changing admission semantics.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import tempfile
import unicodedata
from collections.abc import Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol, cast

from packages.agent_runtime.context.micro_compact import DEFAULT_PREVIEW_CHARS, _compact_tool_stub
from packages.agent_runtime.context_allocation import (
    Allocation,
    resolve_allocation,
    validate_profile,
)
from packages.agent_runtime.context_policy import validate_frozen_context_policy
from packages.agent_runtime.evidence_registry import RESEARCH_TOOL
from packages.agent_runtime.frozen import FrozenAgentSpec
from packages.agent_runtime.memory_tools import THREAD_HISTORY_SEARCH
from packages.agent_runtime.rag_evidence import (
    reproject_rag_evidence_payload,
)
from packages.agent_runtime.tool_offload import READ_ARTIFACT, READ_TOOL_ARTIFACT
from packages.core.errors.exceptions import AgentHubError
from packages.knowledge.evidence_plan import EVIDENCE_VIEW_FORMAT, reproject_evidence_view
from packages.memory.contracts import MemoryProjection
from packages.model_gateway.context_metadata import context_metadata_to_mapping
from packages.model_gateway.contracts import (
    ModelMessage,
    ModelToolDefinition,
    ResolvedModelExecutionPlan,
)


class ContextCategory(StrEnum):
    """The explicit semantic category of one context item."""

    RUNTIME_POLICY = "RUNTIME_POLICY"
    SYSTEM_PROMPT = "SYSTEM_PROMPT"
    CURRENT_USER_TASK = "CURRENT_USER_TASK"
    TOOL_DEFINITIONS = "TOOL_DEFINITIONS"
    RAG_EVIDENCE = "RAG_EVIDENCE"
    TOOL_RESULT = "TOOL_RESULT"
    CONVERSATION = "CONVERSATION"
    WORKING_STATE = "WORKING_STATE"
    # Long-term memory injected from an earlier conversation.  Evidence, not
    # instruction: a preference recorded three months ago must never be able to
    # push the question being asked now out of the window, which is exactly
    # what putting it in the mandatory tier would let it do.
    MEMORY = "MEMORY"


MEMORY_PROJECTION_VERSION = "memory_atomic_v1"

_MANDATORY_CATEGORIES = frozenset(
    {
        ContextCategory.RUNTIME_POLICY,
        ContextCategory.SYSTEM_PROMPT,
        ContextCategory.CURRENT_USER_TASK,
        ContextCategory.TOOL_DEFINITIONS,
    }
)
_PROJECTABLE_CATEGORIES = frozenset(
    {ContextCategory.RAG_EVIDENCE, ContextCategory.TOOL_RESULT, ContextCategory.MEMORY}
)
# Content that entered the window from outside the published agent version.
# Tool output is untrusted because a remote system produced it; memory is
# untrusted because a model wrote it.  Neither may promote itself by putting a
# friendlier ``trust`` value in its own payload.
_UNTRUSTED_CATEGORIES = frozenset({ContextCategory.TOOL_RESULT, ContextCategory.MEMORY})
_ALL_CATEGORIES = frozenset(ContextCategory)
_PROJECTION_UNAVAILABLE = object()
_MEMORY_ROOT_KEYS = frozenset({"data_trust", "memories", "note", "truncated", "trust"})
_APPROVAL_FACT_KEYS = frozenset({"approval_decision", "approval_execution"})
_MEMORY_POOL_BUDGET = "MEMORY_POOL_BUDGET"
_CONTEXT_WINDOW_BUDGET = "CONTEXT_WINDOW_BUDGET"
_PRIORITY_JSON_KEYS = frozenset(
    {
        "status",
        "error_code",
        "error",
        "code",
        "evidence_refs",
        "trust",
        "truncated",
    }
)
_PRESERVED_SCALAR_KEYS = frozenset(
    {
        "status",
        "error_code",
        "error",
        "code",
    }
)


@dataclass(frozen=True, slots=True)
class ContextBudgetConfig:
    """Runtime context budget knobs stored in the published runtime policy."""

    reserved_output_tokens: int = 2_000
    max_retrieval_tokens: int = 5_000
    max_tool_result_tokens: int = 4_000
    # None preserves the historical shared memory+retrieval evidence pool.
    # Published versions created with long-term memory enabled carry this
    # server-owned independent cap explicitly.
    max_memory_tokens: int | None = None
    allocation_profile: str = "legacy"

    @classmethod
    def from_runtime(cls, runtime: Mapping[str, Any]) -> ContextBudgetConfig:
        memory = runtime.get("memory", {})
        return cls(
            **runtime.get("context_budget", {}),
            allocation_profile=runtime.get("allocation_profile", "legacy"),
            max_memory_tokens=(
                0 if memory.get("long_term_memory") is False else memory.get("max_memory_tokens")
            ),
        )

    def __post_init__(self) -> None:
        validate_profile(self.allocation_profile)
        for name in (
            "reserved_output_tokens",
            "max_retrieval_tokens",
            "max_tool_result_tokens",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if self.max_memory_tokens is not None and (
            isinstance(self.max_memory_tokens, bool)
            or not isinstance(self.max_memory_tokens, int)
            or self.max_memory_tokens < 0
        ):
            raise ValueError("max_memory_tokens must be a non-negative integer or None")


class TokenEstimator(Protocol):
    """The small provider-neutral surface required by context admission."""

    def estimate(self, text: str) -> int:
        """Return a deterministic non-negative token estimate for ``text``."""


@dataclass(frozen=True, slots=True)
class ApproxTokenEstimator:
    """Deterministic offline language-aware approx-token estimator.

    tokens ~= ceil(wide_chars / 1.6 + other_chars / 4): this charges
    approximately 0.625 units per wide/full-width character and 0.25 per
    other character. It is a heuristic, not a bound on any particular model.

    Still intentionally not an exact provider tokenizer count: no network,
    no tokenizer dependency, byte-for-byte reproducible. Inject a provider
    estimator through ``ContextBudgetPolicy(estimator=...)`` when one is
    ever available offline.
    """

    def estimate(self, text: str) -> int:
        if not isinstance(text, str):
            raise TypeError("TokenEstimator.estimate expects text")
        if not text:
            return 0
        cjk = 0
        for character in text:
            if unicodedata.east_asian_width(character) in ("W", "F"):
                cjk += 1
        return math.ceil(cjk / 1.6 + (len(text) - cjk) / 4)


@dataclass(frozen=True, slots=True)
class ModelFamilyTokenEstimator:
    """Use a locally available family tokenizer when its coverage is explicit.

    Only use resident or locally verified OpenAI encodings. Counts cover text
    fragments, not the provider's complete chat template.
    Other providers, including DeepSeek and Qwen, retain the deterministic
    approximation because the repository's verified DeepSeek tokenizer only
    supports one frozen summary request shape and cannot safely count general
    tool-bearing runtime messages.
    """

    provider: str
    model: str
    fallback: TokenEstimator = field(default_factory=ApproxTokenEstimator)
    _encoder: Any = field(default=None, repr=False, compare=False)

    @classmethod
    def for_model(
        cls,
        provider: str,
        model: str,
        *,
        fallback: TokenEstimator | None = None,
        calibration_scale: float = 1.0,
    ) -> ModelFamilyTokenEstimator:
        """Apply a run-local provider usage scale only to approximate counts."""
        fallback = fallback if fallback is not None else ApproxTokenEstimator()
        if calibration_scale != 1.0:
            # context_calibration imports the estimator protocol from this module.
            from packages.agent_runtime.context_calibration import CalibratedTokenEstimator

            fallback = CalibratedTokenEstimator(fallback, scale=calibration_scale)
        provider_text = str(provider or "").strip().lower()
        model_text = str(model or "").strip()
        encoder = None
        name = _encoding_name(provider_text, model_text.removeprefix("openai/"))
        if name:
            try:
                from tiktoken.registry import ENCODINGS

                # get_encoding / encoding_for_model may download on a cache
                # miss or corruption, even after a successful preflight check.
                encoder = ENCODINGS.get(name) or _disk_encoding(name)
            except (ImportError, OSError, ValueError, RuntimeError, TypeError, AttributeError):
                encoder = None
        return cls(
            provider=provider_text,
            model=model_text,
            fallback=fallback,
            _encoder=encoder,
        )

    @property
    def uses_local_tokenizer(self) -> bool:
        return self._encoder is not None

    def estimate(self, text: str) -> int:
        if not isinstance(text, str):
            raise TypeError("TokenEstimator.estimate expects text")
        if self._encoder is None:
            return self.fallback.estimate(text)
        if not text:
            return 0
        try:
            return len(self._encoder.encode(text, disallowed_special=()))
        except (TypeError, ValueError, RuntimeError, AttributeError, OverflowError):
            # A local encoder must never make admission less available than the
            # provider-neutral estimator when it cannot encode a value.
            return self.fallback.estimate(text)


def _encoding_name(provider: str, model: str) -> str | None:
    if provider not in {"openai", "openai-compatible"}:
        return None
    family = re.sub(r"-[0-9]{4}-[0-9]{2}-[0-9]{2}$", "", model)
    if family in {
        "gpt-4o",
        "gpt-4o-mini",
        "gpt-4.1",
        "gpt-4.1-mini",
        "gpt-4.1-nano",
        "gpt-5",
        "gpt-5-mini",
        "gpt-5-nano",
        "o1",
        "o1-mini",
        "o3",
        "o3-mini",
        "o4-mini",
    }:
        return "o200k_base"
    if family in {"gpt-4", "gpt-4-turbo", "gpt-3.5-turbo"}:
        return "cl100k_base"
    return None


# tiktoken_ext.openai_public (MIT), ordinary-text patterns and pinned rank
# digests. Special tokens are always treated as literal user text.
_LOCAL_BPE = {
    "cl100k_base": (
        "223921b76ee99bde995b7ff738513eef100fb51d18c93597a113bcffe865b2a7",
        r"'(?i:[sdmt]|ll|ve|re)|[^\r\n\p{L}\p{N}]?+\p{L}++|\p{N}{1,3}+|"
        r" ?[^\s\p{L}\p{N}]++[\r\n]*+|\s++$|\s*[\r\n]|\s+(?!\S)|\s",
    ),
    "o200k_base": (
        "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d",
        r"[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]*"
        r"[\p{Ll}\p{Lm}\p{Lo}\p{M}]+(?i:'s|'t|'re|'ve|'m|'ll|'d)?|"
        r"[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]+"
        r"[\p{Ll}\p{Lm}\p{Lo}\p{M}]*(?i:'s|'t|'re|'ve|'m|'ll|'d)?|"
        r"\p{N}{1,3}| ?[^\s\p{L}\p{N}]+[\r\n/]*|\s*[\r\n]+|\s+(?!\S)|\s+",
    ),
}


def _disk_encoding(name: str) -> Any:
    directory = os.getenv("TIKTOKEN_CACHE_DIR", os.getenv("DATA_GYM_CACHE_DIR"))
    if directory is None:
        directory = os.path.join(tempfile.gettempdir(), "data-gym-cache")
    if not directory or directory.startswith(("//", "\\\\")):
        return None
    url = f"https://openaipublic.blob.core.windows.net/encodings/{name}.tiktoken"
    key = hashlib.sha1(url.encode(), usedforsecurity=False).hexdigest()
    path = Path(directory) / key
    if not path.is_file():
        return None
    return _read_encoding(name, path)


@lru_cache(maxsize=2)
def _read_encoding(name: str, path: Path) -> Any:
    from tiktoken import Encoding

    digest, pattern = _LOCAL_BPE[name]
    with path.open("rb") as stream:
        data = stream.read(5_000_000)
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Invalid local tokenizer ranks")
    ranks = {}
    for line in data.splitlines():
        token, rank = line.split()
        ranks[base64.b64decode(token)] = int(rank)
    return Encoding(name, pat_str=pattern, mergeable_ranks=ranks, special_tokens={})


# Deprecated alias: the old name described byte counting, which this no
# longer does. Kept so existing imports keep working; new code should use
# the honest name.
Utf8ByteTokenEstimator = ApproxTokenEstimator


@dataclass(frozen=True, slots=True)
class ContextMessage:
    """A model message with the metadata admission must not infer.

    ``exchange_group`` is an opaque caller-owned key.  Messages in one group
    are admitted or dropped together.  In particular, an assistant tool-call
    message and its tool observations must be put in the same group.
    """

    message: ModelMessage
    category: ContextCategory
    exchange_group: Hashable | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.message, ModelMessage):
            raise TypeError("message must be a ModelMessage")
        object.__setattr__(self, "category", _coerce_category(self.category))
        if self.exchange_group is not None:
            try:
                hash(self.exchange_group)
            except TypeError:
                raise TypeError("exchange_group must be hashable") from None

    @property
    def role(self) -> str:
        return self.message.role

    @property
    def content(self) -> str | None:
        return self.message.content


# These names make the explicit metadata contract discoverable without
# forcing callers to choose between common terminology.
type CategorizedMessage = ContextMessage
type ContextItem = ContextMessage


@dataclass(frozen=True, slots=True)
class ContextBudgetUsage:
    """Numeric admission telemetry; message text is intentionally absent."""

    context_limit: int | None
    reserved_output: int
    available_input: int
    estimated_input_before: int
    estimated_input_after: int
    truncated: bool
    dropped_exchange_count: int
    estimated_by_category: Mapping[ContextCategory, int] = field(default_factory=dict)
    retained_by_category: Mapping[ContextCategory, int] = field(default_factory=dict)
    truncated_by_category: Mapping[ContextCategory, int] = field(default_factory=dict)
    # Estimated share of the model window used by the admitted context
    # (0.0-1.0). With byte-per-unit accounting this collapsed to a few
    # percent on real Chinese traffic while the window looked "full";
    # keeping it in the trace makes that failure mode visible forever.
    window_utilization: float = 0.0
    context_policy_version: str | None = None
    model_available_input: int | None = None
    allocation_profile: str = "legacy"

    def __post_init__(self) -> None:
        numeric = (
            self.reserved_output,
            self.available_input,
            self.estimated_input_before,
            self.estimated_input_after,
            self.dropped_exchange_count,
        )
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in numeric
        ):
            raise ValueError("context usage counts must be non-negative integers")
        if self.context_limit is not None and (
            isinstance(self.context_limit, bool)
            or not isinstance(self.context_limit, int)
            or self.context_limit < 0
        ):
            raise ValueError("context limit must be a non-negative integer or unknown")
        if self.context_policy_version is None:
            if self.context_limit is None or self.reserved_output > self.context_limit:
                raise ValueError("reserved output cannot exceed context limit")
            if self.available_input != self.context_limit - self.reserved_output:
                raise ValueError("available input must equal context limit minus reserved output")
        elif (
            self.context_policy_version != "adaptive_context_v1"
            or isinstance(self.model_available_input, bool)
            or not isinstance(self.model_available_input, int)
            or not 0 < self.available_input <= self.model_available_input
        ):
            raise ValueError("adaptive input must fit its frozen model intersection")
        if self.estimated_input_after > self.available_input:
            raise ValueError("admitted input cannot exceed available input")
        for name in (
            "estimated_by_category",
            "retained_by_category",
            "truncated_by_category",
        ):
            value = getattr(self, name)
            normalized: dict[ContextCategory, int] = {}
            for category, count in value.items():
                category = _coerce_category(category)
                if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                    raise ValueError(f"{name} values must be non-negative integers")
                normalized[category] = count
            object.__setattr__(self, name, MappingProxyType(normalized))

    @property
    def estimated_input_by_category(self) -> Mapping[ContextCategory, int]:
        return self.estimated_by_category

    @property
    def retained_input_by_category(self) -> Mapping[ContextCategory, int]:
        return self.retained_by_category

    @property
    def truncated_input_by_category(self) -> Mapping[ContextCategory, int]:
        return self.truncated_by_category

    @property
    def estimated_tokens_by_category(self) -> Mapping[ContextCategory, int]:
        return self.estimated_by_category

    @property
    def retained_tokens_by_category(self) -> Mapping[ContextCategory, int]:
        return self.retained_by_category

    @property
    def truncated_tokens_by_category(self) -> Mapping[ContextCategory, int]:
        return self.truncated_by_category


@dataclass(frozen=True, slots=True)
class MemoryAdmission:
    """Text-free attribution for memory after final context admission."""

    projection_version: str = MEMORY_PROJECTION_VERSION
    selected_ids: tuple[str, ...] = ()
    admitted_ids: tuple[str, ...] = ()
    dropped_reasons: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.projection_version != MEMORY_PROJECTION_VERSION:
            raise ValueError(f"unsupported memory projection version: {self.projection_version!r}")

        selected = _validate_memory_identity_tuple(self.selected_ids, "selected_ids")
        admitted = _validate_memory_identity_tuple(self.admitted_ids, "admitted_ids")
        selected_set = set(selected)
        admitted_set = set(admitted)
        if not admitted_set.issubset(selected_set):
            raise ValueError("admitted_ids must be a subset of selected_ids")

        raw_reasons = self.dropped_reasons
        if not isinstance(raw_reasons, Mapping):
            raise TypeError("dropped_reasons must be a mapping")
        dropped_set = selected_set - admitted_set
        reasons: dict[str, str] = {}
        for memory_id, reason in raw_reasons.items():
            if not isinstance(memory_id, str):
                raise TypeError("dropped_reasons keys must be memory id strings")
            if not isinstance(reason, str) or not reason:
                raise ValueError("dropped_reasons values must be non-empty strings")
            reasons[memory_id] = reason
        if set(reasons) != dropped_set:
            raise ValueError("dropped_reasons must contain exactly one reason per dropped id")

        ordered_reasons = {
            memory_id: reasons[memory_id] for memory_id in selected if memory_id in reasons
        }
        object.__setattr__(self, "selected_ids", selected)
        object.__setattr__(self, "admitted_ids", admitted)
        object.__setattr__(self, "dropped_reasons", MappingProxyType(ordered_reasons))

    @property
    def admitted_positions(self) -> tuple[int, ...]:
        """Zero-based positions in the pre-budget selection, never in the compacted list."""
        positions = {key: index for index, key in enumerate(self.selected_ids)}
        return tuple(positions[key] for key in self.admitted_ids)


@dataclass(frozen=True, slots=True)
class ContextAdmissionResult:
    """The provider-neutral model input after budget admission."""

    messages: tuple[ModelMessage, ...]
    tool_definitions: tuple[ModelToolDefinition, ...]
    usage: ContextBudgetUsage
    # Stable semantic metadata for callers that must recompute conversation
    # telemetry after projection. An empty tuple keeps pre-existing callers
    # source-compatible.
    message_categories: tuple[ContextCategory, ...] = ()
    memory_admission: MemoryAdmission | None = None

    def __post_init__(self) -> None:
        messages = tuple(self.messages)
        tools = tuple(self.tool_definitions)
        categories = tuple(self.message_categories)
        if any(not isinstance(message, ModelMessage) for message in messages):
            raise TypeError("messages must contain ModelMessage values")
        if any(not isinstance(tool, ModelToolDefinition) for tool in tools):
            raise TypeError("tool_definitions must contain ModelToolDefinition values")
        if not isinstance(self.usage, ContextBudgetUsage):
            raise TypeError("usage must be ContextBudgetUsage")
        if categories and len(categories) != len(messages):
            raise ValueError("message_categories must contain one category per message")
        if self.memory_admission is not None and not isinstance(
            self.memory_admission, MemoryAdmission
        ):
            raise TypeError("memory_admission must be MemoryAdmission or None")
        normalized_categories = tuple(_coerce_category(category) for category in categories)
        object.__setattr__(self, "messages", messages)
        object.__setattr__(self, "tool_definitions", tools)
        object.__setattr__(self, "message_categories", normalized_categories)

    @property
    def admitted_messages(self) -> tuple[ModelMessage, ...]:
        return self.messages

    @property
    def admitted_tool_definitions(self) -> tuple[ModelToolDefinition, ...]:
        return self.tool_definitions


@dataclass(frozen=True, slots=True)
class _NormalizedMessage:
    item: ContextMessage
    index: int
    raw_tokens: int
    admitted_message: ModelMessage | None = None
    admitted_tokens: int = 0
    was_projected: bool = False
    memory_admitted_ids: tuple[str, ...] = ()
    memory_pool_dropped_ids: tuple[str, ...] = ()
    memory_truncated: bool = False

    @property
    def category(self) -> ContextCategory:
        return self.item.category

    @property
    def group(self) -> Hashable:
        if self.item.exchange_group is not None:
            return self.item.exchange_group
        # A missing group is intentionally not inferred from roles, text, or
        # tool names.  Each ungrouped message is its own atomic exchange.
        return ("__ungrouped_context_message__", self.index)


@dataclass(frozen=True, slots=True)
class _ToolEstimate:
    tool_name: str
    total: int
    name: int
    description: int
    schema: int


@dataclass(frozen=True, slots=True)
class _MemoryPayload:
    note: str | None
    candidates: tuple[MemoryProjection, ...]
    truncated: bool


def render_memory_content(
    entries: list[dict[str, str]], *, note: str | None, truncated: bool = False
) -> str:
    """Use the same untrusted envelope for history planning and final admission."""
    content: dict[str, Any] = {"memories": entries, "trust": "UNTRUSTED"}
    if note is not None:
        content["note"] = note
    if truncated:
        content["truncated"] = True
    return _json_dumps(content)


class ContextBudgetPolicy:
    """Admit explicitly categorized context against a frozen model chain."""

    def __init__(
        self,
        frozen_spec: FrozenAgentSpec | ResolvedModelExecutionPlan | Iterable[Any] | None = None,
        config: ContextBudgetConfig | None = None,
        *,
        model_plan: ResolvedModelExecutionPlan | None = None,
        estimator: TokenEstimator | None = None,
        profiles: Iterable[Any] | None = None,
    ) -> None:
        supplied = [value for value in (frozen_spec, model_plan, profiles) if value is not None]
        if len(supplied) != 1:
            raise TypeError("provide exactly one of frozen_spec, model_plan, or profiles")
        self._profile_source = supplied[0]
        runtime = getattr(self._profile_source, "runtime", {})
        if not isinstance(runtime, Mapping):
            runtime = {}
        policy = runtime.get("context_policy")
        profile = runtime.get("allocation_profile")
        worker_budget = getattr(self._profile_source, "worker_context_budget", None)
        if (
            worker_budget is not None
            and self._profile_source.model_plan is self._profile_source.worker_model_plan
        ):
            # Research dispatch replaces the parent plan with its frozen worker plan.
            config = ContextBudgetConfig(
                **worker_budget, allocation_profile=profile, max_memory_tokens=0
            )
        elif (
            policy is not None
            or profile
            or runtime.get("memory", {}).get("long_term_memory") is False
            or runtime.get("memory", {}).get("max_memory_tokens") is not None
        ):
            frozen = ContextBudgetConfig.from_runtime(runtime)
            if config is None:
                config = frozen
            else:
                # A retry can tighten caps. A caller passing only the numeric
                # budget must never re-enable shared recall on a new version.
                if frozen.max_memory_tokens is not None:
                    config = replace(
                        config,
                        max_memory_tokens=min(
                            frozen.max_memory_tokens,
                            config.max_memory_tokens
                            if config.max_memory_tokens is not None
                            else frozen.max_memory_tokens,
                        ),
                    )
                if profile:
                    config = replace(
                        config,
                        allocation_profile=profile,
                        reserved_output_tokens=frozen.reserved_output_tokens,
                        max_retrieval_tokens=min(
                            config.max_retrieval_tokens, frozen.max_retrieval_tokens
                        ),
                        max_tool_result_tokens=min(
                            config.max_tool_result_tokens, frozen.max_tool_result_tokens
                        ),
                    )
        self.config = config or ContextBudgetConfig()
        self.estimator: TokenEstimator = estimator or Utf8ByteTokenEstimator()
        if not hasattr(self.estimator, "estimate"):
            raise TypeError("estimator must implement estimate(text)")
        self.context_policy = None
        if policy is not None:
            try:
                self.context_policy = validate_frozen_context_policy(
                    policy,
                    [
                        {
                            "profile_id": str(profile.id),
                            "credential_ref": str(profile.provider_credential_id),
                            "provider": profile.provider,
                            "model": profile.model,
                            "max_tokens": profile.max_tokens,
                            "capabilities": {
                                "tool_calling": profile.capabilities.tool_calling,
                                "streaming": profile.capabilities.streaming,
                                "structured_output": profile.capabilities.structured_output,
                                "vision": profile.capabilities.vision,
                                "max_context_tokens": profile.capabilities.max_context_tokens,
                                **(
                                    {
                                        "context_metadata": context_metadata_to_mapping(
                                            profile.capabilities.context_metadata
                                        )
                                    }
                                    if profile.capabilities.context_metadata is not None
                                    else {}
                                ),
                            },
                        }
                        for profile in self._profiles()
                    ],
                    reserved_output_tokens=self.config.reserved_output_tokens,
                )
            except (TypeError, ValueError, AttributeError):
                raise AgentHubError(
                    "AGENT_CONTEXT_POLICY_INVALID", "The frozen context policy is invalid.", 422
                ) from None

    @classmethod
    def from_frozen_spec(
        cls,
        frozen_spec: FrozenAgentSpec,
        config: ContextBudgetConfig | None = None,
        *,
        estimator: TokenEstimator | None = None,
    ) -> ContextBudgetPolicy:
        return cls(frozen_spec, config, estimator=estimator)

    @property
    def context_limit(self) -> int | None:
        return self._effective_context_limit()

    @property
    def effective_context_limit(self) -> int | None:
        return self.context_limit

    @property
    def reserved_output_tokens(self) -> int:
        return self._effective_reserved_output()

    @property
    def effective_reserved_output_tokens(self) -> int:
        return self.reserved_output_tokens

    def admit(
        self,
        messages: Sequence[ModelMessage | ContextMessage] = (),
        categories: Sequence[ContextCategory] | Mapping[int, ContextCategory] | None = None,
        exchange_groups: Sequence[Hashable | None] | Mapping[int, Hashable | None] | None = None,
        tool_definitions: Sequence[ModelToolDefinition] = (),
        *,
        input_cap_tokens: int | None = None,
    ) -> ContextAdmissionResult:
        """Return the admitted messages and tools.

        Raw ``ModelMessage`` values require parallel ``categories`` and may
        optionally receive parallel ``exchange_groups``.  Alternatively,
        callers can pass ``ContextMessage`` values, which carry both pieces of
        metadata inline.  No category is inferred from message text, roles, or
        tool names. For overflow recovery pass the original categorized
        inputs with a cap below the rejected estimated_input_after. This
        tightens selection only. Frozen limits and usage denominators stay
        intact, and mandatory or newest-exchange overflow still raises.
        """

        normalized = self._normalize_messages(messages, categories, exchange_groups)
        memory_payloads = self._validate_memory_payloads(normalized)
        tools = tuple(tool_definitions)
        if any(not isinstance(tool, ModelToolDefinition) for tool in tools):
            raise TypeError("tool_definitions must contain ModelToolDefinition values")
        if input_cap_tokens is not None and (
            type(input_cap_tokens) is not int or input_cap_tokens <= 0
        ):
            raise ValueError("input_cap_tokens must be a positive integer")
        return self._admit_normalized(normalized, tools, memory_payloads, input_cap_tokens)

    def admit_context(
        self,
        messages: Sequence[ModelMessage | ContextMessage] = (),
        categories: Sequence[ContextCategory] | Mapping[int, ContextCategory] | None = None,
        exchange_groups: Sequence[Hashable | None] | Mapping[int, Hashable | None] | None = None,
        tool_definitions: Sequence[ModelToolDefinition] = (),
    ) -> ContextAdmissionResult:
        """Descriptive alias for :meth:`admit` used by runtime integrations."""

        return self.admit(messages, categories, exchange_groups, tool_definitions)

    def _normalize_messages(
        self,
        messages: Sequence[ModelMessage | ContextMessage],
        categories: Sequence[ContextCategory] | Mapping[int, ContextCategory] | None,
        exchange_groups: Sequence[Hashable | None] | Mapping[int, Hashable | None] | None,
    ) -> tuple[ContextMessage, ...]:
        if isinstance(messages, (str, bytes)):
            raise TypeError("messages must be a sequence of ModelMessage values")
        values = tuple(messages)
        if categories is not None and len(values) != _metadata_length(categories):
            raise ValueError("categories must contain one value per message")
        if exchange_groups is not None and len(values) != _metadata_length(exchange_groups):
            raise ValueError("exchange_groups must contain one value per message")

        normalized: list[ContextMessage] = []
        for index, value in enumerate(values):
            if isinstance(value, ContextMessage):
                category = value.category
                group = value.exchange_group
                if categories is not None and _metadata_at(categories, index) != category:
                    raise ValueError("inline category conflicts with categories")
                if exchange_groups is not None and _metadata_at(exchange_groups, index) != group:
                    raise ValueError("inline exchange_group conflicts with exchange_groups")
                normalized.append(value)
                continue
            if not isinstance(value, ModelMessage):
                raise TypeError("messages must contain ModelMessage or ContextMessage values")
            if categories is None:
                raise ValueError(
                    "categories are required for raw messages; context categories must be explicit"
                )
            category = _coerce_category(_metadata_at(categories, index))
            group = None if exchange_groups is None else _metadata_at(exchange_groups, index)
            if group is not None:
                try:
                    hash(group)
                except TypeError:
                    raise TypeError("exchange_group must be hashable") from None
            normalized.append(
                ContextMessage(message=value, category=category, exchange_group=group)
            )
        _validate_atomic_tool_groups(normalized)
        return tuple(normalized)

    @staticmethod
    def _validate_memory_payloads(
        messages: tuple[ContextMessage, ...],
    ) -> Mapping[int, _MemoryPayload]:
        """Parse every explicit MEMORY payload before any budget decision."""

        parsed: dict[int, _MemoryPayload] = {}
        seen_ids: set[str] = set()
        for index, item in enumerate(messages):
            if item.category is not ContextCategory.MEMORY:
                continue
            message = item.message
            if message.name is not None or message.tool_calls or message.tool_call_id is not None:
                raise _memory_payload_invalid()
            if message.role != "system":
                raise AgentHubError(
                    "AGENT_HISTORY_CONTEXT_INSUFFICIENT",
                    "The memory context cannot be admitted with this role.",
                    422,
                )
            payload = _parse_memory_payload(message.content)
            for candidate in payload.candidates:
                if candidate.id in seen_ids:
                    raise _memory_payload_invalid()
                seen_ids.add(candidate.id)
            parsed[index] = payload
        return parsed

    def _admit_normalized(
        self,
        messages: tuple[ContextMessage, ...],
        tools: tuple[ModelToolDefinition, ...],
        memory_payloads: Mapping[int, _MemoryPayload],
        input_cap_tokens: int | None,
    ) -> ContextAdmissionResult:
        context_limit = self._effective_context_limit()
        reserved_output = self._effective_reserved_output()
        if self.context_policy is not None:
            available_input = self.context_policy["input_limit_tokens"]
        elif context_limit is not None and reserved_output < context_limit:
            available_input = context_limit - reserved_output
        else:
            raise _budget_exceeded(
                "Reserved output tokens must be smaller than the effective context limit."
            )
        selection_limit = min(available_input, input_cap_tokens or available_input)
        request_overhead = self._protocol_overhead("request_overhead_tokens")

        tool_estimates = tuple(self._estimate_tool(tool) for tool in tools)
        raw_items = tuple(
            _NormalizedMessage(
                item=item,
                index=index,
                raw_tokens=self._estimate_message(item.message),
            )
            for index, item in enumerate(messages)
        )

        estimated_by_category = {category: 0 for category in ContextCategory}
        for item in raw_items:
            estimated_by_category[item.category] += item.raw_tokens
        estimated_by_category[ContextCategory.TOOL_DEFINITIONS] += sum(
            estimate.total for estimate in tool_estimates
        )
        estimated_by_category[ContextCategory.RUNTIME_POLICY] += request_overhead
        estimated_input_before = sum(estimated_by_category.values())

        mandatory_items = tuple(
            item for item in raw_items if item.category in _MANDATORY_CATEGORIES
        )
        mandatory_message_tokens = sum(item.raw_tokens for item in mandatory_items)
        mandatory_tool_tokens = sum(estimate.total for estimate in tool_estimates)
        mandatory_total = mandatory_message_tokens + mandatory_tool_tokens + request_overhead
        caps = resolve_allocation(available_input, self.config.allocation_profile)
        mandatory_limit = min(selection_limit, caps.mandatory) if caps else selection_limit
        if mandatory_total > mandatory_limit:
            raise _mandatory_overflow(
                mandatory_total=mandatory_total,
                available_input=mandatory_limit,
                tool_estimates=tool_estimates,
            )

        projected = self._project_optional_items(raw_items, memory_payloads, caps)
        selected, dropped_exchange_count = self._select_items(
            projected,
            caps=caps,
            mandatory_total=mandatory_total,
            available_input=selection_limit,
        )
        selected_indices = {item.index for item in selected}

        retained_by_category = {category: 0 for category in ContextCategory}
        truncated_by_category = {category: 0 for category in ContextCategory}
        selected_by_index = {item.index: item for item in selected}
        for item in raw_items:
            if item.index in selected_indices:
                selected_item = selected_by_index[item.index]
                retained = selected_item.admitted_tokens
                retained_by_category[item.category] += retained
                if item.category is not ContextCategory.MEMORY or selected_item.memory_truncated:
                    truncated_by_category[item.category] += max(item.raw_tokens - retained, 0)
            else:
                truncated_by_category[item.category] += item.raw_tokens
        retained_by_category[ContextCategory.TOOL_DEFINITIONS] = mandatory_tool_tokens + sum(
            item.admitted_tokens
            for item in selected
            if item.category is ContextCategory.TOOL_DEFINITIONS
        )
        truncated_by_category[ContextCategory.TOOL_DEFINITIONS] = 0
        retained_by_category[ContextCategory.RUNTIME_POLICY] += request_overhead

        admitted = tuple(
            item
            for item in sorted(selected, key=lambda item: item.index)
            if item.admitted_message is not None
        )
        admitted_messages = tuple(item.admitted_message for item in admitted)
        message_categories = tuple(item.category for item in admitted)
        estimated_input_after = (
            mandatory_tool_tokens
            + request_overhead
            + sum(item.admitted_tokens for item in selected)
        )
        if estimated_input_after > selection_limit:
            raise _budget_exceeded(
                "Context admission exceeded the available input budget after projection."
            )

        truncated = any(value > 0 for value in truncated_by_category.values())
        usage = ContextBudgetUsage(
            allocation_profile=self.config.allocation_profile,
            context_limit=context_limit,
            reserved_output=reserved_output,
            available_input=available_input,
            estimated_input_before=estimated_input_before,
            estimated_input_after=estimated_input_after,
            truncated=truncated,
            dropped_exchange_count=dropped_exchange_count,
            estimated_by_category=estimated_by_category,
            retained_by_category=retained_by_category,
            truncated_by_category=truncated_by_category,
            window_utilization=(
                estimated_input_after / available_input
                if self.context_policy is not None
                else estimated_input_after / context_limit
                if context_limit
                else 0.0
            ),
            context_policy_version=(
                self.context_policy["policy_version"] if self.context_policy is not None else None
            ),
            model_available_input=(
                self.context_policy["model_available_input_tokens"]
                if self.context_policy is not None
                else None
            ),
        )
        return ContextAdmissionResult(
            messages=admitted_messages,
            tool_definitions=tools,
            usage=usage,
            message_categories=message_categories,
            memory_admission=_memory_admission(
                raw_items,
                projected,
                selected,
                memory_payloads,
            ),
        )

    def _project_optional_items(
        self,
        items: tuple[_NormalizedMessage, ...],
        memory_payloads: Mapping[int, _MemoryPayload],
        caps: Allocation | None,
    ) -> tuple[_NormalizedMessage, ...]:
        projected: list[_NormalizedMessage] = []
        # Old specs keep the shared evidence pool for hash and behaviour
        # compatibility. New memory-enabled specs carry an independent cap so
        # a large memory set cannot starve current retrieval evidence.
        memory_limit = self.config.max_memory_tokens
        if caps:
            memory_limit = min(
                caps.memory, memory_limit if memory_limit is not None else caps.memory
            )
        if memory_limit is None:
            pools = {
                "evidence": self.config.max_retrieval_tokens,
                "tool_result": self.config.max_tool_result_tokens,
            }
            allocations = (
                (ContextCategory.MEMORY, "evidence"),
                (ContextCategory.RAG_EVIDENCE, "evidence"),
                (ContextCategory.TOOL_RESULT, "tool_result"),
            )
        else:
            pools = {
                "memory": memory_limit,
                "evidence": self.config.max_retrieval_tokens,
                "tool_result": self.config.max_tool_result_tokens,
            }
            allocations = (
                (ContextCategory.MEMORY, "memory"),
                (ContextCategory.RAG_EVIDENCE, "evidence"),
                (ContextCategory.TOOL_RESULT, "tool_result"),
            )
        if caps:
            pools["evidence"] = min(pools["evidence"], caps.retrieval)
            pools["tool_result"] = min(pools["tool_result"], caps.tool)
        history_groups = {
            (item.group, call.provider_tool_call_id)
            for item in items
            for call in item.item.message.tool_calls
            if call.name == THREAD_HISTORY_SEARCH
            or (
                call.name in (READ_ARTIFACT, READ_TOOL_ARTIFACT)
                and str(call.arguments.get("artifact_ref", "")).strip().startswith("history-")
            )
        }
        memory_group_truncated = False
        for category, pool in allocations:
            remaining = pools[pool]
            category_items = [item for item in items if item.category is category]
            if category in (ContextCategory.TOOL_RESULT, ContextCategory.RAG_EVIDENCE):
                # Newer observations belong to the newest exchange more often
                # than older observations do.  Allocate this independent cap
                # newest-first so an old result cannot starve the current turn.
                # The same holds for retrieval evidence: a second, refined
                # search in a later round is the one the model is acting on,
                # and allocating old-first let a stale first search consume the
                # shared evidence pool down to a bare truncation marker.
                category_items.reverse()
            siblings: dict[Hashable, int] = {}
            if category is ContextCategory.TOOL_RESULT:
                # Parallel replies are admitted atomically. Price smaller replies
                # first within each newest-first exchange, sharing the residual
                # among its remaining siblings. Output order follows item.index.
                exchanges: dict[Hashable, list[_NormalizedMessage]] = {}
                for item in category_items:
                    exchanges.setdefault(item.group, []).append(item)
                category_items = []
                for group, replies in exchanges.items():
                    siblings[group] = len(replies)
                    category_items.extend(sorted(replies, key=lambda reply: reply.raw_tokens))
            for item in category_items:
                if category is ContextCategory.MEMORY:
                    (
                        admitted_message,
                        admitted_tokens,
                        memory_admitted_ids,
                        memory_pool_dropped_ids,
                        memory_truncated,
                    ) = self._project_memory_message(
                        item.item,
                        remaining,
                        memory_payloads[item.index],
                        group_truncated=memory_group_truncated,
                    )
                    if memory_truncated:
                        memory_group_truncated = True
                else:
                    share = remaining
                    if category is ContextCategory.TOOL_RESULT:
                        share //= siblings[item.group]
                        siblings[item.group] -= 1
                    admitted_message, admitted_tokens = self._project_message(
                        item.item,
                        share,
                        category,
                        evidence_budget=pools["evidence"],
                        history_result=(
                            item.group, item.item.message.tool_call_id
                        ) in history_groups,
                    )
                    memory_admitted_ids = ()
                    memory_pool_dropped_ids = ()
                    memory_truncated = False
                message = item.item.message
                was_projected = admitted_message != message
                if admitted_message is None or admitted_tokens > remaining:
                    admitted_message = None
                    admitted_tokens = 0
                    was_projected = True
                if admitted_message is not None:
                    remaining -= admitted_tokens
                    if (
                        category is ContextCategory.TOOL_RESULT
                        and admitted_message.name == RESEARCH_TOOL
                    ):
                        wrapper = json.loads(admitted_message.content or "null")
                        data = wrapper.get("data") if isinstance(wrapper, dict) else None
                        if isinstance(data, dict) and "research_evidence" in data:
                            pools["evidence"] -= _json_estimate(
                                data["research_evidence"], self.estimator
                            )
                projected.append(
                    replace(
                        item,
                        admitted_message=admitted_message,
                        admitted_tokens=admitted_tokens,
                        was_projected=was_projected,
                        memory_admitted_ids=memory_admitted_ids,
                        memory_pool_dropped_ids=memory_pool_dropped_ids,
                        memory_truncated=memory_truncated,
                    )
                )
            pools[pool] = remaining

        projected_by_index = {item.index: item for item in projected}
        result: list[_NormalizedMessage] = []
        for item in items:
            if item.category in _MANDATORY_CATEGORIES:
                result.append(
                    replace(
                        item,
                        admitted_message=item.item.message,
                        admitted_tokens=item.raw_tokens,
                    )
                )
            elif item.category in _PROJECTABLE_CATEGORIES:
                result.append(projected_by_index[item.index])
            else:
                result.append(
                    replace(
                        item,
                        admitted_message=item.item.message,
                        admitted_tokens=item.raw_tokens,
                    )
                )
        return tuple(result)

    def _project_memory_message(
        self,
        item: ContextMessage,
        budget: int,
        payload: _MemoryPayload,
        *,
        group_truncated: bool,
    ) -> tuple[ModelMessage | None, int, tuple[str, ...], tuple[str, ...], bool]:
        """Fit complete memory entries in frozen order under the memory pool."""

        if budget <= 0:
            return None, 0, (), tuple(candidate.id for candidate in payload.candidates), True

        selected: list[MemoryProjection] = []
        rejected: list[str] = []
        for candidate in payload.candidates:
            candidate_selected = (*selected, candidate)
            required = self._memory_projection(
                item.message,
                payload,
                candidate_selected,
                include_note=False,
                include_truncated=group_truncated or payload.truncated or bool(rejected),
            )
            if required is not None and required[1] <= budget:
                selected.append(candidate)
            else:
                rejected.append(candidate.id)
                while selected:
                    retained = self._memory_projection(
                        item.message,
                        payload,
                        tuple(selected),
                        include_note=False,
                        include_truncated=True,
                    )
                    if retained is not None and retained[1] <= budget:
                        break
                    rejected.append(selected.pop().id)

        projected, projected_tokens = self._memory_projection(
            item.message,
            payload,
            tuple(selected),
            include_note=False,
            include_truncated=group_truncated or bool(rejected) or payload.truncated,
        )
        if projected is None:
            projected, projected_tokens = self._memory_projection(
                item.message,
                payload,
                (),
                include_note=False,
                include_truncated=(
                    group_truncated or bool(payload.candidates) or payload.truncated
                ),
            )
        if projected is None or projected_tokens > budget:
            return (
                None,
                0,
                (),
                (
                    *rejected,
                    *(candidate.id for candidate in selected),
                ),
                True,
            )

        with_note = self._memory_projection(
            item.message,
            payload,
            tuple(selected),
            include_note=True,
            include_truncated=group_truncated or bool(rejected) or payload.truncated,
        )
        if with_note is not None and with_note[1] <= budget:
            projected, projected_tokens = with_note

        admitted_ids = tuple(candidate.id for candidate in selected)
        was_truncated = group_truncated or bool(rejected) or payload.truncated
        return projected, projected_tokens, admitted_ids, tuple(rejected), was_truncated

    def _memory_projection(
        self,
        message: ModelMessage,
        payload: _MemoryPayload,
        selected: tuple[MemoryProjection, ...],
        *,
        include_note: bool,
        include_truncated: bool,
    ) -> tuple[ModelMessage, int] | None:
        content = render_memory_content(
            [candidate.as_payload() for candidate in selected],
            note=payload.note if include_note else None,
            truncated=include_truncated,
        )
        projected_message = replace(message, content=content)
        estimated = self._estimate_message(projected_message)
        return projected_message, estimated

    def _select_items(
        self,
        items: tuple[_NormalizedMessage, ...],
        *,
        caps: Allocation | None,
        mandatory_total: int,
        available_input: int,
    ) -> tuple[tuple[_NormalizedMessage, ...], int]:
        budget = available_input - mandatory_total
        groups: dict[Hashable, list[_NormalizedMessage]] = {}
        first_index: dict[Hashable, int] = {}
        for item in items:
            if item.category in _MANDATORY_CATEGORIES:
                continue
            groups.setdefault(item.group, []).append(item)
            first_index.setdefault(item.group, item.index)

        conversation_groups = [
            group
            for group, group_items in groups.items()
            if any(item.category is ContextCategory.CONVERSATION for item in group_items)
        ]
        newest_group = max(conversation_groups, key=lambda group: first_index[group], default=None)

        selected_groups: set[Hashable] = set()
        # Charge only actual dialogue, never the RAG/tool observations that
        # must accompany an assistant call atomically.
        dialogue = {
            group: sum(
                item.admitted_tokens
                for item in groups[group]
                if item.category is ContextCategory.CONVERSATION
            )
            for group in conversation_groups
        }

        # The newest conversation exchange is the one user-visible continuity
        # guarantee.  It is selected first and can never be displaced by old
        # evidence or old conversation groups.
        if newest_group is not None:
            newest_items = groups[newest_group]
            if any(item.admitted_message is None for item in newest_items):
                raise _budget_exceeded(
                    "The newest conversation exchange could not be admitted atomically."
                )
            newest_tokens = sum(item.admitted_tokens for item in newest_items)
            if newest_tokens > budget or (caps and dialogue[newest_group] > caps.conversation):
                raise _budget_exceeded(
                    "The newest conversation exchange cannot fit in the available input budget."
                )

        # Start with every eligible conversation exchange, then remove the
        # oldest groups until the remaining budget is satisfied.  This keeps
        # a newest suffix instead of accidentally retaining an old group while
        # dropping a newer, larger middle group.
        eligible_conversation_groups = [
            group
            for group in conversation_groups
            if all(item.admitted_message is not None for item in groups[group])
        ]
        selected_conversation_groups = set(eligible_conversation_groups)
        conversation_tokens = sum(
            sum(item.admitted_tokens for item in groups[group])
            for group in selected_conversation_groups
        )
        dialogue_tokens = sum(dialogue[group] for group in selected_conversation_groups)
        while selected_conversation_groups and (
            conversation_tokens > budget or (caps and dialogue_tokens > caps.conversation)
        ):
            oldest = min(selected_conversation_groups, key=lambda key: first_index[key])
            selected_conversation_groups.remove(oldest)
            dialogue_tokens -= dialogue[oldest]
            conversation_tokens -= sum(item.admitted_tokens for item in groups[oldest])
        selected_groups.update(selected_conversation_groups)
        remaining = budget - conversation_tokens
        working_remaining = caps.working if caps else budget
        if caps:
            working_remaining -= sum(
                item.admitted_tokens
                for group in selected_groups
                for item in groups[group]
                if item.category is ContextCategory.WORKING_STATE
            )
            if working_remaining < 0:
                raise _budget_exceeded("Grouped working state exceeds its input budget.")

        # Standalone evidence/results use their original order.  They are
        # already bounded independently by _project_optional_items.
        for group in sorted(groups, key=lambda key: first_index[key]):
            if group in selected_groups or group in conversation_groups:
                continue
            if any(item.admitted_message is None for item in groups[group]):
                continue
            group_tokens = sum(item.admitted_tokens for item in groups[group])
            working = sum(
                item.admitted_tokens
                for item in groups[group]
                if item.category is ContextCategory.WORKING_STATE
            )
            if group_tokens <= remaining and working <= working_remaining:
                selected_groups.add(group)
                remaining -= group_tokens
                working_remaining -= working

        selected = tuple(
            item
            for item in items
            if item.category in _MANDATORY_CATEGORIES or item.group in selected_groups
        )
        dropped_exchange_count = sum(
            1 for group in conversation_groups if group not in selected_groups
        )
        return selected, dropped_exchange_count

    def _project_message(
        self,
        item: ContextMessage,
        budget: int,
        category: ContextCategory,
        *,
        evidence_budget: int,
        history_result: bool = False,
    ) -> tuple[ModelMessage | None, int]:
        if budget <= 0:
            return None, 0
        raw_content = item.message.content
        parsed: Any
        if raw_content is None:
            parsed = None
        else:
            try:
                parsed = json.loads(raw_content)
            except (TypeError, ValueError):
                parsed = raw_content
        # Every projected message pays for its envelope metadata before the
        # content can use the remaining pool. This keeps a 4,000-token tool
        # result from being replaced by a marker solely because its name or
        # tool_call_id was omitted from the caller's pre-projection bound.
        metadata_tokens = self._estimate_message(replace(item.message, content=""))
        projection_budget = budget - metadata_tokens
        if projection_budget <= 0:
            return None, 0

        def project(limit: int) -> tuple[Any, bool]:
            # Generic JSON slicing would create a new unbound preview in the
            # next checkpoint. Use the same finite views as record_history_result.
            if (
                history_result
                and isinstance(parsed, dict)
                and parsed.get("trust") == "UNTRUSTED"
                and _json_estimate(parsed, self.estimator) > limit
            ):
                data = parsed.get("data")
                if (
                    parsed.get("status") == "SUCCESS"
                    and not parsed.get("micro_compacted")
                    and not (isinstance(data, dict) and data.get("turns") == [])
                ):
                    stub = json.loads(
                        _compact_tool_stub(item.message, preview_chars=DEFAULT_PREVIEW_CHARS)
                    )
                    stub["truncated"] = True
                    if _json_estimate(stub, self.estimator) <= limit:
                        return stub, True
                marker = {"truncated": True, "trust": "UNTRUSTED"}
                if _json_estimate(marker, self.estimator) <= limit:
                    return marker, True
                return _PROJECTION_UNAVAILABLE, True
            if (
                item.message.name == RESEARCH_TOOL
                and category is ContextCategory.TOOL_RESULT
                and isinstance(parsed, dict)
                and isinstance(parsed.get("data"), dict)
                and "research_evidence" in parsed["data"]
            ):
                result = project_research_result(
                    parsed,
                    limit,
                    self.estimator,
                    evidence_budget,
                )
                return (result if result is not None else _PROJECTION_UNAVAILABLE), True
            return _project_json_value(
                parsed, budget=limit, category=category, estimator=self.estimator
            )

        projected, was_truncated = project(projection_budget)
        if projected is _PROJECTION_UNAVAILABLE:
            return None, 0
        content = _json_dumps(projected)
        if was_truncated:
            # _project_json_value always returns JSON-safe data with a marker,
            # but this guard protects custom estimators and future changes.
            try:
                json.loads(content)
            except ValueError:
                return None, 0
        message = replace(item.message, content=content)
        estimated = self._estimate_message(message)
        if estimated > budget:
            # Redistribute any envelope-imposed overshoot into the content
            # projection itself. A legal, partially usable payload is better
            # than erasing a successful observation.
            residual = max(projection_budget - (estimated - budget), 0)
            projected, was_truncated = project(residual)
            if projected is _PROJECTION_UNAVAILABLE:
                return None, 0
            message = replace(item.message, content=_json_dumps(projected))
            estimated = self._estimate_message(message)
            if estimated > budget:
                return None, 0
        return message, estimated

    def _estimate_message(self, message: ModelMessage) -> int:
        total = self._estimate_text(message.content or "") + self._protocol_overhead(
            "message_overhead_tokens"
        )
        if message.name:
            total += self._estimate_text(message.name)
        if message.tool_call_id:
            total += self._estimate_text(message.tool_call_id)
        for call in message.tool_calls:
            total += self._estimate_text(call.name)
            total += self._estimate_text(call.arguments_json())
            if call.provider_tool_call_id:
                total += self._estimate_text(call.provider_tool_call_id)
        return total

    def _estimate_tool(self, tool: ModelToolDefinition) -> _ToolEstimate:
        name = self._estimate_text(tool.name)
        description = self._estimate_text(tool.description or "")
        schema = self._estimate_text(tool.parameters_json())
        return _ToolEstimate(
            tool_name=tool.name,
            total=name + description + schema + self._protocol_overhead("tool_overhead_tokens"),
            name=name,
            description=description,
            schema=schema,
        )

    def _estimate_text(self, text: str) -> int:
        value = self.estimator.estimate(text)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("TokenEstimator.estimate must return a non-negative integer")
        if self.context_policy is not None and text and value == 0:
            raise ValueError("TokenEstimator.estimate must count non-empty text")
        return value

    def _protocol_overhead(self, key: str) -> int:
        if (
            self.context_policy is None
            or self.context_policy["counter"]["includes_protocol_overhead"]
        ):
            return 0
        return self.context_policy["counter"][key]

    def _profiles(self) -> tuple[Any, ...]:
        source = self._profile_source
        if isinstance(source, FrozenAgentSpec):
            return tuple(source.model_plan.chain)
        if isinstance(source, ResolvedModelExecutionPlan):
            return tuple(source.chain)
        if hasattr(source, "model_plan"):
            plan = source.model_plan
            if hasattr(plan, "chain"):
                return tuple(plan.chain)
        if hasattr(source, "chain") and not isinstance(source, (str, bytes, Mapping)):
            return tuple(source.chain)
        if isinstance(source, Mapping):
            return tuple(source.values())
        try:
            return tuple(cast(Iterable[Any], source))
        except TypeError:
            return (source,)

    def _effective_context_limit(self) -> int | None:
        if self.context_policy is not None:
            # Independent input/output contracts can prove a safe input limit
            # without a declared total window. Do not invent a provider T.
            return self.context_policy["min_total_context_tokens"]
        profiles = self._profiles()
        if not profiles:
            raise _context_limit_unavailable("No frozen model profiles were provided.")
        limits: list[int] = []
        for profile in profiles:
            value = _profile_context_limit(profile)
            if value is None:
                raise _context_limit_unavailable(
                    "Every frozen primary and fallback model profile must declare "
                    "max_context_tokens."
                )
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise _context_limit_unavailable(
                    "Frozen model max_context_tokens must be a positive integer."
                )
            limits.append(value)
        return min(limits)

    def _effective_reserved_output(self) -> int:
        if self.context_policy is not None:
            return self.context_policy["reserved_output_tokens"]
        maximum = self.config.reserved_output_tokens
        for profile in self._profiles():
            value = getattr(profile, "max_tokens", None)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise _budget_exceeded("Frozen model max_tokens must be a non-negative integer.")
            maximum = max(maximum, value)
        if maximum >= self._effective_context_limit():
            raise _budget_exceeded(
                "Reserved output tokens must be smaller than the effective context limit."
            )
        return maximum


def admit_context(
    frozen_spec: FrozenAgentSpec | ResolvedModelExecutionPlan | Iterable[Any],
    messages: Sequence[ModelMessage | ContextMessage] = (),
    categories: Sequence[ContextCategory] | Mapping[int, ContextCategory] | None = None,
    exchange_groups: Sequence[Hashable | None] | Mapping[int, Hashable | None] | None = None,
    tool_definitions: Sequence[ModelToolDefinition] = (),
    *,
    config: ContextBudgetConfig | None = None,
    estimator: TokenEstimator | None = None,
) -> ContextAdmissionResult:
    """Functional entry point for runtime code that does not retain a policy."""

    return ContextBudgetPolicy(
        frozen_spec,
        config,
        estimator=estimator,
    ).admit(messages, categories, exchange_groups, tool_definitions)


def _coerce_category(value: ContextCategory | str) -> ContextCategory:
    if isinstance(value, ContextCategory):
        return value
    try:
        return ContextCategory(value)
    except (TypeError, ValueError):
        raise ValueError(f"unknown context category: {value!r}") from None


def _parse_memory_payload(raw_content: str | None) -> _MemoryPayload:
    if not isinstance(raw_content, str):
        raise _memory_payload_invalid()
    try:
        value = json.loads(
            raw_content,
            object_pairs_hook=_json_object_without_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except (IndexError, TypeError, ValueError):
        raise _memory_payload_invalid() from None
    if not isinstance(value, Mapping) or not set(value).issubset(_MEMORY_ROOT_KEYS):
        raise _memory_payload_invalid()

    note = value.get("note")
    if note is not None and not isinstance(note, str):
        raise _memory_payload_invalid()
    for trust_key in ("trust", "data_trust"):
        trust_value = value.get(trust_key)
        if trust_value is not None and type(trust_value) is not str:
            raise _memory_payload_invalid()
    truncated = value.get("truncated", False)
    if not isinstance(truncated, bool):
        raise _memory_payload_invalid()
    raw_memories = value.get("memories")
    if not isinstance(raw_memories, list):
        raise _memory_payload_invalid()

    candidates: list[MemoryProjection] = []
    for raw_item in raw_memories:
        if not isinstance(raw_item, Mapping):
            raise _memory_payload_invalid()
        try:
            candidate = MemoryProjection(**raw_item)
        except (TypeError, ValueError):
            raise _memory_payload_invalid() from None
        candidates.append(candidate)
    return _MemoryPayload(note=note, candidates=tuple(candidates), truncated=truncated)


def _json_object_without_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _memory_payload_invalid() -> AgentHubError:
    return AgentHubError(
        "AGENT_MEMORY_PAYLOAD_INVALID",
        "The memory context payload is invalid.",
        422,
    )


def _validate_memory_identity_tuple(value: Sequence[str], field_name: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)):
        raise TypeError(f"{field_name} must be a sequence")
    try:
        identifiers = tuple(value)
    except TypeError:
        raise TypeError(f"{field_name} must be a sequence") from None
    if any(type(identifier) is not str for identifier in identifiers):
        raise TypeError(f"{field_name} must contain memory id strings")
    if len(set(identifiers)) != len(identifiers):
        raise ValueError(f"{field_name} must not contain duplicate ids")
    return identifiers


def _memory_admission(
    raw_items: tuple[_NormalizedMessage, ...],
    projected: tuple[_NormalizedMessage, ...],
    selected: tuple[_NormalizedMessage, ...],
    memory_payloads: Mapping[int, _MemoryPayload],
) -> MemoryAdmission | None:
    memory_items = [item for item in raw_items if item.category is ContextCategory.MEMORY]
    if not memory_items:
        return None

    selected_by_index = {item.index: item for item in selected}
    projected_by_index = {item.index: item for item in projected}
    selected_ids: list[str] = []
    admitted_ids: list[str] = []
    dropped_reasons: dict[str, str] = {}
    for raw_item in memory_items:
        payload = memory_payloads[raw_item.index]
        selected_ids.extend(candidate.id for candidate in payload.candidates)
        selected_item = selected_by_index.get(raw_item.index)
        projected_item = projected_by_index[raw_item.index]
        if selected_item is not None and selected_item.admitted_message is not None:
            admitted_ids.extend(selected_item.memory_admitted_ids)
            pool_drops = set(selected_item.memory_pool_dropped_ids)
            for candidate in payload.candidates:
                if candidate.id not in selected_item.memory_admitted_ids:
                    dropped_reasons[candidate.id] = (
                        _MEMORY_POOL_BUDGET
                        if candidate.id in pool_drops
                        else _CONTEXT_WINDOW_BUDGET
                    )
            continue
        pool_drops = set(projected_item.memory_pool_dropped_ids)
        for candidate in payload.candidates:
            dropped_reasons[candidate.id] = (
                _MEMORY_POOL_BUDGET
                if projected_item.admitted_message is None or candidate.id in pool_drops
                else _CONTEXT_WINDOW_BUDGET
            )

    return MemoryAdmission(
        selected_ids=tuple(selected_ids),
        admitted_ids=tuple(admitted_ids),
        dropped_reasons=dropped_reasons,
    )


def _metadata_length(value: Sequence[Any] | Mapping[int, Any]) -> int:
    return len(value)


def _metadata_at(value: Sequence[Any] | Mapping[int, Any], index: int) -> Any:
    if isinstance(value, Mapping):
        if index not in value:
            raise ValueError(f"metadata is missing index {index}")
        return value[index]
    return value[index]


def _profile_context_limit(profile: Any) -> Any:
    capabilities = getattr(profile, "capabilities", None)
    if capabilities is not None:
        return getattr(capabilities, "max_context_tokens", None)
    return getattr(profile, "max_context_tokens", None)


def _context_limit_unavailable(message: str) -> AgentHubError:
    return AgentHubError("AGENT_CONTEXT_LIMIT_UNAVAILABLE", message, 422)


def _budget_exceeded(message: str) -> AgentHubError:
    return AgentHubError("AGENT_CONTEXT_BUDGET_EXCEEDED", message, 422)


def _mandatory_overflow(
    *,
    mandatory_total: int,
    available_input: int,
    tool_estimates: Sequence[_ToolEstimate],
) -> AgentHubError:
    details = [
        "Mandatory context exceeds the available input budget",
        f"required={mandatory_total}",
        f"available={available_input}",
        f"tool_count={len(tool_estimates)}",
    ]
    for index, estimate in enumerate(tool_estimates):
        details.append(
            f"tool[{index}] {estimate.tool_name!r} "
            f"name_tokens={estimate.name} description_tokens={estimate.description} "
            f"json_schema_tokens={estimate.schema}"
        )
    return _budget_exceeded("; ".join(details) + ".")


def _validate_atomic_tool_groups(messages: Sequence[ContextMessage]) -> None:
    groups: dict[Hashable, list[ContextMessage]] = {}
    for index, item in enumerate(messages):
        group = (
            item.exchange_group
            if item.exchange_group is not None
            else ("__ungrouped_context_message__", index)
        )
        groups.setdefault(group, []).append(item)
    for group_items in groups.values():
        tool_messages = [item for item in group_items if item.message.role == "tool"]
        if not tool_messages:
            continue
        has_assistant_tool_call = any(
            item.message.role == "assistant" and bool(item.message.tool_calls)
            for item in group_items
        )
        if not has_assistant_tool_call:
            raise ValueError(
                "tool observations must share an explicit exchange_group with an "
                "assistant tool call"
            )


def _json_dumps(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _json_estimate(value: Any, estimator: TokenEstimator) -> int:
    result = estimator.estimate(_json_dumps(value))
    if isinstance(result, bool) or not isinstance(result, int) or result < 0:
        raise ValueError("TokenEstimator.estimate must return a non-negative integer")
    return result


def project_research_result(
    payload: dict[str, Any], budget: int, estimator: TokenEstimator, evidence_budget: int
) -> dict[str, Any] | None:
    """Spend both pools on complete, stable citation records before optional summaries."""
    data = payload["data"]
    view = data["research_evidence"]
    envelope = {"status": "SUCCESS", "trust": "UNTRUSTED", "truncated": True}
    if (
        payload.get("status") == "SUCCESS"
        and payload.get("trust") == "UNTRUSTED"
        and isinstance(view, dict)
        and view.get("status") == "SUCCESS"
    ):
        if (
            _json_estimate(payload, estimator) <= budget
            and _json_estimate(view, estimator) <= evidence_budget
        ):
            return payload

        def cost(text: str) -> int:
            # Account for the complete wrapper even with non-additive tokenizers.
            if estimator.estimate(text) > evidence_budget:
                return budget + 1
            return _json_estimate(
                {**envelope, "data": {"research_evidence": json.loads(text)}}, estimator
            )

        reduced = reproject_evidence_view(view, budget=budget, estimator=cost)
        recovered = {"research_evidence": reduced} if reduced and reduced["results"] else {}
        # Even when the retrieval pool is exhausted, a complete worker
        # summary can still fit. Never recover loose refs as a substitute.
        for key in ("subagent_results", "orchestration_metrics"):
            if key in data:
                candidate = {**recovered, key: data[key]}
                if _json_estimate({**envelope, "data": candidate}, estimator) <= budget:
                    recovered = candidate
        if recovered:
            return {**envelope, "data": recovered}
    return envelope if _json_estimate(envelope, estimator) <= budget else None


def _project_json_value(
    value: Any,
    *,
    budget: int,
    category: ContextCategory,
    estimator: TokenEstimator,
    _root: bool = True,
) -> tuple[Any, bool]:
    """Return a legal bounded JSON projection and whether it was truncated.

    The trust/truncation metadata belongs to the provider-facing envelope at
    the root of an admitted message. Recursive projection only shortens business
    values and must preserve their JSON type; otherwise a scalar such as
    ``status`` or ``error_code`` turns into a nested metadata object.
    """

    if budget <= 0:
        return _PROJECTION_UNAVAILABLE, True
    normalized = _json_safe(value)
    if (
        category is ContextCategory.RAG_EVIDENCE
        and isinstance(normalized, Mapping)
        and normalized.get("evidence_format") == EVIDENCE_VIEW_FORMAT
    ):
        projected = reproject_evidence_view(normalized, budget=budget, estimator=estimator.estimate)
        if projected is None:
            return _PROJECTION_UNAVAILABLE, True
        return projected, bool(normalized.get("truncated") or projected.get("truncated"))
    if (
        category is ContextCategory.RAG_EVIDENCE
        and isinstance(normalized, Mapping)
        and normalized.get("evidence_format") == "rag_records_v1"
    ):
        projected = reproject_rag_evidence_payload(
            normalized,
            budget,
            estimator,
        )
        if projected is None:
            return _PROJECTION_UNAVAILABLE, True
        return projected, bool(normalized.get("truncated") or projected.get("truncated"))
    trust_fields: dict[str, Any] = {}
    approval_keys_present = False
    approval_fields: dict[str, str] = {}
    if _root and category is ContextCategory.TOOL_RESULT and isinstance(normalized, Mapping):
        approval_keys_present = bool(_APPROVAL_FACT_KEYS.intersection(normalized))
        if _APPROVAL_FACT_KEYS.issubset(normalized):
            decision = normalized["approval_decision"]
            execution = normalized["approval_execution"]
            if type(decision) is str and type(execution) is str:
                approval_fields = {
                    "approval_decision": decision,
                    "approval_execution": execution,
                }
    if _root and category in _UNTRUSTED_CATEGORIES:
        # Tool output and recalled memory are untrusted boundaries regardless
        # of labels supplied by the payload itself.  Never allow a payload to
        # promote itself.
        trust_fields["trust"] = "UNTRUSTED"
    if _root and isinstance(normalized, Mapping) and category not in _UNTRUSTED_CATEGORIES:
        for key in ("trust", "data_trust"):
            if key in normalized:
                trust_fields[key] = normalized[key]
    if _json_estimate(normalized, estimator) <= budget and not trust_fields:
        return normalized, False
    if _json_estimate(normalized, estimator) <= budget:
        candidate = dict(normalized) if isinstance(normalized, Mapping) else normalized
        if isinstance(candidate, dict):
            for key, trust in trust_fields.items():
                # Assigned, not defaulted. For an untrusted category the label
                # is forced, and a payload that already carries ``"trust":
                # "SYSTEM"`` is exactly the case this exists to defeat; for a
                # trusted one the value was read out of this same mapping, so
                # writing it back changes nothing.
                candidate[key] = trust
            if _json_estimate(candidate, estimator) <= budget:
                return candidate, False

    if (
        _root
        and category is ContextCategory.TOOL_RESULT
        and isinstance(normalized, Mapping)
        and isinstance(ref := normalized.get("artifact_ref"), str)
        and (
            re.fullmatch(r"art-[0-9a-f]{32}", ref)
            or (
                (normalized.get("offloaded") is True or normalized.get("micro_compacted") is True)
                and ref.startswith("offload-")
                and ref.removeprefix("offload-").strip()
            )
        )
    ):
        # A shortened pointer could resolve to a different tool's output.
        # Keep the flag and reference together or omit both.
        stub = {"offloaded": True, "artifact_ref": ref, "truncated": True, **trust_fields}
        if _json_estimate(stub, estimator) > budget:
            marker = {"truncated": True, **trust_fields}
            if _json_estimate(marker, estimator) <= budget:
                return marker, True
            return _PROJECTION_UNAVAILABLE, True
        if approval_fields and _json_estimate({**stub, **approval_fields}, estimator) <= budget:
            stub.update(approval_fields)
        for key in (
            "status",
            "error_code",
            "tool",
            "total_chars",
            "total_lines",
            "original_bytes",
            "hint",
            "preview",
        ):
            if (
                key in normalized
                and _json_estimate({**stub, key: normalized[key]}, estimator) <= budget
            ):
                stub[key] = normalized[key]
        return stub, True

    if _root:
        original_truncated = isinstance(normalized, Mapping) and normalized.get("truncated") is True
        if isinstance(normalized, Mapping):
            business_value = {
                key: item
                for key, item in normalized.items()
                if key not in {"trust", "data_trust", "truncated", *_APPROVAL_FACT_KEYS}
            }
        else:
            business_value = normalized

        def project_with_root_envelope(
            reserve_truncated: bool,
            include_approval: bool,
        ) -> tuple[dict[str, Any], bool] | None:
            envelope = dict(trust_fields)
            if include_approval:
                envelope.update(approval_fields)
            if reserve_truncated:
                envelope["truncated"] = True
            inner_budget = budget - _json_estimate(envelope, estimator)
            if inner_budget <= 0:
                return None
            projected, child_truncated = _project_json_value(
                business_value,
                budget=inner_budget,
                category=category,
                estimator=estimator,
                _root=False,
            )
            if projected is _PROJECTION_UNAVAILABLE:
                return None

            if isinstance(business_value, Mapping):
                candidate = {
                    **projected,
                    **trust_fields,
                    **(approval_fields if include_approval else {}),
                }
                was_truncated = (
                    child_truncated
                    or original_truncated
                    or len(projected) < len(business_value)
                    or (approval_keys_present and not include_approval)
                )
            elif isinstance(business_value, list):
                candidate = {
                    "items": projected,
                    **trust_fields,
                    **(approval_fields if include_approval else {}),
                }
                was_truncated = child_truncated
            else:
                candidate = {
                    "value": projected,
                    **trust_fields,
                    **(approval_fields if include_approval else {}),
                }
                was_truncated = child_truncated
            if was_truncated:
                candidate["truncated"] = True
            if _json_estimate(candidate, estimator) <= budget:
                return candidate, was_truncated
            return None

        # Approval decision and execution are one model-visible fact pair.
        # Try to carry both as root metadata; if their combined cost does not
        # fit, remove both and leave the normal truncated marker instead.
        include_approvals = (True, False) if approval_fields else (False,)
        for include_approval in include_approvals:
            projected = project_with_root_envelope(
                reserve_truncated=False,
                include_approval=include_approval,
            )
            if projected is not None and not projected[1]:
                return projected
            projected = project_with_root_envelope(
                reserve_truncated=True,
                include_approval=include_approval,
            )
            if projected is not None:
                return projected
        marker: dict[str, Any] = {"truncated": True}
        marker.update(trust_fields)
        if _json_estimate(marker, estimator) <= budget:
            return marker, True
        return _PROJECTION_UNAVAILABLE, True

    if isinstance(normalized, Mapping):
        result: dict[str, Any] = {}
        truncated = False
        for key in sorted(
            normalized,
            key=lambda item: (
                0 if str(item) in _PRIORITY_JSON_KEYS else 1,
                str(item),
            ),
        ):
            key_string = str(key)
            if key_string in trust_fields:
                result[key_string] = trust_fields[key_string]
                continue
            if key_string in _PRESERVED_SCALAR_KEYS and (
                normalized[key] is None or isinstance(normalized[key], (str, int, float, bool))
            ):
                # Control-plane fields have provider-facing semantics. A
                # budget projection may shorten surrounding business data, but
                # it must not turn SUCCESS or an error code into a nested
                # truncation object.
                child = normalized[key]
                candidate = {**result, key_string: child}
                if _json_estimate(candidate, estimator) <= budget:
                    result[key_string] = child
                else:
                    truncated = True
                continue
            remaining = budget - _json_estimate(result, estimator)
            if remaining <= 0:
                truncated = True
                continue
            child_budget = max(
                remaining - _json_estimate({key_string: {}}, estimator),
                0,
            )
            child, child_truncated = _project_json_value(
                normalized[key],
                budget=child_budget,
                category=category,
                estimator=estimator,
                _root=False,
            )
            if child is _PROJECTION_UNAVAILABLE:
                truncated = True
                continue
            candidate = dict(result)
            candidate[key_string] = child
            if _json_estimate(candidate, estimator) <= budget:
                result[key_string] = child
                truncated = truncated or child_truncated
            else:
                truncated = True
        truncated = truncated or len(result) < len(normalized) or bool(trust_fields)
        for key, trust in trust_fields.items():
            result.setdefault(key, trust)
        result = _fit_mapping_to_budget(result, budget, estimator, trust_fields)
        if result is not None:
            return result, truncated
    elif isinstance(normalized, list):
        values: list[Any] = []
        truncated = False
        for child_value in normalized:
            remaining = budget - _json_estimate({"items": values, "truncated": True}, estimator)
            if remaining <= 0:
                truncated = True
                break
            child, child_truncated = _project_json_value(
                child_value,
                budget=remaining,
                category=category,
                estimator=estimator,
                _root=False,
            )
            if child is _PROJECTION_UNAVAILABLE:
                truncated = True
                break
            candidate = {"items": [*values, child], "truncated": True}
            if trust_fields:
                candidate.update(trust_fields)
            if _json_estimate(candidate, estimator) <= budget:
                values.append(child)
                truncated = truncated or child_truncated
            else:
                truncated = True
                break
        result: Any = values
        if truncated and _root:
            result = {"items": values, "truncated": True}
        if isinstance(result, dict):
            result.update(trust_fields)
            result = _fit_mapping_to_budget(result, budget, estimator, trust_fields)
        if result is not None:
            return result, truncated
    else:
        projected_scalar = normalized
        if isinstance(normalized, str):
            prefix_length = _string_prefix_length(normalized, budget, estimator)
            projected_scalar = normalized[:prefix_length]
        if _json_estimate(projected_scalar, estimator) <= budget:
            return projected_scalar, projected_scalar != normalized

    return _PROJECTION_UNAVAILABLE, True


def _fit_mapping_to_budget(
    value: dict[str, Any],
    budget: int,
    estimator: TokenEstimator,
    trust_fields: Mapping[str, Any],
) -> dict[str, Any] | None:
    if _json_estimate(value, estimator) <= budget:
        return value
    result = dict(value)
    for key in sorted(
        tuple(result),
        key=lambda item: (
            1 if str(item) in _PRIORITY_JSON_KEYS else 0,
            str(item),
        ),
    ):
        if key in trust_fields or key in _PRIORITY_JSON_KEYS or key == "truncated":
            continue
        result.pop(key, None)
        if _json_estimate(result, estimator) <= budget:
            return result
    # Metadata markers are an outer-envelope concern. Returning None here lets
    # the root projector add exactly one marker without polluting a nested
    # business object.
    return None


def _string_prefix_length(value: str, budget: int, estimator: TokenEstimator) -> int:
    """Find the longest JSON-safe UTF-8 prefix that fits the payload envelope."""

    low, high = 0, len(value)
    while low < high:
        middle = (low + high + 1) // 2
        if _json_estimate(value[:middle], estimator) <= budget:
            low = middle
        else:
            high = middle - 1
    return low


def _json_safe(value: Any) -> Any:
    """Normalize arbitrary provider/tool payloads to legal JSON values."""

    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        return json.loads(encoded)
    except (TypeError, ValueError):
        if isinstance(value, Mapping):
            return {str(key): _json_safe(item) for key, item in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            return [_json_safe(item) for item in value]
        if value is None or isinstance(value, (str, int, float, bool)):
            return value if not isinstance(value, float) or math.isfinite(value) else str(value)
        return str(value)


__all__ = [
    "CategorizedMessage",
    "ContextAdmissionResult",
    "ContextBudgetConfig",
    "ContextBudgetPolicy",
    "ContextBudgetUsage",
    "ContextCategory",
    "ContextItem",
    "ContextMessage",
    "MEMORY_PROJECTION_VERSION",
    "MemoryAdmission",
    "TokenEstimator",
    "ApproxTokenEstimator",
    "ModelFamilyTokenEstimator",
    "Utf8ByteTokenEstimator",
    "admit_context",
]
