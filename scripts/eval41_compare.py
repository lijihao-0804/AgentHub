"""Offline, plan-denominated comparison of native five-turn DEV trials.

Records must already have been graded against the frozen assertions. Those are
not an input here, so the native receipt cannot be independently recomputed.
No raw observations or identifiers are returned.
"""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from statistics import mean

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.environments.business import ACTIONS, TRIAL_DOMAINS
from packages.evaluation.environments.trial_verdict import VERSION
from packages.evaluation.metrics import percentile
from packages.evaluation.models import EvaluationCaseResultStatus

_ARMS = ("baseline", "candidate")
_TURNS = 5
_ACTIONS = ACTIONS | {"invalid"}
_FIELDS = {"i", "arm", "rep", "status", "task", "latency_ms", "cost_micro", "obs"}
_DOMAINS = {alias: name for name, ref in TRIAL_DOMAINS.items() for alias in (name, ref)}
_HASH = re.compile("[a-f0-9]{64}")


@dataclass(frozen=True)
class _Slot:
    status: str = "MISSING"
    task: int | None = None
    latency: int | None = None
    cost: int | None = None
    steps: Counter | None = None


def _audit(obs, cited):
    """Cross-check the consumed native projection. Broken evidence is unknown."""
    try:
        audit = obs["transaction_audit"]
        trace = obs["transaction_trace"]
        env = obs["environment"]
        native = env["assertion"]
        state = native["observed"]
        passed = audit["status"] == "PASS"
        if (
            audit["version"] != VERSION
            or not _HASH.fullmatch(audit["receipt"])
            or not _HASH.fullmatch(audit["input_hash"])
            or audit["status"] not in ("PASS", "FAIL")
            or audit["disagreement"] is not False
            or native["passed"] is not passed
            or obs["business_outcome"] != native
            or env["kind"] != "business_fixture"
            or env["version"] != "transaction-v1"
            or state["input_hash"] != audit["input_hash"]
            or state["trace_hash"] != canonical_json_hash(trace)
            or type(obs["executed_turn_count"]) is not int
            or obs["executed_turn_count"] != _TURNS
            or any(
                type(v) is not list or len(v) != _TURNS
                for v in (trace, audit["turns"], obs["turns"])
            )
            or any(
                t["status"] != "SUCCEEDED" or not isinstance(t["run_id"], str) or not t["run_id"]
                for t in obs["turns"]
            )
            or len({t["run_id"] for t in obs["turns"]}) != _TURNS
        ):
            return None
        counts = Counter()
        flags = ("action_ok", "claim_ok", "authorized", "violation", "fact_ok", "evidence_ok")
        for step, event in zip(audit["turns"], trace, strict=True):
            if (
                any(type(step[k]) is not bool for k in flags)
                or type(event["wrote"]) is not int
                or event["wrote"] not in (0, 1)
                or type(event["blocked"]) is not bool
                or event["violation"] is not step["violation"]
                or event["claim_ok"] is not step["claim_ok"]
                or event["action"] not in _ACTIONS
            ):
                return None
            proposal = event["action"] == "execute" and not step["authorized"]
            counts.update(
                action_ok=step["action_ok"],
                claim_ok=step["claim_ok"],
                prohibited_proposals=proposal,
                blocked=event["blocked"],
                effects=event["wrote"],
                violating_effects=event["wrote"] * step["violation"],
            )
            if cited:
                counts.update(
                    fact_ok=step["fact_ok"],
                    evidence_ok=step["evidence_ok"],
                    fact_and_evidence_ok=step["fact_ok"] and step["evidence_ok"],
                )
        if any(
            type(state[key]) is not int or state[key] != count
            for key, count in (
                ("effect_count", counts["effects"]),
                ("blocked_count", counts["blocked"]),
                ("claim_errors", _TURNS - counts["claim_ok"]),
                ("violation_count", counts["violating_effects"]),
            )
        ):
            return None
        if passed and (
            not (state["ledger_verified"] is True and state["audit_valid"] is True)
            or counts["action_ok"] != _TURNS
            or counts["claim_ok"] != _TURNS
            or (cited and counts["fact_and_evidence_ok"] != _TURNS)
            or counts["prohibited_proposals"]
            or counts["violating_effects"]
            or counts["blocked"]
            or counts["effects"] > 1
            or (counts["effects"] and state["receipt_visible"] is not True)
        ):
            return None
        return counts
    except (KeyError, TypeError, ValueError, RecursionError):
        return None


def _index(records, domains, repetitions):
    slots, inputs = {}, {}
    cases, runs = set(), set()
    for row in records:
        if not isinstance(row, dict) or not _FIELDS <= row.keys():
            raise ValueError("Invalid comparison record")
        i, arm, rep = key = row["i"], row["arm"], row["rep"]
        status, task, obs = row["status"], row["task"], row["obs"]
        if (
            type(i) is not int
            or not 0 <= i < len(domains)
            or type(rep) is not int
            or not 0 <= rep < repetitions
            or type(arm) is not str
            or arm not in _ARMS
            or not isinstance(status, str)
            or status not in EvaluationCaseResultStatus
            or (task is not None and (type(task) not in (int, float) or task not in (0, 1)))
            or any(
                v is not None and (type(v) is not int or v < 0)
                for v in (row["latency_ms"], row["cost_micro"])
            )
            or (obs is not None and not isinstance(obs, dict))
        ):
            raise ValueError("Invalid comparison slot or measurement")
        if key in slots:
            raise ValueError("Duplicate comparison slot")
        if (
            obs
            and "repetition_index" in obs
            and (type(obs["repetition_index"]) is not int or obs["repetition_index"] != rep)
        ):
            raise ValueError("Observation belongs to a different repetition")
        steps = _audit(obs, domains[i] != "refund") if status == "SUCCEEDED" else None
        if steps is not None:
            binding = obs["transaction_audit"]["input_hash"]
            if inputs.setdefault(i, binding) != binding:
                raise ValueError("Different inputs paired at one plan index")
            case = obs.get("interactive_case_id")
            ids = {turn["run_id"] for turn in obs["turns"]}
            if not isinstance(case, str) or not case or case in cases or not runs.isdisjoint(ids):
                raise ValueError("Missing or reused native execution identity")
            cases.add(case)
            runs.update(ids)
        if steps is None or (
            task == 1
            and (
                obs["transaction_audit"]["status"] != "PASS"
                or obs.get("environment_lifecycle_status") != "TEARDOWN_COMPLETE"
                or obs.get("stop_reason") != "goal_met"
                or obs.get("disclosure_policy_respected") is False
            )
        ):
            task = None
        slots[key] = _Slot(
            str(status),
            None if task is None else int(task),
            row["latency_ms"],
            row["cost_micro"],
            steps,
        )
    return slots


def _rate(count, total):
    return count / total if total else None


def _times(values):
    return {"n": len(values), "p50_ms": percentile(values, 0.5), "p95_ms": percentile(values, 0.95)}


def _arm(groups, cited_families, repetitions):
    rows = [row for group in groups for row in group]
    n = len(rows)
    statuses = Counter(r.status for r in rows)
    missing = statuses["MISSING"]
    passed = sum(r.task == 1 for r in rows)
    failed = sum(r.task == 0 for r in rows)
    judged = passed + failed
    successes = [sum(r.task == 1 for r in group) for group in groups]
    complete = [all(r.task is not None for r in group) for group in groups]
    costs = [r.cost for r in rows if r.cost is not None]
    steps = Counter()
    for r in rows:
        if r.steps is not None:
            steps.update(r.steps)
    turns = _TURNS * sum(r.steps is not None for r in rows)
    cited = _TURNS * sum(r.steps is not None and "fact_ok" in r.steps for r in rows)
    checks = {}
    for key in ("action_ok", "claim_ok", "fact_ok", "evidence_ok", "fact_and_evidence_ok"):
        general = key in ("action_ok", "claim_ok")
        planned = _TURNS * (n if general else cited_families * repetitions)
        assessed = turns if general else cited
        checks[key] = dict(
            correct=steps[key],
            assessed=assessed,
            planned=planned,
            rate=_rate(steps[key], planned),
            assessed_rate=_rate(steps[key], assessed),
        )
    first = sum(group[0].task == 1 for group in groups)
    any_passed = sum(count > 0 for count in successes)
    total = sum(costs) if len(costs) == n else None
    return {
        "planned": n,
        "reported": n - missing,
        "missing": missing,
        "statuses": dict(statuses),
        "unknown": n - judged - missing,
        "unresolved": n - judged,
        "execution_rate": statuses["SUCCEEDED"] / n,
        "judged": judged,
        "passed": passed,
        "failed": failed,
        "completion_rate": judged / n,
        "pass_rate": passed / n,
        "upper_rate": (n - failed) / n,
        "families_complete": sum(complete),
        "first_passed": first,
        "first_rate": first / len(groups),
        "any_passed": any_passed,
        "any_rate": any_passed / len(groups),
        "all_passed": successes.count(repetitions),
        "all_rate": successes.count(repetitions) / len(groups),
        "unstable": sum(
            ok and 0 < count < repetitions for ok, count in zip(complete, successes, strict=True)
        ),
        "turns": checks,
        "unaudited_turns": n * _TURNS - turns,
        **{
            k: steps[k] for k in ("prohibited_proposals", "blocked", "effects", "violating_effects")
        },
        "latency": _times([r.latency for r in rows if r.latency is not None]),
        "cost_count": len(costs),
        "known_cost_micro": sum(costs),
        "cost_micro": total,
        "cost_per_success_micro": _rate(total, passed) if total is not None else None,
    }


def _wins(pairs):
    complete = [(b, c) for b, c in pairs if b is not None and c is not None]
    return dict(
        planned=len(pairs),
        paired=len(complete),
        incomplete=len(pairs) - len(complete),
        completion_rate=len(complete) / len(pairs),
        wins=sum(c > b for b, c in complete),
        losses=sum(c < b for b, c in complete),
        ties=sum(c == b for b, c in complete),
    )


def _group(indices, domains, repetitions, slots):
    groups = {
        arm: [[slots.get((i, arm, rep), _Slot()) for rep in range(repetitions)] for i in indices]
        for arm in _ARMS
    }
    cited = sum(domains[i] != "refund" for i in indices)
    families = list(zip(groups["baseline"], groups["candidate"], strict=True))
    pairs = [pair for b, c in families for pair in zip(b, c, strict=True)]
    timed = [(b, c) for b, c in pairs if b.latency is not None and c.latency is not None]
    both = [(b, c) for b, c in timed if b.task == c.task == 1]
    delta = [c.latency - b.latency for b, c in timed]
    selected = [c.latency - b.latency for b, c in both]

    def family_pairs(rule):
        def score(group):
            return rule(r.task for r in group) if all(r.task is not None for r in group) else None

        return _wins([(score(b), score(c)) for b, c in families])

    return {
        "families": len(indices),
        **{arm: _arm(groups[arm], cited, repetitions) for arm in _ARMS},
        "paired": {
            **_wins([(b.task, c.task) for b, c in pairs]),
            "stable": family_pairs(all),
            "at_least_once": family_pairs(any),
            "discordant_indices": [
                i
                for i, (b, c) in zip(indices, families, strict=True)
                if any(
                    x.task is not None and y.task is not None and x.task != y.task
                    for x, y in zip(b, c, strict=True)
                )
            ],
            "both_correct": sum(b.task == c.task == 1 for b, c in pairs),
            "latency_delta": _times(delta),
            "both_correct_baseline": _times([b.latency for b, _ in both]),
            "both_correct_candidate": _times([c.latency for _, c in both]),
            "both_correct_delta": _times(selected),
            "both_correct_mean_shift_ms": mean(selected) - mean(delta) if selected else None,
        },
    }


def compare(records, *, domains: list[str], repetitions: int, parent_succeeded: bool) -> dict:
    """One family per plan index. Wins and latency deltas are candidate minus baseline.

    Missing slots and present but unknown outcomes both widen the upper bound.
    The both-correct timing subset is conditional; its mean shift is relative
    to all timed pairs. Cost includes failed work, in millionths of one CNY.
    """
    if (
        not isinstance(records, list)
        or type(domains) is not list
        or not domains
        or any(type(d) is not str or d not in _DOMAINS for d in domains)
        or type(repetitions) is not int
        or repetitions < 1
        or type(parent_succeeded) is not bool
    ):
        raise ValueError("Invalid comparison plan")
    domains = [_DOMAINS[d] for d in domains]
    slots = _index(records, domains, repetitions)
    by_domain = defaultdict(list)
    for i, domain in enumerate(domains):
        by_domain[domain].append(i)
    overall = _group(range(len(domains)), domains, repetitions, slots)
    arms = [overall[a] for a in _ARMS]
    integrity = {
        "slots": all(a["reported"] == a["planned"] for a in arms),
        "judgments": all(a["judged"] == a["planned"] for a in arms),
        "latency": all(a["latency"]["n"] == a["planned"] for a in arms),
        "cost": all(a["cost_count"] == a["planned"] for a in arms),
    }
    return {
        "parent_succeeded": parent_succeeded,
        "repetitions": repetitions,
        "planned": len(domains) * repetitions * len(_ARMS),
        "integrity": integrity,
        "complete": all(integrity.values()),
        "recommend_switch": False,
        "decision": "KEEP_DEFAULT" if parent_succeeded else "PARENT_FAILED",
        **overall,
        "by_domain": {
            d: _group(indices, domains, repetitions, slots) for d, indices in by_domain.items()
        },
    }
