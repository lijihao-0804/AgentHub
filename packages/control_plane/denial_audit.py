"""Persist sampled denials without finishing or borrowing the caller's transaction."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import Engine, event, insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from packages.control_plane.audit import assert_safe_metadata
from packages.control_plane.models import AuditLog
from packages.core.auth.limits import MinuteBudget

_DENIALS = MinuteBudget()
_PENDING = "agenthub.denial_audit.pending"
_LOGGER = logging.getLogger(__name__)


def _write_after_release(session: Session, transaction: SessionTransaction) -> None:
    if transaction.parent is not None:
        return
    events = session.info.pop(_PENDING, None)
    if not events:
        return
    # SessionTransaction.close returns its connection before this hook fires.
    # Even a one-connection pool can now write the independent audit transaction.
    try:
        with type(session)(bind=session.bind) as audit, audit.begin():
            audit.execute(insert(AuditLog.__table__).inline(), events)
    except SQLAlchemyError:
        # Do not turn an authorization refusal into a different API outcome.
        _LOGGER.warning("denial_audit_unavailable")


def record_denial(session: AsyncSession, **fields: Any) -> None:
    if not _DENIALS.allow((fields["action"], fields["actor_user_id"]), 8):
        return
    if not _DENIALS.allow("all", 256):
        return
    fields["safe_metadata"] = assert_safe_metadata(fields["safe_metadata"])
    sync = getattr(session, "sync_session", None)
    if (
        not isinstance(sync, Session)
        or not isinstance(sync.bind, Engine)
        or not sync.in_transaction()
    ):
        # An externally owned connection cannot provide a separate transaction.
        # Let its owner decide whether to persist the entry.
        session.add(AuditLog(**fields))
        return
    if not event.contains(sync, "after_transaction_end", _write_after_release):
        event.listen(sync, "after_transaction_end", _write_after_release)
    sync.info.setdefault(_PENDING, []).append(fields)
