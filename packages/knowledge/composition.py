"""Production knowledge retrieval component composition."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from threading import Lock
from typing import Any

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.config.settings import Settings
from packages.knowledge.adapters.api_embeddings import OpenAICompatibleDenseEmbedder
from packages.knowledge.adapters.api_reranker import OpenAICompatibleReranker
from packages.knowledge.adapters.embeddings import BgeM3DenseEmbedder
from packages.knowledge.adapters.qdrant import QdrantVectorIndex
from packages.knowledge.adapters.reranker import BgeReranker
from packages.knowledge.adapters.sparse import BgeM3SparseEncoder
from packages.knowledge.contracts import DenseEmbedder, Reranker, SparseEncoder, VectorIndex
from packages.knowledge.parser import ProcessDocumentParser
from packages.knowledge.sparse_profile import SPARSE_FIELDS, SparseProfile


@dataclass(frozen=True)
class RetrievalComponents:
    dense: DenseEmbedder
    sparse: SparseEncoder
    reranker: Reranker
    index: VectorIndex


RetrievalComponentsFactory = Callable[[Settings], RetrievalComponents]

logger = logging.getLogger(__name__)

_components_lock = Lock()
_components_cache: dict[tuple[object, ...], RetrievalComponents] = {}


def _model_name(component: object) -> str | None:
    value = getattr(component, "model_name", None)
    return value if isinstance(value, str) and value else None


def _retrieval_components(retriever: object) -> tuple[object, ...]:
    components = getattr(retriever, "components", None)
    if components is not None:
        return (
            getattr(components, "dense", None),
            getattr(components, "sparse", None),
            getattr(components, "reranker", None),
        )
    return (
        getattr(retriever, "dense_embedder", None),
        getattr(retriever, "sparse_encoder", None),
        getattr(retriever, "reranker", None),
    )


def retrieval_model_identity_mismatches(
    retrieval_config: Mapping[str, Any] | None,
    retriever: object,
) -> tuple[tuple[str, str, str], ...]:
    """Return frozen/current model identity drift that must fail closed.

    Legacy versions published before model names became part of retrieval
    configuration remain executable. Test doubles and custom adapters that do
    not expose an identity also remain compatible. Production BGE adapters do
    expose it, so a deployment changed after publication cannot silently run
    a historical version against another model.
    """

    if not isinstance(retrieval_config, Mapping):
        return ()
    dense, sparse, reranker = _retrieval_components(retriever)
    mismatches: list[tuple[str, str, str]] = []
    profile = getattr(sparse, "sparse_profile", None)
    checks = [("embedding_model", dense), ("reranker_model", reranker)]
    if SPARSE_FIELDS.isdisjoint(retrieval_config):
        # Legacy API deployments used an independent local tokenizer. Only
        # local dense models historically shared their name with the tokenizer.
        if isinstance(dense, BgeM3DenseEmbedder):
            checks.append(("embedding_model", sparse))
    elif not isinstance(profile, SparseProfile):
        checks.append(("sparse_model", sparse))
    else:
        deployed = profile.projection()
        # A partial profile must not silently downgrade to legacy behaviour.
        for field in sorted(SPARSE_FIELDS):
            expected = retrieval_config.get(field)
            current = deployed.get(field)
            if isinstance(expected, bool) or expected != current:
                mismatches.append((field, str(expected), str(current)))
    for field, component in checks:
        frozen = retrieval_config.get(field)
        actual = _model_name(component)
        if isinstance(frozen, str) and frozen and actual is not None and frozen != actual:
            mismatch = (field, frozen, actual)
            if mismatch not in mismatches:
                mismatches.append(mismatch)
    return tuple(mismatches)


def document_parser_from_settings(settings: Settings) -> ProcessDocumentParser:
    return ProcessDocumentParser(
        timeout_seconds=settings.knowledge_parser_timeout_seconds,
        max_pdf_pages=settings.knowledge_max_pdf_pages,
        max_parsed_chars=settings.knowledge_max_parsed_chars,
        max_input_bytes=settings.knowledge_max_upload_bytes,
        office_enabled=getattr(settings, "knowledge_office_enabled", False),
        pdf_mode=getattr(settings, "knowledge_pdf_mode", "plain"),
        ocr_language=getattr(settings, "knowledge_ocr_language", "eng"),
    )


def _collection_name(
    settings: Settings, profile: SparseProfile, provider: str, dense: DenseEmbedder
) -> str:
    """Reserve the legacy collection for the original local BGE profile only."""
    base = settings.knowledge_qdrant_collection
    model = settings.knowledge_embedding_model
    size = settings.knowledge_dense_vector_size
    if (
        provider == "local"
        and model == profile.model_name == "BAAI/bge-m3"
        and size == 1024
        and profile.bm25 is None
    ):
        return base
    # Keep the existing local BM25 naming contract. Two compatible API
    # endpoints may serve unrelated weights under exactly the same alias.
    mode = "bm25" if profile.bm25 else "log_tf"
    identity = {
        **(profile.bm25.identity() if profile.bm25 else {"encoder": "log_tf-v1"}),
        "tokenizer": profile.model_name,
        "embedding": model,
        "provider": provider,
        "dimension": size,
    }
    if isinstance(dense, OpenAICompatibleDenseEmbedder):
        identity["embedding_fingerprint"] = dense.document_cache_fingerprint()
    return f"{base}__{mode}_{canonical_json_hash(identity)[:20]}"


def _close_adapter(adapter: object) -> None:
    close = getattr(adapter, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            logger.warning(
                "knowledge_adapter_close_failed", extra={"component": type(adapter).__name__}
            )


def production_retrieval_components(settings: Settings) -> RetrievalComponents:
    """Build and cache real process-local adapters; tests inject their own factory."""

    embedding_provider = getattr(settings, "knowledge_embedding_provider", "local") or "local"
    embedding_api_base_url = (
        getattr(settings, "knowledge_embedding_api_base_url", None) or ""
    ).strip()
    embedding_api_key = (getattr(settings, "knowledge_embedding_api_key", None) or "").strip()
    embedding_api_timeout = float(
        getattr(settings, "knowledge_embedding_api_timeout_seconds", 30.0) or 30.0
    )
    reranker_provider = getattr(settings, "knowledge_reranker_provider", "local") or "local"
    reranker_api_base_url = (
        getattr(settings, "knowledge_reranker_api_base_url", None) or ""
    ).strip()
    reranker_api_key = (getattr(settings, "knowledge_reranker_api_key", None) or "").strip()
    reranker_api_timeout = float(
        getattr(settings, "knowledge_reranker_api_timeout_seconds", 30.0) or 30.0
    )

    sparse_profile = SparseProfile.from_settings(settings)
    bm25 = sparse_profile.bm25

    private_cidrs = tuple(getattr(settings, "model_provider_private_cidrs", ()))
    key = (
        sparse_profile,
        private_cidrs,
        embedding_provider,
        settings.knowledge_embedding_model,
        settings.knowledge_embedding_device,
        settings.knowledge_embedding_batch_size,
        settings.knowledge_dense_vector_size,
        embedding_api_base_url,
        embedding_api_key,
        embedding_api_timeout,
        reranker_provider,
        settings.knowledge_reranker_model,
        settings.knowledge_reranker_device,
        settings.knowledge_reranker_batch_size,
        reranker_api_base_url,
        reranker_api_key,
        reranker_api_timeout,
        settings.qdrant_url,
        settings.knowledge_qdrant_collection,
        settings.knowledge_qdrant_timeout_seconds,
    )
    with _components_lock, ExitStack() as rollback:
        cached = _components_cache.get(key)
        if cached is not None:
            return cached
        dense: DenseEmbedder
        if embedding_provider == "openai_compatible":
            dense = OpenAICompatibleDenseEmbedder(
                base_url=embedding_api_base_url,
                api_key=embedding_api_key,
                model_name=settings.knowledge_embedding_model,
                expected_dimension=settings.knowledge_dense_vector_size,
                batch_size=settings.knowledge_embedding_batch_size,
                timeout_seconds=embedding_api_timeout,
                private_cidrs=private_cidrs,
            )
        elif embedding_provider == "local":
            dense = BgeM3DenseEmbedder(
                model_name=settings.knowledge_embedding_model,
                device=settings.knowledge_embedding_device,
                batch_size=settings.knowledge_embedding_batch_size,
                expected_dimension=settings.knowledge_dense_vector_size,
            )
        else:
            raise ValueError(f"Unsupported knowledge_embedding_provider: {embedding_provider!r}")

        rollback.callback(_close_adapter, dense)
        reranker: Reranker
        if reranker_provider == "openai_compatible":
            reranker = OpenAICompatibleReranker(
                base_url=reranker_api_base_url,
                api_key=reranker_api_key,
                model_name=settings.knowledge_reranker_model,
                timeout_seconds=reranker_api_timeout,
                private_cidrs=private_cidrs,
            )
        elif reranker_provider == "local":
            reranker = BgeReranker(
                model_name=settings.knowledge_reranker_model,
                device=settings.knowledge_reranker_device,
                batch_size=settings.knowledge_reranker_batch_size,
            )
        else:
            raise ValueError(f"Unsupported knowledge_reranker_provider: {reranker_provider!r}")

        rollback.callback(_close_adapter, reranker)
        sparse = BgeM3SparseEncoder(model_name=sparse_profile.model_name, bm25=bm25)
        rollback.callback(_close_adapter, sparse)
        collection = _collection_name(settings, sparse_profile, embedding_provider, dense)
        components = RetrievalComponents(
            dense=dense,
            sparse=sparse,
            reranker=reranker,
            index=QdrantVectorIndex(
                url=settings.qdrant_url,
                collection_name=collection,
                require_revision_coverage=True,
                dense_vector_size=settings.knowledge_dense_vector_size,
                timeout_seconds=settings.knowledge_qdrant_timeout_seconds,
            ),
        )
        _components_cache[key] = components
        rollback.pop_all()
        return components


def onyx_section_selector_from_settings(settings: Settings):
    """Build the opt-in section selector, or None when unconfigured.

    Partial configuration is treated as unconfigured on purpose: a selector
    that exists but cannot authenticate would turn every opt-in retrieval
    into a doomed call followed by a fallback. The tool-level wrapper marks
    the degradation in the trace either way.
    """
    from packages.knowledge.adapters.onyx_selection import OpenAICompatibleSectionSelector

    # getattr rather than attribute access: worker/API unit tests build fake
    # settings objects that predate these keys and must keep working.
    base_url = (getattr(settings, "knowledge_onyx_selector_base_url", None) or "").strip()
    api_key = (getattr(settings, "knowledge_onyx_selector_api_key", None) or "").strip()
    model = getattr(settings, "knowledge_onyx_selector_model", None) or "deepseek-v4.1-flash-1017"
    timeout = getattr(settings, "knowledge_onyx_selector_timeout_seconds", None) or 30.0
    if not base_url or not api_key:
        return None
    return OpenAICompatibleSectionSelector(
        base_url=base_url,
        api_key=api_key,
        model=model,
        timeout_seconds=timeout,
        private_cidrs=tuple(getattr(settings, "model_provider_private_cidrs", ())),
        runtime=True,
    )


def warm_retrieval_components(settings: Settings) -> None:
    """Load the retrieval models before anything asks a question of them.

    If startup warming has not completed and the model cache is cold, the first
    ``search_knowledge`` call loads BGE-M3 and its cross-encoder inside the
    tool's own timeout budget -- about 35 seconds against a 30 second ceiling
    in the API-container measurement from 2026-09-22. In that configuration,
    the first retrieval can come back as TOOL_TIMEOUT and the agent may answer
    "I could not find it". This does not apply once the process has warmed the
    models or already has them resident in its process cache.

    Best effort on purpose: a process that cannot load the models should still
    serve every route that does not need them, and fail loudly at the point of
    use, where the error carries a request id.
    """

    components = production_retrieval_components(settings)
    for part in (components.dense, components.sparse, components.reranker):
        warm = getattr(part, "warm", None)
        if warm is None:
            continue
        try:
            warm()
        except Exception:
            logger.warning(
                "knowledge_model_warm_failed",
                extra={"component": type(part).__name__},
                exc_info=True,
            )


def close_production_retrieval_components() -> None:
    """Close and clear cached production adapters during process shutdown."""

    with _components_lock:
        components = tuple(_components_cache.values())
        _components_cache.clear()
    closed: set[int] = set()
    for item in components:
        for adapter in (item.index, item.reranker, item.sparse, item.dense):
            if id(adapter) not in closed:
                closed.add(id(adapter))
                _close_adapter(adapter)


__all__ = [
    "RetrievalComponents",
    "RetrievalComponentsFactory",
    "onyx_section_selector_from_settings",
    "document_parser_from_settings",
    "production_retrieval_components",
    "retrieval_model_identity_mismatches",
    "warm_retrieval_components",
    "close_production_retrieval_components",
]
