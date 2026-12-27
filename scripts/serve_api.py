"""Local and operator ASGI entry point, including psycopg-compatible Windows loops."""

from __future__ import annotations

import argparse
import os
import sys
from ipaddress import ip_network


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--reload", action="store_true")
    options = parser.parse_args(argv)
    # No proxy headers by default. Trust only operator-specified IPs/networks.
    peers = os.environ.get("AGENTHUB_TRUSTED_PROXY_IPS", "")
    if peers:
        for address in peers.split(","):
            if ip_network(address.strip(), strict=True).prefixlen == 0:
                parser.error("Trusted proxies must be explicit, non-global networks.")
    uvicorn.run(
        "apps.api.main:app",
        host=options.host,
        port=options.port,
        workers=options.workers,
        reload=options.reload,
        proxy_headers=bool(peers),
        forwarded_allow_ips=peers,
        loop="asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto",
    )


if __name__ == "__main__":
    main()
