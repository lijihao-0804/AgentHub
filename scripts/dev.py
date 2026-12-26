"""Lightweight, local-only development shortcuts. Run python -m scripts.dev --help."""

import argparse
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.devtools import report
from scripts.devtools.runner import run, valid_id
from scripts.devtools.test_plan import (
    PYTHON,
    ROOT,
    SCOPES,
    SUITES,
    changed_files,
    git_files,
    plan,
    pytest_step,
    select,
)


def verify_steps(directory: Path):
    # Lint the tracked working files, including staged additions. An argument file
    # avoids the Windows command length limit and untracked experiment directories.
    paths = git_files("ls-files", "-z", "--", "*.py", "*.pyi", "*.ipynb")
    names = ["./" + p for p in sorted(paths) if (ROOT / p).is_file()]
    if not names or any("\n" in p or "\r" in p for p in names):
        raise ValueError("Cannot build tracked lint file list")
    manifest = directory / "ruff-files"
    manifest.write_text("\n".join(names) + "\n", encoding="utf-8")
    yield "ruff:tracked", [PYTHON, "-m", "ruff", "check", "--force-exclude", f"@{manifest}"]
    yield "architecture", [PYTHON, "-m", "scripts.architecture_dependencies", "--check"]
    yield from plan({"all"}, set())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    doctor = commands.add_parser("doctor", help="check local prerequisites")
    test = commands.add_parser("test", help="select local regressions")
    source = test.add_mutually_exclusive_group(required=True)
    source.add_argument("--scope", choices=sorted(SCOPES))
    source.add_argument("--changed", action="store_true", help="include untracked files")
    source.add_argument("--staged", action="store_true", help="select using only staged changes")
    test.add_argument("--base", help="also include commits since the merge base (with --changed)")
    evaluate = commands.add_parser("evaluate", help="offline development fixtures, no model calls")
    evaluate.add_argument("--suite", required=True, choices=sorted(SUITES))
    evaluate.add_argument("--input", type=Path, help="grade a synthetic Coach JSON fixture offline")
    verify = commands.add_parser(
        "verify", help="tracked lint, architecture, docs, all unit and web checks"
    )
    for command in (doctor, test, evaluate, verify):
        command.add_argument(
            "--dry-run", action="store_true", help="print the plan without running"
        )
        command.add_argument(
            "--retry-of",
            metavar="ID",
            help="link this run to a previous invocation (32 lowercase hex digits)",
        )
    summary = commands.add_parser("report", help="summarize local runs")
    summary.add_argument("--last", type=int, default=1, metavar="N")
    args = parser.parse_args(argv)
    if args.action == "report":
        if args.last < 1:
            parser.error("--last must be positive")
        report.show(args.last)
        return 0
    if args.retry_of is not None and not valid_id(args.retry_of):
        parser.error("--retry-of requires 32 lowercase hex digits")
    options = {"dry_run": args.dry_run}
    if args.retry_of is not None:
        options["retry_of"] = args.retry_of
    if args.action == "doctor":
        steps = [("doctor", [PYTHON, "-m", "scripts.devtools.doctor"])]
    elif args.action == "verify":
        with TemporaryDirectory() as tmp:
            return run("verify", list(verify_steps(Path(tmp))), **options)
    elif args.action == "evaluate":
        print("Offline development fixtures only. This is not a live model score.", flush=True)
        if args.input:
            if args.suite != "coach":
                parser.error("--input is supported only for --suite coach")
            steps = [
                (
                    "coach:synthetic",
                    [
                        PYTHON,
                        "-m",
                        "scripts.coach_evaluation",
                        "--synthetic",
                        str(args.input.resolve()),
                    ],
                )
            ]
        else:
            targets = [f"tests/unit/test_{name}.py" for name in SUITES[args.suite]]
            steps = [pytest_step(f"evaluate:{args.suite}", targets)]
    else:
        if args.base and not args.changed:
            parser.error("--base requires --changed")
        if args.scope:
            scopes, direct = {args.scope}, set()
        else:
            files = changed_files(args.base, staged=args.staged)
            scopes, direct = select(files)
            if "all" in scopes:
                print("Shared, deleted or unmapped files: expanding to all unit and web checks.")
            if not scopes and not direct:
                print("No applicable changes. No tests run.")
                return 0
        steps = list(plan(scopes, direct))
    return run(args.action, steps, **options)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"dev: {exc}", file=sys.stderr)
        sys.exit(2)
