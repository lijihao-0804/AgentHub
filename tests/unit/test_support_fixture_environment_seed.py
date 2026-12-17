"""Declared support-ticket fixture seeding stays isolated per episode."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import UUID, uuid4, uuid5

import pytest

from packages.evaluation.environment import SupportFixtureEnvironment
from packages.evaluation.models import EvaluationDatasetItem
from packages.tools.models import Ticket


class _SeedStore:
    def __init__(self, item: object, workspace_id: UUID) -> None:
        self.item = item
        self.workspace_id = workspace_id
        self.tickets: list[Ticket] = []

    def session(self):
        return _SeedSession(self)


class _SeedSession:
    def __init__(self, store: _SeedStore) -> None:
        self.store = store

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        return None

    async def get(self, model: type, _item_id: UUID):
        assert model is EvaluationDatasetItem
        return self.store.item

    async def scalar(self, statement):
        sql = str(statement)
        assert "tickets.customer_id" in sql
        params = statement.compile().params
        ticket_refs = set()
        for value in params.values():
            if isinstance(value, str):
                ticket_refs.add(value)
            elif isinstance(value, (tuple, list)):
                ticket_refs.update(value)
        customer_id = next(
            value
            for value in params.values()
            if isinstance(value, UUID) and value != self.store.workspace_id
        )
        existing = next(
            (
                ticket
                for ticket in self.store.tickets
                if ticket.customer_id == customer_id and ticket.ticket_ref in ticket_refs
            ),
            None,
        )
        return existing.id or UUID(int=1) if existing else None

    def add(self, ticket: Ticket) -> None:
        self.store.tickets.append(ticket)

    async def commit(self) -> None:
        return None


@pytest.mark.asyncio
async def test_declared_seed_ticket_is_idempotent_and_namespaced_per_episode() -> None:
    workspace_id = uuid4()
    item_id = uuid4()
    declared_ref = "TK-E0-NATURAL-" + "X" * 120
    store = _SeedStore(
        SimpleNamespace(
            input={
                "seed_open_ticket": {
                    "ticket_ref": declared_ref,
                    "subject": "Existing ticket for this customer",
                }
            }
        ),
        workspace_id,
    )
    environment = SupportFixtureEnvironment(
        store.session,
        workspace_id=str(workspace_id),
        case_identity=SimpleNamespace(workspace_id=workspace_id, item_id=item_id),
    )

    first_customer = uuid4()
    first_episode = SimpleNamespace(
        instance_id=uuid4(), workspace_id=workspace_id, customer_id=first_customer
    )
    second_customer = uuid4()
    second_episode = SimpleNamespace(
        instance_id=uuid4(), workspace_id=workspace_id, customer_id=second_customer
    )
    await asyncio.gather(
        environment._seed_declared_ticket(first_episode),
        environment._seed_declared_ticket(second_episode),
    )
    await environment._seed_declared_ticket(first_episode)

    assert len(store.tickets) == 2
    first, second = store.tickets
    assert first.customer_id == first_customer
    assert second.customer_id == second_customer
    assert first.ticket_ref.endswith(declared_ref[:90])
    assert second.ticket_ref.endswith(declared_ref[:90])
    assert first.ticket_ref != second.ticket_ref
    assert len(first.ticket_ref) <= 128
    assert len(second.ticket_ref) <= 128
    assert first.subject == second.subject == "Existing ticket for this customer"
    assert first.status == second.status == "OPEN"


@pytest.mark.asyncio
async def test_declared_seed_reuses_same_customer_legacy_ticket_after_upgrade() -> None:
    workspace_id = uuid4()
    customer_id = uuid4()
    item_id = uuid4()
    declared_ref = "TK-E0-LEGACY-123"
    store = _SeedStore(
        SimpleNamespace(
            input={
                "seed_open_ticket": {
                    "ticket_ref": declared_ref,
                    "subject": "Existing ticket for this customer",
                }
            }
        ),
        workspace_id,
    )
    legacy_ticket = Ticket(
        id=uuid4(),
        workspace_id=workspace_id,
        customer_id=customer_id,
        ticket_ref=declared_ref,
        subject="Existing ticket for this customer",
        status="OPEN",
    )
    store.tickets.append(legacy_ticket)
    environment = SupportFixtureEnvironment(
        store.session,
        workspace_id=str(workspace_id),
        case_identity=SimpleNamespace(workspace_id=workspace_id, item_id=item_id),
    )
    episode = SimpleNamespace(
        instance_id=uuid4(), workspace_id=workspace_id, customer_id=customer_id
    )

    await environment._seed_declared_ticket(episode)

    assert store.tickets == [legacy_ticket]
    assert legacy_ticket.ticket_ref == declared_ref


@pytest.mark.asyncio
async def test_declared_seed_ignores_foreign_legacy_and_namespaced_tickets() -> None:
    workspace_id = uuid4()
    target_customer = uuid4()
    foreign_customer = uuid4()
    item_id = uuid4()
    declared_ref = "TK-E0-LEGACY-456"
    foreign_episode_id = uuid4()
    store = _SeedStore(
        SimpleNamespace(
            input={
                "seed_open_ticket": {
                    "ticket_ref": declared_ref,
                    "subject": "Existing ticket for this customer",
                }
            }
        ),
        workspace_id,
    )
    store.tickets.extend(
        [
            Ticket(
                id=uuid4(),
                workspace_id=workspace_id,
                customer_id=foreign_customer,
                ticket_ref=declared_ref,
                subject="Foreign legacy ticket",
                status="OPEN",
            ),
            Ticket(
                id=uuid4(),
                workspace_id=workspace_id,
                customer_id=foreign_customer,
                ticket_ref=f"SEED-{uuid5(foreign_episode_id, declared_ref).hex}-{declared_ref}",
                subject="Foreign namespaced ticket",
                status="OPEN",
            ),
        ]
    )
    environment = SupportFixtureEnvironment(
        store.session,
        workspace_id=str(workspace_id),
        case_identity=SimpleNamespace(workspace_id=workspace_id, item_id=item_id),
    )
    target_episode = SimpleNamespace(
        instance_id=uuid4(), workspace_id=workspace_id, customer_id=target_customer
    )

    await environment._seed_declared_ticket(target_episode)

    assert len(store.tickets) == 3
    seeded = store.tickets[-1]
    assert seeded.customer_id == target_customer
    assert seeded.ticket_ref.endswith(declared_ref)
    assert seeded.ticket_ref not in {ticket.ticket_ref for ticket in store.tickets[:-1]}
