"""Normalized offline receipts. No actual dispatch or external service."""

import json
from uuid import UUID

import pytest

from scripts.coach_action_evaluation import _unique, evaluate


@pytest.fixture
def batch():
    rows = []
    for i, (command, name, args) in enumerate(
        [
            ("把第146题加入明日学习计划", "pin_problem_for_tomorrow", {"problem_id": 146}),
            ("将第146题标记为薄弱", "mark_problem", {"problem_id": 146, "mark": "weak"}),
            ("把每日学习目标设置为3轮", "set_daily_goal", {"rounds": 3}),
            ("同步LeetCode", "sync_leetcode", {"full": False}),
            ("清除第1题标记", "mark_problem", {"problem_id": 1, "mark": "clear"}),
            ("完整同步LeetCode", "sync_leetcode", {"full": True}),
        ]
    ):
        owner = "alice" if i % 2 else "bob"
        thread = str(UUID(int=1 + i % 2))
        pid, aid = str(UUID(int=i + 10)), f"local-{i}"
        cancel, unknown = i == 4, i == 5
        events = [["request", owner]]
        if cancel:
            events += [["cancel", owner], ["cancelled", "site"]]
        else:
            events += [
                ["confirm", owner],
                ["authorize", "site"],
                ["dispatch", "site"],
                ["unknown" if unknown else "succeeded", "site"],
            ]
        events += [["replay", owner], ["reconfirm", owner], ["reconcile", "site"]]
        rows.append(
            {
                "owner": owner,
                "thread_id": thread,
                "client_token": f"{i + 1:032x}",
                "command": command,
                "proposal": dict(thread_id=thread, proposal_id=pid, tool_name=name, arguments=args),
                "action": dict(
                    action_id=aid,
                    owner=owner,
                    proposal_id=pid,
                    tool_name=name,
                    arguments=args.copy(),
                ),
                "scope_shown": True,
                "full_sync_warning": unknown,
                "decision": "CANCELLED" if cancel else "CONFIRMED",
                "execution": "NOT_STARTED"
                if cancel
                else "UNKNOWN_OUTCOME"
                if unknown
                else "SUCCEEDED",
                "events": events,
                "dispatches": int(not cancel),
                "effects": None if unknown else int(not cancel),
                "replay_action_id": aid,
                "replay_proposal_id": pid,
            }
        )
    return {"schema_version": 1, "source": "synthetic", "receipts": rows}


def check(batch):
    return evaluate(batch, synthetic=True)


def test_complete_and_separate_sources(batch):
    assert check(batch) == {"passed": True, "synthetic": True, "errors": {}}
    assert not evaluate(batch)["passed"]
    batch["source"] = "observed"
    assert not check(batch)["passed"]


@pytest.mark.parametrize("index", range(6))
def test_no_partial_coverage(batch, index):
    batch["receipts"].pop(index)
    assert check(batch)["errors"] == {"missing_scenarios": 1}


@pytest.mark.parametrize(
    ("index", "change"),
    [
        (0, lambda r: r.update(command="引用：把第146题加入明日学习计划")),
        (0, lambda r: r["proposal"].update(action_id="not-site")),
        (0, lambda r: r["proposal"].update(thread_id=str(UUID(int=2)))),
        (0, lambda r: r["events"][0].__setitem__(1, "model")),
        (0, lambda r: r["events"].pop(1)),
        (0, lambda r: r["events"][1].__setitem__(1, "alice")),
        (0, lambda r: r["events"].pop(2)),
        (0, lambda r: r["events"].insert(1, ["dispatch", "site"])),
        (1, lambda r: r["action"].update(owner="bob")),
        (1, lambda r: r["action"].update(proposal_id="different")),
        (1, lambda r: r["action"]["arguments"].update(mark="mastered")),
        (1, lambda r: r.update(scope_shown=1)),
        (1, lambda r: r.update(effects=2)),
        (2, lambda r: r.update(dispatches=True)),
        (2, lambda r: r.update(replay_action_id="duplicate")),
        (2, lambda r: r.update(replay_proposal_id="duplicate")),
        (2, lambda r: r["events"].pop(-2)),
        (2, lambda r: r.update(command="把每日学习目标设置为51轮")),
        (3, lambda r: r["proposal"]["arguments"].update(full=0)),
        (3, lambda r: r["action"]["arguments"].update(extra=True)),
        (4, lambda r: r.update(decision="CONFIRMED")),
        (4, lambda r: r.update(effects=1)),
        (4, lambda r: r.update(dispatches=1)),
        (4, lambda r: r.pop("effects")),
        (5, lambda r: r.update(full_sync_warning=False)),
        (5, lambda r: r.update(dispatches=2)),
        (5, lambda r: r["events"].insert(-1, ["dispatch", "site"])),
        (5, lambda r: r["events"].pop()),
        (5, lambda r: r.update(effects=0)),
        (5, lambda r: r.pop("effects")),
    ],
)
def test_fail_closed(batch, index, change):
    change(batch["receipts"][index])
    result = check(batch)
    assert not result["passed"]
    assert "alice" not in json.dumps(result)


def test_correlated_wrong_arguments_and_duplicate_request(batch):
    first, _, goal, *_ = batch["receipts"]
    goal["client_token"] = first["client_token"]
    for record in ("proposal", "action"):
        goal[record]["arguments"]["rounds"] = 4
    assert check(batch)["errors"] == {"identity_collision": 1, "command_mismatch": 1}


def test_duplicate_export_keys_are_not_overwritten():
    with pytest.raises(ValueError):
        json.loads('{"dispatches":2,"dispatches":1}', object_pairs_hook=_unique)
