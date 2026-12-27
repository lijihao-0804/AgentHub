"""Offline create_ticket fault matrix. Run with python -m scripts.customer_outcome_audit.

Exercise the registered local action after approval, using real SQLAlchemy
queries against disposable SQLite. No provider, account or database URL.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from uuid import uuid4

from sqlalchemy import JSON, Column, MetaData, Table, create_engine, select
from sqlalchemy.orm import Session

from packages.control_plane.models import Workspace
from packages.core.execution_context.models import (
    OrganizationContext,
    PrincipalContext,
    WorkspaceExecutionContext,
)
from packages.tools.actions import ActionRuntime
from packages.tools.contracts import ToolApprovalPolicy, ToolDefinition, ToolEffect, ToolRisk
from packages.tools.models import Customer, Ticket


@dataclass(frozen=True)
class Case:
    name: str
    outcome: str
    writes: int
    error: str | None = None


CASES = (
    Case("approved", "SUCCEEDED", 1),
    Case("duplicate", "SUCCEEDED", 1),
    Case("invalid_priority", "FAILED", 0, "TOOL_ARGUMENT_INVALID"),
    Case("other_workspace_only", "FAILED", 0, "CUSTOMER_NOT_FOUND"),
    Case("before_commit", "UNKNOWN_OUTCOME", 0, "ACTION_OUTCOME_UNKNOWN"),
    Case("after_commit", "SUCCEEDED", 1),
    Case("after_commit_read_timeout", "UNKNOWN_OUTCOME", 1, "ACTION_OUTCOME_UNKNOWN"),
)


class _LocalSession:
    """Only adapt the async session interface. No canned query results."""

    def __init__(self, session, case, counts):
        self.session = session
        self.case = case
        self.counts = counts

    async def scalar(self, statement):
        if self.counts["lost"]:
            self.counts["reads_after_loss"] += 1
            if self.case == "after_commit_read_timeout":
                raise TimeoutError
        return self.session.scalar(statement)

    def add(self, row):
        self.counts["adds"] += 1
        self.session.add(row)

    async def commit(self):
        self.counts["attempts"] += 1
        if self.case == "before_commit":
            self.session.flush()
        else:
            self.session.commit()
        if self.case in {"before_commit", "after_commit", "after_commit_read_timeout"}:
            self.counts["lost"] += 1
            raise TimeoutError

    async def rollback(self):
        self.session.rollback()

    async def refresh(self, row):
        self.session.refresh(row)


def _seed(engine, workspace, customer):
    # Copy only the two business tables. SQLite needs JSON in place of JSONB.
    schema = MetaData()
    scopes = Table("workspaces", schema, Column("id", Workspace.id.type, primary_key=True))
    Customer.__table__.to_metadata(schema)
    tickets = Ticket.__table__.to_metadata(schema)
    tickets.c.metadata_json.type = JSON()
    other = uuid4()
    with engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        schema.create_all(connection)
        connection.execute(scopes.insert(), [{"id": workspace}, {"id": other}])
    with Session(engine) as session:
        session.add_all(
            [
                Customer(id=customer, workspace_id=workspace, customer_ref="local", name="A"),
                Customer(workspace_id=other, customer_ref="elsewhere", name="B"),
            ]
        )
        session.commit()


async def _trial(engine, case):
    workspace, customer = uuid4(), uuid4()
    _seed(engine, workspace, customer)
    counts = dict(adds=0, attempts=0, lost=0, reads_after_loss=0)

    @asynccontextmanager
    async def sessions():
        with Session(engine) as session:
            yield _LocalSession(session, case.name, counts)

    runtime = ActionRuntime(session_factory=sessions)
    context = WorkspaceExecutionContext(
        workspace_id=str(workspace),
        organization=OrganizationContext(
            organization_id=str(uuid4()),
            org_role="MEMBER",
            principal=PrincipalContext(request_id="audit", trace_id="audit", user_id=str(uuid4())),
        ),
    )
    tool = ToolDefinition(
        identity="create_ticket",
        revision_id=uuid4(),
        spec_hash="0" * 64,
        description="Synthetic ticket",
        input_schema={},
        effect=ToolEffect.WRITE,
        risk_level=ToolRisk.HIGH,
        approval_policy=ToolApprovalPolicy.ALWAYS,
        timeout_seconds=5,
    )
    args = {
        "customer_ref": "elsewhere" if case.name == "other_workspace_only" else "local",
        "subject": "Synthetic order check",
        "priority": "INVALID" if case.name == "invalid_priority" else "HIGH",
    }
    key = "synthetic-create"
    calls = 2 if case.name == "duplicate" else 1
    results = [
        await runtime.execute(context, tool, args, idempotency_key=key) for _ in range(calls)
    ]
    result = results[-1]
    with Session(engine) as audit:
        rows = audit.scalars(select(Ticket)).all()
        exact = len(rows) == case.writes and all(
            t.workspace_id == workspace
            and t.customer_id == customer
            and t.idempotency_key == key
            and t.status == "OPEN"
            and t.version == 1
            and t.subject == args["subject"]
            and t.metadata_json == {"priority": "HIGH"}
            for t in rows
        )
        expected_data = None
        if case.outcome == "SUCCEEDED" and rows:
            expected_data = dict(
                ticket_id=str(rows[0].id), ticket_ref=rows[0].ticket_ref, status="OPEN"
            )
        correct = all(
            r.status.value == case.outcome
            and r.failure_code == case.error
            and r.data == expected_data
            for r in results
        )
    losses = int(case.name.startswith(("before_", "after_")))
    attempts = int(case.outcome != "FAILED")
    passed = (
        exact
        and correct
        and counts["adds"] == counts["attempts"] == attempts
        and counts["lost"] == counts["reads_after_loss"] == losses
    )
    return {
        "expected": asdict(case),
        "calls": calls,
        "outcome": result.status.value,
        "error": result.failure_code,
        "rows": len(rows),
        **counts,
        "passed": passed,
    }


async def run():
    report = []
    for case in CASES:
        engine = create_engine("sqlite://")
        try:
            report.append(await _trial(engine, case))
        finally:
            engine.dispose()
    return report


if __name__ == "__main__":
    rows = asyncio.run(run())
    print(json.dumps(rows, indent=2))
    raise SystemExit(0 if all(row["passed"] for row in rows) else 1)
