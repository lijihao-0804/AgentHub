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
_STRUCTURE = re.compile(r'["\\{}\[\]\n]')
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


class _InteractiveParser:
    """Only a clean first line can select. Filter private markers even in later prose."""

    def __init__(self) -> None:
        self.choice: str | None = None
        self._eligible = True
        self._prefix = ""
        self._held = StringIO()
        self._line_start = True
        self._fence = ""
        self._fence_line = False
        self._closing = ""
        self._control: StringIO | None = None

    def _hold(self, char: str) -> None:
        if self._held.tell() < _UI_MAX_LINE:
            self._held.write(char)

    def _release(self) -> str:
        text = self._held.getvalue()
        self._held = StringIO()
        self._fence = ""
        self._fence_line = False
        self._closing = ""
        return text

    def _visible(self, char: str, output: StringIO) -> None:
        # Keep just a possible marker suffix across deltas, including overlapping '['.
        if self._prefix == "[[ui" and (char.isspace() or char in "\ufeff{"):
            # A broken delimiter can put the entire private object on the next line.
            self._eligible = False
            self._begin_control()
            if char == "{":
                self._braces = 1
            return
        self._prefix += char
        while not _UI_PREFIX.startswith(self._prefix):
            first, self._prefix = self._prefix[0], self._prefix[1:]
            if self._fence_line:
                if len(self._fence) < 3 and first == self._fence[0]:
                    self._fence += first
                elif len(self._fence) < 3 or self._held.tell() >= _UI_MAX_LINE:
                    # A normal inline code span or long prose must stream as usual.
                    output.write(self._release())
                    output.write(first)
                    self._line_start = first == "\n"
                    continue
                self._hold(first)
                if first == "\n":
                    self._fence_line = False
                    self._line_start = True
                    if self._closing == self._fence:
                        self._release()
                continue
            if self._line_start and (first.isspace() or first == "\ufeff"):
                if first == "\ufeff":
                    self._eligible = False
                self._hold(first)
                continue
            if self._line_start and first in ("`", "~"):
                self._eligible = False
                self._fence = first
                self._fence_line = True
                self._hold(first)
                continue
            if self._held.tell():
                output.write(self._release())
            self._eligible = False
            self._closing = ""
            self._line_start = first == "\n"
            output.write(first)
        if self._prefix == _UI_PREFIX:
            self._begin_control()

    def _begin_control(self) -> None:
        self._prefix = ""
        self.choice = None
        fence = self._fence or self._closing
        self._release()
        self._closing = fence
        self._control = StringIO()
        self._control.write(_UI_PREFIX)
        self._brackets = 2
        self._braces = 0
        self._quoted = False
        self._escaped = False

    def _consume(self, chunk: str, start: int, control: StringIO) -> int:
        # Track JSON strings and nested arrays even after the capture limit.
        # A physical LF inside an open envelope never releases its continuation.
        previous = start
        for token in _STRUCTURE.finditer(chunk, start):
            if previous != token.start():
                self._escaped = False
            previous = token.end()
            char = token[0]
            if char == "\n":
                self._escaped = False
                if self._brackets or self._braces or self._quoted:
                    self._eligible = False
                    continue
                end = token.start()
                if self._eligible and control.tell() + end - start < _UI_MAX_LINE:
                    line = control.getvalue() + chunk[start:end]
                    match = _UI_HEADER.fullmatch(line)
                    if match and _UI_PREFIX not in match[1]:
                        self.choice = match[1]
                self._eligible = False
                self._control = None
                self._line_start = True
                return end + 1
            if self._quoted:
                if char == '"' and not self._escaped:
                    self._quoted = False
                self._escaped = char == "\\" and not self._escaped
            elif char == '"':
                self._quoted = True
            elif char == "[":
                self._brackets += 1
            elif char == "]":
                self._brackets = max(0, self._brackets - 1)
            elif char == "{":
                self._braces += 1
            elif char == "}":
                self._braces = max(0, self._braces - 1)
        if previous < len(chunk):
            self._escaped = False
        if self._eligible:
            room = _UI_MAX_LINE - control.tell()
            if len(chunk) - start >= room:
                self._eligible = False
            else:
                control.write(chunk[start:])
        return len(chunk)

    def feed(self, chunk: str) -> str:
        output = StringIO()
        pos = 0
        while pos < len(chunk):
            if self._control is not None:
                pos = self._consume(chunk, pos, self._control)
            else:
                self._visible(chunk[pos], output)
                pos += 1
        return output.getvalue()

    def finish(self) -> str:
        if self._control is not None or self._prefix.startswith("[[u"):
            self.choice = None
            return ""
        if self._closing and self._closing == self._fence:
            return ""
        return self._release() + self._prefix


class PresentationParser:
    """Select at most once from the caller's trusted candidates.

    Legacy markers are considered only on the first line. Interactive controls
    stay private even when repeated, malformed or truncated.
    The caller separately verifies the outcome, body and absence of tool calls.
    """

    def __init__(self, choices: tuple[str, ...]) -> None:
        self.choice: str | None = None
        self._choices = choices
        self._pending: str | None = "" if type(choices) is tuple and choices else None
        self._ui = _InteractiveParser() if is_interactive_choices(choices) else None

    def feed(self, chunk: str) -> str:
        """Emit visible text immediately once the leading marker is ruled out."""
        pending = self._pending
        if pending is None or not chunk:
            return chunk
        if self._ui is not None:
            output = self._ui.feed(chunk)
            self.choice = self._ui.choice
            return output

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
        if self._ui is not None:
            ui, self._ui = self._ui, None
            output = ui.finish()
            self.choice = ui.choice
            return output
        return pending or ""


def split_presentation(text: str, choices: tuple[str, ...]) -> tuple[str, str | None]:
    """Use the streaming decision verbatim for a complete model response."""
    parser = PresentationParser(choices)
    body = parser.feed(text) + parser.finish()
    return body, parser.choice
