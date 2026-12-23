"""Exercise the default gateway even when the CI environment has legacy SDKs."""

import os
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_default_gateway_dependency_boundary():
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    project = next(p for p in lock["package"] if p["name"] == "agenthub")
    legacy = {d["name"] for d in project["optional-dependencies"]["legacy-gateway"]}
    assert {"litellm", "openai"} <= legacy
    direct = {d["name"] for d in project["dependencies"]}
    assert {"httpcore", "httpx", "tiktoken"} <= direct
    # Include every locked platform variant and only the extras requested by each edge.
    pending = list(project["dependencies"])
    seen = set()
    while pending:
        edge = pending.pop()
        name, extras = edge["name"], tuple(edge.get("extra", ()))
        assert name not in {"litellm", "openai"}
        if (name, extras) in seen:
            continue
        seen.add((name, extras))
        for package in lock["package"]:
            if package["name"] == name:
                pending.extend(package.get("dependencies", ()))
                for extra in extras:
                    pending.extend(package.get("optional-dependencies", {}).get(extra, ()))


def test_gateway_import_without_provider_sdks():
    # A clean interpreter avoids false positives from pytest's sys.modules cache.
    probe = """
import sys

sys.path.insert(0, sys.argv[1])
attempts = []
class BlockSDK:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.partition('.')[0] in {'litellm', 'openai'}:
            attempts.append(fullname)
            raise ModuleNotFoundError(fullname, name=fullname)

sys.meta_path.insert(0, BlockSDK())
import packages.agent_runtime.context_budget
import packages.model_gateway.adapters.common.codec
import packages.model_gateway.adapters.common.transport
import packages.model_gateway.configured_route
import packages.model_gateway.gateway
from packages.model_gateway.adapters.openai_compatible.adapter import NativeProviderAdapter

assert not attempts, attempts
"""
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe, str(ROOT)],
        env={k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ},
        check=True,
        timeout=30,
    )
