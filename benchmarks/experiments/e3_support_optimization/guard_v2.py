"""Compatibility imports for the E3.5 Guard V2 experiments."""

from packages.support.reply_scope_guard import (
    GUARD_V2_VERSION,
    REFUSAL,
    STRONG_ID_FIELDS,
    CustomerReplyGuardV2,
    GuardV2Match,
    GuardV2Policy,
    StrongIdentity,
    build_guard_v2_policy,
    customer_reply_guard_v2,
)

__all__ = [
    "GUARD_V2_VERSION",
    "REFUSAL",
    "STRONG_ID_FIELDS",
    "CustomerReplyGuardV2",
    "GuardV2Match",
    "GuardV2Policy",
    "StrongIdentity",
    "build_guard_v2_policy",
    "customer_reply_guard_v2",
]
