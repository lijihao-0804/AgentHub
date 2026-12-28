"""Offline CLI must select the measured adapter without silently granting consent."""

import io
import json
import sys
from types import SimpleNamespace

import pytest

from scripts import night_oral

_SAMPLE = (
    "【S5】本人：计量时长呢，7分钟就是上限。回查件数起码13件。"
    "【S8】本人：计量时长最后核实是480秒。"
    "【S2】本人：复查结束后看表，回查件数刚好13件。"
)


@pytest.mark.parametrize("arm", ["I", "J"])
def test_adapter_batch_roundtrip_and_isolation(monkeypatch, capsys, arm):
    row = {"authorized": True, "material": _SAMPLE, "draft": "A"}
    cases = [
        {"material": _SAMPLE},
        dict(row, authorized=False),
        dict(row, authorized=1),
        dict(row, expected_snapshot="mismatch"),
        dict(row, extra="untrusted"),
        dict(row, draft=["A"]),
        row,
    ]
    stdin = io.BytesIO(b"\n".join(json.dumps(case).encode() for case in cases))
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=stdin))
    monkeypatch.setattr(sys, "argv", ["night_oral", "--arm", arm])
    night_oral.main()
    results = list(map(json.loads, capsys.readouterr().out.splitlines()))
    assert len(results) == len(cases)
    assert results[:3] == [{"entered": False, "reason": "revoked"}] * 3
    assert results[3] == {"entered": False, "reason": "snapshot_changed"}
    assert results[4:6] == [{"entered": False, "error": "invalid_input"}] * 2
    assert results[-1] == night_oral.evaluate(_SAMPLE, arm, "A", authorized=True)
    assert results[-1]["path"] == "readings"


def test_ambiguous_authorization_is_invalid(monkeypatch, capsys):
    stream = io.BytesIO(b'{"authorized":false,"authorized":true,"material":"synthetic"}')
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=stream))
    monkeypatch.setattr(sys, "argv", ["night_oral", "--arm", "J"])
    night_oral.main()
    assert json.loads(capsys.readouterr().out) == {"entered": False, "error": "invalid_input"}
