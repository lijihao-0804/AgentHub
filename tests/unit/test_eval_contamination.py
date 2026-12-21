from uuid import UUID

import pytest

from packages.core.errors.exceptions import AgentHubError
from packages.evaluation.contamination import validate_exclusions

KEY = "excluded_document_revision_ids"
REV = "abcdefab-cdef-4abc-8def-abcdefabcdef"


def test_optional_exclusions_preserve_source():
    validate_exclusions({"source_kind": "synthetic"})
    ids = [str(UUID(int=i)) for i in reversed(range(64))]
    source = {KEY: ids.copy()}
    validate_exclusions(source)
    assert source == {KEY: ids}


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        [],
        REV,
        (REV,),
        [REV, REV],
        [REV, {}],
        [UUID(REV)],
        [REV.upper()],
        [REV.replace("-", "")],
        ["x" * 36],
        [str(UUID(int=i)) for i in range(65)],
    ],
)
def test_invalid_exclusions_are_safe(invalid):
    with pytest.raises(AgentHubError) as caught:
        validate_exclusions({KEY: invalid})
    assert caught.value.status_code == 422
    assert caught.value.code == "EVALUATION_DATASET_INVALID"
    assert REV not in caught.value.message.lower()


@pytest.mark.parametrize("invalid", [None, [], ["A" * 64], ["a" * 63], ["a" * 64] * 2, [{}]])
def test_invalid_content_exclusions(invalid):
    validate_exclusions({KEY: [REV], "excluded_chunk_hashes": ["b" * 64]})
    with pytest.raises(AgentHubError) as caught:
        validate_exclusions({"excluded_chunk_hashes": invalid})
    assert caught.value.status_code == 422
