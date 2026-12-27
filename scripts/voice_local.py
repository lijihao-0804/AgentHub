"""Disposable Windows Coach/voice lab. No existing database or dotenv inputs.

Use .venv/Scripts/python.exe -IB scripts/voice_local.py --port 18184.
--check runs the real socket smoke test then exits. --check-http needs no
voice implementation and leaves voice disabled. For local synthetic Coach QA,
--collab rehearses a five-turn retry, --collab-continuation a four-turn
split answer and --collab-materials a signed brief and spoken correction.
--collab-github uses synthetic code, commit and PR summaries without GitHub access.
PostgreSQL 16 binaries:
@embedded-postgres/windows-x64 16.16.0-beta.19 unpacked below LIVE/pg.
Session lifecycle inspired by https://github.com/dbfixtures/pytest-postgresql
and event assertions by https://docs.livekit.io/testing/unit-tests/.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import multiprocessing as mp
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
LIVE = ROOT / ".review-local" / "voice-live"
BIN = LIVE / "pg/package/native/bin"
HOST = "127.0.0.1"
CONNECTION = LIVE / "connection.json"


def run(*args):
    subprocess.run(
        args,
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=80,
    )


def free_port():
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def restrict(path):
    # Keep sandbox capability ACEs, remove shared read/write grants.
    run(
        "icacls",
        path,
        "/inheritance:d",
        "/remove:g",
        "*S-1-5-11",
        "*S-1-5-32-545",
        "*S-1-1-0",
        "/grant:r",
        os.environ["USERNAME"] + ":(OI)(CI)F",
    )


@contextmanager
def postgres(folder):
    data = folder / "db"
    pw = folder / "password"
    password = secrets.token_hex(32)
    pw.write_text(password + "\n", encoding="ascii")
    run(
        BIN / "initdb.exe",
        "-D",
        data,
        "-U",
        "voice",
        "--auth=scram-sha-256",
        "--encoding=UTF8",
        "--locale=C",
        f"--pwfile={pw}",
    )
    pw.unlink()
    port = free_port()
    ctl = (BIN / "pg_ctl.exe", "-D", data, "-w", "-t", "30")
    try:
        run(*ctl, "-l", folder / "postgres.log", "-o", f"-h {HOST} -p {port}", "start")
        os.environ["AGENTHUB_DATABASE_URL"] = (
            f"postgresql+asyncpg://voice:{password}@{HOST}:{port}/postgres"
        )
        yield port
    finally:
        if (data / "postmaster.pid").exists():
            run(*ctl, "stop", "-m", "fast")


def migrate():
    from alembic import command
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(cfg, "head")


async def seed():
    from packages.agent_runtime.publish import AgentPublishService
    from packages.control_plane.models import Organization, OrganizationMembership, User, Workspace
    from packages.control_plane.services import TenantService
    from packages.core.auth.security import PasswordService
    from packages.core.config.settings import get_settings
    from packages.core.database import create_database
    from packages.core.execution_context.models import PrincipalContext
    from packages.model_gateway.models import ModelProfile, ProviderCredential
    from scripts.coach_publish import COACH_RUNTIME_CONFIG, COACH_SYSTEM_PROMPT

    settings = get_settings()
    engine, factory = create_database(settings.database_url)
    try:
        async with factory() as session:

            async def add(row):
                session.add(row)
                await session.flush()
                return row.id

            email = f"voice-{uuid4().hex}@example.test"
            password = secrets.token_urlsafe(32)
            actor = await add(
                User(
                    email=email,
                    normalized_email=email,
                    password_hash=PasswordService().hash(password),
                )
            )
            org = await add(Organization(name="Voice local", created_by=actor))
            session.add(OrganizationMembership(organization_id=org, user_id=actor, role="OWNER"))
            workspace = await add(Workspace(organization_id=org, name="Voice local"))
            cred = await add(
                ProviderCredential(
                    workspace_id=workspace,
                    provider="fake",
                    name="local",
                    secret=secrets.token_hex(16),
                )
            )
            profile = await add(
                ModelProfile(
                    workspace_id=workspace,
                    provider_credential_id=cred,
                    model="voice-fake",
                    temperature=0.1,
                    max_tokens=3072,
                    timeout_seconds=5,
                    capabilities={"tool_calling": True, "max_context_tokens": 32768},
                )
            )
            access = await TenantService().get_workspace_access(
                session,
                principal=PrincipalContext(
                    user_id=str(actor), request_id=str(uuid4()), trace_id=str(uuid4())
                ),
                workspace_id=workspace,
            )
            publisher = AgentPublishService(settings=settings)
            agent = await publisher.create_draft(
                session,
                access.context,
                name="Local Voice",
                system_prompt=COACH_SYSTEM_PROMPT,
                model_profile_id=profile,
                model_retry_policy={"max_attempts": 1},
                runtime_config=COACH_RUNTIME_CONFIG,
            )
            version = await publisher.publish(session, access.context, agent.id)
            await session.commit()
            return dict(
                actor_id=str(actor),
                workspace_id=str(workspace),
                agent_id=str(agent.id),
                version_id=str(version.id),
                spec_hash=version.resolved_spec_hash,
                admin_email=email,
                admin_password=password,
            )
    finally:
        await engine.dispose()


def only_db(port):
    def audit(event, args):
        if event == "socket.connect" and args[1] != (HOST, port):
            raise PermissionError("Non-lab connection blocked")

    sys.addaudithook(audit)


def serve(port, pg_port, coach, voice, ready, done, collab=None):
    signal.signal(signal.SIGINT, signal.SIG_IGN)

    if coach:
        os.environ.update(
            {
                (
                    "AGENTHUB_VOICE_SOURCE_KEY"
                    if k == "voice_source_key"
                    else "AGENTHUB_COACH_" + k.upper()
                ): v
                for k, v in coach.items()
            }
        )
    if voice:
        os.environ["AGENTHUB_VOICE_ENABLED"] = "1"
        # Local synthetic usage must not block interruption and recovery tests.
        os.environ["AGENTHUB_VOICE_DAILY_CNY"] = "50"
        os.environ["AGENTHUB_VOICE_SUBJECT_DAILY_CNY"] = "20"
    import uvicorn

    from apps.api.app import create_app

    app = create_app()
    if voice:
        from tests.voice_fake import FakeProvider

        app.state.voice_provider_factory = FakeProvider
        if collab:
            from tests.voice_collab_fake import install

            install(app, scenario=collab)

    async def start():
        only_db(pg_port)
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=HOST,
                port=port,
                proxy_headers=False,
                access_log=False,
                log_level="error",
                timeout_graceful_shutdown=4,
            )
        )
        task = asyncio.create_task(server.serve())
        while not task.done():
            if done.is_set() or not mp.parent_process().is_alive():
                server.should_exit = True
            if server.started:
                ready.set()
            await asyncio.sleep(0.1)
        await task

    asyncio.run(start())


def check(ok, label):
    if not ok:
        raise RuntimeError(label)


def smoke(info, voice):
    import httpx

    with httpx.Client(trust_env=False, timeout=8) as client:
        panel = info["control_url"] + "/api/v1"
        login = client.post(
            panel + "/auth/login",
            json={"email": info["admin_email"], "password": info["admin_password"]},
        )
        check(login.status_code == 200, "login")
        workspace = client.get(
            panel + "/workspaces/" + info["workspace_id"],
            headers={"Authorization": "Bearer " + login.json()["access_token"]},
        )
        check(workspace.status_code == 200, "admin workspace")
    with httpx.Client(trust_env=False, timeout=8) as client:
        path = "/api/v1/coach/conversations/" + str(uuid4())
        url = info["base_url"] + path
        headers = {"Authorization": "Bearer " + info["token"], "X-Coach-Subject": str(uuid4())}
        other = {**headers, "X-Coach-Subject": str(uuid4())}
        check(client.put(url).status_code == 401, "anonymous")
        first = client.put(url, headers=headers)
        check(first.status_code == 200, "bind")
        check(client.put(url, headers=headers).json() == first.json(), "rebind")
        check(client.delete(url, headers=other).status_code == 404, "other subject")
        if voice:
            voice_check(info, path, headers, other, client)
            auth = {"Authorization": "Bearer " + login.json()["access_token"]}
            suffix = f"/api/v1/workspaces/{info['workspace_id']}/evaluations/voice"
            report = info["control_url"] + suffix
            check(client.get(report).status_code == 401, "anonymous metrics")
            check(
                client.get(info["base_url"] + suffix, headers=auth).status_code == 404,
                "control API exposed through Coach",
            )
            response = client.get(report, headers=auth)
            check(
                response.status_code == 200 and "no-store" in response.headers["cache-control"],
                "private report",
            )
            check(
                response.json()["statuses"] == {"SUCCEEDED": 1, "CANCELLED": 1},
                "control API settlements",
            )
            (cohort,) = response.json()["cohorts"]
            check(cohort["total"] == 2 and cohort["first_n"] == 1, "grouped audio coverage")
            check(cohort["gate"] == "insufficient", "sparse evidence")
            profile = cohort["profile_hash"]
            check(
                client.get(report + "?profile_hash=" + profile, headers=auth).json()["total"] == 2,
                "voice profile filter",
            )
            check(
                all(
                    name not in response.text
                    for name in ("transcript", "subject_id", "conversation_id", "thread_id", "死锁")
                ),
                "private receipt",
            )
            check(
                client.get(report + "?interview_mode=answer", headers=auth).json()["total"] == 1,
                "knowledge filter",
            )
            check(
                client.get(report + "?interview_mode=project", headers=auth).json()["total"] == 0,
                "project filter",
            )
        check(client.delete(url, headers=headers).status_code == 204, "delete")
        check(client.put(url, headers=headers).status_code == 404, "revoked")


def voice_check(info, path, headers, other, client):
    from time import perf_counter

    from websockets.exceptions import InvalidStatus
    from websockets.sync.client import connect

    def open_socket(identity, key):
        return connect(
            info["ws_url"] + path + "/voice",
            proxy=None,
            additional_headers={**identity, "X-Voice-Request": key},
            open_timeout=8,
            close_timeout=3,
        )

    def denied(identity, key):
        try:
            with open_socket(identity, key):
                raise RuntimeError("unexpected WS admission")
        except InvalidStatus as exc:
            check(exc.response.status_code == 403, "WS denial status")

    key = uuid4().hex
    denied(other, uuid4().hex)
    with open_socket(headers, key) as ws:
        check(
            json.loads(ws.recv(timeout=8))
            == {"type": "ready", "input_rate": 16000, "output_rate": 24000},
            "ready",
        )
        ws.send(bytes(3200))
        start = perf_counter()
        ws.send('{"type":"commit"}')
        first = None
        heard = answer = ""
        for _ in range(200):
            item = ws.recv(timeout=8)
            if isinstance(item, bytes):
                if first is None and any(item):
                    first = round((perf_counter() - start) * 1000)
                    ws.send(json.dumps({"type": "playback", "first_sound_ms": first}))
                continue
            event = json.loads(item)
            if event["type"] == "transcript":
                heard = event["text"]
            elif event["type"] == "answer":
                answer = event["text"]
            elif event["type"] == "done":
                check(
                    heard
                    and answer
                    and answer == event["text"]
                    and event["intent"] == "tech"
                    and first is not None,
                    "voice result",
                )
                print("Synthetic first nonzero PCM (ms):", first, flush=True)
                break
            else:
                raise RuntimeError("unexpected media event")
        else:
            raise RuntimeError("no terminal event")
    denied(headers, key)
    with open_socket(headers, uuid4().hex) as ws:
        check(json.loads(ws.recv(timeout=8))["type"] == "ready", "second ready")
        check(client.delete(info["base_url"] + path, headers=headers).status_code == 204, "revoke")
        check(json.loads(ws.recv(timeout=8))["type"] == "error", "active revocation")
    denied(headers, uuid4().hex)
    import psycopg

    with psycopg.connect(os.environ["AGENTHUB_DATABASE_URL"].replace("+asyncpg", "")) as db:
        rows = db.execute(
            "SELECT status,metrics,agent_version_id FROM voice_turns ORDER BY created_at"
        ).fetchall()
        check([r[0] for r in rows] == ["SUCCEEDED", "CANCELLED"], "settlement")
        metrics = rows[0][1]
        check(
            str(rows[0][2]) == info["version_id"]
            and metrics["expert_called"]
            and metrics["output_bytes"] > 0
            and metrics["first_sound_ms"] == first,
            "voice metrics",
        )


def _lab_endpoints(args, seeded):
    info = dict(
        seeded,
        token=secrets.token_urlsafe(36),
        base_url=f"http://{HOST}:{args.port}",
        ws_url=f"ws://{HOST}:{args.port}",
        control_url=f"http://{HOST}:18185",
    )
    coach = {
        k: v
        for k, v in info.items()
        if k in ("actor_id", "workspace_id", "agent_id", "version_id", "spec_hash", "token")
    }
    if args.collab in ("github", "materials"):
        # Exercise the actual key split. The server and this one disposable client
        # share the two proofs, never the control listener or a real credential.
        signing = {
            "learning_key": secrets.token_urlsafe(36),
            "voice_source_key": secrets.token_urlsafe(36),
        }
        coach.update(signing)
        info.update(signing)
    targets = [(args.port, coach)]
    if args.collab == "github":
        # The repository lab only exercises the site-authorized Coach API.
        # No management listener, login data or GitHub credentials.
        info = {**coach, "base_url": info["base_url"], "ws_url": info["ws_url"]}
    else:
        targets.insert(0, (18185, {}))
    return info, targets


def launch(args, pg_port):
    import logging

    logging.disable(logging.INFO)
    migrate()
    from packages.agent_runtime.adapters.langgraph import configure_windows_asyncio_policy

    configure_windows_asyncio_policy()
    info, targets = _lab_endpoints(args, asyncio.run(seed()))
    done = mp.Event()
    children = []
    published = False
    try:
        for port, auth in targets:
            ready = mp.Event()
            p = mp.Process(
                target=serve,
                args=(
                    port,
                    pg_port,
                    auth,
                    bool(auth) and not args.check_http,
                    ready,
                    done,
                    args.collab,
                ),
            )
            p.start()
            children.append((p, ready))
        for process, ready in children:
            for _ in range(600):
                if ready.wait(0.1):
                    break
                check(process.is_alive(), "startup")
            check(ready.is_set(), "startup timeout")
        if args.collab != "github":
            smoke(info, args.check)
        if args.collab:
            from tests.voice_collab_fake import check_collaboration

            check_collaboration(info, scenario=args.collab)
            print(f"Synthetic Coach GET and {args.collab} passed", flush=True)
        if args.collab != "github":
            print(
                "HTTP, control and WS passed" if args.check else "HTTP and control passed",
                flush=True,
            )
        if args.check or args.check_http:
            return
        tmp = Path.cwd() / "connection.json"
        tmp.write_text(json.dumps(info, indent=2), encoding="utf-8")
        tmp.rename(CONNECTION)
        published = True
        print("Ready on loopback. Ctrl+C to stop.", flush=True)
        deadline = time.monotonic() + 1800 if args.collab else None
        while not done.wait(0.5):
            if not CONNECTION.exists() or (deadline and time.monotonic() >= deadline):
                break
            check(all(p.is_alive() for p, _ in children), "server exited")
    finally:
        done.set()
        if published:
            CONNECTION.unlink(missing_ok=True)
        for p, _ in children:
            p.join(10)
            if p.is_alive():
                p.terminate()
                p.join()


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18184)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true")
    group.add_argument("--check-http", action="store_true")
    group.add_argument("--collab", action="store_const", const="retry")
    group.add_argument(
        "--collab-continuation", dest="collab", action="store_const", const="continuation"
    )
    group.add_argument("--collab-materials", dest="collab", action="store_const", const="materials")
    group.add_argument("--collab-github", dest="collab", action="store_const", const="github")
    return parser


def main():
    parser = _parser()
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535 or args.port == 18185:
        parser.error("Invalid Coach port")
    if CONNECTION.exists():
        parser.error("Existing connection file. Refusing to overwrite.")
    if not args.check_http and not (ROOT / "tests/voice_fake.py").is_file():
        parser.error("tests/voice_fake.py required")
    sys.path.insert(0, str(ROOT))
    sys.dont_write_bytecode = True
    keep = {
        k: os.environ[k]
        for k in (
            "SystemRoot",
            "WINDIR",
            "USERNAME",
            "COMSPEC",
            "SYSTEMDRIVE",
            "NUMBER_OF_PROCESSORS",
        )
        if k in os.environ
    }
    os.environ.clear()
    os.environ.update(
        keep,
        PATH=str(Path(keep["SystemRoot"]) / "System32"),
        AGENTHUB_LOG_LEVEL="ERROR",
        AGENTHUB_AUTH_JWT_SECRET=secrets.token_hex(32),
        AGENTHUB_CREDENTIAL_MASTER_KEY=secrets.token_hex(32),
    )
    folder = Path(tempfile.mkdtemp(dir=LIVE, prefix="session-"))
    restrict(folder)
    os.environ.update(TMP=str(folder), TEMP=str(folder))
    os.chdir(folder)
    try:
        with postgres(folder) as pg_port:
            launch(args, pg_port)
    finally:
        os.chdir(ROOT)
        if not (folder / "db/postmaster.pid").exists() and folder.resolve().parent == LIVE:
            shutil.rmtree(folder)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
