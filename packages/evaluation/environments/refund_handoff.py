"""Optional, server-side evaluation bridge for a single approved full CNY order.

The host authenticates each call and displays the complete invitation. Only
an independent click may call confirm. Keep the original invitation for
readback after any disconnect. Never feed it to a classifier or resume a click.

    bridge = RefundHandoff(store, scope)
    turn = bridge.turn(scope, messages, ask)
    # Host renders turn.invitation, if present, and retains it server-side.
    result = bridge.confirm(scope, handle=clicked_handle, confirmed=clicked_yes,
                            read_current=read_authoritative_scope_and_order)
    # On disconnect, use only the original invitation for reconciliation.
    result = RefundHandoff(store, scope).readback(scope, invitation=saved_card)
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock

from packages.agent_runtime.refund_authority import RefundScope, RefundTerms
from packages.agent_runtime.refund_review import RefundReview, RefundReviewSession, ReviewScope
from packages.agent_runtime.refund_screen import InviteScreen
from packages.agent_runtime.support_proposal import Ask, Messages
from packages.evaluation.environments.refund_confirmation import (
    RefundConfirmation,
    RefundInvitation,
    RefundResult,
)
from packages.evaluation.environments.refund_lines import RefundDenied, RefundStore


@dataclass(frozen=True, slots=True, repr=False)
class HandoffTurn:
    proposal: str
    invitation: RefundInvitation | None


class RefundHandoff:
    """One serial review slot per authenticated session and approval."""

    def __init__(
        self, store: RefundStore, scope: ReviewScope, *, screen: InviteScreen | None = None
    ):
        self._session = RefundReviewSession(scope, scoped_review=True, screen=screen)
        self._scope = scope
        self._flow = RefundConfirmation(store)
        self._pending: tuple[RefundReview, RefundInvitation] | None = None
        self._lock = Lock()
        self._busy = False
        self._closed = False

    def _check(self, scope: ReviewScope) -> None:
        if self._closed or type(scope) is not ReviewScope or scope != self._scope:
            raise PermissionError("Unavailable refund handoff")
        if self._busy:
            raise RuntimeError("Concurrent refund handoff")

    def _cancel(self, card: RefundInvitation) -> RefundResult:
        return self._flow.confirm(handle=card.handle, request=card.terms, confirmed=False)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._session.close()
            pending, self._pending = self._pending, None
        if pending is not None:
            self._cancel(pending[1])

    def turn(self, scope: ReviewScope, messages: Messages, ask: Ask) -> HandoffTurn:
        """Pass through the policy proposal; only a scoped preview can open a card."""
        with self._lock:
            self._check(scope)
            self._busy = True
            previous, self._pending = self._pending, None
        try:
            if previous is not None:
                self._cancel(previous[1])
            turn = self._session.turn(scope, messages, ask)
            preview = turn.review
            if preview is None:
                return HandoffTurn(turn.proposal, None)
            target = RefundScope(
                str(scope.workspace),
                str(scope.principal),
                str(scope.conversation),
                str(scope.approval),
                preview.order,
                preview.version,
            )
            card = self._flow.invite(RefundTerms(target, "full", "CNY", preview.amount_fen, ()))
            with self._lock:
                if not self._closed:
                    self._pending = (preview, card)
                    return HandoffTurn(turn.proposal, card)
            self._cancel(card)
            raise PermissionError("Closed refund handoff")
        finally:
            with self._lock:
                self._busy = False

    def confirm(
        self,
        scope: ReviewScope,
        *,
        handle: str,
        confirmed: bool,
        read_current: Callable[[], tuple[ReviewScope, dict]],
    ) -> RefundResult:
        """Consume the bound pair once. The host rereads identity and current order."""
        with self._lock:
            self._check(scope)
            if type(confirmed) is not bool:
                raise RefundDenied("explicit_click_required")
            if (
                self._pending is None
                or type(handle) is not str
                or handle != self._pending[1].handle
            ):
                raise RefundDenied("invalid_invitation")
            preview, card = self._pending
            self._pending = None
            self._busy = True
        try:
            try:
                proposal = self._session.decide(
                    scope, preview.handle, confirmed=confirmed, read_current=read_current
                )
                accepted = (
                    confirmed
                    and proposal is not None
                    and json.loads(proposal) == {"action": "execute", "claim": "unverified"}
                )
            except Exception:
                self._cancel(card)
                raise
            with self._lock:
                accepted = accepted and not self._closed
            # Never catch a dispatch failure here and try the operation again.
            return self._flow.confirm(handle=handle, request=card.terms, confirmed=accepted)
        finally:
            with self._lock:
                self._busy = False

    def readback(self, scope: ReviewScope, *, invitation: RefundInvitation) -> RefundResult | None:
        """Use the original server-held card, including after reopening the store."""
        if (
            self._closed
            or type(scope) is not ReviewScope
            or scope != self._scope
            or type(invitation) is not RefundInvitation
            or type(invitation.terms) is not RefundTerms
            or type(invitation.terms.scope) is not RefundScope
        ):
            return None
        terms = invitation.terms
        target = terms.scope
        if (
            terms.mode != "full"
            or terms.currency != "CNY"
            or target.workspace != str(scope.workspace)
            or target.principal != str(scope.principal)
            or target.conversation != str(scope.conversation)
            or target.approval != str(scope.approval)
        ):
            return None
        return self._flow.readback(handle=invitation.handle, request=terms)
