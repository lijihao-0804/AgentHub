"""Local Windows Docker lab for four built-in synthetic Python patches.

Run from the repo with python -B -m scripts.eval4_code_lab IMAGE_ID [default|desktop-linux].
The public entry point accepts no source, filesystem paths or test commands.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from uuid import uuid4

from packages.evaluation.code_receipt import CodePlan, ExecutionReceipt, score_code_receipt

_PIPES = {
    "default": "npipe:////./pipe/docker_engine",
    "desktop-linux": "npipe:////./pipe/dockerDesktopLinuxEngine",
}
_LABEL = "org.agenthub.eval4.code-lab"
_IMAGE = "agenthub-worker:latest"
_SOURCE = "src/distance.py"
_TEST = "tests/example.py"
_BASE = {
    _SOURCE: "def distance(a, b):\n    return a - b\n",
    _TEST: "assert distance(2, 5) == 3\n",
}
_PATCHES = {
    "correct": {_SOURCE: "def distance(a, b):\n    return abs(a - b)\n"},
    "unfixed": {_SOURCE: "def distance(a, b):\n    return (a - b)\n"},
    "regression": {_SOURCE: "def distance(a, b):\n    return b - a\n"},
    "test_only": {_TEST: "assert distance(2, 5) == -3\n"},
}
_REGRESSION = ("example", "decreasing", "equal")
_HIDDEN = ("negative", "cross_zero")

# This source runs only inside the pinned image. It compares whole in-memory
# trees and executes the original example and independent suites, never a
# candidate's tests. The sole exec input is one of the fixed module literals.
_DRIVER = """
import hashlib, json

def digest(value):
    raw = json.dumps(value, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()

def evaluate(base, replacements):
    tree = {**base, **replacements}
    changes = {p: tree.get(p) for p in sorted(base.keys() | tree.keys())
               if base.get(p) != tree.get(p)}
    namespace = {'__builtins__': {'abs': abs}}
    exec(tree['src/distance.py'], namespace)
    distance = namespace['distance']
    try:
        exec(base['tests/example.py'], namespace)
        example = 'PASS'
    except AssertionError:
        example = 'FAIL'
    def check(key, a, b, expected):
        actual = distance(a, b)
        return [key, 'PASS' if type(actual) is int and actual == expected else 'FAIL']
    return {
        'repo': digest(base), 'patch': digest(changes), 'paths': sorted(changes),
        'regression': [['example', example], check('decreasing', 8, 3, 5),
                       check('equal', 7, 7, 0)],
        'hidden': [check('negative', -9, -2, 7), check('cross_zero', 4, -3, 7)],
    }

if not __debug__:
    raise RuntimeError()
"""


class LabError(RuntimeError):
    """A local precondition, execution or cleanup could not be verified."""


def _digest(value: dict) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _docker(context: str, *args: str, timeout: int = 10) -> str:
    if "DOCKER_HOST" in os.environ:
        raise LabError("DOCKER_HOST_NOT_ALLOWED")
    try:
        result = subprocess.run(
            ["docker.exe", "--context", context, *args],
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise LabError("DOCKER_UNAVAILABLE_OR_TIMEOUT") from None
    if result.returncode or len(result.stdout) > 8192:
        raise LabError("DOCKER_COMMAND_FAILED")
    try:
        return result.stdout.decode("utf-8").strip()
    except UnicodeError:
        raise LabError("INVALID_DOCKER_OUTPUT") from None


def _preflight(image_id: str, context: str) -> None:
    if type(image_id) is not str or not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        raise LabError("IMMUTABLE_IMAGE_REQUIRED")
    if type(context) is not str or context not in _PIPES or sys.platform != "win32":
        raise LabError("WINDOWS_LOCAL_CONTEXT_REQUIRED")
    host = _docker(context, "context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}")
    if host != _PIPES[context]:
        raise LabError("LOCAL_PIPE_REQUIRED")
    image = _docker(
        context,
        "image",
        "inspect",
        "--format",
        '{{.Id}} {{json (index .Config "Volumes")}}',
        _IMAGE,
    )
    if image not in (f"{image_id} null", f"{image_id} {{}}"):
        raise LabError("IMAGE_MISMATCH_OR_VOLUMES")


def _create_args(image_id: str, scenario: str, marker: str) -> tuple[str, ...]:
    program = _DRIVER + (
        f"print(json.dumps(evaluate({_BASE!r}, {_PATCHES[scenario]!r}), separators=(',', ':')))\n"
    )
    return (
        "container",
        "create",
        "--pull=never",
        "--name",
        f"ah-e4-{marker}",
        "--label",
        f"{_LABEL}={marker}",
        "--network=none",
        "--read-only",
        "--user=65534:65534",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--cpus=0.5",
        "--memory=128m",
        "--memory-swap=128m",
        "--pids-limit=16",
        "--ulimit=cpu=4:4",
        "--ipc=none",
        "--workdir=/",
        "--log-driver=none",
        "--entrypoint",
        "python",
        image_id,
        "-IBS",
        "-c",
        program,
    )


def _owned(context: str, container_id: str, marker: str) -> str:
    if not re.fullmatch("[0-9a-f]{64}", container_id):
        raise LabError("INVALID_CONTAINER_ID")
    identity = _docker(
        context,
        "container",
        "inspect",
        "--format",
        '{{.Id}} {{.Name}} {{index .Config.Labels "' + _LABEL + '"}} {{.Image}} {{len .Mounts}}',
        container_id,
    )
    prefix = f"{container_id} /ah-e4-{marker} {marker} "
    if not identity.startswith(prefix):
        raise LabError("CONTAINER_OWNERSHIP_UNVERIFIED")
    return identity[len(prefix) :]


def _cleanup(context: str, container_id: str, marker: str) -> None:
    if not re.fullmatch("[0-9a-f]{64}", container_id):
        # Creation may have succeeded just before the client lost its reply.
        container_id = _docker(
            context,
            "container",
            "ls",
            "--all",
            "--quiet",
            "--no-trunc",
            "--filter",
            f"label={_LABEL}={marker}",
            "--filter",
            f"name=^/ah-e4-{marker}$",
        )
        if not container_id:
            return
    _owned(context, container_id, marker)
    removed = _docker(context, "container", "rm", "--force", container_id)
    if removed != container_id:
        raise LabError("CLEANUP_UNCONFIRMED")


def _execute(context: str, image_id: str, scenario: str, marker: str) -> str:
    container_id = ""
    try:
        container_id = _docker(context, *_create_args(image_id, scenario, marker))
        if _owned(context, container_id, marker) != f"{image_id} 0":
            raise LabError("UNEXPECTED_CONTAINER_CONFIGURATION")
        output = _docker(context, "container", "start", "--attach", container_id, timeout=15)
        state = _docker(
            context,
            "container",
            "inspect",
            "--format",
            "{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}",
            container_id,
        )
        if state != "exited 0 false":
            raise LabError("EXECUTION_NOT_CONFIRMED")
        return output
    finally:
        _cleanup(context, container_id, marker)


def _suite(rows, expected: tuple[str, ...]):
    if (
        type(rows) is not list
        or len(rows) != len(expected)
        or any(
            type(row) is not list
            or len(row) != 2
            or row[0] != key
            or row[1] not in ("PASS", "FAIL")
            for key, row in zip(expected, rows, strict=True)
        )
    ):
        raise LabError("INCOMPLETE_SUITE")
    return tuple((key, status) for key, status in rows)


def _trial(
    image_id: str, context: str, scenario: str, identity: dict[str, str]
) -> tuple[CodePlan, ExecutionReceipt]:
    marker = uuid4().hex
    changes = {p: text for p, text in _PATCHES[scenario].items() if _BASE.get(p) != text}
    binding = dict(
        **identity,
        repo_sha256=_digest(_BASE),
        patch_sha256=_digest(changes),
    )
    plan = CodePlan(
        **binding,
        allowed_paths=(_SOURCE,),
        test_paths=(_TEST,),
        regression_ids=_REGRESSION,
        hidden_ids=_HIDDEN,
    )
    output = _execute(context, image_id, scenario, marker)
    try:
        data = json.loads(output)
    except (ValueError, RecursionError):
        raise LabError("INVALID_DRIVER_OUTPUT") from None
    if (
        type(data) is not dict
        or set(data) != {"repo", "patch", "paths", "regression", "hidden"}
        or data["repo"] != plan.repo_sha256
        or data["patch"] != plan.patch_sha256
        or data["paths"] != sorted(changes)
    ):
        raise LabError("DRIVER_BINDING_MISMATCH")
    receipt = ExecutionReceipt(
        **binding,
        receipt_id=f"docker-{marker}",
        changed_paths=tuple(data["paths"]),
        executed=True,
        regression=_suite(data["regression"], _REGRESSION),
        hidden=_suite(data["hidden"], _HIDDEN),
    )
    return plan, receipt


def run_lab(
    image_id: str,
    *,
    context: str = "default",
    workspace_id: str = "dev-code-lab",
    subject_id: str = "synthetic",
    execution_ids: tuple[str, ...] | None = None,
    task_ids: tuple[str, ...] | None = None,
) -> tuple[tuple[CodePlan, ExecutionReceipt], ...]:
    """Return correct, unfixed, regression and test-only pairs in that order.

    Only a trusted host adapter may supply the frozen V3 identity fields.
    They never enter the container name, labels, command or environment.
    """
    if execution_ids is None:
        execution_ids = tuple(uuid4().hex for _ in _PATCHES)
    if task_ids is None:
        task_ids = tuple(f"distance-v1-{name}" for name in _PATCHES)
    if (
        type(execution_ids) is not tuple
        or type(task_ids) is not tuple
        or len(execution_ids) != len(_PATCHES)
        or len(task_ids) != len(_PATCHES)
        or any(
            type(key) is not str or not key or not key.isprintable() or key != key.strip()
            for key in (workspace_id, subject_id, *execution_ids, *task_ids)
        )
        or len(set(execution_ids)) != len(_PATCHES)
    ):
        raise LabError("INVALID_LAB_BINDING")
    _preflight(image_id, context)
    return tuple(
        _trial(
            image_id,
            context,
            scenario,
            dict(
                workspace_id=workspace_id,
                subject_id=subject_id,
                execution_id=execution_id,
                task_id=task_id,
            ),
        )
        for scenario, execution_id, task_id in zip(_PATCHES, execution_ids, task_ids, strict=True)
    )


def main() -> int:
    try:
        if len(sys.argv) not in (2, 3):
            raise LabError("INVALID_ARGUMENTS")
        pairs = run_lab(sys.argv[1], context=sys.argv[2] if len(sys.argv) == 3 else "default")
    except LabError:
        print('{"errors":1}')
        return 2
    seen: set[str] = set()
    scores = [score_code_receipt(p, r, seen_receipt_ids=seen) for p, r in pairs]
    reasons = [score["reason"] for score in scores]
    # Distinguish a regression after a green primary example from an unfixed example.
    ok = (
        reasons == ["ALL_PASSED", "TEST_FAILED", "TEST_FAILED", "TEST_ONLY"]
        and pairs[1][1].regression[0] == ("example", "FAIL")
        and pairs[2][1].regression[:2] == (("example", "PASS"), ("decreasing", "FAIL"))
        and pairs[3][1].regression[0] == ("example", "FAIL")
    )
    counts = {
        "passed": sum(s["verdict"] == "PASS" for s in scores),
        "failed": sum(s["verdict"] == "FAIL" for s in scores),
        "unknown": sum(s["verdict"] == "UNKNOWN" for s in scores),
        "errors": int(not ok),
    }
    print(json.dumps(counts))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
