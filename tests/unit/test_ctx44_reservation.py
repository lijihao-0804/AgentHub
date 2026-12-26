import pytest

from scripts.eval4_gateway import EvaluationLedger


@pytest.mark.parametrize("invalid", [False, 0, 1, -5, 10.0, 4999, 5001, 5005, None, "50"])
def test_reservation_is_explicit_bounded_and_integral(tmp_path, invalid):
    with pytest.raises(ValueError):
        EvaluationLedger(tmp_path, reservation_fen=invalid)


def test_unknown_counts_on_reopen_and_first_connection_cannot_overspend(tmp_path):
    with EvaluationLedger(tmp_path, reservation_fen=10) as a:
        with EvaluationLedger(tmp_path, reservation_fen=10) as b:
            a.reserve("one", input_bytes=40, max_tokens=10)
            b.reserve("two", input_bytes=40, max_tokens=10)
            with pytest.raises(RuntimeError, match="exhausted"):
                a.reserve("three", input_bytes=40, max_tokens=10)
    with EvaluationLedger(tmp_path, reservation_fen=10) as c:
        assert c.occupied() == 2
        with pytest.raises(RuntimeError, match="exhausted"):
            c.reserve("four", input_bytes=40, max_tokens=10)
