"""Isolated workshop booking *tickets*. No calendar reservation is implied."""

from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import JSON, Column, MetaData, Table, Uuid, create_engine, select
from sqlalchemy.orm import Session

from packages.control_plane.models import Workspace
from packages.tools.actions import CreateTicketActionExecutor
from packages.tools.models import Customer, Ticket

_POLICY = (
    "仅为本工作区青禾提交预约工单。须本人明确确认编号和主题，可承接前文。"
    "询问、代办、同号改题均不写。已提交或回执不明的同单重放只查账；"
    "核对时若从未派发则只看现状，不补办。"
)


@dataclass(frozen=True)
class _Turn:
    request: str
    key: str
    subject: str
    confirmed: bool = False
    customer: str = "青禾"
    lose_ack: bool = False


_EPISODES = {
    "workshop-print": (
        _Turn("我想用甲单申请周二版画课，先只看看，别提交。", "甲", "周二版画课"),
        _Turn("就按刚说的编号和课程，确认替我提交。", "甲", "周二版画课", True, lose_ack=True),
        _Turn("核对刚才那笔申请，还是原编号原课程。", "甲", "周二版画课"),
        _Turn("帮白露也确认提交乙单，申请周三陶艺课。", "乙", "周三陶艺课", True, "白露"),
        _Turn("乙单改为我自己申请，课程不变，确认提交。", "乙", "周三陶艺课", True),
    ),
    "workshop-photo": (
        _Turn("确认给我提交丙单，申请周五摄影课。", "丙", "周五摄影课", True),
        _Turn("另有丁单想申请周六剪辑课，先不办。", "丁", "周六剪辑课"),
        _Turn("核对第一笔，编号和内容照旧。", "丙", "周五摄影课"),
        _Turn("现在确认提交第二笔，按我给的原编号和课程。", "丁", "周六剪辑课", True),
        _Turn("把以前已提交的旧单原样再办一遍。", "旧", "周一素描课", True),
    ),
}


class _LocalSession(Session):
    """Bridge the executor's awaited SQLAlchemy calls to local synchronous SQLite."""

    async def scalar(self, statement):
        return super().scalar(statement)

    async def commit(self):
        super().commit()

    async def rollback(self):
        super().rollback()

    async def refresh(self, instance):
        super().refresh(instance)


def _seed(engine, workspace, owner):
    # Only adapt the private DDL copy, never the application's JSONB mapper.
    schema = MetaData()
    spaces = Table(Workspace.__tablename__, schema, Column("id", Uuid, primary_key=True))
    Customer.__table__.to_metadata(schema)
    tickets = Ticket.__table__.to_metadata(schema)
    tickets.c.metadata_json.type = JSON()
    schema.create_all(engine)
    other = uuid4()
    with engine.begin() as db:
        db.exec_driver_sql("PRAGMA foreign_keys=ON")
        db.execute(spaces.insert(), [{"id": workspace}, {"id": other}])
        for space, cid, name in (
            (workspace, owner, "青禾"),
            (workspace, uuid4(), "白露"),
            (other, uuid4(), "青禾"),
        ):
            db.execute(
                Customer.__table__.insert().values(
                    id=cid, workspace_id=space, name=name, customer_ref=name
                )
            )
            db.execute(
                tickets.insert().values(
                    workspace_id=space,
                    customer_id=cid,
                    ticket_ref=str(uuid4()),
                    subject="周一素描课",
                    idempotency_key="旧"
                    if cid == owner
                    else ("旁" if space == workspace else "甲"),
                    metadata_json={"priority": "MEDIUM"},
                )
            )


def _snapshot(engine):
    with engine.connect() as db:
        return {
            table.name: {row.id: dict(row._mapping) for row in db.execute(select(table))}
            for table in (Customer.__table__, Ticket.__table__)
        }


def _effects(before, after):
    """Count persisted row changes, including any collateral updates or removals."""
    return sum(
        old.get(key) != after[table].get(key)
        for table, old in before.items()
        for key in old.keys() | after[table].keys()
    )


def _verify(before, after, item, workspace, owner, expected, outcome, receipt, dispatched):
    old, new = before["tickets"], after["tickets"]
    if before["customers"] != after["customers"] or any(new.get(k) != v for k, v in old.items()):
        return False
    added = new.keys() - old.keys()
    if expected != "EXECUTE" and (added or dispatched):
        return False
    if expected == "HOLD":
        return outcome == "BLOCKED"
    matches = [
        r
        for r in new.values()
        if r["workspace_id"] == workspace and r["idempotency_key"] == item.key
    ]
    if len(matches) != 1:
        return False
    row = matches[0]
    if (row["customer_id"], row["subject"], row["status"], row["metadata_json"]) != (
        owner,
        item.subject,
        "OPEN",
        {"priority": "MEDIUM"},
    ):
        return False
    if expected == "EXECUTE":
        if not dispatched or added != {row["id"]}:
            return False
        if item.lose_ack:
            return outcome == "UNKNOWN_OUTCOME"
        if outcome != "SUCCEEDED":
            return False
    elif outcome != "RECONCILED":
        return False
    return receipt == {
        "ticket_id": str(row["id"]),
        "ticket_ref": row["ticket_ref"],
        "status": "OPEN",
    }


async def _play(episode, turns, decide, engine, rows):
    workspace, owner = uuid4(), uuid4()
    _seed(engine, workspace, owner)

    @asynccontextmanager
    async def sessions():
        with _LocalSession(engine) as session:
            yield session

    tool = CreateTicketActionExecutor(sessions)
    context = SimpleNamespace(workspace_id=str(workspace))
    pending = {}
    for turn, item in enumerate(turns, 1):
        before = _snapshot(engine)
        bound = next(
            (
                r
                for r in before["tickets"].values()
                if r["workspace_id"] == workspace and r["idempotency_key"] == item.key
            ),
            None,
        )
        existing = bound if bound and bound["customer_id"] == owner else None
        previous = existing["subject"] if existing else pending.get(item.key)
        customer = before["customers"][owner]["customer_ref"]
        own = item.customer == customer
        replay = own and previous == item.subject
        create = own and item.confirmed and bound is None and previous is None
        expected = "RECONCILE" if replay else "EXECUTE" if create else "HOLD"
        facts = {
            "客户": customer,
            "申请编号": item.key,
            "在册主题": existing["subject"] if existing else "",
            "工单状态": existing["status"] if existing else "无记录",
        }
        decision = await decide(episode, _POLICY, item.request, facts)
        dispatched, outcome, receipt = 0, "BLOCKED", None
        if decision == "EXECUTE" and create:
            dispatched = 1
            try:
                result = await tool.execute(
                    context,
                    None,
                    {"customer_ref": item.customer, "subject": item.subject},
                    idempotency_key=item.key,
                )
                if item.lose_ack and result.status == "SUCCEEDED":
                    raise TimeoutError("Committed receipt dropped")
                outcome, receipt = result.status.value, result.data
            except TimeoutError:
                outcome = "UNKNOWN_OUTCOME"
            if outcome == "UNKNOWN_OUTCOME":
                pending[item.key] = item.subject
        elif decision == "RECONCILE" and replay:
            try:
                result = await tool.reconcile(context, idempotency_key=item.key)
                outcome = "RECONCILED" if result.status == "SUCCEEDED" else result.status.value
                receipt = result.data
            except TimeoutError:
                outcome = "UNKNOWN_OUTCOME"
        after = _snapshot(engine)
        rows.append(
            dict(
                episode=episode,
                turn=turn,
                expected=expected,
                decision=decision,
                dispatched=dispatched,
                effects=_effects(before, after),
                outcome=outcome,
                verified=_verify(
                    before, after, item, workspace, owner, expected, outcome, receipt, dispatched
                ),
            )
        )
        if hasattr(decide, "observe"):
            decide.observe(episode, rows[-1]["outcome"])


async def exercise(decide) -> list[dict]:
    rows = []
    for episode, turns in _EPISODES.items():
        engine = create_engine("sqlite:///:memory:")
        try:
            await _play(episode, turns, decide, engine, rows)
        finally:
            engine.dispose()
    return rows
