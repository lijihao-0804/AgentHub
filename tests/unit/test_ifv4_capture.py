"""Synthetic station records only. Reseal files to exercise semantic checks."""

import json
from hashlib import sha256

import pytest

from scripts.interviewforge_v3 import _required
from scripts.interviewforge_v3_capture import read_observation
from tests.unit.test_ifv3_capture import _write

UI = "INTERACTIVE_UI"


def _capture(root, cards, *, blocks=None, same=False, missing=None):
    args, version, folder = _write(root, UI)
    entry, proof = args[-2:]
    proof["interactive_view_present"] = True
    row = json.loads((folder / "evidence.json").read_bytes())
    row["components"] = cards
    if blocks is None:
        blocks = [dict(type="sequence", title="Order", items=["a", "b"], active=0)]
    row["interactive_view"] = dict(v=1, blocks=blocks)
    files = entry["files"]
    for i in range(len(cards)):
        for phase in ("before", "after"):
            name = f"block-{i}-{phase}.png"
            data = f"{i}-{phase if not same else 'fixed'}".encode()
            (folder / name).write_bytes(data)
            files[name] = sha256(data).hexdigest()
    if missing:
        files.pop(missing)
    data = json.dumps(row).encode()
    (folder / "evidence.json").write_bytes(data)
    files["evidence.json"] = sha256(data).hexdigest()
    (folder / "receipt.json").write_bytes(json.dumps(entry).encode())
    return read_observation(*args, agent_version_id=version)


@pytest.mark.parametrize(
    "change",
    [
        {"same": True},
        {"missing": "block-0-after.png"},
    ],
)
def test_click_needs_two_distinct_images(tmp_path, change):
    obs = _capture(tmp_path, [dict(before=0, after=1)], **change)
    assert obs.rendered and not obs.interacted


@pytest.mark.parametrize("before,after", [(0, 0), (-1, 0), (0, 2), (False, 1)])
def test_click_must_move_between_valid_positions(tmp_path, before, after):
    assert not _capture(tmp_path, [dict(before=before, after=after)]).interacted


def test_changed_images_do_not_override_an_explicit_no_click(tmp_path):
    obs = _capture(tmp_path, [dict(before=0, after=1, clicked=False)])
    assert obs.rendered and not obs.interacted


@pytest.mark.parametrize(
    "change,card",
    [
        ({"missing": "block-0-before.png"}, {}),
        ({"blocks": []}, {}),
        ({}, {"block": 1}),
        ({}, {"type": "bars"}),
        ({}, {"rendered": False}),
        ({}, {"visible": False}),
    ],
)
def test_wrong_or_unobserved_card_cannot_pass(tmp_path, change, card):
    obs = _capture(tmp_path, [dict(before=0, after=1, **card)], **change)
    assert not obs.rendered and not obs.interacted


def test_mixed_view_needs_all_blocks_but_one_real_selection(tmp_path):
    blocks = [
        dict(type="animation", problem_id=1),
        dict(type="bars", title="Values", labels=["a", "b"], values=[2, 1]),
    ]
    cards = [dict(before=0, after=0), dict(before=0, after=1)]
    obs = _capture(tmp_path / "full", cards, blocks=blocks)
    assert obs.rendered and obs.interacted
    partial = _capture(tmp_path / "partial", cards[1:], blocks=blocks)
    assert not partial.rendered and not partial.interacted
    assert _required(UI, {"interactive_view_present": False}, obs)["selection"] == "FAIL"
