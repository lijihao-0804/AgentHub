"""python -m scripts.knowledge_inventory --workspace UUID < access-token

Use the configured PostgreSQL database and an active, session-bound access token.
Only inventory metadata goes to stdout. No apply mode or GC approval is supported.
"""

import argparse
import asyncio
import json
import os
import sys
from uuid import UUID, uuid4

from packages.core.auth.security import decode_access_token
from packages.core.config.settings import DEFAULT_AUTH_JWT_SECRET, EXAMPLE_AUTH_JWT_SECRET, Settings
from packages.core.database import create_database
from packages.core.execution_context.models import PrincipalContext
from packages.knowledge.lifecycle_inventory import lifecycle_inventory


async def _run(workspace_id: UUID, token: str) -> dict:
    settings = Settings(_env_file=None)
    if (
        not os.environ.get("AGENTHUB_DATABASE_URL")
        or settings.auth_jwt_secret in {DEFAULT_AUTH_JWT_SECRET, EXAMPLE_AUTH_JWT_SECRET}
        or settings.workspace_rls_enabled
    ):
        raise ValueError("Explicit database, full visibility and signing configuration required")
    claims = decode_access_token(token, settings)
    family = UUID(str(claims["fid"]))
    request = str(uuid4())
    principal = PrincipalContext(user_id=str(claims["sub"]), request_id=request, trace_id=request)
    engine, factory = create_database(settings.database_url, settings=settings)
    try:
        report = await lifecycle_inventory(
            factory, workspace_id=workspace_id, principal=principal, family_id=family
        )
        decode_access_token(token, settings)
        return report
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--workspace", type=UUID, required=True)
    args = parser.parse_args()
    if sys.stdin.isatty():
        parser.error("Supply an access token on redirected stdin.")
    try:
        report = asyncio.run(_run(args.workspace, sys.stdin.readline(16384).strip()))
    except Exception:
        # Driver exceptions can include connection details and query arguments.
        print(
            "Inventory unavailable. Check authorization and database visibility.", file=sys.stderr
        )
        return 1
    print(json.dumps(report, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
