"""One optional first-line presentation hint, shared by streaming and final text."""

import re

_PREFIX = "[[view:"
_MAX_LINE = 64  # Includes LF or CRLF. Never buffer an entire model answer.
_HEADER = re.compile(r"\[\[view:([^\[\]\r\n]*)\]\]\r?")
# A model may echo a catalog heading on the marker line. Keep the
# heading as text, without granting a view to a malformed control line.
_CATALOG_ECHO = re.compile(r"\[\[view:([a-z][a-z0-9_]{0,23})\]\][ \t]+(?=#[0-9]{1,9}[ \t])")
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,23}")


class PresentationParser:
    """Select at most once from the caller's trusted candidates.

    A complete control line is hidden even when the choice is invalid. Plain
    prose, incomplete lines and everything after the first line stay literal.
    The caller separately verifies the outcome, body and absence of tool calls.
    """

    def __init__(self, choices: tuple[str, ...]) -> None:
        self.choice: str | None = None
        self._choices = choices
        self._pending: str | None = "" if type(choices) is tuple and choices else None

    def feed(self, chunk: str) -> str:
        """Emit visible text immediately once the leading marker is ruled out."""
        pending = self._pending
        if pending is None or not chunk:
            return chunk

        if len(pending) < len(_PREFIX):
            prefix = pending + chunk[: len(_PREFIX) - len(pending)]
            if not _PREFIX.startswith(prefix):
                return self.finish() + chunk

        room = _MAX_LINE - len(pending)
        end = chunk.find("\n", 0, room)
        if end < 0:
            if len(chunk) >= room:
                return self.finish() + chunk
            self._pending = pending + chunk
            return ""

        self._pending = None
        match = _HEADER.fullmatch(pending + chunk[:end])
        if match is None:
            echo = _CATALOG_ECHO.match(pending + chunk[:end])
            if echo and echo[1] in self._choices:
                return (pending + chunk)[echo.end() :]
            return pending + chunk
        kind = match[1]
        if kind != "none" and _IDENTIFIER.fullmatch(kind) and kind in self._choices:
            self.choice = kind
        return chunk[end + 1 :]

    def finish(self) -> str:
        """Flush a partial prefix once, without treating EOF as a line break."""
        pending, self._pending = self._pending, None
        return pending or ""


def split_presentation(text: str, choices: tuple[str, ...]) -> tuple[str, str | None]:
    """Use the streaming decision verbatim for a complete model response."""
    parser = PresentationParser(choices)
    body = parser.feed(text) + parser.finish()
    return body, parser.choice
