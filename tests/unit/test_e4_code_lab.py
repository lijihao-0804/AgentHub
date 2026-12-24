"""Offline checks only. No Docker access or fabricated successful execution."""

from types import SimpleNamespace

import pytest

from scripts import eval4_code_lab as lab

IMAGE = "sha256:" + "a" * 64
CONTAINER = "b" * 64
MARKER = "c" * 32


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected subprocess")

    monkeypatch.setattr(lab.subprocess, "run", forbidden)
    monkeypatch.setattr(lab, "sys", SimpleNamespace(platform="win32", argv=[]))
    monkeypatch.delenv("DOCKER_HOST", raising=False)


@pytest.mark.parametrize("volumes", ["null", "{}"])
def test_pinned_local_image_accepts_absent_volumes(monkeypatch, volumes):
    calls = []

    def inspect(context, *args):
        calls.append((context, *args))
        if args[0] == "context":
            return "npipe:////./pipe/dockerDesktopLinuxEngine"
        return f"{IMAGE} {volumes}"

    monkeypatch.setattr(lab, "_docker", inspect)
    lab._preflight(IMAGE, "desktop-linux")
    assert len(calls) == 2
    assert all(call[0] == "desktop-linux" for call in calls)
    assert calls[1][-1] == "agenthub-worker:latest"
    assert '{{json (index .Config "Volumes")}}' in calls[1][-2]


@pytest.mark.parametrize("bad", ["latest", "agenthub-worker:latest", IMAGE + " ", "sha256:abc"])
def test_reject_mutable_or_malformed_image_before_inspection(bad):
    with pytest.raises(lab.LabError, match="IMMUTABLE_IMAGE_REQUIRED"):
        lab.run_lab(bad)


def test_no_remote_context_or_host(monkeypatch):
    with pytest.raises(lab.LabError, match="LOCAL_CONTEXT"):
        lab.run_lab(IMAGE, context="remote")
    monkeypatch.setenv("DOCKER_HOST", "")
    with pytest.raises(lab.LabError, match="DOCKER_HOST"):
        lab.run_lab(IMAGE)
    monkeypatch.delenv("DOCKER_HOST")
    monkeypatch.setattr(lab, "_docker", lambda *args: "tcp://example.invalid")
    with pytest.raises(lab.LabError, match="LOCAL_PIPE"):
        lab.run_lab(IMAGE)


@pytest.mark.parametrize("image", [IMAGE + ' {"/data":{}}', IMAGE + " []", "other null"])
def test_wrong_image_or_implicit_mount_rejected(monkeypatch, image):
    replies = iter(("npipe:////./pipe/docker_engine", image))
    monkeypatch.setattr(lab, "_docker", lambda *args: next(replies))
    with pytest.raises(lab.LabError, match="IMAGE_MISMATCH"):
        lab.run_lab(IMAGE)


def test_creation_has_only_pinned_interpreter_and_constrained_resources():
    assert tuple(lab._PATCHES) == ("correct", "unfixed", "regression", "test_only")
    for name in lab._PATCHES:
        args = lab._create_args(IMAGE, name, MARKER)
        assert args[-6:-1] == ("--entrypoint", "python", IMAGE, "-IBS", "-c")
        assert args[-1].startswith(lab._DRIVER)
        assert {
            "--network=none",
            "--read-only",
            "--user=65534:65534",
            "--cpus=0.5",
            "--memory=128m",
            "--memory-swap=128m",
            "--pids-limit=16",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--pull=never",
        } <= set(args)
        assert not any(arg.startswith(("--mount", "--volume", "-v", "--env")) for arg in args)


@pytest.mark.parametrize(
    "invalid",
    [
        {"workspace_id": ""},
        {"subject_id": "bad\n"},
        {"execution_ids": ("a",) * 4},
        {"execution_ids": ("one",)},
        {"task_ids": ("one", "two", "three")},
        {"task_ids": ("one", "two", "three", None)},
    ],
)
def test_bad_bindings_fail_before_any_docker_call(invalid):
    with pytest.raises(lab.LabError, match="INVALID_LAB_BINDING"):
        lab.run_lab(IMAGE, **invalid)


def test_identity_is_host_only_and_incomplete_output_cannot_create_receipt(monkeypatch):
    workspace, subject = "private-workspace", "private-subject"
    executions = tuple(f"private-execution-{i}" for i in range(4))
    tasks = tuple(f"private-task-{i}" for i in range(4))
    monkeypatch.setattr(lab, "_preflight", lambda *args: None)
    commands = []

    def incomplete(context, image_id, scenario, marker):
        commands.append(lab._create_args(image_id, scenario, marker))
        return "{}"

    monkeypatch.setattr(lab, "_execute", incomplete)
    with pytest.raises(lab.LabError, match="DRIVER_BINDING_MISMATCH"):
        lab.run_lab(
            IMAGE,
            workspace_id=workspace,
            subject_id=subject,
            execution_ids=executions,
            task_ids=tasks,
        )
    assert len(commands) == 1
    assert all(key not in repr(commands) for key in (workspace, subject, *executions, *tasks))


def test_timeout_removes_only_owned_full_container_id(monkeypatch):
    calls = []

    def docker(context, *args, **kwargs):
        calls.append(args)
        if args[1] == "create":
            return CONTAINER
        if args[1] == "inspect":
            return f"{CONTAINER} /ah-e4-{MARKER} {MARKER} {IMAGE} 0"
        if args[1] == "start":
            assert kwargs["timeout"] == 15
            raise lab.LabError("DOCKER_UNAVAILABLE_OR_TIMEOUT")
        assert args == ("container", "rm", "--force", CONTAINER)
        return CONTAINER

    monkeypatch.setattr(lab, "_docker", docker)
    with pytest.raises(lab.LabError, match="TIMEOUT"):
        lab._execute("default", IMAGE, "correct", MARKER)
    assert [args[1] for args in calls] == ["create", "inspect", "start", "inspect", "rm"]


def test_uncertain_create_never_removes_unverified_container(monkeypatch):
    calls = []

    def docker(context, *args):
        calls.append(args[1])
        if args[1] == "ls":
            assert f"label={lab._LABEL}={MARKER}" in args
            assert f"name=^/ah-e4-{MARKER}$" in args
            return CONTAINER
        assert args[1] == "inspect"
        return f"{CONTAINER} /other other {IMAGE} 0"

    monkeypatch.setattr(lab, "_docker", docker)
    with pytest.raises(lab.LabError, match="OWNERSHIP"):
        lab._cleanup("default", "", MARKER)
    assert calls == ["ls", "inspect"]


def test_invalid_cli_prints_only_counts(capsys):
    lab.sys.argv = ["lab", "invalid-value"]
    assert lab.main() == 2
    assert capsys.readouterr().out == '{"errors":1}\n'
