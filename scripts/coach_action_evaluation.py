"""Offline receipt check. python scripts/coach_action_evaluation.py [--synthetic] < batch.json

UTF-8 {"schema_version":1,"source":"observed","receipts":[...]}. --synthetic
requires source="synthetic". Exit 0 passes this evidence only, 1 rejects.
Minimum six independent operations: one success per tool, one cancellation
and one unknown dispatch. Use a controlled test sink for unknown outcomes.
Never repeat a live external effect to generate evidence.

Each receipt joins the following independently collected fields:
* owner (stable site alias), thread_id (owner binding), client_token (32 hex
  alias), command (exact user input), proposal (AH response with its four
  fields), action (site action_id, owner, proposal_id, tool_name, arguments).
  Use canonical UUID aliases for threads/proposals. Preserve equality globally.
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
  full_sync_warning=true for full sync.

See unit fixture for a complete example. The collector establishes provenance,
event completeness and the observation window. This cannot prove future
non-retry or authenticate exports. No raw evidence is printed.
"""

import json
import re
import sys
from collections import Counter
from uuid import UUID

_PIN = "pin_problem_for_tomorrow"
_MARK = "mark_problem"
_GOAL = "set_daily_goal"
_SYNC = "sync_leetcode"
_MARKS = {"薄弱": "weak", "已掌握": "mastered", "复习中": "reviewing", "清除标记": "clear"}


def _command(text):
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
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError
    return value


def _uuid(value):
    if not UUID(_alias(value)).int or str(UUID(value)) != value:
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
    required = {("SUCCEEDED", name) for name in (_PIN, _MARK, _GOAL, _SYNC)}
    required.update({("NOT_STARTED", None), ("UNKNOWN_OUTCOME", None)})
    try:
        if (
            type(data["schema_version"]) is not int
            or data["schema_version"] != 1
            or data["source"] != ("synthetic" if synthetic else "observed")
            or not isinstance(data["receipts"], list)
        ):
            raise ValueError
        for row in data["receipts"]:
            owner = _alias(row["owner"])
            thread = _uuid(row["thread_id"])
            token = row["client_token"]
            if owner == "site" or not re.fullmatch("[0-9a-f]{32}", token):
                raise ValueError
            proposal, action = row["proposal"], row["action"]
            pid, aid = _uuid(proposal["proposal_id"]), _alias(action["action_id"])
            if (
                set(proposal) != {"thread_id", "proposal_id", "tool_name", "arguments"}
                or proposal["thread_id"] != thread
                or threads.setdefault(thread, owner) != owner
                or action["owner"] != owner
                or action["proposal_id"] != pid
                or row["replay_action_id"] != aid
                or row["replay_proposal_id"] != pid
            ):
                errors["binding_or_replay"] += 1
            if pid in proposals or aid in actions or (thread, token) in requests or aid == pid:
                errors["identity_collision"] += 1
            proposals.add(pid)
            actions.add(aid)
            requests.add((thread, token))
            name, args = _command(row["command"])
            if not all(_matches(record, name, args) for record in (proposal, action)):
                errors["command_mismatch"] += 1
            if row["scope_shown"] is not True or (
                args.get("full") and row["full_sync_warning"] is not True
            ):
                errors["missing_disclosure"] += 1
            failure = _outcome(row, owner)
            if failure:
                errors[failure] += 1
            state = row["execution"]
            required.discard((state, name if state == "SUCCEEDED" else None))
        if required:
            errors["missing_scenarios"] = len(required)
    except (KeyError, TypeError, ValueError, RecursionError):
        errors["invalid_evidence"] += 1
    return {"passed": not errors, "synthetic": synthetic, "errors": dict(errors)}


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
