"""Audit one trusted local JSON file. Usage: python -m scripts.action_completion_audit FILE"""

import json
import os
import stat
import sys
from pathlib import Path

MAX_BYTES = 2 * 1024 * 1024
ERROR = "ACTION_COMPLETION_AUDIT_FAILED"


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _reject_number(_):
    # All numeric inputs to this schema are integers.
    raise ValueError


def _read_local(name: str) -> bytes:
    if (
        not name
        or name.startswith("-")
        or name.replace("\\", "/").startswith("//")
        or "://" in name
    ):
        raise ValueError
    path = Path(name).absolute()
    if os.name == "nt":
        from ctypes import windll

        # Reject device paths, alternate streams and mapped network drives before any file I/O.
        if (
            path.drive.startswith("\\")
            or path.is_reserved()
            or ":" in str(path)[len(path.drive) :]
            or windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 5, 6)
        ):
            raise ValueError
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
        raise ValueError
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError
    return data


def _audit(name: str) -> str:
    obj = json.loads(
        _read_local(name).decode("utf-8-sig"),
        object_pairs_hook=_unique,
        parse_constant=_reject_number,
        parse_float=_reject_number,
    )
    if not isinstance(obj, dict) or obj.keys() != {"planned_trials", "rows", "repetitions"}:
        raise ValueError

    from packages.evaluation.statistics.action_completion import summarize_action_completion

    report = summarize_action_completion(**obj)
    return json.dumps(report, allow_nan=False, sort_keys=True, separators=(",", ":"))


def main(argv: list[str] | None = None) -> int:
    try:
        args = sys.argv[1:] if argv is None else argv
        if len(args) != 1:
            raise ValueError
        result = _audit(args[0])
    except Exception:
        # Neither parsing errors nor OS / validator exceptions may expose the input.
        print(ERROR, file=sys.stderr)
        return 2
    print(result)
    return 0


if __name__ == "__main__":
    if not __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    raise SystemExit(main())
