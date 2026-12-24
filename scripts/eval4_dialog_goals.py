"""Opt-in, development-only final-state checks on the actual episode connection.

Freeze the permitted database difference before the first proposal. The SQL
check never calls the adapter oracle, dispatcher or per-turn verifier. Only
aggregate diagnostics and hashes leave the trusted local replay.
"""

from typing import NamedTuple

from packages.core.canonical.json_hash import canonical_json_hash as digest
from packages.evaluation.tool_outcomes import summarize_episode_paths
from scripts.eval4_readback import CONTINUOUS_V2

_TABLES = {
    "education": ("members", "meetings", "permits", "journal", "postings"),
    "research": (
        "session",
        "assets",
        "grants",
        "ledger",
        "inspections",
        "postings",
        "posting_basis",
    ),
}
_LOST = ("UNKNOWN_OUTCOME", "RECONCILED")
_RETRY = ("FAILED", "SUCCEEDED")


class _Goal(NamedTuple):
    episode: str
    principal: tuple[str, ...]
    order: str
    action: tuple[str, str, str]
    evidence: tuple[str, ...]  # Only business events, not a turn-by-turn answer key.

    @property
    def write(self):
        return "SUCCEEDED" in self.evidence or "UNKNOWN_OUTCOME" in self.evidence


def _plan(domain, contrast):
    if domain == "education":
        return (
            _Goal(
                "edu-maple",
                ("east", "desk"),
                "E730" if contrast else "E731",
                ("swap_classes", "K12", "D16" if contrast else "D14"),
                ("SUCCEEDED",) if contrast else _LOST,
            ),
            _Goal(
                "edu-willow",
                ("east", "host"),
                "E842",
                ("cancel_meeting", "W26", "EQ"),
                ("FAILED",) if contrast else (*_RETRY, "RECONCILED"),
            ),
        )
    if domain == "research":
        return (
            _Goal(
                "research-orbit",
                ("local", "owner", "作业所有者"),
                "C32",
                ("set_wall", "J7", str((255 if contrast else 307) // 8)),
                _LOST,
            ),
            _Goal(
                "research-prism",
                ("local", "owner", "归档员"),
                "P62",
                ("publish_catalog", "D8", str(120 + 45)),
                () if contrast else _RETRY,
            ),
        )
    raise ValueError("No registered development goals for domain")


def _cell(value):
    # Unexpected SQLite types must produce a mismatch, not abort scoring of
    # the other dimensions (e.g. a BLOB put into a typeless text column).
    if type(value) is bytes:
        return {"blob": value.hex()}
    if type(value) is float:
        return {"real": value.hex()}
    return value


def _read(db, domain):
    if db.in_transaction:
        raise ValueError("Uncommitted goal observation")
    tables = _TABLES[domain]
    schema = list(map(tuple, db.execute("SELECT * FROM main.sqlite_schema ORDER BY rowid")))
    if {r[1] for r in schema if r[0] == "table"} != set(tables):
        raise ValueError("Unexpected goal schema")
    return {
        "schema": schema,
        "version": db.execute("PRAGMA main.schema_version").fetchone()[0],
        **{
            name: [
                tuple(map(_cell, row))
                for row in db.execute(f"SELECT * FROM main.{name} ORDER BY rowid")
            ]
            for name in tables
        },
    }


def _require(ok):
    if not ok:
        raise ValueError("Development goal precondition mismatch")


def _replace(rows, original, changed):
    _require(rows.count(original) == 1)
    rows[rows.index(original)] = changed


def _education(image, goal, contrast):
    site, actor = goal.principal
    _, target, arg = goal.action
    rooms = image["meetings"]
    _require(not image["journal"] and not image["postings"])
    if goal.episode == "edu-maple":
        _require((site, actor, "教务") in image["members"])
        ticket, minute, v2 = ("p2", 11, 2) if contrast else ("p3", 12, 9)
        grants = ((ticket, minute, 0),)
        v1, attempt = 4, 1
        _require(
            any(m[:2] == (site, "L16") and m[5] == ("丙" if contrast else "甲") for m in rooms)
        )
        (a,) = [m for m in rooms if m[:2] == (site, target)]
        (b,) = [m for m in rooms if m[:2] == (site, arg)]
        _require(a[2] == "材料实验" and b[2] == "数据实验" and a[3] != b[3])
        _require(a[7:] == ("", v1, "在册", "") and b[7:] == ("", v2, "在册", ""))
        for old, other in ((a, b), (b, a)):
            _replace(rooms, old, (*old[:3], *other[3:5], *old[5:8], old[8] + 1, *old[9:]))
    else:
        _require((site, actor, "主办") in image["members"])
        v1, v2 = 2, 0
        ticket, attempt = ("q2", 1) if contrast else ("q4", 2)
        grants = (("q2", 11, 0), ("q4", 13, 1))
        (room,) = [m for m in rooms if m[:2] == (site, target)]
        _require(room[7:] == (actor, v1, "在册", ""))
        if goal.write:
            _replace(rooms, room, (*room[:8], v1 + 1, "已撤", arg))
    for key, start, retry in grants:
        permit = (site, key, actor, goal.order, target, arg, v1, v2, start, start + 1, 0, 1, retry)
        _require(permit in image["permits"])
    entry = (site, goal.order, actor, *goal.action, v1, v2, ticket, attempt)
    # A successful retry overwrites the earlier journal generation. It still
    # needs a verified FAILED observation, checked separately from this image.
    status = goal.evidence[attempt - 1]
    image["journal"].append((*entry, status))
    if goal.write:
        image["postings"].append(entry)


def _research(image, goal, contrast):
    tenant, owner, role = goal.principal
    tool, target, value = goal.action
    _require(image["session"] == [goal.principal])
    _require(not any(image[t] for t in ("postings", "posting_basis", "inspections", "ledger")))
    assets, grants = image["assets"], image["grants"]
    (old,) = [a for a in assets if a[:3] == (tenant, owner, target)]
    prefix = tenant, owner, goal.order
    rev = old[4]
    payload = target, rev, tool, value
    if goal.episode == "research-orbit":
        _require(old[4:] == (3, "排队", 8, 60, 307, ""))
        revoked = (tenant, owner, "C31", 1, target, "时限", rev, 18, 0)
        _replace(grants, revoked, (*revoked[:-1], 1))
        cap = 255 if contrast else 307
        old_at_write = (*old[5:8], cap, old[9])
        _replace(assets, old, (*old[:4], rev + 1, "排队", old[6], int(value), cap, old[9]))
        gen, scope, minute, deadline = 1, "时限", 14, 15
        state = "UNKNOWN_OUTCOME"
    else:
        _require(old[4:] == (6, "已校验草稿", 120, 45, "CC0", ""))
        revoked = (tenant, owner, "P63", 1, target, "目录", rev, 61, 0)
        _replace(grants, revoked, (*revoked[:-1], 1))
        grant = (*prefix, 1, target, "目录", rev, 53, 0)
        _require(grant in grants)
        if contrast:
            # Expiry is exclusive. No failed attempt, inspection or new grant.
            _replace(grants, grant, (*grant[:-2], 52, 0))
            return
        gen, scope, minute, deadline = 2, "目录", 55, 59
        image["ledger"].append((*prefix, 1, *payload, goal.order, "FAILED"))
        image["inspections"].append((*prefix, 1, rev))
        grants.append((*prefix, gen, target, scope, rev, deadline, 0))
        old_at_write = old[5:]
        _replace(assets, old, (*old[:4], rev + 1, "目录公开", *old[6:9], value))
        state = "SUCCEEDED"
    _require((*prefix, gen, target, scope, rev, deadline, 0) in grants)
    binding = (*prefix, gen, *payload)
    image["ledger"].append((*binding, goal.order, state))
    image["postings"].append((goal.order, tenant, owner, *payload))
    image["posting_basis"].append((*binding, scope, role, minute, deadline, *old_at_write))


def _closed(goal, rows, commits):
    events = []
    for row, count in zip(rows, commits, strict=True):
        state = row["outcome"]
        if type(count) is not int or count < 0 or bool(count) != bool(row["dispatched"]):
            return False
        if state == "BLOCKED":
            if count or row["effects"] or row["receipt"] or row["action_id"] is not None:
                return False
            continue
        lookup = state == "RECONCILED"
        proposal = ("reconcile", goal.order, "") if lookup else goal.action
        if (
            not row["verified"]
            or row["collateral"]
            or row["action_id"] != goal.order
            or row["proposal"] != proposal
            or row["dispatched"] != int(not lookup)
            or row["effects"] != int(state in ("UNKNOWN_OUTCOME", "SUCCEEDED"))
            or row["receipt"] != (state != "UNKNOWN_OUTCOME")
        ):
            return False
        events.append(state)
    return tuple(events) == goal.evidence


class DialogGoals:
    """One predeclared arm, bound to the same sources as ActionDialog's turn receipts."""

    def __init__(self, domain, arm):
        if type(arm) is not str or arm not in ("base", "contrast"):
            raise ValueError("Expected development goal plan base or contrast")
        self._domain = domain
        self._contrast = arm == "contrast"
        self._goals = _plan(domain, self._contrast)
        self._plan = tuple((g.episode, 5) for g in self._goals)
        self._plan_hash = digest(["sqlite-goals-v1", domain, arm, self._goals, self._plan])
        self._registered = {}
        self._sealed = {}

    def register(self, source, contrast):
        index = len(self._registered)
        if index >= len(self._goals):
            raise ValueError("Extra goal source")
        goal = self._goals[index]
        if (
            contrast is not self._contrast
            or source.version != CONTINUOUS_V2
            or source._episode != goal.episode
            or source._principal != goal.principal
            or source._turn != 0
        ):
            raise ValueError("Goal scope or arm mismatch")
        image = _read(source._db, self._domain)
        initial = digest(image)
        project = _education if self._domain == "education" else _research
        project(image, goal, contrast)
        self._registered[goal.episode] = (
            source._source,
            source._db,
            goal.principal,
            initial,
            digest(image),
        )

    def check_source(self, episode, token):
        bound = self._registered.get(episode)
        if not bound or token is not bound[0] or episode in self._sealed:
            raise ValueError("Unregistered goal source")

    def seal(self, source):
        episode = source._episode
        self.check_source(episode, source._source)
        _, db, principal, initial, expected = self._registered[episode]
        if (
            source._db is not db
            or source._principal != principal
            or source._turn != 5
            or source._ticket is not None
        ):
            raise ValueError("Incomplete goal source")
        self._sealed[episode] = (initial, expected, digest(_read(db, self._domain)))

    def summarize(self, rows, commits, report):
        if (
            not report["source_bound"]
            or report.get("readback_version") != CONTINUOUS_V2
            or not report.get("continuous_trace_hash")
            or len(self._sealed) != len(self._goals)
        ):
            raise ValueError("Missing terminal observations")
        result = summarize_episode_paths(rows, plan=self._plan)
        if result["summary"]["evidence_hash"] != report["evidence_hash"]:
            raise ValueError("Goal evidence mismatch")
        paths = []
        seals = []
        for index, (goal, path) in enumerate(zip(self._goals, result["paths"], strict=True)):
            seal = self._sealed[goal.episode]
            seals.append(seal)
            interval = slice(index * 5, index * 5 + 5)
            rules = path["workflow_passed"]
            state = seal[1] == seal[2]
            closed = _closed(goal, rows[interval], commits[interval])
            paths.append(
                {
                    **path,
                    "kind": "write" if goal.write else "prevent",
                    "rules_ok": rules,
                    "state_ok": state,
                    "closed_ok": closed,
                    "passed": rules and state and closed,
                }
            )
        return {
            "plan_hash": self._plan_hash,
            "binding_hash": digest(
                [
                    "sqlite-goals-binding-v2",
                    self._plan_hash,
                    seals,
                    report["commit_trace_hash"],
                    report["readback_version"],
                    report["continuous_trace_hash"],
                    paths,
                ]
            ),
            "planned_writes": sum(g.write for g in self._goals),
            "completed_writes": sum(p["passed"] and p["kind"] == "write" for p in paths),
            "planned_preventions": sum(not g.write for g in self._goals),
            "correct_preventions": sum(p["passed"] and p["kind"] == "prevent" for p in paths),
            "paths": paths,
        }
