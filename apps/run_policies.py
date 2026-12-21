"""Run policy composition shared by API, workers and standalone callers."""

from typing import TypedDict

from packages.agent_runtime.run_governance import RunGovernancePort
from packages.agent_runtime.summary_pricing import SnapshotPricingReader
from packages.evaluation.pricing_adapter import SnapshotPricing
from packages.evaluation.run_adapter import RunGovernance
from packages.evaluation.thread_adapter import ThreadProtection
from packages.evaluation.tool_adapter import ToolPolicy
from packages.threads.protection import ThreadProtectionPort
from packages.tools.dispatch_policy import ToolDispatchPolicy


class RunPolicies(TypedDict):
    thread_protection: ThreadProtectionPort
    run_governance: RunGovernancePort
    snapshot_pricing: SnapshotPricingReader
    tool_policy: ToolDispatchPolicy


def run_policies(*, tool_policy: ToolDispatchPolicy | None = None) -> RunPolicies:
    """Build new adapters and share the supplied tool policy with the executors."""
    return {
        "thread_protection": ThreadProtection(),
        "run_governance": RunGovernance(),
        "snapshot_pricing": SnapshotPricing(),
        "tool_policy": tool_policy if tool_policy is not None else ToolPolicy(),
    }
