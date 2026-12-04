"""Deterministic online sampling (V2-6, D08).

Cluster by thread: every run in the same (workspace, thread) maps to the same bucket, so a
session is sampled consistently. rate_bps in [0,10000] (basis points).
"""

from __future__ import annotations

import hashlib
import hmac


def inclusion_bucket(*, salt: str, workspace_id: str, thread_id: str) -> int:
    message = f"{workspace_id}:{thread_id}".encode()
    digest = hmac.new(str(salt).encode(), message, hashlib.sha256).digest()
    return int.from_bytes(digest[:8], "big") % 10000


def is_included(*, salt: str, workspace_id: str, thread_id: str, rate_bps: int) -> bool:
    if rate_bps <= 0:
        return False
    if rate_bps >= 10000:
        return True
    return inclusion_bucket(salt=salt, workspace_id=workspace_id, thread_id=thread_id) < rate_bps
