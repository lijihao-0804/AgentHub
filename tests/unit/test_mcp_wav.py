"""Synthetic PCM audio through the SDK result, production adapter and run store."""

import base64
import io
import json
import math
import struct
import wave
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from mcp.types import AudioContent

from packages.agent_runtime.mcp_hooks import mcp_artifact_sink
from packages.agent_runtime.tool_artifacts import RunToolArtifacts
from packages.knowledge.blob_store import LocalBlobStore
from packages.mcp.client import (
    MCP_TOOL_RESULT_TOO_LARGE,
    MCP_TOOL_RESULT_UNSUPPORTED,
    McpCallStatus,
)
from tests.unit.test_mcp_responses import invoke

pytestmark = pytest.mark.asyncio


@pytest.fixture
def wav():
    stream = io.BytesIO()
    with wave.open(stream, "wb") as writer:
        writer.setparams((1, 2, 8000, 0, "NONE", ""))
        writer.writeframes(
            b"".join(
                struct.pack("<h", int(8000 * math.sin(math.tau * 440 * i / 8000)))
                for i in range(800)
            )
        )
    return stream.getvalue()


def audio(raw, mime="audio/wav"):
    return AudioContent.model_validate(
        {"type": "audio", "mimeType": mime, "data": base64.b64encode(raw).decode()}
    )


@pytest.mark.parametrize("mime", ["audio/wav", "audio/x-wav"])
async def test_pcm_artifact_roundtrip(tmp_path, wav, mime):
    reader = RunToolArtifacts(LocalBlobStore(tmp_path), uuid4(), uuid4())
    manifests = {}
    sink = mcp_artifact_sink(reader, name="echo", manifests=manifests)
    block = audio(wav, mime)
    outcome = await invoke([block], artifact_sink=sink)
    assert outcome.status is McpCallStatus.OK
    (descriptor,) = outcome.data["artifacts"]
    ref = descriptor["artifact_ref"]
    assert descriptor == {
        "artifact_ref": ref,
        "type": "audio",
        "index": 0,
        "encoding": "base64",
        "mime_type": "audio/wav",
        "size_bytes": len(wav),
    }
    assert block.data[:32] not in json.dumps([outcome.data, manifests])
    args = {"artifact_ref": ref, "limit": 256}
    other = RunToolArtifacts(reader.store, reader.workspace_id, uuid4())
    assert (await other.read(manifests, args, budget=4096))["error_code"] == "ARTIFACT_UNAVAILABLE"
    chunks = []
    for offset in range(0, len(block.data), 256):
        page = await reader.read(manifests, {**args, "offset": offset}, budget=4096)
        chunks.append(page["content"])
    restored = base64.b64decode("".join(chunks), validate=True)
    assert restored == wav
    with wave.open(io.BytesIO(restored)) as stream:
        assert (
            stream.getnchannels(),
            stream.getsampwidth(),
            stream.getframerate(),
            stream.getnframes(),
        ) == (1, 2, 8000, 800)


async def test_audio_rejected_before_staging(wav):
    sink = AsyncMock()
    for bad in (
        audio(wav, "audio/mpeg"),
        audio(wav, "image/png"),
        audio(b"bad"),
        audio(wav[:-1]),
        audio(wav).model_copy(update={"data": "!bad!"}),
    ):
        result = await invoke([audio(wav), bad], artifact_sink=sink)
        assert result.failure_code == MCP_TOOL_RESULT_UNSUPPORTED
    assert (await invoke([audio(wav)])).failure_code == MCP_TOOL_RESULT_UNSUPPORTED
    result = await invoke([audio(wav)] * 2, limit=3000, artifact_sink=sink)
    assert result.failure_code == MCP_TOOL_RESULT_TOO_LARGE
    sink.assert_not_awaited()
