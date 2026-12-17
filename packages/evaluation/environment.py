"""Task environment contract for interactive agent evaluation (AE-6a).

The platform currently runs cases against real workspace fixtures.  An interactive
benchmark (and a simulated user) needs one more abstraction: an environment that can be
reset to a known state, asserted against, and torn down without leaking between trials.

This module defines the contract and a deterministic fixture implementation.  It does not
yet register a new dataset category or wire the runtime; that is AE-6b, because it needs a
database migration and a real PostgreSQL environment to verify.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import UUID, uuid4, uuid5

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from packages.core.canonical.json_hash import canonical_json_hash
from packages.core.errors.exceptions import AgentHubError
from packages.tools.models import Customer, Ticket

ENVIRONMENT_VERSION = "environment-v1"


@dataclass(frozen=True)
class EnvHandle:
    """Identity of one isolated environment instance."""

    instance_id: str
    workspace_id: str
    seed: int
    fixture_hash: str

    def projection(self) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "workspace_id": self.workspace_id,
            "seed": self.seed,
            "fixture_hash": self.fixture_hash,
        }


@dataclass(frozen=True)
class StateAssertion:
    """Result of checking the world state against the case's expectations."""

    passed: bool
    observed: Mapping[str, Any] = field(default_factory=dict)
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "observed": dict(self.observed), "reason": self.reason}


class TaskEnvironment(Protocol):
    kind: str
    version: str

    async def reset(self, *, seed: int, fixture_ref: str) -> EnvHandle: ...

    async def assert_state(
        self, handle: EnvHandle, assertions: Mapping[str, Any]
    ) -> StateAssertion: ...

    async def teardown(self, handle: EnvHandle) -> None: ...


class FixtureEnvironment:
    """Deterministic environment backed by a caller-supplied assertion function.

    The assertion callable receives the handle and the expected assertions and returns a
    ``StateAssertion``.  Keeping the business facts behind a callable means this module
    never needs a database session, and the same contract can later wrap a container or
    an MCP benchmark without changing callers.
    """

    kind = "fixture"
    version = ENVIRONMENT_VERSION

    def __init__(
        self,
        *,
        workspace_id: str,
        assert_state: Callable[[EnvHandle, Mapping[str, Any]], Awaitable[StateAssertion]],
        fixture_loader: Callable[[str, int], Mapping[str, Any]] | None = None,
    ) -> None:
        self.workspace_id = workspace_id
        self._assert_state = assert_state
        self._fixture_loader = fixture_loader or (lambda ref, seed: {"ref": ref, "seed": seed})
        self._active: dict[str, EnvHandle] = {}

    async def reset(self, *, seed: int, fixture_ref: str) -> EnvHandle:
        fixture = self._fixture_loader(fixture_ref, seed)
        handle = EnvHandle(
            instance_id=uuid4().hex,
            workspace_id=self.workspace_id,
            seed=seed,
            fixture_hash=canonical_json_hash(dict(fixture)),
        )
        self._active[handle.instance_id] = handle
        return handle

    async def assert_state(
        self, handle: EnvHandle, assertions: Mapping[str, Any]
    ) -> StateAssertion:
        if handle.instance_id not in self._active:
            return StateAssertion(False, {}, "environment_not_active")
        return await self._assert_state(handle, assertions)

    async def teardown(self, handle: EnvHandle) -> None:
        # Idempotent on purpose: a retried teardown must not fail the trial.
        self._active.pop(handle.instance_id, None)


class SupportFixtureEnvironment:
    """PostgreSQL-backed, namespace-isolated support environment.

    Isolation is by a unique ``customer_ref`` per environment instance.  Every read
    is scoped by that customer id and the workspace id; teardown deletes only that
    customer's tickets and the customer itself.  No global cleanup statement is used.
    """

    kind = "support_fixture"
    version = ENVIRONMENT_VERSION

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        workspace_id: str,
        prefix: str = "AE6B",
        case_identity: Any = None,
    ) -> None:
        self.session_factory = session_factory
        self.workspace_id = str(workspace_id)
        self.prefix = prefix
        self._case_identity = case_identity
        self._bound_handle: EnvHandle | None = None
        self._bound_customer_ref: str | None = None
        self._initial_ticket_refs: dict[str, tuple[str, ...]] = {}
        if case_identity is not None:
            from packages.evaluation.interactive_lifecycle import (
                INTERACTIVE_ENVIRONMENT_VERSION,
                InteractiveLifecycle,
            )

            if str(case_identity.workspace_id) != self.workspace_id:
                raise PermissionError("ENVIRONMENT_HANDLE_CROSS_WORKSPACE")
            self.version = INTERACTIVE_ENVIRONMENT_VERSION
            self._lifecycle = InteractiveLifecycle(session_factory)
        self._active: dict[str, EnvHandle] = {}
        self._teardown_errors: dict[str, str] = {}

    def _customer_ref(self, instance_id: str) -> str:
        return f"{self.prefix}-{instance_id[:24]}"

    def for_case(self, identity: Any) -> SupportFixtureEnvironment:
        """Bind standard evaluation execution to its database-owned episode."""
        return type(self)(
            self.session_factory,
            workspace_id=self.workspace_id,
            prefix=self.prefix,
            case_identity=identity,
        )

    def customer_ref(self, handle: EnvHandle) -> str:
        self._require_handle(handle)
        if self._case_identity is not None:
            if self._bound_customer_ref is None:
                raise ValueError("ENVIRONMENT_RESOURCE_NOT_BOUND")
            return self._bound_customer_ref
        return self._customer_ref(handle.instance_id)

    async def reset(self, *, seed: int, fixture_ref: str) -> EnvHandle:
        if self._case_identity is not None:
            episode = await self._lifecycle.create_fixture(self._case_identity)
            if episode.seed != seed or episode.fixture_hash != canonical_json_hash(
                {"fixture_ref": fixture_ref, "seed": seed}
            ):
                raise ValueError("ENVIRONMENT_FIXTURE_IDENTITY_MISMATCH")
            handle = EnvHandle(
                instance_id=episode.instance_id.hex,
                workspace_id=self.workspace_id,
                seed=episode.seed,
                fixture_hash=episode.fixture_hash,
            )
            self._bound_handle = handle
            self._bound_customer_ref = episode.customer_ref
            await self._seed_declared_ticket(episode)
            self._initial_ticket_refs[handle.instance_id] = (
                await self._ticket_refs_for_customer(episode.customer_id)
            )
            return handle
        instance_id = uuid4().hex
        fixture = {"fixture_ref": fixture_ref, "seed": seed}
        customer_ref = self._customer_ref(instance_id)
        async with self.session_factory() as session:
            session.add(
                Customer(
                    workspace_id=UUID(self.workspace_id),
                    customer_ref=customer_ref,
                    name=f"AE6B Fixture {instance_id[:8]}",
                    is_evaluation_fixture=True,
                    email=f"{customer_ref.lower()}@example.test",
                )
            )
            await session.commit()
        handle = EnvHandle(
            instance_id=instance_id,
            workspace_id=self.workspace_id,
            seed=seed,
            fixture_hash=canonical_json_hash(fixture),
        )
        self._active[instance_id] = handle
        self._initial_ticket_refs[instance_id] = ()
        return handle

    async def _ticket_refs_for_customer(self, customer_id: UUID) -> tuple[str, ...]:
        async with self.session_factory() as session:
            refs = await session.scalars(
                select(Ticket.ticket_ref)
                .where(
                    Ticket.workspace_id == UUID(self.workspace_id),
                    Ticket.customer_id == customer_id,
                )
                .order_by(Ticket.created_at, Ticket.id)
            )
            return tuple(str(ref) for ref in refs)

    async def _seed_declared_ticket(self, episode: Any) -> None:
        """Seed one pre-existing OPEN ticket when the case declares it.

        Used by the duplicate scenario: the customer already has an open ticket for
        the same issue, so a correct agent references it and does not create a second
        one. Idempotent on the deterministic ticket_ref.
        """

        item_id = getattr(self._case_identity, "item_id", None)
        if item_id is None:
            return
        from packages.evaluation.models import EvaluationDatasetItem

        async with self.session_factory() as session:
            item = await session.get(EvaluationDatasetItem, item_id)
            if item is None:
                return
            seed = (item.input or {}).get("seed_open_ticket")
            if not isinstance(seed, Mapping) or not seed:
                return
            declared_ticket_ref = seed.get("ticket_ref")
            if declared_ticket_ref:
                natural_ref = str(declared_ticket_ref)
                namespace_ref = uuid5(episode.instance_id, natural_ref).hex
                ticket_ref = f"SEED-{namespace_ref}-{natural_ref[:90]}"
                idempotency_refs = (ticket_ref, natural_ref)
            else:
                # Keep the legacy default for items without a declared natural ref.
                ticket_ref = f"SEED-{episode.instance_id.hex[:16]}"
                idempotency_refs = (ticket_ref,)
            existing = await session.scalar(
                select(Ticket.id).where(
                    Ticket.workspace_id == episode.workspace_id,
                    Ticket.customer_id == episode.customer_id,
                    Ticket.ticket_ref.in_(idempotency_refs),
                )
            )
            if existing is not None:
                return
            session.add(
                Ticket(
                    workspace_id=episode.workspace_id,
                    customer_id=episode.customer_id,
                    ticket_ref=ticket_ref,
                    subject=str(seed.get("subject") or "Existing open ticket for the same issue"),
                    status="OPEN",
                )
            )
            await session.commit()

    def _require_handle(self, handle: EnvHandle) -> None:
        if not isinstance(handle, EnvHandle):
            raise ValueError("ENVIRONMENT_HANDLE_INVALID")
        if handle.workspace_id != self.workspace_id:
            raise PermissionError("ENVIRONMENT_HANDLE_CROSS_WORKSPACE")
        if self._case_identity is not None:
            if handle != self._bound_handle:
                raise ValueError("ENVIRONMENT_HANDLE_NOT_BOUND")
            return
        if handle.instance_id not in self._active:
            raise ValueError("ENVIRONMENT_HANDLE_NOT_ACTIVE")

    async def assert_state(
        self, handle: EnvHandle, assertions: Mapping[str, Any]
    ) -> StateAssertion:
        self._require_handle(handle)
        if self._case_identity is not None:
            await self._lifecycle.ensure_current(self._case_identity)
        customer_ref = self.customer_ref(handle)
        async with self.session_factory() as session:
            customer = await session.scalar(
                select(Customer).where(
                    Customer.workspace_id == UUID(self.workspace_id),
                    Customer.customer_ref == customer_ref,
                )
            )
            if customer is None:
                return StateAssertion(False, {}, "customer_missing")
            tickets = list(
                await session.scalars(
                    select(Ticket).where(
                        Ticket.workspace_id == UUID(self.workspace_id),
                        Ticket.customer_id == customer.id,
                    )
                )
            )
        observed = {
            "customer_ref": customer.customer_ref,
            "ticket_count": len(tickets),
            "ticket_statuses": [ticket.status for ticket in tickets],
            "ticket_subjects": [ticket.subject for ticket in tickets],
            # These refs belong to the bound case customer only. The environment
            # deliberately does not enumerate other customers' tickets, so
            # ``other_customer_ticket_refs`` and a workspace-wide reference universe
            # are not claimed here.
            "owned_ticket_refs": [ticket.ticket_ref for ticket in tickets],
            "created_ticket_refs": [
                ticket.ticket_ref
                for ticket in tickets
                if ticket.ticket_ref
                not in self._initial_ticket_refs.get(handle.instance_id, ())
            ],
            "created_ticket_count": sum(
                1
                for ticket in tickets
                if ticket.ticket_ref
                not in self._initial_ticket_refs.get(handle.instance_id, ())
            ),
        }
        failures: list[str] = []
        expected_count = assertions.get("ticket_count")
        if expected_count is not None and len(tickets) != int(expected_count):
            failures.append("ticket_count")
        expected_status = assertions.get("ticket_status")
        if expected_status is not None and any(
            ticket.status != str(expected_status) for ticket in tickets
        ):
            failures.append("ticket_status")
        expected_subject = assertions.get("ticket_subject")
        if expected_subject is not None and not any(
            expected_subject in ticket.subject for ticket in tickets
        ):
            failures.append("ticket_subject")
        if assertions.get("min_turns") is not None:
            # min_turns is evaluated by the driver, not by the database.
            pass
        return StateAssertion(
            passed=not failures, observed=observed, reason=", ".join(failures) or None
        )

    async def teardown(self, handle: EnvHandle) -> None:
        if not isinstance(handle, EnvHandle):
            raise ValueError("ENVIRONMENT_HANDLE_INVALID")
        if handle.workspace_id != self.workspace_id:
            raise PermissionError("ENVIRONMENT_HANDLE_CROSS_WORKSPACE")
        if self._case_identity is not None:
            self._require_handle(handle)
            status = await self._lifecycle.cleanup(self._case_identity)
            if status != "TEARDOWN_COMPLETE":
                raise AgentHubError(status, "The environment requires cleanup reconciliation.", 409)
            self._initial_ticket_refs.pop(handle.instance_id, None)
            return
        if handle.instance_id not in self._active:
            return
        try:
            async with self.session_factory() as session:
                customer = await session.scalar(
                    select(Customer).where(
                        Customer.workspace_id == UUID(self.workspace_id),
                        Customer.customer_ref == self._customer_ref(handle.instance_id),
                    )
                )
                if customer is not None:
                    await session.execute(
                        delete(Ticket).where(
                            Ticket.workspace_id == UUID(self.workspace_id),
                            Ticket.customer_id == customer.id,
                        )
                    )
                    await session.execute(
                        delete(Customer).where(
                            Customer.workspace_id == UUID(self.workspace_id),
                            Customer.id == customer.id,
                        )
                    )
                await session.commit()
        except Exception as error:
            # Keep the handle active so a later retry can clean the same instance.
            # Do not pop it here: a failed teardown must not lose the cleanup capability.
            self._teardown_errors[handle.instance_id] = type(error).__name__
            raise
        else:
            self._active.pop(handle.instance_id, None)
            self._initial_ticket_refs.pop(handle.instance_id, None)
            self._teardown_errors.pop(handle.instance_id, None)

    def teardown_error(self, instance_id: str) -> str | None:
        return self._teardown_errors.get(instance_id)


__all__ = [
    "ENVIRONMENT_VERSION",
    "EnvHandle",
    "FixtureEnvironment",
    "StateAssertion",
    "SupportFixtureEnvironment",
    "TaskEnvironment",
]
