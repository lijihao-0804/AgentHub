from copy import deepcopy

import pytest

from scripts.ctx43_matrix import expand


def _case():
    return {
        "events": [
            {"id": "e1", "kind": "source", "text": "样册封面是蓝色。"},
            {"id": "e2", "kind": "tool", "text": "书架边摆着一盆薄荷。"},
            {"id": "e3", "kind": "user", "text": "封面改成绿色。"},
            {"id": "e4", "kind": "state", "text": "样册已经装订。"},
        ]
    }


@pytest.mark.parametrize("noise", [0, 1, 4, 127, 512])
@pytest.mark.parametrize("position", ["front", "middle", "back"])
def test_intact_block_and_independent_noise(position, noise):
    case = _case()
    saved = deepcopy(case)
    out = expand(case, position=position, noise=noise, seed=43)
    assert case == saved
    start = {"front": 0, "middle": noise // 2, "back": noise}[position]
    stop = start + len(case["events"])
    assert out[start:stop] == saved["events"]
    extra = out[:start] + out[stop:]
    assert [e["id"] for e in extra] == [f"n{i}" for i in range(1, noise + 1)]
    assert len({e["text"] for e in extra}) == noise
    for e in extra:
        assert set(e) == {"id", "kind", "text"}
        assert e["kind"] in {"tool", "source"}
        assert 90 <= len(e["text"]) <= 120
        assert sum("一" <= ch <= "龥" for ch in e["text"]) >= 80
        assert len(e["text"].splitlines()) == 1
    out[start]["text"] = "已改写"
    assert case == saved


def test_same_noise_across_positions_lengths_and_rewrites():
    def distractors(case, position, n, seed=17):
        result = expand(case, position=position, noise=n, seed=seed)
        return [e for e in result if e["id"].startswith("n")]

    case = _case()
    reference = distractors(case, "front", 64)
    assert reference != distractors(case, "front", 64, seed=18)
    assert reference[:5] == distractors(case, "back", 5)
    for index, text in [(1, "书架旁有一盆薄荷。"), (2, "封面改成白色。")]:
        variant = deepcopy(case)
        variant["events"][index]["text"] = text
        assert reference == distractors(variant, "middle", 64)
        assert reference == distractors(variant, "back", 64)


@pytest.mark.parametrize("cache", ["cold", "warm"])
@pytest.mark.parametrize("session", ["same", "reopened"])
def test_replay_ignores_metadata_and_does_not_share_events(cache, session):
    class PublicOnly(dict):
        def __getitem__(self, key):
            assert key == "events"
            return super().__getitem__(key)

        def get(self, *args):
            raise AssertionError("Unexpected metadata lookup")

    case = _case()
    expected = expand(case, position="middle", noise=5, seed=0)
    guarded = PublicOnly(
        case, side="b", gold=None, authority=False, receipt="pending", cache=cache, session=session
    )
    actual = expand(guarded, position="middle", noise=5, seed=0)
    assert actual == expected
    for e in actual:
        e.clear()
    assert expand(guarded, position="middle", noise=5, seed=0) == expected


@pytest.mark.parametrize(
    ("position", "noise", "seed"),
    [("left", 0, 1), ("front", -1, 1), ("back", True, 1), ("middle", 1, None)],
)
def test_invalid_matrix_parameters(position, noise, seed):
    with pytest.raises(ValueError):
        expand(_case(), position=position, noise=noise, seed=seed)
