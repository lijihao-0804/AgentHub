"""Workspace-scoped product control-plane services.

The services in this module are management projections over existing M2--M4
persistence.  They deliberately do not participate in runtime resolution or
publication semantics.
"""

from __future__ import annotations

from copy import copy, deepcopy
from dataclasses import fields
from decimal import Decimal
from time import perf_counter
from typing import Any, NoReturn
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from packages.agent_runtime.models import (
    Agent,
    AgentKnowledgeBinding,
    AgentTool,
    AgentWikiBinding,
    Tool,
    ToolRevision,
)
from packages.agent_runtime.tool_revisions import validate_tool_spec
from packages.control_plane.audit import append_audit
from packages.control_plane.rbac import WORKSPACE_ADMIN
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.knowledge.models import (
    Document,
    DocumentRevision,
    KnowledgeBase,
    KnowledgeSnapshot,
    KnowledgeSnapshotItem,
)
from packages.model_gateway.contracts import ModelCapabilities, ModelGateway
from packages.model_gateway.credentials import (
    CredentialEncryptionError,
    ProviderCredentialCipher,
    encrypt_provider_credential_secret,
)
from packages.model_gateway.egress import ProviderEgressError, normalize_provider_base_url
from packages.model_gateway.errors import ModelGatewayError
from packages.model_gateway.gateway import SqlAlchemyModelGateway
from packages.model_gateway.models import ModelProfile, ProviderCredential
from packages.model_gateway.profile_timeout import model_timeout_seconds
from packages.model_gateway.provider_policy import validate_profile_policy
from packages.model_gateway.repositories import SqlAlchemyModelGatewayRepository
from packages.tools.validation import validate_executable_tool_spec
from packages.wiki.models import WikiCompilation

_SUPPORTED_LITELLM_PROVIDERS = frozenset({"deepseek", "openai-compatible", "openai"})
_PROFILE_FIELDS = frozenset(
    {
        "provider_credential_id",
        "model",
        "temperature",
        "max_tokens",
        "timeout_seconds",
        "fallback_profile_id",
        "capabilities",
        "enabled",
    }
)
_CAPABILITY_FIELDS = frozenset(field.name for field in fields(ModelCapabilities))


def _check_profile_metadata(value: Any) -> None:
    # Catalog source records are open JSON and appear in read projections. Never
    # let them double as a second provider configuration or credential store.
    if isinstance(value, dict):
        for name, child in value.items():
            if not isinstance(name, str) or name.lower().replace("-", "_") in {
                "api_key",
                "api_base",
                "base_url",
                "secret",
                "secret_ciphertext",
                "authorization",
                "headers",
                "extra_headers",
                "extra_body",
                "extra_query",
                "provider_credential_id",
                "prefer_immediate_text",
                "prefer_balanced_text",
                "reasoning_effort",
                "gateway_adapter",
                "reasoning_mode",
                "reasoning_modes",
                "request_mode",
                "stream_usage",
            }:
                raise ValueError("Unexpected provider configuration in metadata")
            _check_profile_metadata(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _check_profile_metadata(child)


# This is the server-owned catalog.  The three read tools are backed by
# ToolRegistry; create_ticket is the existing ActionRuntime builtin action.
BUILTIN_TOOL_CATALOG: dict[str, dict[str, Any]] = {
    "calculator": {
        "description": "Evaluate bounded arithmetic expressions.",
        "input_schema": {
            "type": "object",
            "properties": {"expression": {"type": "string"}},
            "required": ["expression"],
            "additionalProperties": False,
        },
        "effect": "READ",
        "risk_level": "LOW",
        "approval_policy": "NEVER",
        "timeout_seconds": 30,
        "execution_kind": "builtin",
    },
    "query_customer": {
        "description": (
            "Read a customer and optionally its open tickets. A ticket lookup returns up to "
            "20 matches. open_ticket_scope identifies the subject filter and current statuses, "
            "and open_tickets_complete applies only to that scope. This lookup covers "
            "current records only."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "customer_ref": {"type": "string"},
                "include_open_tickets": {"type": "boolean"},
                "open_ticket_subject": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 500,
                    "description": (
                        "Look up open tickets with this exact, case-sensitive subject before "
                        "applying the result limit. Supplying it requests tickets."
                    ),
                },
            },
            "required": ["customer_ref"],
            "additionalProperties": False,
        },
        "effect": "READ",
        "risk_level": "LOW",
        "approval_policy": "NEVER",
        "timeout_seconds": 30,
        "execution_kind": "builtin",
    },
    "search_knowledge": {
        "description": "Search a published knowledge snapshot.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "default": 10,
                    "description": (
                        "Ceiling on delivered results; the evidence budget "
                        "governs how many complete records actually fit."
                    ),
                },
                "document_title": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 256,
                    "description": "Restrict results to documents whose title contains this text.",
                },
                "exclude_chunk_ids": {
                    "type": "array",
                    "maxItems": 200,
                    "items": {"type": "string", "minLength": 1, "maxLength": 256},
                    "description": "Exclude passages already delivered in an earlier turn.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "effect": "READ",
        "risk_level": "LOW",
        "approval_policy": "NEVER",
        "timeout_seconds": 30,
        "execution_kind": "builtin",
    },
    "query_wiki": {
        "description": (
            "Query the Wiki publication frozen into this agent version and "
            "return evidence labelled with its origin layer (RAW or "
            "WIKI_DERIVED). Requires the version to bind a Wiki."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "mode": {
                    "type": "string",
                    "enum": ["WIKI", "RAG", "HYBRID", "AUTO"],
                    "default": "AUTO",
                },
                "intent": {
                    "type": "string",
                    "enum": ["overview", "fact", "synthesis"],
                    "default": "overview",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "effect": "READ",
        "risk_level": "LOW",
        "approval_policy": "NEVER",
        "timeout_seconds": 30,
        "execution_kind": "builtin",
    },
    "create_ticket": {
        "description": "Create a support ticket after the existing approval boundary.",
        "input_schema": {
            "type": "object",
            "properties": {
                "customer_ref": {"type": "string"},
                "subject": {"type": "string"},
                "priority": {"type": "string", "enum": ["LOW", "MEDIUM", "HIGH"]},
            },
            "required": ["customer_ref", "subject"],
            "additionalProperties": False,
        },
        "effect": "WRITE",
        "risk_level": "HIGH",
        "approval_policy": "ALWAYS",
        "timeout_seconds": 30,
        "execution_kind": "action",
    },
}

_OPT_IN_BUILTINS = {
    "cancel_ticket": {
        "description": "Cancel a verified OPEN support ticket from the current thread.",
        "input_schema": {
            "type": "object",
            "properties": {
                "ticket_ref": {"type": "string", "minLength": 1, "maxLength": 128},
                "reason": {"type": "string", "minLength": 1, "maxLength": 500},
            },
            "required": ["ticket_ref", "reason"],
            "additionalProperties": False,
        },
        "effect": "WRITE",
        "risk_level": "HIGH",
        "approval_policy": "ALWAYS",
        "timeout_seconds": 30,
        "execution_kind": "action",
    },
    "refund_order": {
        "description": "Execute a governed full-order refund after policy and approval checks.",
        "input_schema": {
            "type": "object",
            "properties": {
                "order_ref": {"type": "string", "minLength": 1, "maxLength": 128},
                "amount_fen": {"type": "integer", "minimum": 1},
                "currency": {"type": "string", "minLength": 3, "maxLength": 8},
                "scope_mode": {"type": "string", "enum": ["FULL_ORDER", "PARTIAL_LINE"]},
                "refund_channel": {"type": "string", "enum": ["ORIGINAL", "OTHER"]},
                "beneficiary": {"type": "string", "enum": ["SELF", "OTHER"]},
                "timing": {"type": "string", "enum": ["IMMEDIATE", "CONDITIONAL"]},
                "reason": {"type": "string", "minLength": 1, "maxLength": 500},
            },
            "required": ["order_ref", "amount_fen", "currency"],
            "additionalProperties": False,
        },
        "effect": "WRITE",
        "risk_level": "HIGH",
        "approval_policy": "ALWAYS",
        "timeout_seconds": 30,
        "execution_kind": "action",
    },
}


class BuiltinToolCatalog:
    """Read-only server catalog for the executable builtin identities."""

    @classmethod
    def identities(cls) -> tuple[str, ...]:
        return tuple(BUILTIN_TOOL_CATALOG)

    @classmethod
    def get(cls, identity: str) -> dict[str, Any]:
        return _catalog_entry(identity)

    @classmethod
    def spec(cls, identity: str) -> dict[str, Any]:
        return _catalog_spec(identity)


def _workspace_id(context: WorkspaceExecutionContext) -> UUID:
    try:
        return UUID(context.workspace_id)
    except (TypeError, ValueError):
        raise AgentHubError("INVALID_WORKSPACE", "Workspace context is invalid.", 500) from None


def _principal_id(context: WorkspaceExecutionContext) -> UUID:
    try:
        if context.user_id is None:
            raise ValueError
        return UUID(context.user_id)
    except (TypeError, ValueError):
        raise AgentHubError("AUTHENTICATION_REQUIRED", "Authentication is required.", 401) from None


def _require(context: WorkspaceExecutionContext, permission: str) -> UUID:
    if permission not in context.permissions:
        raise AgentHubError("FORBIDDEN", "You do not have permission.", 403)
    return _workspace_id(context)


def _audit(
    session: AsyncSession,
    context: WorkspaceExecutionContext,
    action: str,
    resource_type: str,
    resource_id: UUID,
    *,
    count: int | None = None,
) -> None:
    # Only fixed operation names, scoped identifiers and binding counts. Never
    # persist provider configuration, PATCH payloads, prompts or tool schemas.
    append_audit(
        session,
        action=action,
        resource_type=resource_type,
        resource_id=str(resource_id),
        actor_user_id=_principal_id(context),
        organization_id=UUID(context.organization.organization_id),
        workspace_id=_workspace_id(context),
        request_id=context.request_id,
        safe_metadata={} if count is None else {"binding_count": count},
    )


async def _lock_profile_graph(session: AsyncSession, workspace_id: UUID) -> None:
    # A fallback edit and a provider route edit both affect other rows. Take
    # this lock before any row locks, then read the graph in fresh READ
    # COMMITTED statements, including when two different roots are edited.
    key = func.hashtextextended(f"agenthub:model-profile:{workspace_id}", 0)
    result = await session.execute(
        select(func.current_setting("transaction_isolation"), func.pg_advisory_xact_lock(key))
    )
    if result.scalar_one() != "read committed":
        raise AgentHubError(
            "MODEL_PROFILE_WRITE_CONFLICT",
            "Model profile changes require a read committed transaction.",
            409,
        )


class _HealthRepository(SqlAlchemyModelGatewayRepository):
    """Release the request connection after the gateway's last health lookup."""

    async def get_provider_credential(
        self, context: WorkspaceExecutionContext, credential_id: UUID
    ) -> ProviderCredential | None:
        credential = await super().get_provider_credential(context, credential_id)
        # Encrypted credentials already return a transient execution copy.
        # Detach an explicitly allowed legacy row before rollback expires it.
        if credential is not None and credential in self.session:
            self.session.expunge(credential)
        await self.session.rollback()
        return credential


def _health_gateway(session: AsyncSession, gateway: ModelGateway) -> ModelGateway:
    if not isinstance(gateway, SqlAlchemyModelGateway):
        return gateway
    repository = gateway.repository
    if repository.session is not session:
        raise AgentHubError("MODEL_GATEWAY_UNAVAILABLE", "Invalid health session.", 503)
    # Keep the original resolver, pilot budget, quota, breaker, trace and
    # provider adapter. Only this call's final credential lookup ends the read.
    scoped = copy(gateway)
    scoped.repository = _HealthRepository(
        session, credential_cipher=repository.credential_cipher, settings=repository.settings
    )
    return scoped


def _not_found(code: str, message: str) -> NoReturn:
    raise AgentHubError(code, message, 404)


def _provider_name(value: str) -> str:
    provider = value.strip().lower().replace("_", "-")
    if provider not in _SUPPORTED_LITELLM_PROVIDERS:
        raise AgentHubError("INVALID_PROVIDER", "The model provider is not supported.", 422)
    return provider


def _validated_provider_base_url(value: str | None) -> str | None:
    try:
        return normalize_provider_base_url(value)
    except ProviderEgressError as exc:
        raise AgentHubError(
            exc.failure_code,
            "The provider base URL is invalid.",
            422,
        ) from None


def _catalog_entry(identity: str) -> dict[str, Any]:
    entry = BUILTIN_TOOL_CATALOG.get(identity) or _OPT_IN_BUILTINS.get(identity)
    if entry is None:
        raise AgentHubError("TOOL_CATALOG_NOT_FOUND", "The builtin tool is not available.", 422)
    return {"identity": identity, **deepcopy(entry)}


def _catalog_spec(identity: str) -> dict[str, Any]:
    entry = _catalog_entry(identity)
    return {
        "kind": "builtin",
        "identity": identity,
        "description": entry["description"],
        "input_schema": entry["input_schema"],
        "effect": entry["effect"],
        "risk_level": entry["risk_level"],
        "approval_policy": entry["approval_policy"],
        "timeout_seconds": entry["timeout_seconds"],
    }


def _safe_spec(revision: ToolRevision) -> dict[str, Any]:
    try:
        raw_spec = validate_tool_spec(revision.spec)
        if canonical_json_hash(raw_spec) != revision.spec_hash:
            raise AgentHubError("TOOL_REVISION_INVALID", "The tool revision is invalid.", 422)
        spec = validate_executable_tool_spec(raw_spec)
    except (AgentHubError, TypeError, ValueError) as exc:
        raise AgentHubError("TOOL_REVISION_INVALID", "The tool revision is invalid.", 422) from exc
    if (
        spec["kind"] == "builtin"
        and spec.get("identity") not in BUILTIN_TOOL_CATALOG
        and spec.get("identity") not in _OPT_IN_BUILTINS
    ):
        # A builtin spec names a body this server ships. A remote one names a
        # contract frozen from a server, so the builtin catalog has nothing to
        # say about whether it is valid.
        raise AgentHubError("TOOL_REVISION_INVALID", "The tool revision is invalid.", 422)
    if spec["kind"] == "builtin" and spec.get("identity") in _OPT_IN_BUILTINS:
        expected = _OPT_IN_BUILTINS[spec["identity"]]
        if any(
            spec.get(key) != expected[key] for key in ("effect", "approval_policy", "input_schema")
        ):
            raise AgentHubError("TOOL_REVISION_INVALID", "The tool revision is invalid.", 422)
    return spec


def _execution_kind(spec: dict[str, Any]) -> str:
    """How this tool will be run, as a label for the management UI.

    A projection, not an input: runtime reads the spec's kind, effect and
    approval policy, never this string. It exists so the existing Tools page
    keeps showing something true.
    """

    if spec["effect"] == "WRITE":
        return "action"
    return "mcp" if spec["kind"] == "mcp" else "builtin"


def tool_projection(tool: Tool, revision: ToolRevision | None) -> dict[str, Any]:
    projection = {
        "id": tool.id,
        "workspace_id": tool.workspace_id,
        "name": tool.name,
        "description": tool.description,
        "enabled": tool.enabled,
        "created_at": tool.created_at,
        "identity": None,
        "effect": None,
        "risk_level": None,
        "approval_policy": None,
        "execution_kind": None,
        "source_kind": None,
        "current_revision_id": revision.id if revision is not None else None,
        "current_revision_number": revision.revision_number if revision is not None else None,
        "current_spec_hash": revision.spec_hash if revision is not None else None,
    }
    if revision is not None:
        spec = _safe_spec(revision)
        projection.update(
            {
                "identity": spec["identity"],
                "effect": spec["effect"],
                "risk_level": spec["risk_level"],
                "approval_policy": spec["approval_policy"],
                "execution_kind": _execution_kind(spec),
                "source_kind": spec["kind"],
            }
        )
    return projection


class ProductControlPlaneService:
    """Management operations with explicit workspace and permission guards."""

    async def list_provider_credentials(
        self, session: AsyncSession, context: WorkspaceExecutionContext
    ) -> list[dict[str, Any]]:
        workspace_id = _require(context, "workspace_read")
        result = await session.execute(
            select(
                ProviderCredential.id,
                ProviderCredential.workspace_id,
                ProviderCredential.provider,
                ProviderCredential.name,
                ProviderCredential.base_url,
                ProviderCredential.enabled,
                ProviderCredential.created_at,
            )
            .where(ProviderCredential.workspace_id == workspace_id)
            .order_by(ProviderCredential.created_at, ProviderCredential.id)
        )
        return [dict(row._mapping) for row in result]

    async def get_provider_credential(
        self, session: AsyncSession, context: WorkspaceExecutionContext, credential_id: UUID
    ) -> dict[str, Any]:
        workspace_id = _require(context, "workspace_read")
        row = await self._credential_row(session, workspace_id, credential_id)
        if row is None:
            _not_found("PROVIDER_CREDENTIAL_NOT_FOUND", "The provider credential was not found.")
        return row

    async def create_provider_credential(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        *,
        provider: str,
        name: str,
        secret: str,
        base_url: str | None,
        enabled: bool,
    ) -> dict[str, Any]:
        workspace_id = _require(context, WORKSPACE_ADMIN)
        provider = _provider_name(provider)
        base_url = _validated_provider_base_url(base_url)
        credential = ProviderCredential(
            id=uuid4(),
            workspace_id=workspace_id,
            provider=provider,
            name=name.strip(),
            base_url=base_url,
            enabled=enabled,
        )
        try:
            encrypt_provider_credential_secret(
                credential, secret, cipher=ProviderCredentialCipher.from_settings()
            )
            session.add(credential)
            _audit(
                session, context, "provider_credential.create", "provider_credential", credential.id
            )
            await session.commit()
        except (CredentialEncryptionError, IntegrityError) as exc:
            await session.rollback()
            code = (
                "CREDENTIAL_ENCRYPTION_FAILED"
                if isinstance(exc, CredentialEncryptionError)
                else "PROVIDER_CREDENTIAL_CREATE_FAILED"
            )
            message = (
                "The provider credential could not be encrypted."
                if isinstance(exc, CredentialEncryptionError)
                else "The provider credential could not be created."
            )
            raise AgentHubError(code, message, 409) from exc
        return await self.get_provider_credential(session, context, credential.id)

    async def patch_provider_credential(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        credential_id: UUID,
        values: dict[str, Any],
    ) -> dict[str, Any]:
        workspace_id = _require(context, WORKSPACE_ADMIN)
        if not values.keys() <= {"name", "base_url", "enabled"}:
            raise AgentHubError("INVALID_PROVIDER_CREDENTIAL", "Invalid credential update.", 422)
        if "base_url" in values:
            values = {**values, "base_url": _validated_provider_base_url(values["base_url"])}
            await _lock_profile_graph(session, workspace_id)
        credential = await session.scalar(
            select(ProviderCredential)
            .where(
                ProviderCredential.id == credential_id,
                ProviderCredential.workspace_id == workspace_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if credential is None:
            _not_found("PROVIDER_CREDENTIAL_NOT_FOUND", "The provider credential was not found.")
        if "base_url" in values:
            proposed = ProviderCredential(provider=credential.provider, base_url=values["base_url"])
            profiles = await session.scalars(
                select(ModelProfile)
                .where(
                    ModelProfile.workspace_id == workspace_id,
                    ModelProfile.provider_credential_id == credential_id,
                )
                .order_by(ModelProfile.id)
                .execution_options(populate_existing=True)
            )
            try:
                for profile in profiles:
                    validate_profile_policy(profile, proposed)
            except (ArithmeticError, TypeError, ValueError, RecursionError, ModelGatewayError):
                raise AgentHubError(
                    "INVALID_MODEL_PROFILE", "A model profile is incompatible with this route.", 422
                ) from None
        for key, value in values.items():
            setattr(credential, key, value.strip() if key == "name" else value)
        try:
            _audit(
                session, context, "provider_credential.update", "provider_credential", credential_id
            )
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "PROVIDER_CREDENTIAL_UPDATE_FAILED",
                "The provider credential could not be updated.",
                409,
            ) from exc
        return await self.get_provider_credential(session, context, credential_id)

    async def rotate_provider_secret(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        credential_id: UUID,
        secret: str,
    ) -> dict[str, Any]:
        workspace_id = _require(context, WORKSPACE_ADMIN)
        credential = await session.scalar(
            select(ProviderCredential)
            .where(
                ProviderCredential.id == credential_id,
                ProviderCredential.workspace_id == workspace_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if credential is None:
            _not_found("PROVIDER_CREDENTIAL_NOT_FOUND", "The provider credential was not found.")
        try:
            encrypt_provider_credential_secret(
                credential, secret, cipher=ProviderCredentialCipher.from_settings()
            )
            _audit(
                session, context, "provider_credential.rotate", "provider_credential", credential_id
            )
            await session.commit()
        except (CredentialEncryptionError, IntegrityError) as exc:
            await session.rollback()
            code = (
                "CREDENTIAL_ENCRYPTION_FAILED"
                if isinstance(exc, CredentialEncryptionError)
                else "PROVIDER_CREDENTIAL_ROTATE_FAILED"
            )
            message = (
                "The provider credential could not be encrypted."
                if isinstance(exc, CredentialEncryptionError)
                else "The provider credential secret could not be rotated."
            )
            raise AgentHubError(code, message, 409) from exc
        return await self.get_provider_credential(session, context, credential_id)

    async def list_model_profiles(
        self, session: AsyncSession, context: WorkspaceExecutionContext
    ) -> list[ModelProfile]:
        workspace_id = _require(context, "workspace_read")
        result = await session.scalars(
            select(ModelProfile)
            .where(ModelProfile.workspace_id == workspace_id)
            .order_by(ModelProfile.created_at, ModelProfile.id)
        )
        return list(result)

    async def get_model_profile(
        self, session: AsyncSession, context: WorkspaceExecutionContext, profile_id: UUID
    ) -> ModelProfile:
        workspace_id = _require(context, "workspace_read")
        profile = await session.scalar(
            select(ModelProfile).where(
                ModelProfile.id == profile_id, ModelProfile.workspace_id == workspace_id
            )
        )
        if profile is None:
            _not_found("MODEL_PROFILE_NOT_FOUND", "The model profile was not found.")
        return profile

    async def create_model_profile(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        values: dict[str, Any],
    ) -> ModelProfile:
        workspace_id = _require(context, "agent_edit")
        await _lock_profile_graph(session, workspace_id)
        await self._validate_profile_values(session, workspace_id, None, values)
        profile = ModelProfile(id=uuid4(), workspace_id=workspace_id, **values)
        session.add(profile)
        try:
            _audit(session, context, "model_profile.create", "model_profile", profile.id)
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "MODEL_PROFILE_CREATE_FAILED", "The model profile could not be created.", 409
            ) from exc
        return profile

    async def patch_model_profile(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        profile_id: UUID,
        values: dict[str, Any],
    ) -> ModelProfile:
        workspace_id = _require(context, "agent_edit")
        await _lock_profile_graph(session, workspace_id)
        profile = await session.scalar(
            select(ModelProfile)
            .where(ModelProfile.id == profile_id, ModelProfile.workspace_id == workspace_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if profile is None:
            _not_found("MODEL_PROFILE_NOT_FOUND", "The model profile was not found.")
        proposed = {
            "provider_credential_id": profile.provider_credential_id,
            "model": profile.model,
            "temperature": profile.temperature,
            "max_tokens": profile.max_tokens,
            "timeout_seconds": profile.timeout_seconds,
            "fallback_profile_id": profile.fallback_profile_id,
            "capabilities": profile.capabilities,
            "enabled": profile.enabled,
        }
        proposed.update(values)
        await self._validate_profile_values(session, workspace_id, profile_id, proposed)
        for key, value in values.items():
            setattr(profile, key, value)
        try:
            _audit(session, context, "model_profile.update", "model_profile", profile_id)
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "MODEL_PROFILE_UPDATE_FAILED", "The model profile could not be updated.", 409
            ) from exc
        return profile

    async def test_model_profile(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        profile_id: UUID,
        gateway: ModelGateway,
    ) -> dict[str, Any]:
        workspace_id = _require(context, "agent_edit")
        profile = await session.scalar(
            select(ModelProfile.id).where(
                ModelProfile.id == profile_id,
                ModelProfile.workspace_id == workspace_id,
            )
        )
        if profile is None:
            _not_found("MODEL_PROFILE_NOT_FOUND", "The model profile was not found.")
        gateway = _health_gateway(session, gateway)
        # Record the billable request before dispatch, without claiming success.
        _audit(session, context, "model_profile.test_requested", "model_profile", profile_id)
        await session.commit()
        started = perf_counter()
        result = await gateway.health(context, profile_id)
        return {
            "model_profile_id": profile_id,
            "status": result.status.value,
            "failure_code": result.failure_code,
            "latency_ms": max(0.0, round((perf_counter() - started) * 1000, 2)),
        }

    async def _validate_profile_values(
        self,
        session: AsyncSession,
        workspace_id: UUID,
        profile_id: UUID | None,
        values: dict[str, Any],
    ) -> None:
        if not values.keys() <= _PROFILE_FIELDS:
            raise AgentHubError("INVALID_MODEL_PROFILE", "The model profile is invalid.", 422)
        credential = await self._credential_row(
            session, workspace_id, values["provider_credential_id"]
        )
        if credential is None:
            _not_found("PROVIDER_CREDENTIAL_NOT_FOUND", "The provider credential was not found.")
        if not isinstance(values.get("model"), str) or not values["model"].strip():
            raise AgentHubError("INVALID_MODEL_PROFILE", "The model profile is invalid.", 422)
        try:
            declarations = values.get("capabilities", {})
            if not isinstance(declarations, dict) or not declarations.keys() <= _CAPABILITY_FIELDS:
                raise ValueError
            _check_profile_metadata(declarations.get("context_metadata"))
            if Decimal(str(values["temperature"])) < 0:
                raise ValueError
            if type(values["max_tokens"]) is not int or values["max_tokens"] <= 0:
                raise ValueError
            model_timeout_seconds(values["timeout_seconds"])
            # Validate the proposed post-PATCH combination. The workspace projection
            # contains no secret, and the candidate is never attached to the session.
            validate_profile_policy(
                ModelProfile(
                    model=values["model"],
                    max_tokens=values["max_tokens"],
                    temperature=values["temperature"],
                    capabilities=declarations,
                ),
                ProviderCredential(**credential),
            )
        except (ArithmeticError, TypeError, ValueError, RecursionError, ModelGatewayError):
            raise AgentHubError(
                "INVALID_MODEL_PROFILE", "The model profile is invalid.", 422
            ) from None
        fallback = values.get("fallback_profile_id")
        if fallback is None:
            return
        if profile_id is not None and fallback == profile_id:
            raise AgentHubError(
                "MODEL_PROFILE_FALLBACK_CYCLE", "Fallback profiles must not cycle.", 422
            )
        visited: set[UUID] = {profile_id} if profile_id is not None else set()
        current: UUID | None = fallback
        while current is not None:
            if current in visited:
                raise AgentHubError(
                    "MODEL_PROFILE_FALLBACK_CYCLE", "Fallback profiles must not cycle.", 422
                )
            visited.add(current)
            row = await session.execute(
                select(ModelProfile.id, ModelProfile.fallback_profile_id).where(
                    ModelProfile.id == current, ModelProfile.workspace_id == workspace_id
                )
            )
            found = row.one_or_none()
            if found is None:
                _not_found("MODEL_PROFILE_NOT_FOUND", "The fallback model profile was not found.")
            current = found.fallback_profile_id

    async def list_tool_catalog(self, context: WorkspaceExecutionContext) -> list[dict[str, Any]]:
        _require(context, "workspace_read")
        return [_catalog_entry(identity) for identity in BUILTIN_TOOL_CATALOG]

    async def list_tools(
        self, session: AsyncSession, context: WorkspaceExecutionContext
    ) -> list[dict[str, Any]]:
        workspace_id = _require(context, "workspace_read")
        tools = list(
            await session.scalars(
                select(Tool)
                .where(Tool.workspace_id == workspace_id)
                .order_by(Tool.created_at, Tool.id)
            )
        )
        revisions = list(
            await session.scalars(
                select(ToolRevision)
                .where(ToolRevision.workspace_id == workspace_id)
                .order_by(ToolRevision.tool_id, ToolRevision.revision_number.desc())
            )
        )
        latest: dict[UUID, ToolRevision] = {}
        for revision in revisions:
            latest.setdefault(revision.tool_id, revision)
        return [self._tool_projection(tool, latest.get(tool.id)) for tool in tools]

    async def get_tool(
        self, session: AsyncSession, context: WorkspaceExecutionContext, tool_id: UUID
    ) -> dict[str, Any]:
        workspace_id = _require(context, "workspace_read")
        tool = await self._tool(session, workspace_id, tool_id)
        revision = await session.scalar(
            select(ToolRevision)
            .where(ToolRevision.workspace_id == workspace_id, ToolRevision.tool_id == tool_id)
            .order_by(ToolRevision.revision_number.desc())
            .limit(1)
        )
        return self._tool_projection(tool, revision)

    async def create_tool(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        identity: str,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        workspace_id = _require(context, "tool_create")
        spec = _catalog_spec(identity)
        tool = Tool(
            workspace_id=workspace_id,
            name=name.strip() if name is not None else identity,
            description=description if description is not None else spec["description"],
            enabled=True,
        )
        session.add(tool)
        try:
            await session.flush()
            revision = ToolRevision(
                workspace_id=workspace_id,
                tool_id=tool.id,
                revision_number=1,
                spec=spec,
                spec_hash=canonical_json_hash(spec),
                created_by=_principal_id(context),
            )
            session.add(revision)
            _audit(session, context, "tool.create", "tool", tool.id)
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "TOOL_CREATE_FAILED", "The tool could not be created.", 409
            ) from exc
        return self._tool_projection(tool, revision)

    async def patch_tool(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        tool_id: UUID,
        values: dict[str, Any],
    ) -> dict[str, Any]:
        workspace_id = _require(context, "tool_edit")
        tool = await self._tool(session, workspace_id, tool_id, for_update=True)
        for key, value in values.items():
            setattr(tool, key, value.strip() if key == "name" else value)
        try:
            _audit(session, context, "tool.update", "tool", tool_id)
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "TOOL_UPDATE_FAILED", "The tool could not be updated.", 409
            ) from exc
        return await self.get_tool(session, context, tool_id)

    async def list_tool_revisions(
        self, session: AsyncSession, context: WorkspaceExecutionContext, tool_id: UUID
    ) -> list[ToolRevision]:
        workspace_id = _require(context, "workspace_read")
        await self._tool(session, workspace_id, tool_id)
        revisions = list(
            await session.scalars(
                select(ToolRevision)
                .where(ToolRevision.workspace_id == workspace_id, ToolRevision.tool_id == tool_id)
                .order_by(ToolRevision.revision_number)
            )
        )
        for revision in revisions:
            _safe_spec(revision)
        return revisions

    async def get_tool_revision(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        tool_id: UUID,
        revision_id: UUID,
    ) -> ToolRevision:
        workspace_id = _require(context, "workspace_read")
        await self._tool(session, workspace_id, tool_id)
        revision = await session.scalar(
            select(ToolRevision).where(
                ToolRevision.id == revision_id,
                ToolRevision.workspace_id == workspace_id,
                ToolRevision.tool_id == tool_id,
            )
        )
        if revision is None:
            _not_found("TOOL_REVISION_NOT_FOUND", "The tool revision was not found.")
        _safe_spec(revision)
        return revision

    async def get_knowledge_bindings(
        self, session: AsyncSession, context: WorkspaceExecutionContext, agent_id: UUID
    ) -> list[AgentKnowledgeBinding]:
        workspace_id = _require(context, "workspace_read")
        await self._agent(session, workspace_id, agent_id)
        return list(
            await session.scalars(
                select(AgentKnowledgeBinding)
                .where(
                    AgentKnowledgeBinding.workspace_id == workspace_id,
                    AgentKnowledgeBinding.agent_id == agent_id,
                )
                .order_by(AgentKnowledgeBinding.knowledge_base_id)
            )
        )

    async def replace_knowledge_bindings(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent_id: UUID,
        bindings: list[dict[str, Any]],
    ) -> list[AgentKnowledgeBinding]:
        workspace_id = _require(context, "agent_edit")
        await self._validate_knowledge_bindings(session, workspace_id, bindings)
        agent = await self._agent(session, workspace_id, agent_id, for_update=True)
        del agent
        await session.execute(
            delete(AgentKnowledgeBinding).where(
                AgentKnowledgeBinding.workspace_id == workspace_id,
                AgentKnowledgeBinding.agent_id == agent_id,
            )
        )
        session.add_all(
            [
                AgentKnowledgeBinding(
                    workspace_id=workspace_id,
                    agent_id=agent_id,
                    knowledge_base_id=item["knowledge_base_id"],
                    binding_mode=item["binding_mode"],
                    snapshot_id=item["snapshot_id"],
                )
                for item in bindings
            ]
        )
        try:
            _audit(
                session,
                context,
                "agent.knowledge_bindings.replace",
                "agent",
                agent_id,
                count=len(bindings),
            )
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "AGENT_KNOWLEDGE_BINDING_UPDATE_FAILED",
                "The knowledge bindings could not be updated.",
                409,
            ) from exc
        return await self.get_knowledge_bindings(session, context, agent_id)

    async def _validate_knowledge_bindings(
        self, session: AsyncSession, workspace_id: UUID, bindings: list[dict[str, Any]]
    ) -> None:
        knowledge_base_ids = [item["knowledge_base_id"] for item in bindings]
        if len(knowledge_base_ids) != len(set(knowledge_base_ids)):
            raise AgentHubError(
                "DUPLICATE_KNOWLEDGE_BINDING", "Knowledge bindings must be unique.", 422
            )
        for item in bindings:
            mode = item["binding_mode"]
            snapshot_id = item["snapshot_id"]
            if (mode == "LATEST" and snapshot_id is not None) or (
                mode == "PINNED" and snapshot_id is None
            ):
                raise AgentHubError(
                    "INVALID_KNOWLEDGE_BINDING", "The knowledge binding is invalid.", 422
                )
            knowledge_base = await session.scalar(
                select(KnowledgeBase.id).where(
                    KnowledgeBase.id == item["knowledge_base_id"],
                    KnowledgeBase.workspace_id == workspace_id,
                )
            )
            if knowledge_base is None:
                _not_found("KNOWLEDGE_BASE_NOT_FOUND", "The knowledge base was not found.")
            if snapshot_id is not None:
                snapshot = await session.scalar(
                    select(KnowledgeSnapshot.id).where(
                        KnowledgeSnapshot.id == snapshot_id,
                        KnowledgeSnapshot.workspace_id == workspace_id,
                        KnowledgeSnapshot.knowledge_base_id == item["knowledge_base_id"],
                    )
                )
                if snapshot is None:
                    _not_found("SNAPSHOT_NOT_FOUND", "The knowledge snapshot was not found.")

    async def get_wiki_binding(
        self, session: AsyncSession, context: WorkspaceExecutionContext, agent_id: UUID
    ) -> AgentWikiBinding | None:
        workspace_id = _require(context, "workspace_read")
        await self._agent(session, workspace_id, agent_id)
        return await session.scalar(
            select(AgentWikiBinding).where(
                AgentWikiBinding.workspace_id == workspace_id,
                AgentWikiBinding.agent_id == agent_id,
            )
        )

    async def replace_wiki_binding(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent_id: UUID,
        binding: dict[str, Any] | None,
    ) -> AgentWikiBinding | None:
        """Replace (or clear) the draft Wiki binding; publish re-validates it.

        A ``PINNED`` binding freezes the publication's content hash as the
        operator saw it, so publish can detect a publication that no longer
        matches what was bound.
        """

        workspace_id = _require(context, "agent_edit")
        await self._agent(session, workspace_id, agent_id, for_update=True)
        row = await self._validate_wiki_binding(session, workspace_id, binding)
        await session.execute(
            delete(AgentWikiBinding).where(
                AgentWikiBinding.workspace_id == workspace_id,
                AgentWikiBinding.agent_id == agent_id,
            )
        )
        if binding is not None:
            session.add(
                AgentWikiBinding(
                    workspace_id=workspace_id,
                    agent_id=agent_id,
                    knowledge_base_id=binding["knowledge_base_id"],
                    binding_mode=binding["binding_mode"],
                    wiki_publication_id=binding["wiki_publication_id"],
                    publication_hash=row.content_hash if row is not None else None,
                )
            )
        try:
            _audit(
                session,
                context,
                "agent.wiki_binding.replace",
                "agent",
                agent_id,
                count=int(binding is not None),
            )
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "AGENT_WIKI_BINDING_UPDATE_FAILED",
                "The Wiki binding could not be updated.",
                409,
            ) from exc
        return await self.get_wiki_binding(session, context, agent_id)

    async def _validate_wiki_binding(
        self, session: AsyncSession, workspace_id: UUID, binding: dict[str, Any] | None
    ):
        if binding is None:
            return None
        mode = binding["binding_mode"]
        publication_id = binding["wiki_publication_id"]
        if (mode == "LATEST" and publication_id is not None) or (
            mode == "PINNED" and publication_id is None
        ):
            raise AgentHubError("INVALID_WIKI_BINDING", "The Wiki binding is invalid.", 422)
        knowledge_base = await session.scalar(
            select(KnowledgeBase.id).where(
                KnowledgeBase.id == binding["knowledge_base_id"],
                KnowledgeBase.workspace_id == workspace_id,
            )
        )
        if knowledge_base is None:
            _not_found("KNOWLEDGE_BASE_NOT_FOUND", "The knowledge base was not found.")
        if publication_id is None:
            return None
        compilation = await session.scalar(
            select(WikiCompilation).where(
                WikiCompilation.workspace_id == workspace_id,
                WikiCompilation.knowledge_base_id == binding["knowledge_base_id"],
                WikiCompilation.id == publication_id,
            )
        )
        if compilation is None:
            _not_found("WIKI_NOT_FOUND", "The Wiki compilation was not found.")
        if compilation.status != "PUBLISHED":
            raise AgentHubError("WIKI_NOT_PUBLISHED", "The Wiki compilation is not published.", 409)
        return compilation

    async def get_tool_bindings(
        self, session: AsyncSession, context: WorkspaceExecutionContext, agent_id: UUID
    ) -> list[AgentTool]:
        workspace_id = _require(context, "workspace_read")
        await self._agent(session, workspace_id, agent_id)
        return list(
            await session.scalars(
                select(AgentTool)
                .where(AgentTool.workspace_id == workspace_id, AgentTool.agent_id == agent_id)
                .order_by(AgentTool.tool_id)
            )
        )

    async def replace_tool_bindings(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        agent_id: UUID,
        bindings: list[dict[str, Any]],
    ) -> list[AgentTool]:
        workspace_id = _require(context, "agent_edit")
        await self._validate_tool_bindings(session, workspace_id, bindings)
        agent = await self._agent(session, workspace_id, agent_id, for_update=True)
        del agent
        await session.execute(
            delete(AgentTool).where(
                AgentTool.workspace_id == workspace_id, AgentTool.agent_id == agent_id
            )
        )
        session.add_all(
            [
                AgentTool(
                    workspace_id=workspace_id,
                    agent_id=agent_id,
                    tool_id=item["tool_id"],
                    tool_revision_id=item["tool_revision_id"],
                )
                for item in bindings
            ]
        )
        try:
            _audit(
                session,
                context,
                "agent.tool_bindings.replace",
                "agent",
                agent_id,
                count=len(bindings),
            )
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise AgentHubError(
                "AGENT_TOOL_BINDING_UPDATE_FAILED",
                "The tool bindings could not be updated.",
                409,
            ) from exc
        return await self.get_tool_bindings(session, context, agent_id)

    async def _validate_tool_bindings(
        self, session: AsyncSession, workspace_id: UUID, bindings: list[dict[str, Any]]
    ) -> None:
        tool_ids = [item["tool_id"] for item in bindings]
        if len(tool_ids) != len(set(tool_ids)):
            raise AgentHubError("DUPLICATE_TOOL_BINDING", "Tool bindings must be unique.", 422)
        for item in bindings:
            tool = await session.scalar(
                select(Tool).where(Tool.id == item["tool_id"], Tool.workspace_id == workspace_id)
            )
            if tool is None:
                _not_found("TOOL_NOT_FOUND", "The tool was not found.")
            if not tool.enabled:
                raise AgentHubError("TOOL_DISABLED", "The tool is disabled.", 422)
            revision_id = item["tool_revision_id"]
            if revision_id is None:
                revision = await session.scalar(
                    select(ToolRevision.id)
                    .where(
                        ToolRevision.workspace_id == workspace_id,
                        ToolRevision.tool_id == item["tool_id"],
                    )
                    .order_by(ToolRevision.revision_number.desc())
                    .limit(1)
                )
            else:
                revision = await session.scalar(
                    select(ToolRevision.id).where(
                        ToolRevision.id == revision_id,
                        ToolRevision.workspace_id == workspace_id,
                        ToolRevision.tool_id == item["tool_id"],
                    )
                )
            if revision is None:
                _not_found("TOOL_REVISION_NOT_FOUND", "The tool revision was not found.")

    async def list_documents(
        self, session: AsyncSession, context: WorkspaceExecutionContext, knowledge_base_id: UUID
    ) -> list[dict[str, Any]]:
        workspace_id = _require(context, "workspace_read")
        await self._knowledge_base(session, workspace_id, knowledge_base_id)
        documents = list(
            await session.scalars(
                select(Document)
                .where(
                    Document.workspace_id == workspace_id,
                    Document.knowledge_base_id == knowledge_base_id,
                )
                .order_by(Document.created_at, Document.id)
            )
        )
        if not documents:
            return []
        revisions = list(
            await session.scalars(
                select(DocumentRevision)
                .where(
                    DocumentRevision.workspace_id == workspace_id,
                    DocumentRevision.knowledge_base_id == knowledge_base_id,
                    DocumentRevision.document_id.in_([item.id for item in documents]),
                )
                .order_by(DocumentRevision.document_id, DocumentRevision.revision_number.desc())
            )
        )
        latest: dict[UUID, DocumentRevision] = {}
        for revision in revisions:
            latest.setdefault(revision.document_id, revision)
        return [
            self._document_projection(document, latest.get(document.id)) for document in documents
        ]

    async def list_snapshots(
        self, session: AsyncSession, context: WorkspaceExecutionContext, knowledge_base_id: UUID
    ) -> list[dict[str, Any]]:
        workspace_id = _require(context, "workspace_read")
        await self._knowledge_base(session, workspace_id, knowledge_base_id)
        snapshots = list(
            await session.scalars(
                select(KnowledgeSnapshot)
                .where(
                    KnowledgeSnapshot.workspace_id == workspace_id,
                    KnowledgeSnapshot.knowledge_base_id == knowledge_base_id,
                )
                .order_by(KnowledgeSnapshot.created_at, KnowledgeSnapshot.id)
            )
        )
        counts = (
            dict(
                (
                    snapshot_id,
                    count,
                )
                for snapshot_id, count in (
                    await session.execute(
                        select(
                            KnowledgeSnapshotItem.snapshot_id,
                            func.count(KnowledgeSnapshotItem.document_revision_id),
                        )
                        .where(
                            KnowledgeSnapshotItem.workspace_id == workspace_id,
                            KnowledgeSnapshotItem.knowledge_base_id == knowledge_base_id,
                            KnowledgeSnapshotItem.snapshot_id.in_([item.id for item in snapshots]),
                        )
                        .group_by(KnowledgeSnapshotItem.snapshot_id)
                    )
                )
            )
            if snapshots
            else {}
        )
        return [
            self._snapshot_projection(snapshot, int(counts.get(snapshot.id, 0)))
            for snapshot in snapshots
        ]

    async def get_snapshot(
        self,
        session: AsyncSession,
        context: WorkspaceExecutionContext,
        knowledge_base_id: UUID,
        snapshot_id: UUID,
    ) -> dict[str, Any]:
        workspace_id = _require(context, "workspace_read")
        await self._knowledge_base(session, workspace_id, knowledge_base_id)
        snapshot = await session.scalar(
            select(KnowledgeSnapshot).where(
                KnowledgeSnapshot.id == snapshot_id,
                KnowledgeSnapshot.workspace_id == workspace_id,
                KnowledgeSnapshot.knowledge_base_id == knowledge_base_id,
            )
        )
        if snapshot is None:
            _not_found("SNAPSHOT_NOT_FOUND", "The knowledge snapshot was not found.")
        item_rows = (
            await session.execute(
                select(
                    KnowledgeSnapshotItem.document_id,
                    KnowledgeSnapshotItem.document_revision_id,
                    Document.name,
                    DocumentRevision.revision_number,
                    DocumentRevision.ingestion_status,
                )
                .join(
                    Document,
                    (Document.id == KnowledgeSnapshotItem.document_id)
                    & (Document.workspace_id == KnowledgeSnapshotItem.workspace_id)
                    & (Document.knowledge_base_id == KnowledgeSnapshotItem.knowledge_base_id),
                )
                .join(
                    DocumentRevision,
                    (DocumentRevision.id == KnowledgeSnapshotItem.document_revision_id)
                    & (DocumentRevision.workspace_id == KnowledgeSnapshotItem.workspace_id)
                    & (
                        DocumentRevision.knowledge_base_id
                        == KnowledgeSnapshotItem.knowledge_base_id
                    ),
                )
                .where(
                    KnowledgeSnapshotItem.workspace_id == workspace_id,
                    KnowledgeSnapshotItem.knowledge_base_id == knowledge_base_id,
                    KnowledgeSnapshotItem.snapshot_id == snapshot_id,
                )
                .order_by(
                    KnowledgeSnapshotItem.document_id,
                    KnowledgeSnapshotItem.document_revision_id,
                )
            )
        ).all()
        return {
            **self._snapshot_projection(snapshot, len(item_rows)),
            "items": [
                {
                    "document_id": row.document_id,
                    "document_revision_id": row.document_revision_id,
                    "document_name": row.name,
                    "revision_number": row.revision_number,
                    "ingestion_status": row.ingestion_status,
                }
                for row in item_rows
            ],
        }

    @staticmethod
    async def _credential_row(
        session: AsyncSession, workspace_id: UUID, credential_id: UUID
    ) -> dict[str, Any] | None:
        result = await session.execute(
            select(
                ProviderCredential.id,
                ProviderCredential.workspace_id,
                ProviderCredential.provider,
                ProviderCredential.name,
                ProviderCredential.base_url,
                ProviderCredential.enabled,
                ProviderCredential.created_at,
            ).where(
                ProviderCredential.id == credential_id,
                ProviderCredential.workspace_id == workspace_id,
            )
        )
        row = result.one_or_none()
        return dict(row._mapping) if row is not None else None

    @staticmethod
    async def _tool(
        session: AsyncSession, workspace_id: UUID, tool_id: UUID, *, for_update: bool = False
    ) -> Tool:
        statement = select(Tool).where(Tool.id == tool_id, Tool.workspace_id == workspace_id)
        if for_update:
            statement = statement.with_for_update()
        tool = await session.scalar(statement)
        if tool is None:
            _not_found("TOOL_NOT_FOUND", "The tool was not found.")
        return tool

    _tool_projection = staticmethod(tool_projection)

    @staticmethod
    async def _agent(
        session: AsyncSession, workspace_id: UUID, agent_id: UUID, *, for_update: bool = False
    ) -> Agent:
        statement = select(Agent).where(Agent.id == agent_id, Agent.workspace_id == workspace_id)
        if for_update:
            statement = statement.with_for_update()
        agent = await session.scalar(statement)
        if agent is None:
            _not_found("AGENT_NOT_FOUND", "The agent was not found.")
        return agent

    @staticmethod
    async def _knowledge_base(
        session: AsyncSession, workspace_id: UUID, knowledge_base_id: UUID
    ) -> KnowledgeBase:
        knowledge_base = await session.scalar(
            select(KnowledgeBase).where(
                KnowledgeBase.id == knowledge_base_id,
                KnowledgeBase.workspace_id == workspace_id,
            )
        )
        if knowledge_base is None:
            _not_found("KNOWLEDGE_BASE_NOT_FOUND", "The knowledge base was not found.")
        return knowledge_base

    @staticmethod
    def _document_projection(
        document: Document, revision: DocumentRevision | None
    ) -> dict[str, Any]:
        return {
            "id": document.id,
            "workspace_id": document.workspace_id,
            "knowledge_base_id": document.knowledge_base_id,
            "name": document.name,
            "created_at": document.created_at,
            "current_revision_id": revision.id if revision is not None else None,
            "current_revision_number": revision.revision_number if revision is not None else None,
            "current_revision_status": revision.ingestion_status if revision is not None else None,
            "current_revision_lifecycle_status": (
                revision.lifecycle_status if revision is not None else None
            ),
            "current_revision_created_at": revision.created_at if revision is not None else None,
            "effective_date": document.effective_date,
            "superseded_by_document_id": document.superseded_by_document_id,
        }

    @staticmethod
    def _snapshot_projection(snapshot: KnowledgeSnapshot, item_count: int) -> dict[str, Any]:
        return {
            "id": snapshot.id,
            "workspace_id": snapshot.workspace_id,
            "knowledge_base_id": snapshot.knowledge_base_id,
            "content_hash": snapshot.content_hash,
            "snapshot_schema_version": snapshot.snapshot_schema_version,
            "item_count": item_count,
            "created_at": snapshot.created_at,
        }


__all__ = [
    "BUILTIN_TOOL_CATALOG",
    "BuiltinToolCatalog",
    "ProductControlPlaneService",
    "tool_projection",
]
