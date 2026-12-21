"""D05: distinguish package-level edges from implementation imports at startup."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.architecture_dependencies import scan

ROOT = Path(__file__).resolve().parents[2]


def test_full_graph_keeps_application_and_contract_boundaries():
    graph = scan(ROOT)["full"]
    assert not graph["apps"].get("knowledge")
    assert not graph["apps"].get("core")
    assert not [edge for edge in graph["edges"] if edge.startswith("core > ")]
    assert "evaluation" not in graph["shortest_cycles"]
    for edge, allowed in {
        "model_gateway > observability": {"contracts", "noop", "timing"},
        "observability > model_gateway": {"contracts"},
        "memory > agent_runtime": {"memory_governance", "models"},
    }.items():
        target = edge.split(" > ")[1]
        paths = {f"packages.{target}.{name}" for name in allowed}
        unexpected = [site for site in graph["edges"].get(edge, ()) if site[2] not in paths]
        assert not unexpected, unexpected


_COLD = """
import importlib, json, sys
sys.path.insert(0, sys.argv[1])
module = importlib.import_module('packages.' + sys.argv[2])
for name in sys.argv[3:]:
    getattr(module, name)
print(json.dumps([m for m in sys.modules if m.startswith(('apps.', 'packages.')) or m == 'apps']))
"""


@pytest.mark.parametrize(
    ("entry", "exports", "peer", "allowed"),
    [
        ("core.auth.service", ["AuthService", "AuthenticationResult"], "control_plane", set()),
        ("core.config.settings", ["Settings"], "knowledge", set()),
        ("tools.contracts", ["ToolDefinition"], "agent_runtime", set()),
        ("knowledge.contracts", ["RetrievedEvidence"], "agent_runtime", set()),
        ("memory.contracts", ["MemorySelector", "MemoryWriteQueue"], "agent_runtime", set()),
        ("observability.contracts", ["TraceSink", "TraceSpan"], "model_gateway", set()),
        ("model_gateway.contracts", ["ModelMessage"], "observability", set()),
        (
            "model_gateway.gateway",
            ["ModelGatewayService"],
            "observability",
            {"", ".contracts", ".noop", ".timing"},
        ),
        *[
            (
                entry,
                [name],
                "agent_runtime",
                {
                    "",
                    ".context",
                    ".context.memory_governance",
                    ".memory_governance",
                },
            )
            for entry, name in [
                ("memory.store", "SqlAlchemyMemoryStore"),
                ("memory.rendering", "memory_entry"),
                ("agent_runtime.memory_governance", "filter_active_memories"),
            ]
        ],
    ],
)
def test_cold_exports(entry, exports, peer, allowed):
    output = subprocess.check_output(
        [sys.executable, "-I", "-B", "-c", _COLD, str(ROOT), entry, *exports], text=True
    )
    modules = set(json.loads(output))
    assert not {m for m in modules if m.split(".")[0] == "apps"}
    assert not {m for m in modules if m.startswith("packages.evaluation")}
    if entry.endswith(".contracts"):
        assert not modules.intersection(
            {
                "packages.model_gateway.gateway",
                "packages.memory.store",
                "packages.memory.service",
                "packages.tools.runtime",
                "packages.knowledge.service",
            }
        )
    prefix = f"packages.{peer}"
    assert {m for m in modules if m == prefix or m.startswith(prefix + ".")} <= {
        prefix + suffix for suffix in allowed
    }
    assert not modules.intersection(
        {
            "packages.agent_runtime.runtime_service",
            "packages.agent_runtime.runtime_graph",
            "packages.observability.safe",
            "packages.observability.metrics",
            "packages.observability.runs",
        }
    )


def test_memory_facade_reexports_the_same_governance_objects():
    from packages.agent_runtime import memory_governance as public
    from packages.agent_runtime.context import memory_governance as leaf
    from packages.memory import rendering, store

    assert store.ScopedMemoryRecord is rendering.ScopedMemoryRecord is leaf.ScopedMemoryRecord
    assert (
        store.filter_active_memories is public.filter_active_memories is leaf.filter_active_memories
    )
    assert rendering.format_enhanced_memory_notes is leaf.format_enhanced_memory_notes


@pytest.mark.asyncio
async def test_trace_failure_does_not_leak_content_or_retry_the_sink(caplog):
    from packages.model_gateway.gateway import _end_trace_span, _start_trace_span

    class BrokenSink:
        attempts = 0

        async def start_span(self, name, attributes):
            self.attempts += 1
            raise RuntimeError("synthetic-private-marker")

    sink = BrokenSink()
    span = await _start_trace_span(sink, "model.generate", {})
    await _end_trace_span(span, attributes={"attempt_count": 1})
    assert sink.attempts == 1
    assert "synthetic-private-marker" not in caplog.text
