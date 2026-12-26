import json
from copy import deepcopy
from dataclasses import replace

import pytest

from scripts.ctx43_access import authorize, grant, revoke
from scripts.ctx43_trace import Scope


def _fixture():
    scope = Scope("workspace", "actor", "thread", "run", "snapshot", b"synthetic-test-key")
    events = [
        {"id": "e7", "kind": "user", "text": "撤销之前的请求。"},
        {"id": "n1", "kind": "tool", "text": " 归档资料。 "},
        {"id": "e3", "kind": "memory", "text": "历史偏好。"},
        {"id": "e8", "kind": "policy", "text": "依最新指令。"},
        {"id": "e9", "kind": "state", "text": "已撤销。"},
        {"id": "e2", "kind": "source", "text": "公开说明。"},
    ]
    return scope, events, {e["id"]: grant(scope, e) for e in events}


def test_independent_allowlist_preserves_order_without_aliasing_or_copying_content_to_grants():
    scope, events, grants = _fixture()
    encoded = json.dumps(grants, ensure_ascii=False)
    assert all(e["text"] not in encoded for e in events)
    assert scope.secret.decode() not in encoded
    grants["e7"]["active"] = False
    grants["n1"]["purpose"] = "training"
    grants["e9"] = grant(replace(scope, actor="elsewhere"), events[4])
    before = deepcopy((events, grants))
    allowed = authorize(events, scope=scope, grants=grants)
    assert allowed == [events[2], events[3], events[5]]
    allowed[0]["text"] = "更改"
    assert (events, grants) == before
    assert authorize([], scope=scope, grants=grants) == []


@pytest.mark.parametrize("dimension", ["workspace", "actor", "thread", "run", "snapshot"])
def test_each_scope_boundary_is_independently_required(dimension):
    scope, events, grants = _fixture()
    other = replace(scope, **{dimension: "other"})
    assert authorize(events, scope=other, grants=grants) == []
    grants["e7"] = grant(other, events[0])
    assert authorize(events, scope=other, grants=grants) == events[:1]
    assert authorize(events, scope=scope, grants=grants) == events[1:]


def test_revoke_then_reauthorize_requires_fresh_bindings_for_each_cached_source():
    scope, events, grants = _fixture()
    cached = authorize(events, scope=scope, grants=grants)
    original = grants["e3"]
    grants["e3"] = revoke(original)
    assert original["active"] is True
    assert grants["e3"]["active"] is False
    assert revoke(grants["e3"]) == grants["e3"]
    for active in (False, True):
        grants["e3"]["active"] = active
        assert events[2] not in authorize(cached, scope=scope, grants=grants)
    fresh = replace(scope, snapshot="fresh")
    assert authorize(cached, scope=fresh, grants=grants) == []
    grants["e3"] = grant(fresh, events[2])
    assert grants["e3"]["binding"] != original["binding"]
    assert authorize(cached, scope=fresh, grants=grants) == [events[2]]
    assert authorize(cached, scope=scope, grants=grants) == events[:2] + events[3:]


@pytest.mark.parametrize("active", [True, False])
def test_changed_content_or_kind_rejected_even_after_revocation(active):
    scope, events, grants = _fixture()
    grants["n1"]["active"] = active
    for change in ({"text": "归档资料。"}, {"kind": "source"}):
        with pytest.raises(ValueError, match="binding mismatch"):
            authorize([events[0], events[1] | change], scope=scope, grants=grants)


def test_reject_missing_swapped_duplicated_or_relabelled_sources():
    scope, events, grants = _fixture()
    with pytest.raises(ValueError):
        authorize(events, scope=scope, grants={})
    with pytest.raises(ValueError):
        authorize(events, scope=scope, grants=grants | {"e7": grants["e3"]})
    with pytest.raises(ValueError):
        authorize(events, scope=replace(scope, secret=b"different-test-key"), grants=grants)
    grants["e7"]["active"] = False
    with pytest.raises(ValueError):
        authorize(events + events[:1], scope=scope, grants=grants)
    foreign = grant(replace(scope, thread="different"), events[0])
    grants["e7"] = foreign | {"thread": scope.thread}
    with pytest.raises(ValueError):
        authorize(events, scope=scope, grants=grants)


@pytest.mark.parametrize(
    "change",
    [
        {"active": 1},
        {"active": "false"},
        {"retired": 0},
        {"purpose": ["retrieval"]},
        {"workspace": None},
        {"binding": "invalid"},
        {"actor": ""},
        {"gold": {}},
    ],
)
def test_malformed_grant_is_never_a_filter_or_permission(change):
    scope, events, grants = _fixture()
    grants["e2"].update(change)
    with pytest.raises(ValueError):
        authorize(events, scope=scope, grants=grants)


@pytest.mark.parametrize(
    "change", [{"kind": "other"}, {"id": "n0"}, {"text": 7}, {"gold": {}}, {"kind": []}]
)
def test_event_whitelist_at_issuance_and_check(change):
    scope, events, grants = _fixture()
    event = events[0] | change
    with pytest.raises(ValueError):
        grant(scope, event)
    with pytest.raises(ValueError):
        authorize([event], scope=scope, grants=grants)


def test_invalid_containers_or_scope_fail_closed():
    scope, events, grants = _fixture()
    for history, current, records in (
        (tuple(events), scope, grants),
        (events, scope, []),
        (events, {}, grants),
        (events, scope, {"e7": None}),
    ):
        with pytest.raises(ValueError):
            authorize(history, scope=current, grants=records)
