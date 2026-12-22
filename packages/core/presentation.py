"""Stable public identifiers for presentation v1."""

from types import MappingProxyType

# A v1 key identifies one stable public example. Changing the worked example
# requires a new identifier, so an old answer never silently points elsewhere.
_EXAMPLES = (
    ("lru_cache", 146),
    ("binary_search", 704),
    ("sliding_window", 3),
    ("array", 283),
    ("linked_list", 206),
    ("tree", 94),
    ("graph", 207),
    ("dp", 70),
    ("stack_queue", 20),
    ("code_trace", 1),
)
PROBLEM_BY_KIND = MappingProxyType(dict(_EXAMPLES))
KIND_BY_PROBLEM = MappingProxyType({problem: kind for kind, problem in _EXAMPLES})


def is_presentation_kind_v1(value: object) -> bool:
    return type(value) is str and value in PROBLEM_BY_KIND
