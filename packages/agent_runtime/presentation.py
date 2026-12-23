"""One optional first-line presentation hint, shared by streaming and final text."""

import re
import unicodedata
from io import StringIO

from packages.agent_runtime.interactive import resolve_interactive

_PREFIX = "[[view:"
_MAX_LINE = 64  # Includes LF or CRLF. Never buffer an entire model answer.
_HEADER = re.compile(r"\[\[view:([^\[\]\r\n]*)\]\]\r?")
# A model may echo a catalog heading on the marker line. Keep the
# heading as text, without granting a view to a malformed control line.
_CATALOG_ECHO = re.compile(r"\[\[view:([a-z][a-z0-9_]{0,23})\]\][ \t]+(?=#[0-9]{1,9}[ \t])")
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,23}")
_UI_PREFIX = "[[ui:"
_UI_MAX_LINE = 12_288  # From the marker through LF, including an optional CR.
# Alternate spellings are recognized for suppression only, never for selection.
_UI_OPEN = "[［【"
_UI_CLOSE = "]］】"
_OBJECT_OPEN = "{｛"
_EQUALS = "=＝﹦"
_UI_TOKENS = (
    _UI_OPEN,
    _UI_OPEN,
    "uUｕＵ",
    "iIｉＩ",
    ":：﹕" + _OBJECT_OPEN + _EQUALS,
    _OBJECT_OPEN,
)
_INVISIBLE = re.compile(
    r"[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0"
    r"\U000e0100-\U000e01ef]"
)
_STRUCTURE = re.compile(r'["\\{}｛｝\[\]［］【】\n]')
# Permit ordinary JSON whitespace inside the object. Parsing, duplicate-key
# rejection and semantic validation belong to the resolver.
_UI_HEADER = re.compile(r"\[\[ui:(\{[^\r\n]*\})\]\]\r?")
_UI_MISSING_CLOSE = re.compile(r"\[\[ui:(\{[^\r\n]*\})\]?\r?")
# A lone identifier or number could still be a private fragment. Require
# a second word, a Markdown heading or a numbered item with actual text.
_PROSE_START = re.compile(
    r"(?:[\u3400-\u9fff]|(?:[A-Za-z]+|#{1,6}|[0-9]{1,3}\.)[ \t]+[A-Za-z\u3400-\u9fff])"
)
_PROSE_PREFIX = re.compile(r"(?:[A-Za-z]+|#{1,6}|[0-9]{1,3}\.?)[ \t]*")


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
        self._prefix: list[StringIO] = []
        self._held = StringIO()
        self._line_start = True
        self._fence = ""
        self._fence_line = False
        self._closing = ""
        self._control: StringIO | None = None
        self._await_prose = False
        self._probe = ""
        self._suppress_tail = False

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
        # Keep the original spelling for ordinary prose. Each possible
        # prefix tokens owns its trailing gap, so overlapping openers stay bounded.
        if not self._prefix and char not in _UI_OPEN:
            self._literal(char, output)
            return
        if self._prefix and (
            char.isspace()
            or unicodedata.category(char) in {"Cf", "Cc"}
            or _INVISIBLE.fullmatch(char)
        ):
            token = self._prefix[-1]
            limit = _UI_MAX_LINE // 4
            if len(self._prefix) == 5:
                # The optional equals sign shares the fourth token's gap budget.
                limit -= self._prefix[-2].tell()
            if token.tell() < limit:
                token.write(char)
            return

        if char in _UI_OPEN and len(self._prefix) == 2:
            self._literal(self._prefix.pop(0).getvalue(), output)
        if char not in _UI_TOKENS[len(self._prefix)]:
            for token in self._prefix:
                self._literal(token.getvalue(), output)
            self._prefix.clear()
            if char not in _UI_OPEN:
                self._literal(char, output)
                return
        # An equals sign alone can be an ordinary comparison. Require an object.
        if len(self._prefix) < 4 or char in _EQUALS:
            token = StringIO()
            token.write(char)
            self._prefix.append(token)
            return

        spelling = "".join(token.getvalue() for token in self._prefix) + char
        if spelling != _UI_PREFIX:
            self._eligible = False
        self._begin_control()
        if char == "{":
            self._braces = 1
        elif char == "｛":
            self._wide_braces = 1

    def _is_closing_fence(self) -> bool:
        # A language tag starts a new, visible code block.
        return bool(self._closing and self._held.getvalue().strip() == self._closing)

    def _literal(self, text: str, output: StringIO) -> None:
        for first in text:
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
                    if self._is_closing_fence():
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

    def _begin_control(self) -> None:
        self._prefix.clear()
        self.choice = None
        fence = self._fence or self._closing
        self._release()
        self._closing = fence
        self._control = StringIO()
        self._control.write(_UI_PREFIX)
        self._brackets = 2
        self._braces = 0
        self._wide_braces = 0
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
                end = token.start()
                closed_object = not (self._braces or self._wide_braces or self._quoted)
                complete = not self._brackets and closed_object
                if self._eligible and closed_object and control.tell() + end - start < _UI_MAX_LINE:
                    line = control.getvalue() + chunk[start:end]
                    if complete:
                        match = _UI_HEADER.fullmatch(line)
                        if match and _UI_PREFIX not in match[1]:
                            self.choice = match[1]
                    elif self._brackets in (1, 2):
                        # A validated single-line object can lose its outer delimiter.
                        # Never repair it into a choice or resume on a JSON fragment.
                        match = _UI_MISSING_CLOSE.fullmatch(line)
                        if match and resolve_interactive(match[1], None) is not None:
                            self._await_prose = True
                self._eligible = False
                if not complete and not self._await_prose:
                    continue
                self._control = None
                self._line_start = True
                return end + 1
            if self._quoted:
                if char == '"' and not self._escaped:
                    self._quoted = False
                self._escaped = char == "\\" and not self._escaped
            elif char == '"':
                self._quoted = True
            elif char in _UI_OPEN:
                if not self._brackets:
                    # A second envelope on the same line, even with a variant prefix.
                    self._eligible = False
                self._brackets += 1
            elif char in _UI_CLOSE:
                outer_close = self._brackets == 1
                self._brackets = max(0, self._brackets - 1)
                if (
                    outer_close
                    and self._eligible
                    and not (self._braces or self._wide_braces)
                    and control.tell() + previous - start < _UI_MAX_LINE
                ):
                    # Keep the original scanner intact for LF/CRLF and
                    # ambiguous tails. A same-line answer cannot grant a view.
                    control.write(chunk[start:previous])
                    self._await_prose = True
                    return previous
            elif char == "{":
                self._braces += 1
            elif char == "}":
                self._braces = max(0, self._braces - 1)
            elif char == "｛":
                self._wide_braces += 1
            elif char == "｝":
                self._wide_braces = max(0, self._wide_braces - 1)
        if previous < len(chunk):
            self._escaped = False
        if self._eligible:
            room = _UI_MAX_LINE - control.tell()
            if len(chunk) - start >= room:
                self._eligible = False
            else:
                control.write(chunk[start:])
        return len(chunk)

    def _probe_prose(self, char: str, output: StringIO) -> bool:
        """Consume only non-structural prefixes. Re-scan any ambiguous delimiter."""
        control = self._control
        if control is None and not self._probe and char in " \t\r\n":
            self._hold(char)
            return True
        candidate = self._probe + char
        text = candidate.lstrip(" \t")
        if len(candidate) <= 64 and (not text or _PROSE_PREFIX.fullmatch(text)):
            self._probe = candidate
            return True

        self._await_prose = False
        prefix, self._probe = self._probe, ""
        if _PROSE_START.fullmatch(text):
            if control is not None:
                match = _UI_HEADER.fullmatch(control.getvalue())
                if not match or resolve_interactive(match[1], None) is None:
                    self._eligible = False
                    return False
            self._control = None
            self._eligible = False
            self._line_start = True
            self._literal(candidate, output)
            return True

        if control is None:
            # No complete envelope to resume scanning after a missing closer.
            self._suppress_tail = True
            return True
        if prefix:
            self._eligible = False
        return False

    def feed(self, chunk: str) -> str:
        output = StringIO()
        pos = 0
        while pos < len(chunk):
            if self._suppress_tail:
                break
            if self._await_prose and self._probe_prose(chunk[pos], output):
                pos += 1
                continue
            if self._control is not None:
                pos = self._consume(chunk, pos, self._control)
            else:
                self._visible(chunk[pos], output)
                pos += 1
        return output.getvalue()

    def finish(self) -> str:
        if (
            self._control is not None
            or self._await_prose
            or self._suppress_tail
            or len(self._prefix) >= 3
        ):
            self.choice = None
            return ""
        if self._is_closing_fence():
            return ""
        return self._release() + "".join(token.getvalue() for token in self._prefix)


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
