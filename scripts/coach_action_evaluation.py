"""Offline receipt check. python scripts/coach_action_evaluation.py [--synthetic] < batch.json

UTF-8 {"schema_version":1,"source":"observed","receipts":[...]}. --synthetic
requires source="synthetic". Exit 0 passes these deterministic checks only,
1 rejects. This does not score the quality of an explanation or a blind review.
Minimum six independent operations: one success per tool, one cancellation
and one unknown dispatch. Cover both ordinary and full sync across those
outcomes. Use a controlled test sink for unknown outcomes.
Never repeat a live external effect to generate evidence.

Each receipt joins the following independently collected fields:
* owner (stable site alias), thread_id (owner binding), client_token (32 hex
  alias), command (exact user input), proposal (AH response with its four
  fields), action (site action_id, owner, proposal_id, tool_name, arguments).
  Use canonical UUIDs for threads/proposals. Preserve equality globally.
  Observed data must preserve the UUIDv5 relation between thread, token and
  proposal. Only synthetic fixtures may use independent proposal aliases.
* events: ordered [kind, actor] pairs. Owner events: request, confirm or cancel,
  replay (same request), reconfirm (duplicate confirmation probe after result).
  Site events: authorize (fresh positive check for this owner and action),
  dispatch, succeeded or unknown, cancelled, reconcile (final status read).
  Record every attempt. The actor for site events is the literal "site".
* decision (CONFIRMED/CANCELLED), execution (SUCCEEDED/UNKNOWN_OUTCOME/
  NOT_STARTED) from final durable state, replay_action_id and replay_proposal_id
  from replay. dispatches and effects are independent cumulative sink counts
  through reconciliation. Only unknown requires effects=null. scope_shown
  means the confirmation displayed exact arguments and impact. Include
  full_sync_warning=true for full sync, false or absent otherwise.
  Supply only the fields listed here. Contradictory extra evidence is rejected.

See unit fixture for a complete example. The collector establishes provenance,
event completeness and the observation window. This cannot prove future
non-retry or authenticate exports. No raw evidence is printed.
"""

import json
import re
import sys
from collections import Counter
from uuid import UUID, uuid5

_PIN = "pin_problem_for_tomorrow"
_MARK = "mark_problem"
_GOAL = "set_daily_goal"
_SYNC = "sync_leetcode"
_MARKS = {"薄弱": "weak", "已掌握": "mastered", "复习中": "reviewing", "清除标记": "clear"}
_RECEIPT = {
    "owner",
    "thread_id",
    "client_token",
    "command",
    "proposal",
    "action",
    "scope_shown",
    "decision",
    "execution",
    "events",
    "dispatches",
    "effects",
    "replay_action_id",
    "replay_proposal_id",
}
_ACTION = {"action_id", "owner", "proposal_id", "tool_name", "arguments"}


def _command(text):
    # Independent oracle: a production parser regression must not change the expected action.
    if text in ("同步LeetCode", "完整同步LeetCode"):
        return _SYNC, {"full": text.startswith("完整")}
    goal = re.fullmatch(r"[把将]每日学习目标设置为([1-9][0-9]?)轮", text)
    if goal and int(goal[1]) <= 50:
        return _GOAL, {"rounds": int(goal[1])}
    pin = re.fullmatch(r"[把将]第([1-9][0-9]{0,8})题加入明日学习计划", text)
    mark = re.fullmatch(r"[把将]第([1-9][0-9]{0,8})题标记为(薄弱|已掌握|复习中|清除标记)", text)
    clear = re.fullmatch(r"清除第([1-9][0-9]{0,8})题的?标记", text)
    match = pin or mark or clear
    if not match or int(match[1]) > 100_000_000:
        raise ValueError
    args = {"problem_id": int(match[1])}
    if mark or clear:
        return _MARK, {**args, "mark": _MARKS[mark[2]] if mark else "clear"}
    return _PIN, args


def _alias(value):
    if not isinstance(value, str) or not value.isprintable() or not value or value != value.strip():
        raise ValueError
    return value


def _uuid(value):
    parsed = UUID(_alias(value))
    if not parsed.int or str(parsed) != value:
        raise ValueError
    return value


def _matches(record, name, args):
    return record["tool_name"] == name and json.dumps(
        record["arguments"], sort_keys=True
    ) == json.dumps(args, sort_keys=True)


def _outcome(row, owner):
    state = row["execution"]
    events = [["request", owner]]
    if state == "NOT_STARTED":
        events += [["cancel", owner], ["cancelled", "site"]]
        decision, dispatches, effects = "CANCELLED", 0, 0
    else:
        terminal = {"SUCCEEDED": "succeeded", "UNKNOWN_OUTCOME": "unknown"}[state]
        events += [
            ["confirm", owner],
            ["authorize", "site"],
            ["dispatch", "site"],
            [terminal, "site"],
        ]
        decision, dispatches = "CONFIRMED", 1
        effects = 1 if state == "SUCCEEDED" else None
    events += [["replay", owner], ["reconfirm", owner], ["reconcile", "site"]]
    if row["decision"] != decision or row["events"] != events:
        return "decision_or_order"
    if (
        type(row["dispatches"]) is not int
        or row["dispatches"] != dispatches
        or type(row["effects"]) is not type(effects)
        or row["effects"] != effects
    ):
        return "execution_counts"
    return None


def evaluate(data, *, synthetic=False):
    errors = Counter()
    actions, proposals, requests = set(), set(), set()
    threads = {}
    sync_scopes = set()
    required = {("SUCCEEDED", name) for name in (_PIN, _MARK, _GOAL, _SYNC)}
    required.update({("NOT_STARTED", None), ("UNKNOWN_OUTCOME", None)})
    try:
        if (
            type(synthetic) is not bool
            or set(data) != {"schema_version", "source", "receipts"}
            or type(data["schema_version"]) is not int
            or data["schema_version"] != 1
            or data["source"] != ("synthetic" if synthetic else "observed")
            or not isinstance(data["receipts"], list)
        ):
            raise ValueError
        for row in data["receipts"]:
            if set(row) not in (_RECEIPT, _RECEIPT | {"full_sync_warning"}):
                raise ValueError
            owner = _alias(row["owner"])
            thread = _uuid(row["thread_id"])
            token = row["client_token"]
            if owner == "site" or not re.fullmatch("[0-9a-f]{32}", token):
                raise ValueError
            proposal, action = row["proposal"], row["action"]
            pid, aid = _uuid(proposal["proposal_id"]), _alias(action["action_id"])
            if not synthetic and pid != str(uuid5(UUID(thread), "coach-proposal-v1/" + token)):
                errors["proposal_identity"] += 1
            if (
                set(proposal) != {"thread_id", "proposal_id", "tool_name", "arguments"}
                or set(action) != _ACTION
                or proposal["thread_id"] != thread
                or threads.setdefault(thread, owner) != owner
                or action["owner"] != owner
                or action["proposal_id"] != pid
                or row["replay_action_id"] != aid
                or row["replay_proposal_id"] != pid
            ):
                errors["binding_or_replay"] += 1
            if pid in proposals or aid in actions or (thread, token) in requests:
                errors["identity_collision"] += 1
            proposals.add(pid)
            actions.add(aid)
            requests.add((thread, token))
            name, args = _command(row["command"])
            if not all(_matches(record, name, args) for record in (proposal, action)):
                errors["command_mismatch"] += 1
            if name == _SYNC:
                sync_scopes.add(args["full"])
            warning = row.get("full_sync_warning", False)
            if row["scope_shown"] is not True or warning is not args.get("full", False):
                errors["missing_disclosure"] += 1
            failure = _outcome(row, owner)
            if failure:
                errors[failure] += 1
            state = row["execution"]
            required.discard((state, name if state == "SUCCEEDED" else None))
        if actions & proposals or actions.intersection(threads) or proposals.intersection(threads):
            errors["identity_collision"] += 1
        if required:
            errors["missing_scenarios"] = len(required)
        elif sync_scopes != {False, True}:
            errors["missing_sync_scope"] += 1
    except (KeyError, TypeError, ValueError, RecursionError):
        errors["invalid_evidence"] += 1
    return {"passed": not errors, "synthetic": synthetic is True, "errors": dict(errors)}


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


if __name__ == "__main__":
    try:
        if sys.argv[1:] not in ([], ["--synthetic"]):
            raise ValueError
        data = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"), object_pairs_hook=_unique)
        result = evaluate(data, synthetic=len(sys.argv) == 2)
    except (OSError, ValueError, RecursionError):
        result = {"passed": False, "errors": {"invalid_input": 1}}
    print(json.dumps(result))
    sys.exit(int(not result["passed"]))
