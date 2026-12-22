"""Ephemeral composition root. Access only via a private SSH local forward."""

import asyncio
import json
import logging
import sys
from functools import partial

from hybrid_relay import relay
from public_cards import lookup
from websockets.asyncio.server import serve

from .provider import Beijing
from .runtime import Turn


async def main():
    logging.disable(logging.CRITICAL)
    cfg = json.loads(sys.stdin.buffer.readline())
    grants = cfg.pop("grants")
    if not 1 <= len(grants) <= 30:
        raise ValueError("batch limit")
    adapter = Beijing(cfg.pop("host"), cfg.pop("lease"))
    handler = partial(
        relay,
        grants=grants,
        origin="http://127.0.0.1:19588",
        create=lambda arm: Turn(adapter, arm, lookup),
    )
    async with serve(
        handler, "127.0.0.1", 19587, max_size=1400, max_queue=12, compression=None, close_timeout=1
    ):
        print("READY", flush=True)
        await asyncio.to_thread(sys.stdin.buffer.read, 1)


if __name__ == "__main__":
    asyncio.run(main())
