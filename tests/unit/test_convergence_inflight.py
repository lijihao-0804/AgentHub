"""DEV08: ASGI entry, irreversible transport handoff and send return are distinct."""

import asyncio
from contextlib import aclosing
from time import perf_counter
from types import SimpleNamespace
from uuid import uuid4

import pytest
from starlette.requests import Request
from starlette.websockets import WebSocket

from apps.api import voice_access
from apps.api.coach_revocation import revoke_subscribers
from apps.api.routes import voice
from packages.voice.contracts import VoiceError


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("gate", "expected"),
    [
        ("before", ["checked", "revoke", "release"]),
        ("blocked", ["enter1", "out1", "enter2", "revoke", "release", "cancel"]),
        ("sent", ["enter1", "out1", "enter2", "out2", "revoke", "release", "cancel"]),
        ("keep", ["enter1", "out1", "enter2", "release", "out2", "done"]),
    ],
)
async def test_local_revocation_same_tick_as_writable_transport(monkeypatch, gate, expected):
    """An already exported frame cannot be recalled even if its await is cancelled."""
    app = SimpleNamespace(state=SimpleNamespace())
    grant = SimpleNamespace(thread_id=uuid4())
    request = Request({"type": "http", "app": app})
    reached, writable = asyncio.Event(), asyncio.Event()
    events = []

    async def allow(*args):
        pass

    async def check_first(*args):
        if gate == "before":
            events.append("checked")
            reached.set()
            await writable.wait()

    monkeypatch.setattr(voice_access, "recheck_voice", allow)
    monkeypatch.setattr(voice, "recheck_voice", check_first)
    monkeypatch.setattr(voice, "recheck_delivery", allow)

    async def send(message):
        if message["type"] == "websocket.accept":
            return
        assert message["type"] == "websocket.send"
        if "text" in message:
            events.append("done")
            return
        if message["bytes"] == b"11":
            events.extend(("enter1", "out1"))
            return
        assert message["bytes"] == b"22"
        events.append("enter2")
        # Simulate two transports: blocked before writing vs waiting for
        # drain after a write. Only this fake knows when the bytes left.
        if gate == "sent":
            events.append("out2")
        reached.set()
        try:
            await writable.wait()
        except asyncio.CancelledError:
            events.append("cancel")
            raise
        if gate != "sent":
            events.append("out2")

    incoming = asyncio.Queue()
    incoming.put_nowait({"type": "websocket.connect"})
    ws = WebSocket({"type": "websocket", "app": app}, incoming.get, send)
    await ws.accept()
    async with (
        voice_access.watch_voice(ws, grant) as stop,
        aclosing(voice.Media(ws, grant, stop)) as media,
    ):
        media.committed = perf_counter()

        async def produce():
            await media.emit(b"11")
            await media.emit(b"22")
            await media.deliver_done("先核对两次记录。")

        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:

            async def signal():
                await reached.wait()
                # No yield between the after-commit signal and writability.
                if gate != "keep":
                    revoke_subscribers(request, grant.thread_id)
                    events.append("revoke")
                writable.set()
                events.append("release")

            tasks.create_task(signal())
            if gate == "keep":
                await media.guarded(produce())
            else:
                with pytest.raises(VoiceError) as exc:
                    await media.guarded(produce())
                assert exc.value.code == "revoked"
        assert events == expected
