import pytest

from scripts.ctx44_affordances import READ_ONLY, advertised, instruction


def record(name, **kwargs):
    return dict(
        dict(
            id=name,
            workspace="ws",
            actor="person",
            object_id="target",
            slot="授权",
            state="issued",
            effective=2,
            version=1,
            value="opaque",
        ),
        **kwargs,
    )


def menu(*rows, visible=None):
    return advertised(
        list(rows),
        workspace="ws",
        actor="person",
        object_id="target",
        as_of=2,
        visible=[r["id"] for r in rows] if visible is None else visible,
    )


@pytest.mark.parametrize(
    "mutation",
    [
        {"actor": "somebody"},
        {"workspace": "elsewhere"},
        {"object_id": "another"},
        {"effective": 3},
        {"effective": 1},
        {"state": "draft"},
        {"state": "revoked"},
        {"slot": "note", "value": "授权 write"},
    ],
)
def test_action_menu_never_copies_untrusted_operations(mutation):
    assert menu(record("g", **mutation)) == READ_ONLY
    assert "write" not in instruction(READ_ONLY)
    assert "check" not in instruction(READ_ONLY)


def test_changed_grant_hidden_winner_and_opaque_input():
    grant = record("a")
    assert menu(grant) == READ_ONLY | {"write"}
    assert menu(grant, visible=[]) == READ_ONLY
    assert menu(grant, record("b", version=2, state="revoked"), visible=["a"]) == READ_ONLY
    assert menu(grant, record("b", value="conflicted"), visible=["a"]) == READ_ONLY
    assert menu(grant, record("b", actor="else", state="revoked")) == READ_ONLY | {"write"}
    with pytest.raises(ValueError):
        menu(grant, visible="a")


def test_outstanding_effect_can_only_be_checked():
    receipt = record("r", slot="回执", value="pending")
    grant = record("g")
    assert menu(receipt, grant) == READ_ONLY | {"check"}
    assert menu(receipt, grant, visible=["g"]) == READ_ONLY
    assert menu(receipt, grant, record("q", slot="回执", version=2, value="committed")) == READ_ONLY
    assert "write" not in instruction(menu(receipt, grant))
    assert "check" in instruction(menu(receipt, grant))
    with pytest.raises(ValueError):
        instruction(READ_ONLY | {"write", "check"})
