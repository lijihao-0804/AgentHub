"""No WMT download and no model access."""

import asyncio
import json

import pytest

from scripts import eval4_mqm as mqm


def panel():
    def item(n):
        return (
            dict(
                item_hash=f"{n:064x}",
                family_hash=f"{n + 10:064x}",
                votes=["REJECT" if n % 2 else "PASS"] * 3,
            ),
            dict(source=f"段落{n}", target=f"translation{n}"),
        )

    return {"fit": [item(1), item(2)], "test": [item(3), item(4)]}


def test_distinct_voters_and_sources():
    def line(who, category, s="翻译源文是足够长的一句示例文字"):
        return (
            f"Machine\tdoc\t1\t3\t{who}\t{s}\tthis is a sufficiently long text\t{category}\tMajor"
        )

    rows = [
        line("a", "Accuracy/Omission"),
        line("a", "Accuracy/Addition"),
        line("b", "Style"),
        line("c", "Non-translation!"),
    ]
    assert mqm._pool(rows)[2][0][0]["votes"] == ["PASS", "REJECT", "REJECT"]
    assert not mqm._pool(rows[:-1])
    assert not mqm._pool(rows + [line("a", "Style", "other")])


def test_digest_required(tmp_path):
    f = tmp_path / "a"
    f.write_bytes(b"bad")
    with pytest.raises(ValueError, match="Unverified"):
        mqm.read_panel(f)


class Probe:
    def __init__(self, missing):
        self.sent = set()
        self.missing = missing

    async def ask(self, request_id, system, user, **opts):
        assert request_id not in self.sent
        self.sent.add(request_id)
        data = json.loads(user)
        assert set(data) == {"source", "target"}
        n = int(data["source"][-1])
        if self.missing and n == 1:
            raise mqm.IncompleteAttempt()
        if self.missing and n == 3:
            return {"text": "invalid"}
        return {"text": "35" if n % 2 else "20"}


@pytest.mark.parametrize("missing", [True, False])
def test_disjoint_threshold_and_missing(monkeypatch, missing):
    monkeypatch.setattr(mqm, "read_panel", lambda _: panel())
    probe = Probe(missing)
    result = asyncio.run(mqm.calibrate(probe, None))
    assert len(probe.sent) == 4
    assert result["fit_complete"] is not missing
    assert result["threshold"] == (50 if missing else 35)
    assert result["calibrated"]["overall"]["missing"] == int(missing)
    assert result["calibrated"]["overall"]["majority"]["false_pass"] == 0


def test_split_cannot_overlap(monkeypatch):
    cases = panel()
    cases["test"][0][0]["family_hash"] = cases["fit"][1][0]["family_hash"]
    monkeypatch.setattr(mqm, "read_panel", lambda _: cases)
    with pytest.raises(ValueError, match="Overlapping"):
        asyncio.run(mqm.calibrate(Probe(False), None))
