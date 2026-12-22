"""One optional first-line presentation hint, shared by streaming and final text."""

import re
from io import StringIO

_PREFIX = "[[view:"
_MAX_LINE = 64  # Includes LF or CRLF. Never buffer an entire model answer.
_HEADER = re.compile(r"\[\[view:([^\[\]\r\n]*)\]\]\r?")
# A model may echo a catalog heading on the marker line. Keep the
# heading as text, without granting a view to a malformed control line.
_CATALOG_ECHO = re.compile(r"\[\[view:([a-z][a-z0-9_]{0,23})\]\][ \t]+(?=#[0-9]{1,9}[ \t])")
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,23}")
_UI_PREFIX = "[[ui:"
_UI_MAX_LINE = 12_288  # From the marker through LF, including an optional CR.
_NONSPACE = re.compile(r"\S")
# Permit ordinary JSON whitespace inside the object. Parsing, duplicate-key
# rejection and semantic validation belong to the resolver.
_UI_HEADER = re.compile(r"\[\[ui:(\{[^\r\n]*\})\]\]\r?")


def is_interactive_choices(choices: object) -> bool:
    return (
        type(choices) is tuple
        and len(choices) == 1
        and type(choices[0]) is str
        and choices[0] == "interactive_v1"
    )


class PresentationParser:
    """Select at most once from the caller's trusted candidates.

    A complete control line is hidden even when the choice is invalid. Plain
    prose and everything after the first line stay literal. Unlike legacy
    markers, a recognized UI prefix stays hidden even on truncation.
    The caller separately verifies the outcome, body and absence of tool calls.
    """

    def __init__(self, choices: tuple[str, ...]) -> None:
        self.choice: str | None = None
        self._choices = choices
        self._pending: str | None = "" if type(choices) is tuple and choices else None
        self._ui = StringIO() if is_interactive_choices(choices) else None

    def feed(self, chunk: str) -> str:
        """Emit visible text immediately once the leading marker is ruled out."""
        pending = self._pending
        if pending is None or not chunk:
            return chunk
        if self._ui is not None:
            return self._feed_ui(chunk, pending, self._ui)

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

    def _feed_ui(self, chunk: str, prefix: str, buffer: StringIO) -> str:
        # Hold indentation only until the first non-space rules a marker in or out.
        start = 0
        if not prefix:
            first = _NONSPACE.search(chunk)
            start = first.start() if first else len(chunk)
            buffer.write(chunk[: min(start, _UI_MAX_LINE - buffer.tell())])
            if not first:
                return ""
        if prefix != _UI_PREFIX:
            stop = start + len(_UI_PREFIX) - len(prefix)
            candidate = prefix + chunk[start:stop]
            if not _UI_PREFIX.startswith(candidate):
                return self.finish() + chunk[start:]
            self._pending = candidate
            if candidate != _UI_PREFIX:
                return ""
            buffer.seek(0)
            buffer.truncate()
            start = stop

        # Once recognized, consume through LF even after overflow. A full
        # buffer leaves no room for LF and can never yield a selection.
        end = chunk.find("\n", start)
        room = _UI_MAX_LINE - len(_UI_PREFIX) - buffer.tell()
        stop = min(start + room, len(chunk) if end < 0 else end)
        buffer.write(chunk[start:stop])
        if end < 0:
            return ""
        if end - start < room:
            match = _UI_HEADER.fullmatch(_UI_PREFIX + buffer.getvalue())
            if match:
                self.choice = match[1]
        self.finish()
        return chunk[end + 1 :]

    def finish(self) -> str:
        """Flush a partial prefix once, without treating EOF as a line break."""
        pending, self._pending = self._pending, None
        if self._ui is not None:
            buffer, self._ui = self._ui, None
            if pending == _UI_PREFIX:
                return ""
            return buffer.getvalue() + (pending or "")
        return pending or ""


def split_presentation(text: str, choices: tuple[str, ...]) -> tuple[str, str | None]:
    """Use the streaming decision verbatim for a complete model response."""
    parser = PresentationParser(choices)
    body = parser.feed(text) + parser.finish()
    return body, parser.choice
