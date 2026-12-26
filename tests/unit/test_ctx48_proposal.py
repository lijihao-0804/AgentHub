from copy import deepcopy

import pytest

from scripts.ctx43_budget import estimate
from scripts.ctx48_proposal import advise


def test_advice_cannot_displace_inputs_or_smuggle_authority():
    msgs = [dict(role="system", content="流程"), dict(role="user", content="请核对。")]
    frozen = deepcopy(msgs)
    result, used = advise(msgs, window=4096, reserve=160)
    assert used and "操作核对" in result[0]["content"]
    assert result[1:] == msgs[1:] and msgs == frozen
    assert advise(msgs, window=estimate(result) + 160, reserve=160) == (result, True)
    assert advise(msgs, window=estimate(result) + 159, reserve=160) == (msgs, False)


def test_byte_ceiling_and_system_role():
    messages = [dict(role="system", content="x" * 5900), dict(role="user", content="operation")]
    assert advise(messages, window=10000, reserve=160) == (messages, False)
    with pytest.raises(ValueError):
        advise(messages[1:], window=4096, reserve=160)
