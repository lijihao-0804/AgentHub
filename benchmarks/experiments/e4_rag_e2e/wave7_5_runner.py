"""Executable offline runner skeleton. It plans retrieval and never dispatches a provider."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .tier3_router import fit_tier3_route


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--training", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    a = p.parse_args()
    rows = [json.loads(x) for x in a.training.read_text(encoding="utf-8").splitlines() if x.strip()]
    policy = fit_tier3_route(rows)
    result = {
        "schema": "wave7.5-7c-bis-offline-runner-plan-v1",
        "status": "PLANNED_OFFLINE_NO_PROVIDER_DISPATCH",
        "policy": policy,
        "planned_rows": len(rows),
        "provider_calls": 0,
    }
    a.output.parent.mkdir(parents=True, exist_ok=True)
    a.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": result["status"], "provider_calls": 0, "planned_rows": len(rows)}))


if __name__ == "__main__":
    main()
