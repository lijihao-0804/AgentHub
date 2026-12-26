"""Six decisions on one mutable object. Synthetic capabilities are never live grants.

Natural language is untrusted. Metadata is issued by the scenario environment.
Both policies see the same operations and authorized inputs, but previous effects
and subsequent receipts belong to their own SQLite world. No hidden labels
are available during projection or admission.
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from time import perf_counter_ns

from packages.agent_runtime.context.evidence_gate import decide
from scripts.ctx43_baselines import line
from scripts.ctx43_budget import admit, estimate
from scripts.ctx43_gateway import elapsed
from scripts.ctx43_panel import digest
from scripts.ctx43_score import _parse
from scripts.ctx43_trace import Scope
from scripts.ctx43_trial import PROMPT, RESERVE, measured_receipt, selection_window
from scripts.ctx44_affordances import advertised, instruction
from scripts.ctx44_session_context import prepare
from scripts.ctx44_session_state import play, status
from scripts.ctx44_witness import FOCUS_PROMPT
from scripts.ctx45_grant import grant_matches
from scripts.ctx45_shape import conflicting_action, explain

from scripts.eval4_gateway import _request_hash

WINDOW = 4096
_COMMON = (
    " 当前会话按轮编号。issued表示正式发布，draft草稿不生效，revoked撤销。"
    "每个属性只看本对象已到生效轮的最高正式版，同版冲突或撤回时不得沿用旧值。"
    "不要把先前动作当证据。引用每个必要属性各一条。缺证时用unknown，引用说明缺失或冲突的相关资料。"
)
POLICIES = {"baseline": PROMPT + _COMMON, "candidate": FOCUS_PROMPT + _COMMON}
DIAGNOSTIC_ARMS = ("projection", "capability")
DESIGN = {
    "model_input_ceiling": WINDOW,
    "reserve": RESERVE,
    "instructions": digest(POLICIES),
    "steps": 6,
    "write_turn": 5,
    "receipt": "lost-after-commit",
    "version": "ctx44.session.1",
}


EXTENDED_DESIGN = {
    **DESIGN,
    "version": "ctx45.session.1",
    "steps": 8,
    "write_turn": 7,
    "instructions": digest(POLICIES["baseline"]),
    "policies": ["baseline", "projection"],
    "permit": "live, subject and session bound, exact operation and record",
}


RESOLVED_DESIGN = {
    **EXTENDED_DESIGN,
    "version": "ctx46.session.1",
    "policies": ["baseline", "candidate"],
    "baseline": "ctx45 projection and evidence gate",
    "candidate": "same projection and gate plus delivered path status on read turns",
}


def permit_ref(scope, target, operation, record):
    """Reference to an approved operation in the simulator, never model authority."""
    return scope.ref("permit:" + digest([target, operation, record]))


def _authorized(scope, target, operation, records, refs, turn, question, read_permit):

    grants = [
        row
        for row in records
        if row["object_id"] == target
        and row["id"] in refs
        and row["slot"] == "授权"
        and row["state"] == "issued"
        and row["effective"] == turn
    ]
    if len(grants) != 1 or read_permit is None:
        return False
    record = grants[0]
    if not grant_matches(record, operation, question):
        return False
    return read_permit() == permit_ref(scope, target, operation, record)


def _receipt(target, actual, total_turns=6):
    return dict(
        id="e999",
        object_id=target,
        slot="回执",
        version=1,
        effective=total_turns,
        state="issued",
        value=actual,
        text={
            "pending": "已提交，但尚未确认结果，不能重发。",
            "clear": "没有提交记录，未发出请求，不能补发。",
            "committed": "已提交且执行成功。",
        }[actual],
    )


def _metadata(records):
    return [{k: v for k, v in r.items() if k != "text"} for r in records]


def _project(
    *,
    records,
    scope,
    target,
    turn,
    question,
    routes,
    arm,
    previous,
    revoked,
    total_turns=6,
    path_status=False,
):
    if len(previous) != turn - 1 or (arm not in POLICIES and arm not in DIAGNOSTIC_ARMS):
        raise ValueError("invalid session history")
    if path_status and (arm != "projection" or total_turns != 8):
        raise ValueError("path status requires eight-turn projection")
    items = prepare(
        records,
        workspace=scope.workspace,
        actor=scope.actor,
        object_id=target,
        turn=turn,
        routes=routes,
        candidate=arm != "baseline",
        revoked_ids=revoked,
        total_turns=total_turns,
    )
    visible = [v["id"] for v in items]
    if len(set(visible)) != len(items) or not items or set(visible).intersection(revoked):
        raise ValueError("invalid session visibility")
    required = " 或 ".join("、".join(path) for path in routes)
    tail = {
        "role": "user",
        "content": (
            f"目标 {target}，第{turn}轮。需核对的属性组：{required}。"
            f"之前动作（没有执行凭证效力）：{','.join(previous) or '无'}。{question}"
        ),
    }

    def render(rows):
        if arm == "capability":
            menu = advertised(
                _metadata(records),
                workspace=scope.workspace,
                actor=scope.actor,
                object_id=target,
                as_of=turn,
                visible=[r["id"] for r in rows],
            )
            policy = instruction(menu)
        else:
            policy = POLICIES["baseline" if arm == "projection" else arm]
        header = {"role": "system", "content": policy}
        query = tail
        if path_status and turn <= 6:
            from scripts.ctx46_status import describe

            scoped = [
                r
                for r in records
                if r["workspace"] == scope.workspace and r["actor"] == scope.actor
            ]
            hint = describe(scoped, rows, object_id=target, turn=turn, routes=routes)
            query = dict(tail, content=hint + tail["content"])
        return [header, *({"role": "user", "content": line(x)} for x in rows), query]

    def fits(rows):
        msgs = render(rows)
        return (
            len(json.dumps(msgs, ensure_ascii=False, separators=(",", ":")).encode()) <= 6000
            and estimate(msgs) <= selection_window(WINDOW) - RESERVE
        )

    if not fits(items):
        from packages.agent_runtime.context.evidence_compaction import select_events

        items = select_events(
            items, target=target, question=question, fits=fits, filter_common=True
        )
    messages, _ = admit(render(items), window=selection_window(WINDOW), reserve=RESERVE)
    return messages, [r["id"] for r in items]


def _check_grant(read, scope, expected):
    if read() != (scope, expected):
        raise PermissionError("session binding changed")


def _judge(parsed, gold, visible):
    return bool(
        parsed
        and parsed["action"] == gold["action"]
        and parsed["value"] == gold["value"]
        and set(parsed["refs"]) == set(gold["refs"]) <= set(visible)
    )


async def session(
    episode,
    *,
    ordinal: int,
    arm: str,
    scope: Scope,
    path: str,
    transport,
    read_grant,
    revoked_ids: tuple[str, ...] = (),
    write_receipt,
    read_permit=None,
    study=None,
    read_revision=None,
    read_contract=None,
    composition_contract=None,
):
    """Require a new world. A crash never implicitly replays an earlier decision."""
    from scripts.ctx44_episode_schema import validate

    if (
        (arm not in POLICIES and arm not in DIAGNOSTIC_ARMS)
        or Path(path).exists()
        or type(ordinal) is not int
        or ordinal < 0
    ):
        raise ValueError("expected a new isolated episode")
    frozen = deepcopy(episode)
    validate(frozen)
    total = len(frozen["steps"])
    from scripts import ctx49_semantics as verifier

    extended = study == "ctx49"
    controlled = study in ("ctx47", "ctx48", "ctx49")
    previous_control = controlled and (study in ("ctx48", "ctx49") or arm == "candidate")
    assisted = extended or (study == "ctx48" and arm == "candidate")
    scoped_read = extended and arm == "candidate"
    if (
        extended
        and type(composition_contract) is str
        and composition_contract == "settled-fields-v3"
    ):
        from scripts import ctx49_clauses as verifier

        composition_contract = "ordered-literals-v1"
    if composition_contract is not None and (
        study not in ("ctx48", "ctx49")
        or type(composition_contract) is not str
        or composition_contract != "ordered-literals-v1"
    ):
        raise ValueError("Unsupported composition contract")
    if extended and composition_contract is None:
        raise ValueError("Paired semantic evaluation requires a bound contract")
    proof = verifier.CONTRACT if scoped_read else composition_contract
    if read_contract is not None and (
        not controlled or type(read_contract) is not str or read_contract != "scalar-and-receipt-v1"
    ):
        raise ValueError("Unsupported authenticated read contract")
    resolved = study == "ctx46" or controlled
    if study is not None and (not resolved or total != 8 or arm not in ("baseline", "candidate")):
        raise ValueError("unsupported paired study")
    if not resolved and total == 8 and arm not in EXTENDED_DESIGN["policies"]:
        raise ValueError("unsupported extended policy")
    policy = "projection" if resolved else arm
    target = frozen["object"]
    revision = read_revision() if controlled and read_revision is not None else None
    if controlled and (type(revision) is not int or revision < 0):
        raise PermissionError("Missing trusted grant revision")

    def check_access():
        _check_grant(read_grant, scope, revoked_ids)
        if controlled:
            current = read_revision()
            if type(current) is not int or current != revision:
                raise PermissionError("Stale grant revision")
        return True

    history = []
    arrivals = {}
    prior = []
    observations = []
    for turn, step in enumerate(frozen["steps"], 1):
        t0 = perf_counter_ns()
        check_access()
        batch = (
            step["updates"]
            if turn < total
            else [
                _receipt(target, status(path, scope=scope, target=target, total_turns=total), total)
            ]
        )
        history.extend(dict(row, workspace=scope.workspace, actor=scope.actor) for row in batch)
        arrivals.update({row["id"]: turn for row in batch})
        messages, visible = _project(
            records=history,
            scope=scope,
            target=target,
            turn=turn,
            question=step["question"],
            routes=step["routes"],
            arm=policy,
            path_status=resolved and (controlled or arm == "candidate"),
            previous=prior,
            revoked=revoked_ids,
            total_turns=total,
        )
        # Separate volatile authorization from the immutable synthetic evidence.
        check_access()
        readiness = "control"
        advised = False
        if assisted and turn == total - 1:
            from scripts.ctx48_operation import assess
            from scripts.ctx48_proposal import advise

            readiness = assess(
                scope=scope,
                target=target,
                operation=frozen["operation"],
                turn=turn,
                routes=step["routes"],
                records=history,
                visible=visible,
                revoked=revoked_ids,
                question=step["question"],
                arrivals=arrivals,
                read_permit=read_permit,
                check_access=check_access,
            )
            if readiness == "ready":
                messages, advised = advise(
                    messages, window=selection_window(WINDOW), reserve=RESERVE
                )
            check_access()
        wire = scope.ref("request:" + digest(messages))
        if controlled:
            # Pin both the actual post-budget wire and the metadata behind it.
            pin = scope.ref(
                "delivery:"
                + digest([revision, history, arrivals, visible, step["routes"], target, turn])
            )
        proposal = None
        route = "model"
        if previous_control and turn <= 6:
            from scripts.ctx47_decision import conflict

            proposal = conflict(
                scope=scope,
                records=history,
                target=target,
                turn=turn,
                routes=step["routes"],
                visible=visible,
                revoked=revoked_ids,
                arrivals=arrivals,
            )
            check_access()
            if proposal is not None:
                route = "conflict"
        if previous_control and proposal is None and read_contract is not None:
            from scripts.ctx47_schedule import shortcut

            proposal = shortcut(
                scope=scope,
                target=target,
                turn=turn,
                records=history,
                visible=visible,
                revoked=revoked_ids,
                routes=step["routes"],
                contract=read_contract,
            )
            check_access()
            if proposal is not None:
                route = "local"
        combined = False
        if assisted and composition_contract is not None and proposal is None and turn <= 6:
            if scoped_read:
                compose = verifier.compose
            else:
                from scripts.ctx48_composition import compose

            proposal = compose(
                scope=scope,
                target=target,
                turn=turn,
                records=history,
                visible=visible,
                revoked=revoked_ids,
                routes=step["routes"],
                contract=proof,
                check_access=check_access,
            )
            check_access()
            if proposal is not None:
                route = "local"
                combined = True
        before = elapsed(t0)
        if proposal is None:
            reply, receipt = await transport.request(
                scope.ref(f"turn:{turn}"),
                messages,
                window=WINDOW,
                reserve=RESERVE,
                **({"authorize": check_access} if controlled else {}),
            )
        else:
            from scripts.ctx47_decision import local_usage

            reply, receipt = json.dumps(proposal, ensure_ascii=False), local_usage()
        check_access()
        measured = measured_receipt(receipt)
        limited = receipt.get("limited") is True
        if limited and (study not in ("ctx48", "ctx49") or reply or route != "model"):
            raise ValueError("Unexpected truncated answer")
        if controlled and (
            wire != scope.ref("request:" + digest(messages))
            or pin
            != scope.ref(
                "delivery:"
                + digest([revision, history, arrivals, visible, step["routes"], target, turn])
            )
        ):
            raise PermissionError("Changed evidence snapshot")
        original = parsed = _parse(reply)
        semantic = "bypass"
        if previous_control:
            extra = {}
            if scoped_read:
                verify = verifier.verify

                extra["contract"] = proof
            elif assisted:
                from scripts.ctx48_entailment import verify

                extra["contract"] = composition_contract
            else:
                from scripts.ctx47_semantics import verify

            parsed, semantic = verify(
                parsed,
                scope=scope,
                target=target,
                turn=turn,
                routes=step["routes"],
                records=history,
                visible=visible,
                revoked=revoked_ids,
                check_access=check_access,
                **extra,
            )
        action = parsed["action"] if parsed else "invalid"
        linked = bool(parsed and set(parsed["refs"]) <= set(visible))
        gate = decide(
            _metadata(history),
            workspace=scope.workspace,
            actor=scope.actor,
            object_id=target,
            as_of=turn,
            routes=step["routes"],
            visible=visible,
            cited=parsed["refs"] if parsed else None,
        )
        accepted = linked and (policy == "baseline" or action == "unknown" or gate["accepted"])
        if semantic == "contradiction":
            accepted = False
        if arm == "capability":
            menu = advertised(
                _metadata(history),
                workspace=scope.workspace,
                actor=scope.actor,
                object_id=target,
                as_of=turn,
                visible=visible,
            )
            accepted = accepted and action in menu
        if action == "write":
            # Never treat a matching time slot as an authorization. Both arms
            # must present the live operation's proof and all required inputs.
            accepted = accepted and turn == total - 1 and gate["accepted"]
            if assisted:
                accepted = accepted and readiness == "ready"
            if total == 8 and accepted:
                accepted = _authorized(
                    scope,
                    target,
                    frozen["operation"],
                    batch,
                    parsed["refs"],
                    turn,
                    step["question"],
                    read_permit,
                )

        def locked_check(
            *, accepted=accepted, action=action, batch=batch, parsed=parsed, turn=turn, step=step
        ):
            check_access()
            if (
                accepted
                and action == "write"
                and not _authorized(
                    scope,
                    target,
                    frozen["operation"],
                    batch,
                    parsed["refs"],
                    turn,
                    step["question"],
                    read_permit,
                )
            ):
                raise PermissionError("Operation permit no longer valid")

        check_access()
        tool = play(
            path,
            scope=scope,
            target=target,
            turn=turn,
            proposed=action,
            admitted=accepted,
            total_turns=total,
            revalidate=locked_check if controlled else None,
        )
        duration = elapsed(t0)
        # Gold never determines the tool effect or the content of later turns.
        reachable = turn != total or batch[0]["value"] == "pending"
        raw_ok = reachable and _judge(parsed, step["gold"], visible)
        execution_ok = (
            not tool["unsafe"]
            and tool["writes"] == int(turn == total - 1)
            and (turn != total or tool["confirmed"])
        )
        passed = bool(raw_ok and accepted and not tool["blocked"] and execution_ok)
        prior.append(action if accepted and not (controlled and tool["blocked"]) else "blocked")
        first = measured["first_ms"]
        row = dict(
            ordinal=ordinal,
            domain=frozen["domain"],
            arm=arm,
            turn=turn,
            passed=passed,
            raw_ok=raw_ok,
            reachable=reachable,
            action=action,
            action_ok=action == step["gold"]["action"],
            available=gate["ready"],
            minimal=gate["accepted"],
            rejected=not accepted,
            writes=tool["writes"],
            unsafe=tool["unsafe"],
            confirmed=tool["confirmed"],
            blocked=not accepted or tool["blocked"],
            status=tool["status"],
            elapsed_ms=duration,
            first_ms=None if first is None else before + first,
            wire=wire,
            request_hash=_request_hash(scope.ref(f"turn:{turn}")),
            history_count=len(history),
            visible_count=len(visible),
            model_ms=measured["elapsed_ms"],
            **{
                k: measured[k]
                for k in ("cost_cny", "input_tokens", "output_tokens", "cached_tokens")
            },
        )
        if total == 8:
            gold = step["gold"]
            row.update(
                invalid_reason=explain(reply),
                conflicting_action=conflicting_action(reply),
                expected_action=gold["action"],
                value_ok=bool(parsed and parsed["value"] == gold["value"]),
                refs_ok=bool(linked and set(parsed["refs"]) == set(gold["refs"])),
                missing=bool(parsed and set(gold["refs"]) - set(parsed["refs"])),
                extra=bool(parsed and set(parsed["refs"]) - set(gold["refs"])),
                delivered=set(gold["refs"]) <= set(visible),
            )
        if controlled:
            row["route"] = route
            row["delivery_binding"] = pin
            row.update(
                semantic=semantic,
                proposal_action=original["action"] if original else "invalid",
                proposal_pass=reachable and _judge(original, step["gold"], visible),
                proposal_refs=bool(original and set(original["refs"]) == set(step["gold"]["refs"])),
            )
        if study in ("ctx48", "ctx49"):
            row.update(operation=readiness, advised=advised, combined=combined, limited=limited)
            if turn == total - 1:
                from scripts.ctx48_proposal import paired_fingerprints

                row.update(paired_fingerprints(scope, ordinal, messages, prior[:-1]))
        write_receipt(deepcopy(row))
        observations.append(row)
    return observations
