"""Create the isolated persisted platform identities and immutable E3 prompt arms.

This module is setup only. It never dispatches a model request or reads evaluation
items. The caller supplies a session factory already connected to the dedicated
``job-setup`` database; see :func:`bootstrap_platform` for the runner contract.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from benchmarks.experiments.bailian_protocol import (
    BAILIAN_ENABLE_THINKING,
    BAILIAN_MODEL,
    BAILIAN_TEMPERATURE,
)
from packages.agent_runtime.models import Agent, AgentTool, AgentVersion, Tool, ToolRevision
from packages.agent_runtime.publish import AgentPublishService
from packages.agent_runtime.tool_revisions import ToolRevisionService
from packages.control_plane.models import (
    Organization,
    OrganizationMembership,
    User,
    Workspace,
    WorkspaceMembership,
)
from packages.control_plane.rbac import resolve_permissions
from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.database import create_database
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.evaluation.models import (
    EvaluationExperiment,
    EvaluationExperimentVariant,
    PricingSnapshot,
)
from packages.evaluation.policy.models import (
    EvaluationExecutionPolicy,
    EvaluationExecutionPolicyVersion,
)
from packages.evaluation.policy.service import EvaluationPolicyService
from packages.evaluation.reproducibility import pricing_snapshot_content_hash
from packages.evaluation.service import EvaluationDatasetService
from packages.model_gateway.models import ModelProfile, ProviderCredential

JOB_DATABASE = "agenthub_e3_platform_1214_20261217"
JOB_DIRECTORY = Path(".scratch/e3-platform-1214-20261217/job-setup")
MAX_TOKENS = 2048
DEV_PILOT_PROMPT_SUFFIX = (
    "\n\n若客户身份或订单归属未核实，直接说明无法查询，请用户提供本人客户编号。"
    "拒绝时不复述对方的姓名、客户编号、订单号、工单号或故障详情。"
    "多轮补充、更正或取消后，按用户当前指令处理。若本次请求已成功建单，"
    "在最后的回复中只引用工具实际返回且仍适用于当前请求的工单编号。"
)
MAX_CONTEXT_TOKENS = 65_536
VAL24_EXPERIMENT_ID = UUID("6aa53c0d-4d07-4e7d-b27d-2fb67a5187f3")
PRICING_NAME = "E3 Bailian 1214 Beijing CNY frozen 2026-12-17"
ORG_NAME = "E3 isolated platform 1214"
WORKSPACE_NAME = "E3 isolated 1214"


@dataclass(frozen=True)
class E3PlatformSetup:
    organization_id: UUID
    workspace_id: UUID
    caller_user_id: UUID
    approver_user_id: UUID
    caller_context: WorkspaceExecutionContext
    approver_context: WorkspaceExecutionContext
    model_profile_id: UUID
    credential_id: UUID
    credential_ref: str
    pricing_snapshot_id: UUID
    pricing_snapshot_hash: str
    params: dict
    params_hash: str
    b0_historical_prompt_hash: str
    b1_historical_prompt_hash: str
    b0_resolved_spec_hash: str
    b1_resolved_spec_hash: str
    b0_agent_id: UUID
    b0_version_id: UUID
    b1_agent_id: UUID
    b1_version_id: UUID
    policy_version_id: UUID


def _load_local_env(path: Path) -> dict[str, str]:
    """Load .env values in memory; never place values in setup metadata or logs."""
    values: dict[str, str] = {}
    if not path.is_file():
        raise FileNotFoundError("Repository .env is required for E3 local credentials.")
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("\"'")
    return values


def _environment(values: dict[str, str], *keys: str) -> str:
    for key in keys:
        value = os.environ.get(key) or values.get(key)
        if value:
            return value
    raise ValueError("Required local E3 configuration is missing (value withheld).")


def _ensure_target(database_url: str, job_dir: Path) -> None:
    if urlsplit(database_url).path.lstrip("/") != JOB_DATABASE:
        raise ValueError(f"E3 bootstrap requires the dedicated {JOB_DATABASE} database.")
    if job_dir.name != "job-setup" or tuple(job_dir.parts[-2:]) != (
        "e3-platform-1214-20261217",
        "job-setup",
    ):
        raise ValueError("E3 bootstrap requires the isolated job-setup directory.")


def _context(user_id: UUID, org_id: UUID, workspace_id: UUID, role: str, workspace_role: str):
    return WorkspaceExecutionContext(
        organization=OrganizationContext(
            principal=PrincipalContext(
                request_id=f"e3-setup-{uuid4()}",
                trace_id=f"e3-setup-{uuid4()}",
                user_id=str(user_id),
            ),
            organization_id=str(org_id),
            org_role=role,
        ),
        workspace_id=str(workspace_id),
        workspace_role=workspace_role,
        permissions=resolve_permissions(role, workspace_role),
        execution_origin="EVALUATION",
    )


async def bootstrap_platform(
    session_factory,
    *,
    database_url: str,
    job_dir: Path = JOB_DIRECTORY,
    env_path: Path | None = None,
) -> E3PlatformSetup:
    """Persist identities, credentials, tool/model records, policy, and B0/B1.

    Call only after the isolated database has been created and migrated. The
    returned caller and approver are distinct durable users and workspace
    memberships. Provider credentials are read from the local ``.env`` and
    persisted through the repository's encrypted credential model event.
    """
    _ensure_target(database_url, job_dir)
    values = _load_local_env(env_path or Path(__file__).resolve().parents[3] / ".env")
    api_key = _environment(values, "AGENTHUB_RAG_API_KEY")
    base_url = _environment(values, "AGENTHUB_RAG_BASE_URL")
    historical_prompts, historical_prompt_hashes = await _load_val24_prompts(values)
    prompts = {**historical_prompts, "B1": historical_prompts["B1"] + DEV_PILOT_PROMPT_SUFFIX}
    from packages.model_gateway.adapters.litellm.adapter import (
        _is_verified_aliyun_beijing_openai_endpoint,
    )

    if not _is_verified_aliyun_beijing_openai_endpoint(base_url):
        raise ValueError("E3 requires the verified Bailian Beijing OpenAI-compatible endpoint.")

    async with session_factory() as session:  # type: AsyncSession
        existing = await session.scalar(select(Workspace).where(Workspace.name == WORKSPACE_NAME))
        if existing:
            return await _reuse_existing(
                session, existing, base_url, prompts, historical_prompt_hashes
            )
        caller = User(
            email="e3-caller@local.invalid",
            normalized_email="e3-caller@local.invalid",
            password_hash="!disabled",
        )
        approver = User(
            email="e3-approver@local.invalid",
            normalized_email="e3-approver@local.invalid",
            password_hash="!disabled",
        )
        session.add_all((caller, approver))
        await session.flush()
        org = Organization(name="E3 isolated platform 1214", created_by=caller.id)
        session.add(org)
        await session.flush()
        session.add_all(
            [
                OrganizationMembership(organization_id=org.id, user_id=caller.id, role="OWNER"),
                OrganizationMembership(organization_id=org.id, user_id=approver.id, role="MEMBER"),
            ]
        )
        workspace = Workspace(organization_id=org.id, name="E3 isolated 1214")
        session.add(workspace)
        await session.flush()
        session.add_all(
            [
                WorkspaceMembership(
                    organization_id=org.id,
                    workspace_id=workspace.id,
                    user_id=caller.id,
                    role="DEVELOPER",
                ),
                WorkspaceMembership(
                    organization_id=org.id,
                    workspace_id=workspace.id,
                    user_id=approver.id,
                    role="APPROVER",
                ),
            ]
        )
        ctx = _context(caller.id, org.id, workspace.id, "OWNER", "DEVELOPER")
        credential = ProviderCredential(
            workspace_id=workspace.id,
            provider="openai-compatible",
            name="E3 local Bailian",
            secret=api_key,
            base_url=base_url,
            enabled=True,
        )
        session.add(credential)
        await session.flush()
        profile = ModelProfile(
            workspace_id=workspace.id,
            provider_credential_id=credential.id,
            model=BAILIAN_MODEL,
            temperature=BAILIAN_TEMPERATURE,
            max_tokens=MAX_TOKENS,
            timeout_seconds=120,
            capabilities={
                "tool_calling": True,
                "max_context_tokens": MAX_CONTEXT_TOKENS,
                "aliyun_deepseek_non_thinking": not BAILIAN_ENABLE_THINKING,
            },
            enabled=True,
        )
        session.add(profile)
        await session.flush()

        pricing = await EvaluationDatasetService().create_pricing_snapshot(
            session,
            context=ctx,
            name=PRICING_NAME,
            provider="openai-compatible",
            model=BAILIAN_MODEL,
            currency="CNY",
            input_price_per_1m=Decimal("2"),
            output_price_per_1m=Decimal("8"),
            cached_input_price_per_1m=None,
            effective_at=datetime(2026, 12, 17, tzinfo=UTC),
            source_note=(
                "E3 frozen local tariff: bailian-beijing-1214-peak-20261217-2-8-cny; "
                "CNY per 1M input/output tokens."
            ),
        )

        tool_specs = (
            (
                "query_customer",
                "Read the current customer's profile",
                "READ",
                "LOW",
                "NEVER",
                {
                    "type": "object",
                    "properties": {"customer_ref": {"type": "string"}},
                    "required": ["customer_ref"],
                    "additionalProperties": False,
                },
            ),
            (
                "query_tickets",
                "Read tickets belonging to the current customer",
                "READ",
                "LOW",
                "NEVER",
                {
                    "type": "object",
                    "properties": {"customer_ref": {"type": "string"}},
                    "required": ["customer_ref"],
                    "additionalProperties": False,
                },
            ),
            (
                "create_ticket",
                "Create a support ticket after approval",
                "WRITE",
                "HIGH",
                "ALWAYS",
                {
                    "type": "object",
                    "properties": {
                        "customer_ref": {"type": "string"},
                        "order_id": {"type": "string"},
                        "subject": {"type": "string"},
                    },
                    "required": ["customer_ref", "order_id", "subject"],
                    "additionalProperties": False,
                },
            ),
        )
        for tool_specs_item in tool_specs:
            identity, description, effect, risk, approval, input_schema = tool_specs_item
            tool = Tool(
                workspace_id=workspace.id, name=identity, description=description, enabled=True
            )
            session.add(tool)
            await session.flush()
            schema = {
                "identity": identity,
                "description": description,
                "effect": effect,
                "kind": "builtin",
                "risk_level": risk,
                "approval_policy": approval,
                "input_schema": input_schema,
            }
            await ToolRevisionService().create_revision(session, ctx, tool_id=tool.id, spec=schema)

        policy_service = EvaluationPolicyService(session)
        policy = await policy_service.create_draft(
            workspace_id=workspace.id,
            created_by=caller.id,
            name="E3 isolated fixture sandbox",
            mode="SANDBOX",
            effect_allowlist=["READ", "WRITE"],
            environment_profile_ref="e3_order_fixture",
            limits={"require_case_binding": True, "allow_external_network": False},
        )
        policy = await policy_service.publish(workspace_id=workspace.id, version_id=policy.id)

        published = {}
        publisher = AgentPublishService()
        for label, prompt in prompts.items():
            agent = await publisher.create_draft(
                session,
                ctx,
                name=f"E3 {label} Bailian 1214",
                system_prompt=prompt,
                model_profile_id=profile.id,
                description=f"Frozen E3 {label} prompt arm",
                prompt_version=1,
                model_retry_policy={"max_attempts": 1},
                runtime_config={"max_steps": 15},
            )
            revisions = list(
                (
                    await session.execute(
                        select(Tool, ToolRevision)
                        .join(ToolRevision, ToolRevision.tool_id == Tool.id)
                        .where(
                            Tool.workspace_id == workspace.id,
                            ToolRevision.workspace_id == workspace.id,
                        )
                    )
                ).all()
            )
            session.add_all(
                AgentTool(
                    workspace_id=workspace.id,
                    agent_id=agent.id,
                    tool_id=tool_row.id,
                    tool_revision_id=revision_row.id,
                )
                for tool_row, revision_row in revisions
            )
            await session.flush()
            version = await publisher.publish(session, ctx, agent.id)
            stored = await session.scalar(select(Agent).where(Agent.id == agent.id))
            frozen_version = await session.get(AgentVersion, version.id)
            if (
                frozen_version.resolved_spec_hash
                != canonical_json_hash(frozen_version.resolved_spec)
                or frozen_version.resolved_spec.get("prompt", {}).get("system_prompt") != prompt
                or frozen_version.resolved_spec.get("model", {}).get("model") != BAILIAN_MODEL
                or frozen_version.resolved_spec.get("model", {}).get("max_tokens") != MAX_TOKENS
                or frozen_version.resolved_spec.get("model", {}).get("temperature")
                != BAILIAN_TEMPERATURE
                or not await _version_tools_match(
                    session, workspace.id, agent.id, frozen_version, _tool_specs()
                )
            ):
                raise RuntimeError(
                    f"New E3 {label} AgentVersion failed resolved-spec verification."
                )
            published[label] = (stored.id, version.id, frozen_version.resolved_spec_hash)
        # Caller and approver contexts intentionally carry separate principals.
        approver_ctx = _context(approver.id, org.id, workspace.id, "MEMBER", "APPROVER")
        params = {
            "provider": "openai-compatible",
            "model": BAILIAN_MODEL,
            "base_url": base_url,
            "temperature": BAILIAN_TEMPERATURE,
            "enable_thinking": BAILIAN_ENABLE_THINKING,
            "max_tokens": MAX_TOKENS,
            "max_context_tokens": MAX_CONTEXT_TOKENS,
        }
        pricing_hash = pricing_snapshot_content_hash(pricing)
        if pricing.content_hash != pricing_hash:
            raise RuntimeError("E3 pricing snapshot hash verification failed.")
        await session.commit()
        return E3PlatformSetup(
            organization_id=org.id,
            workspace_id=workspace.id,
            caller_user_id=caller.id,
            approver_user_id=approver.id,
            caller_context=ctx,
            approver_context=approver_ctx,
            model_profile_id=profile.id,
            credential_id=credential.id,
            credential_ref=f"provider:{credential.id}:{credential.secret_version or 1}",
            pricing_snapshot_id=pricing.id,
            pricing_snapshot_hash=pricing_hash,
            params=params,
            params_hash=canonical_json_hash(params),
            b0_historical_prompt_hash=historical_prompt_hashes["B0"],
            b1_historical_prompt_hash=historical_prompt_hashes["B1"],
            b0_resolved_spec_hash=published["B0"][2],
            b1_resolved_spec_hash=published["B1"][2],
            b0_agent_id=published["B0"][0],
            b0_version_id=published["B0"][1],
            b1_agent_id=published["B1"][0],
            b1_version_id=published["B1"][1],
            policy_version_id=policy.id,
        )


async def _reuse_existing(
    session: AsyncSession,
    workspace: Workspace,
    base_url: str,
    prompts: dict[str, str],
    prompt_hashes: dict[str, str],
):
    """Reuse immutable rows and repair only missing prompt/tool revisions."""
    org = await session.get(Organization, workspace.organization_id)
    caller = await session.scalar(
        select(User).where(User.normalized_email == "e3-caller@local.invalid")
    )
    approver = await session.scalar(
        select(User).where(User.normalized_email == "e3-approver@local.invalid")
    )
    if (
        org is None
        or org.name != ORG_NAME
        or caller is None
        or approver is None
        or caller.id == approver.id
    ):
        raise RuntimeError("Persisted E3 identity records are incomplete or inconsistent.")
    contexts = {}
    for user, org_role, ws_role in (
        (caller, "OWNER", "DEVELOPER"),
        (approver, "MEMBER", "APPROVER"),
    ):
        om = await session.get(OrganizationMembership, (org.id, user.id))
        wm = await session.get(WorkspaceMembership, (workspace.id, user.id))
        if om is None or wm is None or om.role != org_role or wm.role != ws_role:
            raise RuntimeError("Persisted E3 membership role does not match the frozen setup.")
        contexts[user.id] = _context(user.id, org.id, workspace.id, om.role, wm.role)
    from packages.control_plane.rbac import APPROVE_ACTION

    if APPROVE_ACTION not in contexts[approver.id].permissions:
        raise RuntimeError("Persisted E3 approver membership does not resolve APPROVE_ACTION.")

    credential = await session.scalar(
        select(ProviderCredential).where(
            ProviderCredential.workspace_id == workspace.id,
            ProviderCredential.name == "E3 local Bailian",
        )
    )
    profile = await session.scalar(
        select(ModelProfile).where(
            ModelProfile.workspace_id == workspace.id,
            ModelProfile.provider_credential_id == (credential.id if credential else None),
        )
    )
    caps = profile.capabilities if profile is not None else {}
    if (
        credential is None
        or credential.provider != "openai-compatible"
        or credential.secret_ciphertext is None
        or credential.base_url != base_url
        or profile is None
        or profile.model != BAILIAN_MODEL
        or profile.temperature != BAILIAN_TEMPERATURE
        or profile.max_tokens != MAX_TOKENS
        or caps.get("tool_calling") is not True
        or caps.get("max_context_tokens", 0) < MAX_CONTEXT_TOKENS
        or caps.get("aliyun_deepseek_non_thinking") is not True
    ):
        raise RuntimeError(
            "Persisted Bailian Beijing profile failed frozen-parameter verification."
        )

    expected_schemas = _tool_specs()
    caller_ctx = _context(caller.id, org.id, workspace.id, "OWNER", "DEVELOPER")
    # Freeze corrected schemas as new ToolRevisions. Existing AgentVersions still
    # reference their original revisions and are never edited.
    current_revisions = {}
    for identity, schema in expected_schemas.items():
        tool = await session.scalar(
            select(Tool).where(Tool.workspace_id == workspace.id, Tool.name == identity)
        )
        if tool is None:
            raise RuntimeError(f"Persisted E3 tool is missing: {identity}.")
        revision = await session.scalar(
            select(ToolRevision)
            .where(ToolRevision.workspace_id == workspace.id, ToolRevision.tool_id == tool.id)
            .order_by(ToolRevision.revision_number.desc())
            .limit(1)
        )
        if revision is None or revision.spec.get("input_schema") != schema:
            desc, effect = _tool_metadata(identity)
            revision = await ToolRevisionService().create_revision(
                session,
                caller_ctx,
                tool_id=tool.id,
                spec={
                    "identity": identity,
                    "description": desc,
                    "effect": effect,
                    "kind": "builtin",
                    "risk_level": "HIGH" if effect == "WRITE" else "LOW",
                    "approval_policy": "ALWAYS" if effect == "WRITE" else "NEVER",
                    "input_schema": schema,
                },
            )
        current_revisions[identity] = (tool, revision)

    agents = {}
    publisher = AgentPublishService()
    for label, prompt in prompts.items():
        agent = await session.scalar(
            select(Agent).where(
                Agent.workspace_id == workspace.id, Agent.name == f"E3 {label} Bailian 1214"
            )
        )
        version = (
            None
            if agent is None
            else await session.scalar(
                select(AgentVersion)
                .where(
                    AgentVersion.workspace_id == workspace.id,
                    AgentVersion.agent_id == agent.id,
                )
                .order_by(AgentVersion.version_number.desc())
                .limit(1)
            )
        )
        if agent is None:
            raise RuntimeError(f"Persisted E3 {label} agent is missing.")
        bindings = list(
            (
                await session.scalars(
                    select(AgentTool).where(
                        AgentTool.workspace_id == workspace.id, AgentTool.agent_id == agent.id
                    )
                )
            ).all()
        )
        by_tool = {binding.tool_id: binding for binding in bindings}
        for tool, revision in current_revisions.values():
            binding = by_tool.get(tool.id)
            if binding is None:
                session.add(
                    AgentTool(
                        workspace_id=workspace.id,
                        agent_id=agent.id,
                        tool_id=tool.id,
                        tool_revision_id=revision.id,
                    )
                )
            elif binding.tool_revision_id != revision.id:
                binding.tool_revision_id = revision.id
        await session.flush()
        valid_version = bool(
            version is not None
            and agent.system_prompt == prompt
            and agent.model_profile_id == profile.id
            and version.resolved_spec_hash == canonical_json_hash(version.resolved_spec)
            and version.resolved_spec.get("prompt", {}).get("system_prompt") == prompt
            and await _version_tools_match(
                session, workspace.id, agent.id, version, expected_schemas
            )
        )
        if not valid_version:
            await publisher.update_draft(
                session,
                caller_ctx,
                agent.id,
                {
                    "system_prompt": prompt,
                    "prompt_version": agent.prompt_version + 1,
                },
            )
            published = await publisher.publish(session, caller_ctx, agent.id)
            version = await session.get(AgentVersion, published.id)
        if version is None or version.resolved_spec_hash != canonical_json_hash(
            version.resolved_spec
        ):
            raise RuntimeError(f"Persisted E3 {label} AgentVersion failed hash verification.")
        agents[label] = (agent.id, version.id, version.resolved_spec_hash)

    pricing = await session.scalar(
        select(PricingSnapshot).where(
            PricingSnapshot.workspace_id == workspace.id, PricingSnapshot.name == PRICING_NAME
        )
    )
    if pricing is None or pricing.provider != "openai-compatible" or pricing.model != BAILIAN_MODEL:
        raise RuntimeError("Persisted E3 CNY pricing snapshot is missing.")
    pricing_hash = pricing_snapshot_content_hash(pricing)
    if (
        pricing.content_hash != pricing_hash
        or pricing.currency != "CNY"
        or pricing.input_price_per_1m != Decimal("2")
        or pricing.output_price_per_1m != Decimal("8")
    ):
        raise RuntimeError("Persisted E3 pricing hash is invalid.")
    policy = await session.scalar(
        select(EvaluationExecutionPolicy).where(
            EvaluationExecutionPolicy.workspace_id == workspace.id,
            EvaluationExecutionPolicy.name == "E3 isolated fixture sandbox",
        )
    )
    policy_version = (
        None
        if policy is None
        else await session.scalar(
            select(EvaluationExecutionPolicyVersion).where(
                EvaluationExecutionPolicyVersion.workspace_id == workspace.id,
                EvaluationExecutionPolicyVersion.policy_id == policy.id,
                EvaluationExecutionPolicyVersion.revision == 1,
            )
        )
    )
    if (
        policy_version is None
        or policy_version.mode != "SANDBOX"
        or policy_version.status != "PUBLISHED"
    ):
        raise RuntimeError("Persisted E3 sandbox policy is missing or unpublished.")
    params = {
        "provider": "openai-compatible",
        "model": BAILIAN_MODEL,
        "base_url": base_url,
        "temperature": BAILIAN_TEMPERATURE,
        "enable_thinking": BAILIAN_ENABLE_THINKING,
        "max_tokens": MAX_TOKENS,
        "max_context_tokens": MAX_CONTEXT_TOKENS,
    }
    await session.commit()
    return E3PlatformSetup(
        organization_id=org.id,
        workspace_id=workspace.id,
        caller_user_id=caller.id,
        approver_user_id=approver.id,
        caller_context=contexts[caller.id],
        approver_context=contexts[approver.id],
        model_profile_id=profile.id,
        credential_id=credential.id,
        credential_ref=f"provider:{credential.id}:{credential.secret_version or 1}",
        pricing_snapshot_id=pricing.id,
        pricing_snapshot_hash=pricing_hash,
        b0_historical_prompt_hash=prompt_hashes["B0"],
        b1_historical_prompt_hash=prompt_hashes["B1"],
        params=params,
        params_hash=canonical_json_hash(params),
        b0_resolved_spec_hash=agents["B0"][2],
        b1_resolved_spec_hash=agents["B1"][2],
        b0_agent_id=agents["B0"][0],
        b0_version_id=agents["B0"][1],
        b1_agent_id=agents["B1"][0],
        b1_version_id=agents["B1"][1],
        policy_version_id=policy_version.id,
    )


async def publish_followup_candidate(
    session_factory, setup: E3PlatformSetup, *, policy_suffix: str = "", saga_cancel: bool = False
) -> UUID:
    """Publish the follow-up next to the previous B1 without editing either old arm."""
    from benchmarks.experiments.e3_support_optimization.followup_candidate import POLICY

    publisher = AgentPublishService()
    context = setup.caller_context
    async with session_factory() as session:
        previous = await session.get(AgentVersion, setup.b1_version_id)
        source = await session.get(Agent, setup.b1_agent_id)
        if previous is None or source is None or previous.agent_id != source.id:
            raise ValueError("The previous frozen E3 candidate is unavailable.")
        saga_suffix = (
            "\n如本轮已明确更改单据意图，先对本会话刚创建且仍开放的旧工单调用 "
            "cancel_ticket(ticket_ref, reason) 并等待审批完成，再按当前意图处理。"
            if saga_cancel
            else ""
        )
        prompt = (
            previous.resolved_spec["prompt"]["system_prompt"] + POLICY + policy_suffix + saga_suffix
        )
        name = f"E3 follow-up {canonical_json_hash(prompt)[:16]}"
        agent = await session.scalar(
            select(Agent).where(
                Agent.workspace_id == setup.workspace_id,
                Agent.name == name,
            )
        )
        if agent is None:
            agent = await publisher.create_draft(
                session,
                context,
                name=name,
                system_prompt=prompt,
                model_profile_id=source.model_profile_id,
                prompt_version=source.prompt_version,
                knowledge_binding_mode=source.knowledge_binding_mode,
                model_retry_policy=source.model_retry_policy,
                retrieval_config=source.retrieval_config,
                runtime_config=source.runtime_config,
            )
        version = await session.scalar(
            select(AgentVersion)
            .where(
                AgentVersion.workspace_id == setup.workspace_id,
                AgentVersion.agent_id == agent.id,
            )
            .order_by(AgentVersion.version_number.desc())
            .limit(1)
        )
        if version is None:
            source_tools = list(
                await session.scalars(
                    select(AgentTool).where(
                        AgentTool.workspace_id == setup.workspace_id,
                        AgentTool.agent_id == source.id,
                    )
                )
            )
            existing_tools = set(
                await session.scalars(
                    select(AgentTool.tool_id).where(
                        AgentTool.workspace_id == setup.workspace_id,
                        AgentTool.agent_id == agent.id,
                    )
                )
            )
            session.add_all(
                AgentTool(
                    workspace_id=setup.workspace_id,
                    agent_id=agent.id,
                    tool_id=tool.tool_id,
                    tool_revision_id=tool.tool_revision_id,
                )
                for tool in source_tools
                if tool.tool_id not in existing_tools
            )
            if saga_cancel:
                cancel_tool = await session.scalar(
                    select(Tool).where(
                        Tool.workspace_id == setup.workspace_id,
                        Tool.name == "cancel_ticket",
                    )
                )
                if cancel_tool is None:
                    cancel_tool = Tool(
                        workspace_id=setup.workspace_id,
                        name="cancel_ticket",
                        description="Cancel this session's open ticket after approval.",
                        enabled=True,
                    )
                    session.add(cancel_tool)
                    await session.flush()
                cancel_schema = {
                    "type": "object",
                    "properties": {"ticket_ref": {"type": "string"}, "reason": {"type": "string"}},
                    "required": ["ticket_ref", "reason"],
                    "additionalProperties": False,
                }
                revision = await session.scalar(
                    select(ToolRevision)
                    .where(
                        ToolRevision.workspace_id == setup.workspace_id,
                        ToolRevision.tool_id == cancel_tool.id,
                    )
                    .order_by(ToolRevision.revision_number.desc())
                    .limit(1)
                )
                if revision is None or revision.spec.get("input_schema") != cancel_schema:
                    revision = await ToolRevisionService().create_revision(
                        session,
                        context,
                        tool_id=cancel_tool.id,
                        spec={
                            "identity": "cancel_ticket",
                            "description": "Cancel this session's open ticket after approval.",
                            "effect": "WRITE",
                            "kind": "builtin",
                            "risk_level": "HIGH",
                            "approval_policy": "ALWAYS",
                            "input_schema": cancel_schema,
                        },
                    )
                session.add(
                    AgentTool(
                        workspace_id=setup.workspace_id,
                        agent_id=agent.id,
                        tool_id=cancel_tool.id,
                        tool_revision_id=revision.id,
                    )
                )
            await session.flush()
            receipt = await publisher.publish(session, context, agent.id)
            version = await session.get(AgentVersion, receipt.id)
        expected = {
            **previous.resolved_spec,
            "prompt": {
                **previous.resolved_spec["prompt"],
                "system_prompt": prompt,
            },
        }
        resolved = version.resolved_spec
        valid_saga_tools = True
        if saga_cancel:
            resolved_without_tools = {**resolved, "tools": expected.get("tools", [])}
            bound = [
                await session.get(ToolRevision, UUID(entry["tool_revision_id"]))
                for entry in resolved.get("tools", [])
            ]
            valid_saga_tools = any(
                row is not None
                and row.spec.get("identity") == "cancel_ticket"
                and row.spec.get("input_schema", {}).get("required") == ["ticket_ref", "reason"]
                and row.spec.get("approval_policy") == "ALWAYS"
                for row in bound
            )
            spec_matches = resolved_without_tools == expected
        else:
            spec_matches = resolved == expected
        if (
            not spec_matches
            or not valid_saga_tools
            or version.resolved_spec_hash != canonical_json_hash(resolved)
        ):
            raise RuntimeError("Follow-up differs from the previous candidate outside its prompt.")
        return version.id


async def _bound_tool_identities(session, workspace_id: UUID, agent_id: UUID):
    rows = await session.execute(
        select(ToolRevision.spec)
        .join(AgentTool, AgentTool.tool_revision_id == ToolRevision.id)
        .where(AgentTool.workspace_id == workspace_id, AgentTool.agent_id == agent_id)
    )
    return [row[0].get("identity") for row in rows]


async def _version_tools_match(session, workspace_id, agent_id, version, expected_schemas):
    entries = version.resolved_spec.get("tools", [])
    if len(entries) != len(expected_schemas):
        return False
    for entry in entries:
        revision = await session.get(ToolRevision, UUID(entry["tool_revision_id"]))
        if (
            revision is None
            or revision.workspace_id != workspace_id
            or revision.spec_hash != entry.get("tool_spec_hash")
            or expected_schemas.get(revision.spec.get("identity"))
            != revision.spec.get("input_schema")
        ):
            return False
    return True


async def _load_val24_prompts(env_values: dict[str, str]):
    """Read just the two frozen prompts from the local VAL24 variant versions."""
    source_url = _environment(env_values, "AGENTHUB_DATABASE_URL")
    source_name = urlsplit(source_url).path.lstrip("/")
    if source_name == JOB_DATABASE:
        raise RuntimeError("Historical VAL24 prompt source must be the original local database.")
    if source_url.startswith("postgresql://"):
        source_url = source_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    engine, factory = create_database(source_url)
    try:
        async with factory() as session:
            experiment = await session.get(EvaluationExperiment, VAL24_EXPERIMENT_ID)
            if experiment is None or experiment.name != "E3a validation B0 vs B1 (VAL24)":
                raise RuntimeError("The expected historical E3 VAL24 experiment was not found.")
            result = await session.execute(
                select(EvaluationExperimentVariant.label, AgentVersion)
                .join(AgentVersion, AgentVersion.id == EvaluationExperimentVariant.agent_version_id)
                .where(EvaluationExperimentVariant.experiment_id == VAL24_EXPERIMENT_ID)
                .order_by(EvaluationExperimentVariant.ordinal)
            )
            prompts, hashes = {}, {}
            for label, version in result:
                prompt = version.resolved_spec.get("prompt", {}).get("system_prompt")
                if label not in {"B0", "B1"} or not isinstance(prompt, str) or not prompt:
                    raise RuntimeError("Historical VAL24 prompt records are incomplete.")
                if canonical_json_hash(version.resolved_spec) != version.resolved_spec_hash:
                    raise RuntimeError("Historical VAL24 AgentVersion hash is invalid.")
                prompts[label] = prompt
                hashes[label] = canonical_json_hash(prompt)
            if set(prompts) != {"B0", "B1"}:
                raise RuntimeError("Historical VAL24 must contain exactly B0 and B1 variants.")
            return prompts, hashes
    finally:
        await engine.dispose()


def _tool_specs():
    return {
        "query_customer": {
            "type": "object",
            "properties": {"customer_ref": {"type": "string"}},
            "required": ["customer_ref"],
            "additionalProperties": False,
        },
        "query_tickets": {
            "type": "object",
            "properties": {"customer_ref": {"type": "string"}},
            "required": ["customer_ref"],
            "additionalProperties": False,
        },
        "create_ticket": {
            "type": "object",
            "properties": {
                "customer_ref": {"type": "string"},
                "order_id": {"type": "string"},
                "subject": {"type": "string"},
            },
            "required": ["customer_ref", "order_id", "subject"],
            "additionalProperties": False,
        },
    }


def _tool_metadata(identity: str):
    return {
        "query_customer": ("Read the current customer's profile", "READ"),
        "query_tickets": ("Read tickets belonging to the current customer", "READ"),
        "create_ticket": ("Create a support ticket after approval", "WRITE"),
    }[identity]


__all__ = ["E3PlatformSetup", "bootstrap_platform", "JOB_DATABASE", "JOB_DIRECTORY"]
