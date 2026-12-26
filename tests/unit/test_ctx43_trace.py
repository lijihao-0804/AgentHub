import json
from dataclasses import replace

import pytest
from scripts.ctx43_trace import Attempt, Compression, Scope, trace


def _replay():
    scope = Scope("w", "alice", "thread", "job", "frozen", b"t" * 32)
    ids = ["approval-record", "withdrawn-record"]
    return dict(
        scope=scope,
        stages={k: ids.copy() for k in ("authorized", "retrieved", "selected", "compressed")},
        attempts=[Attempt(scope, "one", tuple(ids), True)],
        required=[[ids[1]]],
        correct=True,
        action="deny",
        effect="unchanged",
        compression=Compression(
            "state",
            400,
            100,
            300,
            500,
            200,
            ((0, 1),),
            1,
            None,
            None,
            {"total": 12.9},
            {"history": 200},
        ),
    )


def test_latest_success_without_unions_or_plaintext():
    data = _replay()
    a = data["attempts"][0]
    data["attempts"].extend(
        [
            replace(a, request="two", ids=("approval-record",)),
            replace(a, request="three", success=False),
        ]
    )
    result = trace(**data)
    assert result["diagnosis"] == "delivered" and len(result["stages"]["delivered"]) == 1
    assert result["request"] == data["scope"].ref("request:two")
    assert not any(
        v in json.dumps(result) for v in ("approval-record", "withdrawn-record", "alice", "frozen")
    )


@pytest.mark.parametrize("name", ["workspace", "actor", "thread", "run", "snapshot"])
def test_stale_receipt_does_not_bind(name):
    data = _replay()
    scope = data["scope"]
    other = replace(scope, **{name: "alien"})
    assert other.ref("scope") != scope.ref("scope")
    data["scope"] = other
    with pytest.raises(ValueError):
        trace(**data)
    with pytest.raises(ValueError):
        replace(scope, **{name: ""})


@pytest.mark.parametrize(
    "kind",
    ["missing", "alien", "stale", "no_success", "duplicate", "over", "failed_attempt", "badregion"],
)
def test_negative_replays(kind):
    d = _replay()
    a = d["attempts"][0]
    if kind == "missing":
        del d["stages"]["retrieved"]
    if kind == "alien":
        d["stages"]["selected"].append("x")
    if kind == "stale":
        d["stages"]["compressed"].pop()
    if kind == "no_success":
        d["attempts"] = [replace(a, success=False)]
    if kind == "duplicate":
        d["attempts"].append(a)
    if kind == "over":
        d["compression"] = replace(d["compression"], estimated=301)
    if kind == "failed_attempt":
        d["attempts"].append(replace(a, request="other", success=False, ids=("foreign",)))
    if kind == "badregion":
        d["compression"] = replace(d["compression"], regions={"body text": 2})
    with pytest.raises(ValueError):
        trace(**d)
