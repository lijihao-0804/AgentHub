"""Private functional evaluation protocol tested only on synthetic fixtures."""

import hashlib
import json
from uuid import uuid4

import httpx
import pytest

from packages.agent_templates.teaching import public_example
from scripts import coach_holdout as gate
from tests.unit.test_coach_audit_receipts import _stream
from tests.unit.test_coach_evaluation import uid


def item():
    return dict(
        id="private_1",
        session="x",
        family="held",
        body={"input_text": "Synthetic", "presentation": "teaching-v1"},
        expected_view="graph",
        expected_line=None,
        rubric="secret",
    )


def candidate():
    return dict(
        build="a" * 40, site_build="b" * 40, version=str(uuid4()), spec="c" * 64, plan="d" * 64
    )


def test_exposure_precedes_read_and_cannot_change_candidate(tmp_path):
    raw = json.dumps([item()]).encode()
    sha = hashlib.sha256(raw).hexdigest()
    (tmp_path / "sealed").mkdir()
    path = tmp_path / "sealed" / "test.json"
    path.write_bytes(raw)
    result = gate.expose(tmp_path, {"test": sha}, candidate())
    assert result == [item()]
    assert gate.inputs(result) == [[item()["body"]]]
    with pytest.raises(FileExistsError):
        gate.expose(tmp_path, {"renamed": sha}, candidate())
    with pytest.raises(ValueError):
        gate.expose(tmp_path, {"test": "a" * 64}, candidate())
    assert len(list((tmp_path / "exposures").glob("*.json"))) == 2


@pytest.mark.parametrize(
    "field", ["client_token", "rubric", "learning_context", "expected_line", "family", "id"]
)
def test_no_labels_or_prior_identity_in_request(field):
    row = item()
    row["body"][field] = "untrusted"
    with pytest.raises(ValueError):
        gate.inputs([row])


def test_duplicate_prompts_and_split_groups_fail():
    row = item()
    other = dict(row, id="two", session="y")
    with pytest.raises(ValueError):
        gate.inputs([row, other])
    with pytest.raises(ValueError):
        gate.inputs(
            [
                row,
                dict(other, body=dict(row["body"], input_text="2")),
                dict(row, id="three", body=dict(row["body"], input_text="3")),
            ]
        )


def test_view_and_line_are_exact():
    view = public_example("graph").model_dump(mode="json")
    good = dict(answer="ok", view=view, line=None)
    assert gate.projection_matches(item(), good)
    for change in [
        dict(answer=""),
        dict(view=None),
        dict(view=dict(view, v=True)),
        dict(answer="[[view:none]]"),
        dict(view=dict(view, extra=True)),
    ]:
        assert not gate.projection_matches(item(), good | change)
    code = dict(item(), expected_view=None, expected_line=1)
    line = dict(v=1, line=1, category="syntax")
    assert gate.projection_matches(code, dict(good, view=None, line=line))
    assert not gate.projection_matches(code, dict(good, view=None, line=dict(line, line=True)))
    assert not gate.projection_matches(code, None)


@pytest.mark.parametrize("fault", [None, "failed", "usage", "revoke"])
def test_single_attempt_original_resolution_and_revocation(fault):
    seen = []

    def send(req):
        path = req.url.path
        seen.append(req.method)
        if req.method == "PUT":
            return httpx.Response(
                200, json=dict(conversation_id=path.split("/")[-1], thread_id=uid(6))
            )
        if req.method == "DELETE":
            return httpx.Response(500 if fault == "revoke" else 204)
        if path.endswith("/turns/stream"):
            assert set(json.loads(req.content)) == {"input_text", "presentation", "client_token"}
            return _stream(fault)
        if path.endswith("/turns/resolve"):
            return httpx.Response(200, json=dict(thread_id=uid(6), run_id=uid(1), turn_id=uid(2)))
        return httpx.Response(
            200,
            json=dict(
                thread_id=uid(6),
                id=uid(1),
                agent_version_id=uid(3),
                status="SUCCEEDED",
                failure_code=None,
                final_output="private",
                model_step_count=1,
                tool_call_count=0,
                total_input_tokens=2,
                total_output_tokens=1,
                total_tokens=3,
            ),
        )

    rows = []
    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        args = (client, uid(3), gate.inputs([item()]), rows.append)
        if fault == "revoke":
            with pytest.raises(ValueError):
                gate.infer(*args)
            assert "revoked" not in rows[-1]
        else:
            gate.infer(*args)
            assert rows[0] == {"attempt": 0} and rows[-1] == {"revoked": 0}
            if fault:
                assert rows[1] == {"failed": 0}
            else:
                assert rows[1]["run"] == uid(1)
    assert seen[0] == "PUT" and seen[-1] == "DELETE" and seen.count("POST") <= 2
