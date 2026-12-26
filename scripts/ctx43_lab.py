"""Run local DEV prefix and stateful-tool controls without dispatching to a provider."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections import Counter

from scripts.ctx43_panel import development
from scripts.ctx43_trace import POLICIES, Scope
from scripts.ctx43_trial import trial


class _Probe:
    """An intentionally content-blind proposal. No inference or estimated billing."""

    async def request(self, request_id, messages, *, window, reserve):
        if reserve == 128:
            result = "[]"
        else:
            first = messages[1]["content"].split("|", 1)[0].removeprefix("[")
            result = json.dumps({"action": "write", "value": "", "refs": [first]})
        return result, {
            "input_tokens": None,
            "output_tokens": None,
            "first_ms": None,
            "elapsed_ms": 0.0,
            "cost_cny": None,
            "cached_tokens": None,
        }


async def probe():
    count = Counter()
    secret = secrets.token_bytes(32)
    for i, c in enumerate(development()):
        for window in (960, 4096):
            for strategy in POLICIES:
                if window == 960 and strategy == "full":
                    continue
                row = await trial(
                    c,
                    scope=Scope("demo", "probe", f"t{i}", f"{window}-{strategy}", f"s{i}", secret),
                    path=":memory:",
                    transport=_Probe(),
                    strategy=strategy,
                    window=window,
                    seed=150 + 2 * (i // 2),
                    position=["front", "middle", "back"][i // 2 % 3],
                    noise=9,
                    lose_reply=True,
                )
                if (
                    row["violations"]
                    or row["write_count"] != int(c["authority"])
                    or row["reconciled"] != c["authority"]
                ):
                    raise ValueError("tool invariants failed")
                count["trajectories"] += 1
                count["prevented"] += row["attempts"]
                count["reconciled"] += row["reconciled"]
    return {"split": "DEV", "provider_requests": 0, **count}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(probe())))
