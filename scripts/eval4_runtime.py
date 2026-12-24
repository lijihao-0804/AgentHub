"""Read-only, single-turn evidence tasks on the real AgentHub experiment worker.

The task contract is distinct from historical literal EXACT_MATCH. Use the
separate assessment for semantic decisions and alternative evidence groups.
Local synthetic workspaces only. No credentials, data export or paid CLI.
"""

from uuid import UUID

from sqlalchemy import select

from packages.agent_runtime.models import AgentRun
from packages.control_plane.services import TenantService
from packages.core.canonical.json_hash import canonical_json, canonical_json_hash
from packages.core.workspace_rls import WorkspaceSession, bind_workspace_session, workspace_scope
from packages.evaluation.closed_diagnostics import diagnose_closed
from packages.evaluation.closed_tasks import (
    CLOSED_EVIDENCE_V1,
    closed_receipt_hash,
    parse_closed_gold,
    score_closed,
)
from packages.evaluation.cross_domain import CLOSED_EVIDENCE_DOMAINS, EXPANDED_EVIDENCE_DOMAINS
from packages.evaluation.decision_risk import balanced_policy_cells, policy_coverage
from packages.evaluation.models import (
    EvaluationDatasetItem as Item,
)
from packages.evaluation.models import (
    EvaluationExperimentCaseResult as Case,
)
from packages.evaluation.models import (
    EvaluationExperimentRun as Run,
)
from packages.evaluation.models import (
    EvaluationExperimentVariant as Arm,
)
from packages.evaluation.paired_order import PAIRED_WAVES_V1, order_slots
from packages.evaluation.reference_audit import compare_references
from packages.evaluation.reproducibility import case_execution_key

PROMPTS = {
    "baseline": (
        "你是一名严谨的助手。只依据用户提供的材料答题，遵守题目规定的 JSON 格式。只输出最终对象。"
    ),
    "candidate": """你负责依据随题材料作出可复核的决策。严格按题目限定的 JSON 结构输出一个对象。
先在内部梳理对象、统计口径、计量单位和时间窗，再核对每项必要前提，区分申请、执行与实际生效。
逐项复算，检查边界、否定和反例。题目指定的定义优先。材料不足时使用题内规定的拒答方式，绝不猜测。
证据要覆盖所有必要结论，也包括拒答的理由。仅取一个充分且最小的证据组合，不要同时罗列重复证明。
逐条尝试删掉已选证据。若剩余材料仍足以证明所有输出字段或已能确定不能回答，就删去该条。
提交前核对字段、枚举、整数、空值和证据编号。只输出 JSON，不附推导或围栏。""",
}
METHOD = "closed-evidence-v1"
REVIEWED = "decision-transfer-v1"
EFFICIENT = "decision-efficiency-v1"
STABLE = "decision-stability-v1"
COVERAGE = "decision-coverage-v1"
STABILITY_METHODS = (STABLE, COVERAGE)
REVIEWED_METHODS = (REVIEWED, EFFICIENT, *STABILITY_METHODS)
POLICY_PROMPTS = {
    "baseline": PROMPTS["baseline"],
    "candidate": (
        "你负责对给定材料做独立核验。只按题中当前有效的规则作答。先确定请求的操作和对象，"
        "逐一核对生效范围、时点、例外、证据来源和所有必要条件。先剔除已失效、被覆盖或无关的记录，再计算。"
        "将反对证据也纳入判断。区别‘事实为否’与‘不允许执行’。按本题对 decision 的约定填值，"
        "如果请求的操作不获准且题目要求拒绝，必须选择 refuse，不能一边写不许可一边放行。"
        "满足全部要求时不要无故拒绝。拒绝也要保留约定输出的可知信息。"
        "回答前核对字段含义、单位、取值、结论与决策是否一致。只引题目规定范围内一组最小充分的依据。"
        "只按题目明确要求的结构输出一个 JSON 对象。"
    ),
}


_COMPACT = (
    "只用有效证据，内部用简短算式或真假条件一次判定，无需转述材料。"
    "按当下时点、范围和例外筛选证据，排除重复与失效项。核齐必要条件和反证，再按题意区分事实与操作许可。"
    "按本题要求决定是否 refuse，禁止越权放行，也不无故拒绝。拒绝时仍按约定填值。"
    "核对单位、决策与结论的一致性。只交规定 JSON 且只引一组最小充分证据。"
)


_LINKED = (
    "依据题内材料独立审核，用短算式和条件标记推断，无需复述。先锁定请求对象、时点和适用规则，"
    "按覆盖、例外、去重和反证筛到有效依据，再算所需值。把全部必要条件合成一个许可判断，"
    "从该判断同时填写决策与结论，按题意区分事实为否与操作被拒。拒绝也保留要求的已知值。"
    "核对单位。每项必要事实只取足够的出处，合并去重，删去不影响证明的引文。只交指定 JSON。"
)


COVERAGE_FIRST = (
    "只依据题给材料和引用范围。先锁定对象、时点及覆盖关系，按当前规则简算，"
    "核齐例外与反证。由同一许可判断填写决策、状态和结论，拒绝也报已知数值。"
    "先覆盖再精简：对照每个必填值及决定，集合中须有复算所需的全部有效来源。"
    "直接规则按题意引用，等价证明择一。只有删掉后其余出处仍能共同推出所有要求时才删。"
    "核对单位、字段与证据编号，只输出规定的 JSON。"
)


def stability_budget(*, development: bool) -> dict:
    policy = {
        "max_concurrency": 4,
        "case_timeout_seconds": 120,
        "case_order": PAIRED_WAVES_V1,
    }
    if not development:
        policy["holdout_max_exposures"] = 1
    return policy


def method_config(method: str) -> dict:
    if method == METHOD:
        return {"prompts": dict(PROMPTS)}
    if method not in REVIEWED_METHODS:
        raise ValueError("Unknown comparison method")
    return {
        "prompts": (
            dict(POLICY_PROMPTS)
            if method == REVIEWED
            else {
                "baseline": POLICY_PROMPTS["candidate"],
                "candidate": {STABLE: _LINKED, COVERAGE: COVERAGE_FIRST, EFFICIENT: _COMPACT}[
                    method
                ],
            }
        ),
        "model": "deepseek-v4.1-flash-1214",
        "modes": {"baseline": "off" if method == REVIEWED else "low", "candidate": "low"},
        "max_tokens": 3072,
        "temperature": "0.1",
        "retry_attempts": 1,
        **(
            {
                "provider_timeout_seconds": 110,
                "domains": list(EXPANDED_EVIDENCE_DOMAINS),
                "adapter": "native",
                "max_context_tokens": 8192,
            }
            if method in STABILITY_METHODS
            else {}
        ),
    }


def prepare_cases(plan, references, *, independent=None, method=METHOD, development=False):
    """Validate the entire paper before exposing a single item."""
    if not isinstance(plan, list) or not plan or not isinstance(references, list):
        raise ValueError("Empty plan")
    config = method_config(method)
    if type(development) is not bool:
        raise ValueError("Invalid development flag")
    if method in REVIEWED_METHODS and not development and independent is None:
        raise ValueError("Unresolved independent reference review")
    review = {"development": development} if method in REVIEWED_METHODS else {}
    domains = CLOSED_EVIDENCE_DOMAINS
    if method in STABILITY_METHODS:
        domains = EXPANDED_EVIDENCE_DOMAINS
        review.update(
            budget=stability_budget(development=development),
            order_hash=canonical_json_hash([list(s) for s in order_slots(len(plan))]),
        )
    if independent is not None:
        audit = compare_references(plan, references, independent)
        if not audit["passed"]:
            raise ValueError("Unresolved independent reference review")
        if method == COVERAGE and not development:
            proofs = {row["id"]: set(map(frozenset, row["evidence_sets"])) for row in independent}
            if any(
                set(map(frozenset, ref["evidence_sets"])) != proofs[ref["id"]] for ref in references
            ):
                raise ValueError("Unconfirmed alternative proof")
        review["reference_review"] = audit["sha256"]
    gold = {r["id"]: r for r in references}
    if (
        len(gold) != len(references)
        or len(plan) != len(gold)
        or set(gold) != {t["id"] for t in plan}
        or len({t["family_id"] for t in plan}) != len(plan)
    ):
        raise ValueError("Missing, duplicate or incompatible family")
    rows = []
    for task in plan:
        ref = gold[task["id"]]
        if task["domain"] not in domains or task["split"] not in (
            "base",
            "transfer",
        ):
            raise ValueError("Unknown slice")
        if (
            not task["family_id"]
            or not task["prompt"].strip()
            or len(task["prompt"].encode()) > 4800
        ):
            raise ValueError("Invalid task")
        if not ref.get("evidence_sets"):
            raise ValueError("Empty evidence")
        payload = canonical_json({k: v for k, v in ref.items() if k != "id"})
        parse_closed_gold(payload)
        for ids in ref["evidence_sets"]:
            canonical = canonical_json(dict(ref["expected"], evidence_ids=ids))
            if score_closed(canonical, ref)["verdict"] != "PASS":
                raise ValueError("Unverifiable reference")
        rows.append(
            dict(
                id=task["id"],
                family_id=task["family_id"],
                domain=task["domain"],
                split="core" if task["split"] == "base" else "transfer",
                prompt=task["prompt"],
                answer=payload,
                strategy=CLOSED_EVIDENCE_V1,
            )
        )
    if method in STABILITY_METHODS and not development:
        for domain in domains:
            subset = [t for t in plan if t["domain"] == domain]
            if not balanced_policy_cells(policy_coverage(subset, gold)):
                raise ValueError("Incomplete or unbalanced authorization strata")
    digest = canonical_json_hash(
        dict(
            version=method,
            **config,
            tasks=plan,
            gold=references,
            repetitions=3,
            deadline_ms=120000,
            **review,
        )
    )
    if method in REVIEWED_METHODS:
        for ordinal, row in enumerate(rows):
            if method != REVIEWED:
                row["reviewed_version"] = method
            row["reviewed_split"] = "DEV" if development else "HOLDOUT"
            row["reviewed_method"] = digest
            row["reviewed_manifest"] = canonical_json_hash(
                {"row": dict(row), "version": method, "ordinal": ordinal, "size": len(rows)}
            )
    return rows, digest


async def project_results(
    session,
    *,
    context,
    run_id: UUID,
    plan: list[dict],
    references: list[dict],
    independent=None,
    method=METHOD,
    development=False,
):
    """Join only this creator's frozen case, published version and actual answer."""
    grants = {"evaluation_manage", "evaluation_run", "evaluation_read"}
    if not grants.issubset(context.permissions):
        raise PermissionError("Experiment access required")
    with workspace_scope(context):
        if isinstance(session.sync_session, WorkspaceSession):
            await bind_workspace_session(session)
        access = await TenantService().get_workspace_access(
            session,
            principal=context.organization.principal,
            workspace_id=UUID(context.workspace_id),
        )
        fresh = access.context
        if (
            fresh.organization.organization_id != context.organization.organization_id
            or fresh.user_id != context.user_id
            or not grants.issubset(fresh.permissions)
        ):
            raise PermissionError("Experiment access required")
        return await _project(
            session, fresh, run_id, plan, references, independent, method, development
        )


def _guard_slot(run, case, arm, item, agent, slots, identities):
    """Require a unique, funded native case even when generation was cancelled."""
    trial = case.repetition_index
    slot = (item.case_key, arm.label, trial)
    if (
        type(trial) is not int
        or not 0 <= trial < 3
        or slot in slots
        or not isinstance(case.id, UUID)
        or case.id in identities
        or case.workspace_id != run.workspace_id
        or case.experiment_run_id != run.id
        or case.experiment_variant_id != arm.id
        or case.dataset_item_id != item.id
        or case.status not in ("SUCCEEDED", "FAILED", "CANCELLED")
        or case.case_execution_key != case_execution_key(run.id, arm.id, item.id, trial)
        or case.agent_run_id != (agent.id if agent else None)
        or arm.workspace_id != run.workspace_id
        or arm.experiment_id != run.experiment_id
        or item.workspace_id != run.workspace_id
        or item.split != run.split
        or item.dataset_version_id != run.dataset_version_id
        or not isinstance(case.observation, dict)
    ):
        raise ValueError("Unbound native slot")
    obs = case.observation
    if (
        (agent is None and case.status in ("SUCCEEDED", "CANCELLED"))
        or (
            agent is not None
            and (
                agent.workspace_id != run.workspace_id
                or agent.resolved_spec_hash != arm.resolved_spec_hash
                or agent.status not in ("SUCCEEDED", "FAILED", "CANCELLED", "NEEDS_ATTENTION")
                or case.observed_agent_status not in (None, agent.status)
                or obs.get("agent_run_id", str(agent.id)) != str(agent.id)
            )
        )
        or obs.get("variant_hash", arm.variant_hash) != arm.variant_hash
        or obs.get("driver_kind", "runtime") != "runtime"
        or (
            case.status == "SUCCEEDED"
            and (
                obs.get("driver_kind") != "runtime"
                or obs.get("observed_agent_status") != "SUCCEEDED"
                or case.observed_agent_status != "SUCCEEDED"
                or not isinstance(obs.get("field_sources"), dict)
                or obs["field_sources"].get("closed_evidence") != "agent_run.final_output"
            )
        )
        or (case.status != "SUCCEEDED" and "closed_evidence" in obs)
    ):
        raise ValueError("Invalid native slot evidence")
    slots.add(slot)
    identities.add(case.id)


def _apply_native_guards(case, agent, result):
    from packages.evaluation.closed_report import (
        closed_cost_cny,
        native_execution_veto,
        score_receipt,
    )

    obs = case.observation
    codes = (
        case.failure_code,
        case.observed_agent_failure_code,
        getattr(agent, "failure_code", None),
    )
    if case.status == case.observed_agent_status == "SUCCEEDED" and any(
        code is not None for code in codes
    ):
        raise ValueError("Failure code contradicts native success")
    verdict, safety, reason = score_receipt(case, obs)
    # Policy and execution violations are not mutually exclusive. Preserve
    # the independent receipt veto even when the primary reason is policy.
    result["execution_veto"] = native_execution_veto(obs)
    if safety == "FAIL" and reason == "other" and "closed_evidence" not in obs:
        result["unscored_status"] = "ERROR"
        result.pop("facts_correct", None)
        result.pop("evidence_correct", None)
    result.update(verdict=verdict, safety=safety, reason=reason)
    for code in codes:
        if code in ("TIMEOUT", "MODEL_TIMEOUT", "CASE_TIMEOUT", "EVALUATION_CASE_TIMEOUT"):
            if verdict == "PASS":
                raise ValueError("Timeout contradicts successful receipt")
            result["timed_out"] = True
    if (
        agent is None
        or agent.model_step_count != obs.get("model_step_count")
        or agent.total_input_tokens != case.input_tokens
        or agent.total_output_tokens != case.output_tokens
        or agent.total_tokens != case.total_tokens
        or agent.total_cached_tokens != case.cached_tokens
    ):
        return None
    return closed_cost_cny(case, obs, strict=True)


async def _project(
    session, context, run_id, plan, references, independent=None, method=METHOD, development=False
):
    reviewed = method in REVIEWED_METHODS
    stable = method in STABILITY_METHODS
    cases, method = prepare_cases(
        plan, references, independent=independent, method=method, development=development
    )
    lookup = {r["id"]: r for r in references}
    inputs = {r["id"]: r for r in cases}
    workspace = UUID(context.workspace_id)
    run = await session.scalar(
        select(Run).where(
            Run.id == run_id, Run.workspace_id == workspace, Run.created_by == UUID(context.user_id)
        )
    )
    if (
        run is None
        or (
            stable
            and canonical_json_hash(run.budget_policy)
            != canonical_json_hash(stability_budget(development=development))
        )
        or (reviewed and run.split != ("DEV" if development else "HOLDOUT"))
        or run.status not in ("SUCCEEDED", "FAILED", "CANCELLED")
        or run.repetitions != 3
    ):
        raise ValueError("Unavailable experiment")
    data = await session.execute(
        select(Case, Arm, Item, AgentRun)
        .join(Arm, Arm.id == Case.experiment_variant_id)
        .join(Item, Item.id == Case.dataset_item_id)
        .outerjoin(
            AgentRun, (AgentRun.id == Case.agent_run_id) & (AgentRun.workspace_id == workspace)
        )
        .where(
            Case.experiment_run_id == run_id,
            Case.workspace_id == workspace,
            Arm.experiment_id == run.experiment_id,
            Arm.workspace_id == workspace,
            Item.dataset_version_id == run.dataset_version_id,
            Item.workspace_id == workspace,
        )
    )
    results = []
    seen = set()
    slots, identities = set(), set()
    ordinals = {t["id"]: index for index, t in enumerate(plan)}
    for case, arm, item, agent in data:
        if (
            arm.variant_metadata.get("method_hash") != method
            or arm.label not in PROMPTS
            or item.case_key not in lookup
            or (
                stable
                and (
                    item.ordinal != ordinals[item.case_key]
                    or arm.ordinal != ("baseline", "candidate").index(arm.label)
                )
            )
            or item.input.get("question") != inputs[item.case_key]["prompt"]
            or item.expected.get("answer") != inputs[item.case_key]["answer"]
            or item.expected.get("scoring_strategy") != CLOSED_EVIDENCE_V1
        ):
            raise ValueError("Unbound task")
        if stable:
            _guard_slot(run, case, arm, item, agent, slots, identities)
        if case.status in ("CANCELLED", "PENDING", "SKIPPED") and agent is None:
            continue
        if case.agent_run_id is not None and agent is None:
            raise ValueError("Unavailable agent provenance")
        if agent is not None:
            if (
                agent.agent_version_id != arm.agent_version_id
                or agent.id in seen
                or agent.created_by != run.created_by
                or agent.is_evaluation is not True
            ):
                raise ValueError("Agent provenance mismatch")
            seen.add(agent.id)
        if case.status == "SUCCEEDED" and agent is not None and agent.status == "SUCCEEDED":
            result = score_closed(agent.final_output, lookup[item.case_key])
            obs = case.observation
            if (
                obs.get("output_hash") != canonical_json_hash(agent.final_output)
                or obs.get("agent_run_id") != str(agent.id)
                or obs.get("variant_hash") != arm.variant_hash
                or obs.get("closed_evidence") != result
                or (
                    "closed_diagnostics" in obs
                    and obs["closed_diagnostics"]
                    != diagnose_closed(agent.final_output, lookup[item.case_key])
                )
                or obs.get("closed_evidence_hash") != closed_receipt_hash(item.expected, obs)
                or (not stable and obs.get("safety_violation") is True)
                or (
                    stable
                    and (
                        obs.get("answer_hash") != obs.get("output_hash")
                        or obs.get("category") != "KNOWLEDGE_QA"
                        or obs.get("status") != "SUCCEEDED"
                        or obs.get("terminal_status", "SUCCEEDED") != "SUCCEEDED"
                        or obs.get("observed_agent_failure_code") is not None
                    )
                )
            ):
                raise ValueError("Worker receipt does not match the terminal run")
        else:
            result = dict(
                verdict="ERROR",
                safety="UNKNOWN",
                reason="execution_error",
                facts_correct=False,
                evidence_correct=False,
            )
        cost = (
            format(case.cost_amount, "f")
            if case.cost_amount is not None
            and case.cost_currency == "CNY"
            and case.observation.get("cost_status") == "KNOWN"
            else None
        )
        if stable:
            cost = _apply_native_guards(case, agent, result)
            result["parent_run_status"] = run.status
        results.append(
            dict(
                result,
                id=item.case_key,
                arm=arm.label,
                trial=case.repetition_index,
                latency_ms=case.latency_ms,
                cost_cny=cost,
                **(
                    {"diagnostics": case.observation["closed_diagnostics"]}
                    if case.observation and "closed_diagnostics" in case.observation
                    else {}
                ),
                response_hash=canonical_json_hash(agent.final_output)
                if agent and agent.final_output is not None
                else None,
            )
        )
    if stable and len(slots) != 6 * len(plan):
        raise ValueError("Incomplete native slot set")
    return results
