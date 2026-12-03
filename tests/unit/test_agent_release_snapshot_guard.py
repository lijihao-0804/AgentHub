from types import SimpleNamespace
from uuid import uuid4

import pytest

from packages.agent_runtime.frozen import FrozenKnowledgeBinding
from packages.agent_runtime.release import AgentReleaseService
from packages.core.errors.exceptions import AgentHubError


@pytest.mark.parametrize(
    ("mode", "mismatch", "failure"),
    [
        ("PINNED", None, None),
        ("PINNED", "snapshot", "AGENT_RELEASE_SNAPSHOT_MISMATCH"),
        ("PINNED", "variant", "AGENT_RELEASE_VARIANT_MISMATCH"),
        ("LATEST", None, "AGENT_RELEASE_KNOWLEDGE_NOT_PINNED"),
    ],
)
def test_gate_must_bind_the_same_version_and_published_snapshot(mode, mismatch, failure) -> None:
    version_id, base_id, snapshot_id = uuid4(), uuid4(), uuid4()
    version = SimpleNamespace(id=version_id, resolved_spec_hash="a" * 64)
    spec = SimpleNamespace(
        knowledge_bindings=(FrozenKnowledgeBinding(base_id, mode, snapshot_id, "b" * 64),)
    )
    variant = SimpleNamespace(
        agent_version_id=uuid4() if mismatch == "variant" else version_id,
        resolved_spec_hash=version.resolved_spec_hash,
        effective_knowledge_snapshots=[
            {
                "knowledge_base_id": str(base_id),
                "binding_mode": "PINNED",
                "snapshot_id": str(uuid4() if mismatch == "snapshot" else snapshot_id),
                "snapshot_content_hash": "b" * 64,
            }
        ],
    )
    if failure is None:
        AgentReleaseService._verify_variant(version, spec, variant)
    else:
        with pytest.raises(AgentHubError) as problem:
            AgentReleaseService._verify_variant(version, spec, variant)
        assert problem.value.code == failure
