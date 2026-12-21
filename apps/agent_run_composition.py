"""Production dependencies shared by the API and the agent-run worker."""

from __future__ import annotations

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.agent_runtime.adapters.langgraph import LangGraphCheckpointAdapter
from packages.agent_runtime.event_wakeup import RedisRunEventWakeup
from packages.agent_runtime.runtime import AgentRunService
from packages.approvals import ApprovalService
from packages.artifacts.recorder import ToolResultArtifactRecorder
from packages.core.config.settings import Settings
from packages.core.http.quota import QuotaError, workspace
from packages.knowledge.adapters.embeddings import BgeM3DenseEmbedder
from packages.knowledge.composition import (
    onyx_section_selector_from_settings,
    production_retrieval_components,
)
from packages.knowledge.retrieval import SessionScopedKnowledgeRetriever
from packages.mcp.runtime import McpActionExecutor, McpToolExecutor
from packages.memory.contracts import MemoryWriteQueue
from packages.memory.store import SqlAlchemyMemoryStore
from packages.model_gateway.credentials import ProviderCredentialCipher
from packages.model_gateway.gateway import QuotaGatewayFactory
from packages.model_gateway.quota import WorkspaceQuotas
from packages.observability import ProductionTraceSink
from packages.threads.context import SqlAlchemyThreadContextProvider
from packages.tools.actions import ActionRuntime
from packages.tools.audit import SqlAlchemyToolAuditSink
from packages.tools.registry import ToolRegistry
from packages.tools.runtime import ToolRuntime


class QuotaRunService(AgentRunService):
    """The graph producer owns execution capacity, independent of SSE followers."""

    def __init__(self, *args, quotas: WorkspaceQuotas, **kwargs):
        super().__init__(*args, **kwargs)
        self.quotas = quotas
        self.model_gateway_factory = QuotaGatewayFactory(self.model_gateway_factory, quotas)

    async def _create_run(self, context, *args, **kwargs):
        admission = self.quotas.runs(context)
        # Thread-turn binding may return an already running or completed row.
        # Only its database execution owner may consume quota or change status.
        if kwargs.get("thread_turn_id") is not None:
            return await super()._create_run(context, *args, **kwargs)
        async with admission.admit(context) as slot:
            run = await super()._create_run(context, *args, **kwargs)
            try:
                slot.check()
                await admission.prepay(context, run.id)
            except (QuotaError, asyncio.CancelledError):
                # The row exists, but no dispatch or enqueue has occurred.
                await asyncio.shield(
                    self._complete_run(
                        context,
                        run.id,
                        status="FAILED",
                        final_output=None,
                        failure_code="WORKSPACE_QUOTA_UNAVAILABLE",
                        model_step_count=0,
                        tool_call_count=0,
                        usage_records=[],
                    )
                )
                raise
            return run

    async def _invoke_graph(self, graph, state, run):
        if workspace(graph.context) != run.workspace_id:
            raise QuotaError("WORKSPACE_SCOPE_INVALID")
        # Only the database execution owner reaches this point. Thread runs
        # created elsewhere have no receipt and are charged on first dispatch.
        async with self.quotas.execution(graph.context, run.id):
            return await super()._invoke_graph(graph, state, run)

    async def resume(self, context, **kwargs):
        async with self.quotas.runs(context).admit(context, resume=True):
            return await super().resume(context, **kwargs)


def build_agent_run_service(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    memory_writer: MemoryWriteQueue,
    quotas: WorkspaceQuotas | None = None,
) -> AgentRunService:
    from functools import partial

    from packages.evaluation.online.terminal import enqueue_terminal

    broker = getattr(memory_writer, "celery_app", None)
    trace_sink = ProductionTraceSink()
    retrieval_components = production_retrieval_components(settings)
    # Knowledge may use an external API. Never route private context there.
    local_dense = (
        retrieval_components.dense
        if settings.knowledge_embedding_provider == "local"
        and isinstance(retrieval_components.dense, BgeM3DenseEmbedder)
        and not hasattr(retrieval_components.dense, "base_url")
        and not hasattr(retrieval_components.dense, "api_key")
        else None
    )
    retriever = SessionScopedKnowledgeRetriever(
        session_factory=session_factory,
        components=retrieval_components,
        rrf_k=settings.knowledge_rrf_k,
        min_rerank_score=settings.knowledge_min_rerank_score,
        superseded_rank_penalty=settings.knowledge_superseded_rank_penalty,
        trace_sink=trace_sink,
    )
    # Governed reads and approved writes resolve the same MCP connection.
    mcp_executor = McpToolExecutor(session_factory, settings=settings)
    if settings.workspace_quotas is not None and quotas is None:
        raise QuotaError()
    service_type = AgentRunService if quotas is None else partial(QuotaRunService, quotas=quotas)
    return service_type(
        session_factory,
        credential_cipher=ProviderCredentialCipher.from_settings(settings),
        tool_runtime=ToolRuntime(
            session_factory=session_factory,
            registry=ToolRegistry(
                retriever=retriever,
                section_selector=onyx_section_selector_from_settings(settings),
            ),
            audit_sink=SqlAlchemyToolAuditSink(session_factory),
            trace_sink=trace_sink,
            mcp_handler=mcp_executor.execute_read,
        ),
        trace_sink=trace_sink,
        approval_service=ApprovalService(
            session_factory, ttl_seconds=settings.approval_ttl_seconds, settings=settings
        ),
        action_runtime=ActionRuntime(
            session_factory=session_factory, mcp_executor=McpActionExecutor(mcp_executor)
        ),
        checkpoint_adapter=LangGraphCheckpointAdapter(settings.database_url),
        thread_context_provider=SqlAlchemyThreadContextProvider(
            session_factory,
            embedder=local_dense
            if getattr(settings, "thread_history_semantic_enabled", False) is True
            else None,
        ),
        memory_selector=SqlAlchemyMemoryStore(
            session_factory,
            embedder=local_dense
            if getattr(settings, "memory_semantic_enabled", False) is True
            else None,
        ),
        memory_writer=memory_writer,
        terminal_observer=partial(enqueue_terminal, broker) if broker is not None else None,
        artifact_recorder=ToolResultArtifactRecorder(session_factory),
        stream_grace_seconds=settings.run_stream_grace_seconds,
        event_wakeup=None if settings.testing else RedisRunEventWakeup(settings.redis_url),
    )
