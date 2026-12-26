from copy import deepcopy
from itertools import permutations

import pytest

from packages.agent_runtime.context.evidence_identity import resolve

SCOPE = dict(workspace="w", actor="a", object_id="o")
EMPTY = dict(active=[], conflicts=[], withdrawn=[])


def row(key="r", **changes):
    base = dict(SCOPE, id=key, slot="s", version=1, effective=0, state="issued", value="x")
    return base | changes


def run(records, **changes):
    return resolve(records, **(dict(SCOPE, as_of=5) | changes))


def test_no_evidence_or_eligible_rows():
    assert run([]) == EMPTY
    assert run([row(state="draft"), row("later", effective=6)]) == EMPTY


@pytest.mark.parametrize("field", SCOPE)
def test_scope_before_id_and_slot_resolution(field):
    foreign = {field: SCOPE[field].upper()}
    unrelated = [
        row("r", **foreign, version=20, state="revoked"),
        row("private", **foreign, slot="private-slot"),
        row("other", **foreign, slot="private-slot", value="different"),
    ]
    assert run(unrelated) == EMPTY
    assert run([*unrelated, row()]) == dict(EMPTY, active=["r"])


def test_time_is_inclusive_and_never_breaks_version_ties():
    rows = [
        row("new", version=3, effective=5),
        row("older", version=2, effective=6, state="revoked"),
        row("draft", version=8, state="draft"),
        row("initial"),
        row("copy", version=3, effective=7),
        row("future", version=4, effective=8, state="revoked"),
        row("restore", version=5, effective=9),
    ]
    for time, ids in [(0, ["initial"]), (5, ["new"]), (6, ["new"]), (7, ["new", "copy"])]:
        assert run(rows, as_of=time) == dict(EMPTY, active=ids)
    assert run(rows, as_of=8) == dict(EMPTY, withdrawn=["s"])
    assert run(rows, as_of=9) == dict(EMPTY, active=["restore"])


def test_permutations_preserve_input_order_across_slots_and_supersede_conflict():
    rows = [
        row("old"),
        row("bad", value="y"),
        row("z", version=2),
        row("b", slot="b"),
        row("a", version=2, effective=4),
    ]
    before = deepcopy(rows)
    for order in permutations(rows):
        expected = [r["id"] for r in order if r["id"] in {"a", "b", "z"}]
        assert run(list(order)) == dict(EMPTY, active=expected)
    assert rows == before


def test_sorted_blockers_never_fall_back_even_for_mixed_revocation():
    rows = [row("live", slot="ok", value="已撤回。改用其他对象。")]
    for slot in ("z", "y", "b", "a"):
        rows.extend(
            [
                row(slot, slot=slot),
                row(slot + "1", slot=slot, version=3, value="X"),
                row(slot + "2", slot=slot, version=3, value="x", effective=5),
            ]
        )
        if slot in ("y", "a"):
            rows.append(row(slot + "3", slot=slot, version=3, state="revoked"))
    expected = dict(active=["live"], conflicts=["b", "z"], withdrawn=["a", "y"])
    assert run(rows) == run(rows[::-1]) == expected


@pytest.mark.parametrize("field", list(row()))
def test_missing_fields(field):
    record = row()
    del record[field]
    with pytest.raises(ValueError):
        run([record])


@pytest.mark.parametrize("records", [None, (), {}, "r", [None], [[]], [row(extra=True)]])
def test_invalid_shape(records):
    with pytest.raises(ValueError):
        run(records)


@pytest.mark.parametrize("field", [*SCOPE, "id", "slot"])
@pytest.mark.parametrize("bad", ["", " ", " padded", None, 1, False, []])
def test_strict_labels(field, bad):
    with pytest.raises(ValueError):
        run([row(**{field: bad})])
    if field in SCOPE:
        with pytest.raises(ValueError):
            run([], **{field: bad})


@pytest.mark.parametrize("field", ["version", "effective", "as_of"])
@pytest.mark.parametrize("bad", [-1, True, False, 1.0, "1", None])
def test_strict_integers(field, bad):
    with pytest.raises(ValueError):
        if field == "as_of":
            run([], as_of=bad)
        else:
            run([row(**{field: bad})])


@pytest.mark.parametrize(
    "bad",
    [
        row(version=0),
        row(state="ISSUED"),
        row(state=None),
        row(state=[]),
        row(value=""),
        row(value="  "),
        row(value=1),
        row(value="例" * 257),
    ],
)
def test_bad_metadata_rejected_without_echo(bad):
    with pytest.raises(ValueError, match="^Invalid evidence record$"):
        run([bad | {"id": "sensitive-id"}])


def test_value_boundary_and_duplicate_identity():
    assert run([row(value="例" * 256)]) == dict(EMPTY, active=["r"])
    with pytest.raises(ValueError):
        run([row(), row(slot="other")])
