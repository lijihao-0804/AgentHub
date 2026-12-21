"""Opt in with AGENTHUB_NODE_TEST=1. Only local cached Linux images are used."""

import asyncio
import io
import json
import os
import platform
import signal
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from uuid import UUID, uuid4

from packages.agent_runtime.graph.tool_artifacts import RunToolArtifacts
from packages.knowledge.blob_store import BlobStoreError, LocalBlobStore
from packages.tools.contracts import ToolResult

INVALID_KEYS = ["run/blob:alt", "run/file.", "run/file ", "run/CON.txt", "run//blob", "run/./blob"]
BODY = "合成😀" * 200
REVERSE_BODY = "反向🚀\n" * 200


async def _stage(reader, manifests, body=BODY):
    result = await reader.stage(
        name="rows",
        result=ToolResult.success(body),
        config={"threshold_bytes": 1},
        budget=1000,
        manifests=manifests,
    )
    return result["artifact_ref"]


async def _exercise(root, phase):
    store = LocalBlobStore(root)
    reverse = phase in {"reverse", "verify_reverse"}
    body = REVERSE_BODY if reverse else BODY
    reader = RunToolArtifacts(store, UUID(int=3 if reverse else 1), UUID(int=4 if reverse else 2))
    checkpoint = root / "manifest.json"
    if phase == "recover" and os.name == "posix":
        alias = root / "alias"
        alias.symlink_to(root / "tool-results", target_is_directory=True)
        sibling = root / "tool-results" / "sentinel"
        sibling.write_bytes(b"other")
        try:
            await store.delete("alias/sentinel")
        except BlobStoreError:
            pass
        else:
            raise AssertionError("namespace alias accepted")
        assert sibling.read_bytes() == b"other"
    if phase in {"publish", "reverse"}:
        manifests = {}
        await _stage(reader, manifests, body)
        checkpoint.write_text(json.dumps(manifests))
        return
    manifests = json.loads(checkpoint.read_text())
    (ref,) = manifests
    key = reader._key(manifests[ref]["digest"])
    path = root / key
    args = {"artifact_ref": ref, "limit": 10}

    async def read(target=reader):
        return await target.read(manifests, args, budget=1000)

    if phase == "kill":
        for invalid in INVALID_KEYS:
            try:
                store._path_for(invalid)
            except BlobStoreError:
                continue
            raise AssertionError("Nonportable key accepted")
        assert await reader.load(manifests[ref]) == BODY
        assert (await read())["content"] == BODY[:10]

        async def partial():
            yield b"x" * (2**20)
            assert any(p.stat().st_size for p in root.glob(".upload-*"))
            os.kill(os.getpid(), signal.SIGKILL)

        await store.put(key, partial())
        raise AssertionError
    assert (await read())["content"] == body[:10]
    assert await reader.load(manifests[ref]) == body
    if phase in {"verify", "verify_reverse"}:
        return
    if phase in {"recover", "repair"} and __name__ == "__main__":
        assert any(p.stat().st_size == 2**20 for p in root.glob(".upload-*"))
    for other in (
        RunToolArtifacts(store, uuid4(), reader.run_id),
        RunToolArtifacts(store, reader.workspace_id, uuid4()),
    ):
        await _stage(other, {})
        assert (await read(other))["error_code"] == "ARTIFACT_UNAVAILABLE"
    for damage in (b"x", b"x" * len(BODY.encode()), None):
        if damage is None:
            path.unlink()
        else:
            path.write_bytes(damage)
        assert (await read())["error_code"] == "ARTIFACT_UNAVAILABLE"
        assert await _stage(reader, manifests) == ref
        assert (await read()).get("content") == BODY[:10], "restaged reference still unreadable"


if __name__ == "__main__":
    print(platform.system(), platform.release(), sys.argv[1], flush=True)
    assert platform.system() == "Linux"
    asyncio.run(_exercise(Path("/data"), sys.argv[1]))
else:
    import pytest

    ROOT = Path(__file__).resolve().parents[2]
    ENDPOINT = (
        "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
    )
    DOCKER = ["docker", "-H", ENDPOINT]
    ENABLED = pytest.mark.skipif(
        os.getenv("AGENTHUB_NODE_TEST") != "1", reason="requires local Docker"
    )
    PYTHON = "/app/.venv/bin/python"

    # Explicit leaf modules keep the payload independent of pytest collection.
    SOURCES = """
    agent_runtime/context_allocation agent_runtime/context_budget agent_runtime/context_policy
    agent_runtime/evidence_registry agent_runtime/frozen agent_runtime/graph/tool_artifacts
    agent_runtime/graph/tool_offload agent_runtime/rag_evidence agent_runtime/runtime_config
    core/errors/exceptions core/execution_context/models core/network_address
    core/text/terms core/text/__init__
    knowledge/blob_store knowledge/contracts knowledge/evidence_plan knowledge/evidence_records
    memory/contracts memory/selection_policy
    model_gateway/capabilities model_gateway/context_metadata
    model_gateway/contracts model_gateway/egress model_gateway/errors tools/contracts
    """.split()

    @pytest.fixture
    def probe():
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as archive:
            archive.add(__file__, arcname="probe.py")
            for name in SOURCES:
                source = f"packages/{name}.py"
                archive.add(ROOT / source, arcname=source, recursive=False)
        bootstrap = """
import sys, tarfile, runpy
tarfile.open(fileobj=sys.stdin.buffer, mode="r|").extractall(filter="data")
runpy.run_path("probe.py", run_name="__main__")
"""

        def run(command, phase):
            result = subprocess.run(
                [*DOCKER, *command, "-c", bootstrap, phase], input=stream.getvalue()
            )
            print(phase, result.returncode)
            assert result.returncode == (137 if phase == "kill" else 0)

        return run

    @pytest.mark.asyncio
    async def test_restage_after_storage_loss(tmp_path):
        await _exercise(tmp_path, "publish")
        await _exercise(tmp_path, "recover")

    @pytest.mark.parametrize("key", INVALID_KEYS)
    def test_portable_blob_namespace(tmp_path, key):
        with pytest.raises(BlobStoreError, match="BLOB_KEY_INVALID"):
            LocalBlobStore(tmp_path)._path_for(key)

    @ENABLED
    def test_linux_node_loss(probe):
        volume = "host-test-" + uuid4().hex
        subprocess.run([*DOCKER, "volume", "create", volume], check=True)
        try:
            for phase in ("publish", "kill", "recover"):
                probe(
                    [
                        "run",
                        "--pull",
                        "never",
                        "--network",
                        "none",
                        "--init",
                        "--rm",
                        "-i",
                        "-w",
                        "/probe",
                        "-v",
                        volume + ":/data",
                        "--entrypoint",
                        PYTHON,
                        "agenthub-api:latest",
                    ],
                    phase,
                )
        finally:
            subprocess.run([*DOCKER, "volume", "rm", volume], check=True)

    @ENABLED
    @pytest.mark.skipif(os.name != "nt", reason="requires Windows and Docker Desktop Linux")
    def test_windows_linux_shared_directory(probe):
        # Bind once while empty. Each exec starts a new Linux process.
        print(platform.system(), platform.version(), flush=True)
        with tempfile.TemporaryDirectory(prefix="agenthub-node-") as folder:
            root = Path(folder)
            assert not any(root.iterdir())
            cid = subprocess.check_output(
                [
                    *DOCKER,
                    "run",
                    "--pull",
                    "never",
                    "--network",
                    "none",
                    "--init",
                    "-d",
                    "-w",
                    "/probe",
                    "--mount",
                    f"type=bind,source={root},target=/data",
                    "--entrypoint",
                    PYTHON,
                    "agenthub-api:latest",
                    "-c",
                    "import time; time.sleep(180)",
                ],
                text=True,
            ).strip()
            try:
                worker = ["exec", "-i", cid, PYTHON]
                asyncio.run(_exercise(root, "publish"))
                probe(worker, "kill")
                asyncio.run(_exercise(root, "verify"))
                probe(worker, "repair")
                asyncio.run(_exercise(root, "verify"))
                probe(worker, "reverse")
                asyncio.run(_exercise(root, "verify_reverse"))
            finally:
                subprocess.run([*DOCKER, "rm", "-fv", cid], check=True)
