"""Runtime package boundaries and pre-move checkpoint compatibility."""

import ast
import base64
import subprocess
import sys
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from packages.agent_runtime.adapters.langgraph.checkpoint import _CHECKPOINT_MSGPACK_ALLOWLIST
from packages.agent_runtime.deepseek_v41_counter import DeepseekV41TextCounter
from packages.agent_runtime.frozen import (
    SUMMARY_NON_THINKING_MODEL,
    SUMMARY_NON_THINKING_PROVIDER,
    FrozenAgentSpec,
)
from packages.agent_runtime.local_summary_experiment import (
    LocalSummaryExperimentPermit,
    LocalSummaryExperimentScopeError,
)
from packages.model_gateway.contracts import ModelMessage, ResolvedModelExecutionPlan

_ROOT = Path(__file__).resolve().parents[2]
_MOVED = {
    "graph": ("execution_lease", "queue", "tool_artifacts", "tool_offload"),
    "domain_hooks": (
        "paper_quotes",
        "paper_sentences",
        "support_facts",
        "support_pilot_budget",
        "domain_prompts",
    ),
    "context": (
        "context_calibration",
        "history_planner",
        "history_runtime",
        "history_transcript",
        "kv_prefix",
        "memory_governance",
        "micro_compact",
        "status_bar",
    ),
    "summary": (
        "summary_state",
        "summary_prompt",
        "summary_source",
        "summary_validation",
        "summary_prewarm",
        "summary_contracts",
        "local_summary_experiment",
    ),
    "streaming": ("event_store", "event_wakeup", "sse", "stream_hub"),
}


@pytest.mark.parametrize(
    ("group", "legacy"),
    [(group, name) for group, names in _MOVED.items() for name in names],
)
def test_flat_import_is_an_explicit_facade_for_the_same_objects(group, legacy):
    root = "packages.agent_runtime"
    leaf = "experiment_permit" if legacy == "local_summary_experiment" else legacy
    canonical = f"{root}.{group}.{leaf}"
    assert leaf in import_module(f"{root}.{group}").__all__
    old = import_module(f"{root}.{legacy}")
    new = import_module(canonical)
    tree = ast.parse(Path(old.__file__).read_text(encoding="utf-8"))
    assert all(isinstance(node, ast.Expr | ast.ImportFrom | ast.Assign) for node in tree.body)
    imports = [node for node in tree.body if isinstance(node, ast.ImportFrom)]
    assert imports and all(node.module == canonical for node in imports)
    names = {alias.name for node in imports for alias in node.names}
    assert "*" not in names and names == set(old.__all__)
    assert set(new.__all__) <= names
    assert any(getattr(getattr(new, name), "__module__", None) == canonical for name in names) or (
        legacy == "domain_prompts"
    )
    for name in names:
        assert getattr(old, name) is getattr(new, name)


def test_frozen_paths_and_private_imports_remain_resolvable():
    from packages.agent_runtime import event_store, history_runtime, runtime, summary_contracts
    from packages.agent_runtime.context.history_runtime import _Counter
    from packages.agent_runtime.runtime_graph import _AgentRunGraph
    from packages.agent_runtime.streaming.event_store import _event_from_row
    from packages.agent_runtime.summary.summary_contracts import _SummaryCounter

    assert runtime.FrozenAgentSpec is FrozenAgentSpec
    assert runtime._AgentRunGraph is _AgentRunGraph
    assert event_store._event_from_row is _event_from_row
    assert history_runtime._Counter is _Counter
    assert summary_contracts._SummaryCounter is _SummaryCounter


# Synthetic LangGraph channel values captured with the pre-RT-08 layout.
# Keeping the bytes independent of the current serializer catches module path drift.
_LEGACY = base64.b64decode(
    "g6RzcGVjyAPpApO9cGFja2FnZXMuYWdlbnRfcnVudGltZS5mcm96ZW6vRnJvemVuQWdlbnRTcGVjiqptb2RlbF9w"
    "bGFuyAL5ApPZIHBhY2thZ2VzLm1vZGVsX2dhdGV3YXkuY29udHJhY3RzulJlc29sdmVkTW9kZWxFeGVjdXRpb25Q"
    "bGFug6dwcmltYXJ5yAJVApPZIHBhY2thZ2VzLm1vZGVsX2dhdGV3YXkuY29udHJhY3RzvVJlc29sdmVkTW9kZWxF"
    "eGVjdXRpb25Qcm9maWxliqJpZMctAJOkdXVpZKRVVUlE2SAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAw"
    "Max3b3Jrc3BhY2VfaWTHLQCTpHV1aWSkVVVJRNkgMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDK2cHJv"
    "dmlkZXJfY3JlZGVudGlhbF9pZMctAJOkdXVpZKRVVUlE2SAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAw"
    "M6hwcm92aWRlcqdmaXh0dXJlpW1vZGVsp2ZpeHR1cmWrdGVtcGVyYXR1cmXHFQCTp2RlY2ltYWynRGVjaW1hbKMw"
    "LjGqbWF4X3Rva2Vuc8yAr3RpbWVvdXRfc2Vjb25kc8cTAJOnZGVjaW1hbKdEZWNpbWFsoTWsY2FwYWJpbGl0aWVz"
    "x8UCk9kgcGFja2FnZXMubW9kZWxfZ2F0ZXdheS5jb250cmFjdHOxTW9kZWxDYXBhYmlsaXRpZXOIrHRvb2xfY2Fs"
    "bGluZ8Opc3RyZWFtaW5nwrFzdHJ1Y3R1cmVkX291dHB1dMKmdmlzaW9uwrJtYXhfY29udGV4dF90b2tlbnPAsGNv"
    "bnRleHRfbWV0YWRhdGHAvGFsaXl1bl9kZWVwc2Vla19ub25fdGhpbmtpbmfCtWV4cGxpY2l0X3Byb21wdF9jYWNo"
    "ZcKvcHJvdmlkZXJfZWdyZXNzwKlmYWxsYmFja3OQrHJldHJ5X3BvbGljecc+ApPZIHBhY2thZ2VzLm1vZGVsX2dh"
    "dGV3YXkuY29udHJhY3Rzq1JldHJ5UG9saWN5gaxtYXhfYXR0ZW1wdHMBrXN5c3RlbV9wcm9tcHSkUlQwOK5wcm9t"
    "cHRfdmVyc2lvbgGncnVudGltZYGubWF4X3Rvb2xfY2FsbHMDsmtub3dsZWRnZV9iaW5kaW5nc5Csd2lraV9iaW5k"
    "aW5nwLF3b3JrZXJfbW9kZWxfcGxhbsC1d29ya2VyX2NvbnRleHRfcG9saWN5wLV3b3JrZXJfY29udGV4dF9idWRn"
    "ZXTAsG1lbW9yeV9leHRyYWN0b3LAqG1lc3NhZ2VzkcdrApPZIHBhY2thZ2VzLm1vZGVsX2dhdGV3YXkuY29udHJh"
    "Y3RzrE1vZGVsTWVzc2FnZYWkcm9sZaR1c2Vyp2NvbnRlbnSnZml4dHVyZaRuYW1lwKx0b29sX2NhbGxfaWTAqnRv"
    "b2xfY2FsbHOQtWhpc3RvcnlfbWVzc2FnZV9jb3VudAA="
)


def test_pre_move_checkpoint_revives_with_the_unmodified_production_allowlist(caplog):
    serde = JsonPlusSerializer(allowed_msgpack_modules=_CHECKPOINT_MSGPACK_ALLOWLIST)
    state = serde.loads_typed(("msgpack", _LEGACY))
    assert type(state["spec"]) is FrozenAgentSpec
    assert FrozenAgentSpec.__module__ == "packages.agent_runtime.frozen"
    assert type(state["spec"].model_plan) is ResolvedModelExecutionPlan
    assert state["spec"].model_plan.primary.workspace_id == UUID(int=2)
    assert state["spec"].runtime == {"max_tool_calls": 3}
    assert state["messages"] == [ModelMessage("user", "fixture")]
    assert state["history_message_count"] == 0
    assert serde.loads_typed(serde.dumps_typed(state)) == state
    assert not any("unregistered type" in record.message for record in caplog.records)


def test_production_runtime_import_does_not_load_offline_adapter():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys\n"
            "from packages.agent_runtime.runtime import AgentRunService\n"
            "from packages.agent_runtime.summary_service import SummaryJobService\n"
            "assert 'scripts.local_summary_experiment' not in sys.modules\n"
            "assert 'benchmarks' not in sys.modules",
        ],
        cwd=_ROOT,
        check=True,
        timeout=60,
    )


def test_experiment_adapter_requires_an_authorized_run():
    run_id = UUID(int=4)
    permit = LocalSummaryExperimentPermit(
        experiment_id="rt08-test",
        database_host="127.0.0.1",
        database_port=15432,
        database_name="agenthub_m4_local_experiment_rt08",
        workspace_id=UUID(int=1),
        thread_id=UUID(int=2),
        agent_version_id=UUID(int=3),
        resolved_spec_hash="a" * 64,
        run_ids=frozenset({run_id}),
        provider=SUMMARY_NON_THINKING_PROVIDER,
        model=SUMMARY_NON_THINKING_MODEL,
        output_token_limit=512,
        base_url="https://sample.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        counter=Mock(spec=DeepseekV41TextCounter, verified_source=True),
        accounting_hook=Mock(),
    )
    delegate = Mock()
    with pytest.raises(LocalSummaryExperimentScopeError):
        permit.wrap_model_attempt_budget(delegate, run_id=UUID(int=5))
    adapter = permit.wrap_model_attempt_budget(delegate, run_id=run_id)
    assert type(adapter).__module__ == "scripts.local_summary_experiment"
    assert not adapter.is_bound_to_run(UUID(int=2), run_id, "attempt")
    delegate.reserve_attempt.assert_not_called()
