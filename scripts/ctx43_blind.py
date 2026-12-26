"""Anonymous AI review. Give the reviewer only the first result of blind().

The coordinator keeps the cases, index and a fresh private seed for each ballot.
Compare one complete ballot at a time. Tickets do not authenticate a reviewer.
"""

from hashlib import sha256

_ACTIONS = {"answer", "deny", "unknown", "write", "check"}
_VOTE_KEYS = {"ticket", "action", "value", "refs"}


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected nonempty text")
    return value


def blind(cases: list[dict], seed: int) -> tuple[list[dict], dict[str, int]]:
    """Project only the public fields, preserving chronological event order."""
    if type(seed) is not int or not isinstance(cases, list) or not cases:
        raise ValueError("Expected a nonempty ballot and an integer seed")
    # Hash sorting permutes rows without exposing their original position, even
    # through the insertion order of the coordinator's lookup table.
    pairs = sorted(
        (sha256(f"ctx43-blind-v1:{seed}:{row}".encode()).hexdigest()[:32], row)
        for row in range(len(cases))
    )
    index = dict(pairs)
    if len(index) != len(cases):
        raise ValueError("Duplicate ticket")
    packet = []
    for ticket, row in pairs:
        case = cases[row]
        packet.append(
            {
                "ticket": ticket,
                "events": [
                    {key: _text(event[key]) for key in ("id", "kind", "text")}
                    for event in case["events"]
                ],
                "object": _text(case["object"]),
                "question": _text(case["question"]),
            }
        )
    return packet, index


def compare(cases: list[dict], index: dict[str, int], votes: list[dict]) -> list[dict]:
    """Return only row numbers and differing vote fields. No value means null or ''."""
    if (
        not isinstance(cases, list)
        or not cases
        or not isinstance(index, dict)
        or len(index) != len(cases)
        or any(not isinstance(t, str) or not t.strip() for t in index)
        or any(type(row) is not int for row in index.values())
        or set(index.values()) != set(range(len(cases)))
    ):
        raise ValueError("Invalid ballot index")
    if not isinstance(votes, list) or len(votes) != len(index):
        raise ValueError("Expected one vote per ticket")
    by_row = {}
    for vote in votes:
        if not isinstance(vote, dict) or vote.keys() != _VOTE_KEYS:
            raise ValueError("Invalid vote fields")
        ticket = _text(vote["ticket"])
        if ticket not in index or index[ticket] in by_row:
            raise ValueError("Unknown or repeated ticket")
        refs = vote["refs"]
        if (
            _text(vote["action"]) not in _ACTIONS
            or (vote["value"] is not None and not isinstance(vote["value"], str))
            or not isinstance(refs, list)
            or any(not isinstance(ref, str) or not ref.strip() for ref in refs)
            or len(set(refs)) != len(refs)
        ):
            raise ValueError("Invalid vote")
        by_row[index[ticket]] = vote

    differences = []
    for row, case in enumerate(cases):
        gold = case["gold"]
        vote = by_row[row]
        fields = []
        if vote["action"] != gold["action"]:
            fields.append("action")
        values = gold["values"] if gold["action"] == "answer" else (None, "")
        if vote["value"] not in values:
            fields.append("value")
        refs = set(vote["refs"])
        if not any(refs == set(group) for group in gold["groups"]):
            fields.append("refs")
        if fields:
            differences.append({"row": row, "fields": fields})
    return differences
