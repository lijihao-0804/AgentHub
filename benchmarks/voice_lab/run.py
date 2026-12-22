"""Operator CLI for an isolated synthetic benchmark. One grant per utterance/variant."""

import argparse
import asyncio
import hashlib
import io
import json
import os
import random
import re
import secrets
import shlex
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import policy
from .provider import Beijing

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / ".review-local" / "voice-hybrid31"
LAB = Path(__file__).resolve().parent
ARM = "ABC"
MAX_SLOTS = 68
VALIDATION = (
    "fd1b98809c504489c585d2060bb84b6d6f94849dcabb33b62a4581bb02eac73e",
    "296633141303ccc1d32646f175a2bf0582401a7c4fc6647872e8a7245e43dc2d",
)
RATES = {
    "omni_per_million": [3.3, 27, 20, 107],
    "asr_s": 0.00033,
    "tts_character": 0.0001,
    "expert_peak_per_million": [2, 8],
    "listen_s": 0.00022,
}
RUBRIC = (
    "Blind judge: use independent ASR only, require all key facts and no contradiction; "
    "report speech intent as behavioral, apply explicit tech transfer separately. "
    "Score expert drafts independently. Check speech for omissions and added/wrong facts. "
    "Provider or playback failure = fail. No selective reruns; unique input per case across arms."
)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def dump(path, data):
    with path.open("x", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())


def lease(ttl):
    allowed = {"AGENTHUB_RAG_BASE_URL", "AGENTHUB_RAG_API_KEY"}
    cfg = {
        k: v.strip().strip("'\"")
        for k, _, v in (
            s.partition("=") for s in (ROOT / ".env").read_text(encoding="utf-8-sig").splitlines()
        )
        if k in allowed
    }
    host = urlsplit(cfg["AGENTHUB_RAG_BASE_URL"]).hostname
    if not re.fullmatch(r"ws-[a-z0-9]+\.cn-beijing\.maas\.aliyuncs\.com", host or ""):
        raise ValueError("Beijing only")
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=12) as client:
        r = client.post(
            f"https://{host}/api/v1/tokens?expire_in_seconds={ttl}",
            headers={"Authorization": "Bearer " + cfg.pop("AGENTHUB_RAG_API_KEY")},
        )
    if r.status_code != 200 or not r.json().get("token", "").startswith("st-"):
        raise RuntimeError("lease unavailable")
    return host, r.json()["token"]


def bundle(site):
    # Package only the context policy's Python import closure, lab and IF media/public data.
    files = {}
    for name, module in tuple(sys.modules.items()):
        if name == "packages" or name.startswith("packages."):
            path = Path(module.__file__).resolve()
            rel = path.relative_to(ROOT).as_posix()
            if not rel.startswith("packages/") or path.suffix != ".py":
                raise ValueError("source allowlist")
            files[rel] = path.read_bytes()
    for name in ("__init__", "service", "provider", "policy", "runtime"):
        files["benchmarks/voice_lab/" + name + ".py"] = (LAB / (name + ".py")).read_bytes()
    files["benchmarks/__init__.py"] = b""
    for name in ("hybrid_relay.py", "public_cards.py"):
        files[name] = (site / name).read_bytes()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name)
            z.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
    return out.getvalue()


def launch(deploy, blob, grants, ttl):
    name = "if-ah-voice-" + secrets.token_hex(5)
    archive = f"/run/{name}/source.zip"
    bootstrap = (
        f"import sys,pathlib,runpy;f=pathlib.Path({archive!r});"
        f"f.write_bytes(sys.stdin.buffer.read({len(blob)}));sys.path.insert(0,str(f));"
        "runpy.run_module('benchmarks.voice_lab.service',run_name='__main__')"
    )
    args = ["systemd-run", "--pipe", "--wait", "--quiet", "--collect", "--unit=" + name]
    for value in (
        "DynamicUser=yes",
        "RuntimeDirectory=" + name,
        "RuntimeDirectoryMode=0700",
        f"RuntimeMaxSec={ttl}",
        "TimeoutStopSec=3",
        "PrivateTmp=yes",
        "NoNewPrivileges=yes",
        "ProtectHome=yes",
        "ProtectSystem=strict",
        "InaccessiblePaths=-/opt/interview-forge/data -/srv/interview-forge-private "
        "-/etc/if-agenthub-hint",
        "MemoryMax=256M",
        "UMask=0077",
        "LimitCORE=0",
    ):
        args += ["-p", value]
    args += ["/opt/interview-forge/.venv/bin/python", "-IBu", "-c", bootstrap]
    host, token = lease(ttl + 15)
    payload = json.dumps(
        dict(host=host, lease=token, grants=grants), separators=(",", ":")
    ).encode()
    print(name, "starting", flush=True)
    proc = subprocess.Popen(
        deploy.ssh("direct") + [deploy.HOST, shlex.join(args)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=deploy.safe_env(),
    )
    try:
        proc.stdin.write(blob + payload + b"\n")
        proc.stdin.flush()
        if proc.stdout.readline().strip() != b"READY":
            raise RuntimeError("VPS service unavailable")
        return proc
    except BaseException:
        proc.stdin.close()
        proc.wait(timeout=10)
        raise


def reserve(size):
    # 0.60 CNY reserved per hard-capped generation. Never refund partial or cancelled calls.
    ledger = OUT / "slots"
    ledger.mkdir(exist_ok=True)
    for _ in range(size):
        for i in range(MAX_SLOTS):
            try:
                dump(ledger / f"{i:02}.json", {"at": time.time(), "yuan": 0.60})
                break
            except FileExistsError:
                continue
        else:
            raise RuntimeError("hard lab ceiling reached")


def revision(root):
    return subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()


async def compare(opts, site, client, deploy):
    hold = opts.mode in ("holdout", "validation")
    validation = opts.mode == "validation"
    out = OUT / opts.tag
    out.mkdir(parents=True, exist_ok=False)
    base = site.parents[1] / "output" / "voice-lab"
    inputs = base / "inputs"
    q_sha, key_sha = client.Q_SHA, client.KEY_SHA
    ids = ["detail"]
    probes = {"f01": "B", "f02": "C", "f03": "C"} if opts.mode == "probes" else {}
    if probes:
        ids = list(probes)
        inputs = base / "repairs" / "inputs"
    if hold:
        private = base / ("holdout32" if validation else "holdout31")
        if validation:
            q_sha, key_sha = VALIDATION
        for file, sha in (("questions.json", q_sha), ("key.json", key_sha)):
            if digest((private / file).read_bytes()) != sha:
                raise RuntimeError("dataset drift")
        inputs = private / "inputs"
        ids = (
            [f"s{i:02}" for i in range(1, 8)] if validation else [f"h{i:02}" for i in range(1, 11)]
        )
    frames = {i: client.clip(inputs / (i + ".wav")) for i in ids}
    subjects = [secrets.token_urlsafe(32) for _ in range(2)]
    plan = []
    grants = {}
    rng = random.Random(3107)
    for i, q in enumerate(ids):
        arms = list(ARM if hold else probes.get(q, opts.arms))
        rng.shuffle(arms)
        for arm in arms:
            ticket = secrets.token_urlsafe(32)
            subject = subjects[i % 2]
            grants[ticket] = dict(subject=subject, arm=arm, frames=[digest(b) for b in frames[q]])
            plan.append((q, arm, ticket, subject))
    blob = bundle(site)
    manifest = dict(
        build=revision(ROOT),
        site=revision(site),
        runtime=digest(blob),
        operator=digest(Path(__file__).read_bytes()),
        client=digest((site / "hybrid_client.py").read_bytes()),
        knowledge=digest((site / "public_cards.py").read_bytes()),
        pricing=RATES,
        evaluator=RUBRIC,
        dataset=q_sha if hold else "dev",
        key=key_sha if hold else None,
        paired_concurrency=1 if validation or probes else 3,
        models=[policy.OMNI, policy.EXPERT, policy.ASR, policy.TTS, policy.VOICE],
        started=time.time(),
        pcm={q: digest(b"".join(frames[q])) for q in ids},
        order=[q + a for q, a, _, _ in plan],
    )
    dump(out / "manifest.json", manifest)
    reserve(len(plan))
    if hold:
        dump(OUT / ("exposure-" + q_sha + ".json"), manifest)
    proc = launch(deploy, blob, grants, 640 if hold else 195)
    try:
        await client.deny(19588, subjects[1], plan[0][2])
        await client.deny(19588, subjects[0], plan[0][2], True)
        print("foreign subject/origin denied", flush=True)

        async def item(q, arm, ticket, subject):
            dest = out / (q + arm if hold or probes else arm)
            interrupt = client.clip(base / "inputs" / "barge.wav") if opts.mode == "barge" else None
            try:
                async with asyncio.timeout(70):
                    result = await client.run(19588, subject, ticket, frames[q], dest, interrupt)
            except Exception as exc:
                result = {"status": type(exc).__name__}
            dump(dest.with_suffix(".json"), result)
            print(
                dest.name,
                result["status"],
                result.get("route", "-") if not hold else "",
                result.get("sound_ms"),
                result.get("mute_ack_ms"),
                flush=True,
            )
            await client.deny(19588, subject, ticket)

        width = manifest["paired_concurrency"]
        for i in range(0, len(plan), width):
            await asyncio.gather(*(item(*e) for e in plan[i : i + width]))
        print("used tickets denied", flush=True)
    finally:
        proc.stdin.close()
        code = proc.wait(timeout=12)
        print("VPS exit", code, flush=True)
        if code:
            raise RuntimeError("check unit")


def listen(out):
    paths = sorted(out.glob("*.wav"))
    if not paths or len(paths) > 30:
        raise ValueError("no recordings or too many")
    manifest = json.loads((out / "manifest.json").read_text())
    if (
        manifest["dataset"] != "dev"
        and not (OUT / ("exposure-" + manifest["dataset"] + ".json")).exists()
    ):
        raise RuntimeError("missing exposure")
    reserve(1)
    adapter = Beijing(*lease(380))
    for path in paths:
        receipt = path.with_suffix(".listen.json")
        dump(path.with_suffix(".listening"), {"sha": digest(path.read_bytes()), "at": time.time()})
        data = adapter.listen(path.read_bytes())
        dump(receipt, data)
        print(path.stem, len(data["text"]), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("site", type=Path)
    parser.add_argument(
        "mode", choices=("dev", "barge", "holdout", "validation", "listen", "probes")
    )
    parser.add_argument("tag")
    parser.add_argument("--arms", default="ABC", choices=("ABC", "A", "B", "C"))
    opts = parser.parse_args()
    if not re.fullmatch("[a-zA-Z0-9_-]{1,32}", opts.tag):
        parser.error("bad tag")
    if opts.mode == "listen":
        return listen(OUT / opts.tag)
    site = opts.site.resolve() / "tools" / "voice_lab"
    sys.path.insert(0, str(site))
    import deploy
    import hybrid_client

    asyncio.run(compare(opts, site, hybrid_client, deploy))


if __name__ == "__main__":
    main()
