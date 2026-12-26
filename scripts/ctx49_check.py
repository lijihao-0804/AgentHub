"""Offline V4.9 release check. No loader for credentials or provider access.

The two trusted digests must come from the separate freeze and recovery steps.
Never publish a private plan, vote packet, ledger or evidence bundle.
"""

import argparse
import json
from pathlib import Path

from scripts.ctx49_release import review, select


def _object(entries):
    obj = dict(entries)
    if len(entries) != len(obj):
        raise ValueError("Ambiguous JSON")
    return obj


def _reject(_):
    raise ValueError("Nonfinite value")


def _load(path):
    with Path(path).open("rb") as stream:
        raw = stream.read(64 * 1024 * 1024 + 1)
    if len(raw) > 64 * 1024 * 1024:
        raise ValueError("Input too large")
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_reject)
    if type(obj) is not dict:
        raise ValueError("Missing root object")
    return obj


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    dev = actions.add_parser("select", help="Choose a policy using DEV evidence only")
    dev.add_argument("development")
    check = actions.add_parser(
        "review", help="Evaluate a frozen candidate without changing defaults"
    )
    check.add_argument("plan")
    check.add_argument("evidence")
    check.add_argument("--frozen-hash", required=True)
    check.add_argument("--recovered-hash", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "select":
            result = select(**_load(args.development))
            code = 0
        else:
            report = review(
                _load(args.plan),
                _load(args.evidence),
                frozen_hash=args.frozen_hash,
                recovered_hash=args.recovered_hash,
            )
            # Omit customer-supplied domain labels and any raw observation.
            result = {
                "decision": report["decision"],
                "reasons": sorted(
                    {
                        key.split(".domain.")[0] + (".domain" if ".domain." in key else "")
                        for key in report["reasons"]
                    }
                ),
                "risk": report["risk"],
            }
            code = 0 if report["decision"] == "recommend" else 1
        encoded = json.dumps(result, sort_keys=True, allow_nan=False)
    except (
        ValueError,
        TypeError,
        LookupError,
        ArithmeticError,
        OSError,
        RecursionError,
        AttributeError,
    ):
        print('{"decision":"blocked","error":"unverified_input"}')
        return 2
    print(encoded)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
