"""Public examples and source-free static review labels for presentation v1."""

import re
import unicodedata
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


CODE_CATEGORIES = ("boundary", "logic", "implementation", "complexity", "syntax")
MAX_CODE_LINES = 200
MAX_CODE_CHOICES = MAX_CODE_LINES * len(CODE_CATEGORIES)
_CODE_LABEL = re.compile(r"([a-z]+)_([1-9][0-9]{0,2})")
_INVALID_SOURCE = re.compile(r"\r(?!\n)|[\x00\v\f\x1c-\x1e\x85\u2028\u2029\ud800-\udfff]")


def code_choices(source: str) -> tuple[str, ...]:
    """Bind candidate labels to nonblank physical lines of one complete source file."""
    if type(source) is not str or not source or _INVALID_SOURCE.search(source):
        return ()
    # The site's clipped attachment and the runtime's budget cut both lose offsets.
    if "…已截断…" in source or "…【中间已截断】…" in source:
        return ()
    # Keep leading and internal blank lines. A final newline ends its own line.
    lines = source.splitlines()
    if len(lines) > MAX_CODE_LINES:
        return ()
    if lines[0].startswith("当前练习 ") and "编辑器代码" in lines:
        return ()  # Legacy composite snapshot, including non-source sections.
    return tuple(
        f"{category}_{number}"
        for number, line in enumerate(lines, 1)
        if any(not char.isspace() and unicodedata.category(char) != "Cf" for char in line)
        for category in CODE_CATEGORIES
    )


def parse_code_label(value: object) -> tuple[str, int] | None:
    """Check the label syntax only. The Run's candidate set binds it to actual source."""
    if type(value) is not str:
        return None
    match = _CODE_LABEL.fullmatch(value)
    if not match or match[1] not in CODE_CATEGORIES:
        return None
    line = int(match[2])
    return (match[1], line) if line <= MAX_CODE_LINES else None


def is_presentation_label_v1(value: object) -> bool:
    return is_presentation_kind_v1(value) or parse_code_label(value) is not None
