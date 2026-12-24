"""One optional first-line presentation hint, shared by streaming and final text."""

import re
import unicodedata
from io import StringIO

from packages.agent_runtime.interactive import decode_envelope, resolve_interactive
from packages.model_gateway.contracts import has_visible_content

_PREFIX = "[[view:"
_MAX_LINE = 64  # Includes LF or CRLF. Never buffer an entire model answer.
_HEADER = re.compile(r"\[\[view:([^\[\]\r\n]*)\]\]\r?")
# A model may echo a catalog heading on the marker line. Keep the
# heading as text, without granting a view to a malformed control line.
_CATALOG_ECHO = re.compile(r"\[\[view:([a-z][a-z0-9_]{0,23})\]\][ \t]+(?=#[0-9]{1,9}[ \t])")
_INLINE_VIEW = re.compile(r"\[\[view:[a-z][a-z0-9_]{0,23}\]\][ \t]*(?=[\w*#])")
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,23}")
_UI_PREFIX = "[[ui:"
_UI_NONE = "[[ui:none]]"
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
# Horizontal indentation (tab and Unicode Zs) is part of the answer. Only
# recognize a literal escaped line ending here, never unescape the answer.
_INDENT = (
    " \t\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u202f\u205f\u3000"
)
# At most one identical escaped blank line can follow the separator.
_SOFT_BREAK = re.compile(r"(?P<escaped>\\r\\n|\\n)(?P<blank>(?P=escaped))?|[\r\u2028\u2029]")
_BREAK_PREFIX = ("\\", "\\r", "\\r\\")
# A lone identifier or number could still be a private fragment. Require
# a second word, a Markdown heading or a numbered item with actual text.
_PROSE_START = re.compile(
    r"(?:[\u3400-\u9fff]|(?:[A-Za-z]+|#{1,6}|[0-9]{1,3}\.)[ \t]+[A-Za-z\u3400-\u9fff])"
)
_PROSE_PREFIX = re.compile(r"(?:[A-Za-z]+|#{1,6}|[0-9]{1,3}\.?)[ \t]*")
_MD_PREFIX = re.compile(r"(?:[-+*][ \t]+)?(?:\*{0,2}|_{1,2}|~{1,2}|\x60{1,2})|[-+]")
_MD_START = re.compile(
    r"(?:(?:[-+*][ \t]+)(?:\*{1,2}|__)?|\*{1,2}|__)[A-Za-z\u3400-\u9fff]|~{3}|\x60{3}"
)


def _closed_envelope(value: str, *, strict: bool = False) -> bool:
    # A structurally closed object separates the following prose even when the
    # renderer rejects its schema. This never selects or repairs a component.
    if value == _UI_NONE:
        return True
    match = _UI_HEADER.fullmatch(value)
    if not match or _UI_PREFIX in match[1]:
        return False
    if strict:
        # New separators must follow an independently valid, complete control.
        return resolve_interactive(match[1], None) is not None
    return decode_envelope(match[1]) is not None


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
        self._diagnostic = "other"
        self.saw_control = False
        self.leading_control = False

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
        if not self.saw_control:
            self.leading_control = output.tell() == 0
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
        self._diagnostic = "incomplete" if self._eligible else "other"
        self.saw_control = True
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
                if complete:
                    self._diagnostic = "other"
                if self._eligible and closed_object and control.tell() + end - start < _UI_MAX_LINE:
                    line = control.getvalue() + chunk[start:end]
                    if complete:
                        match = _UI_HEADER.fullmatch(line)
                        if match and _UI_PREFIX not in match[1]:
                            self.choice = match[1]
                            self._diagnostic = "no_body"
                        elif line in (_UI_NONE, _UI_NONE + "\r"):
                            self._diagnostic = "no_body"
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
                    self._diagnostic = "no_body"
                    self._await_prose = True
                    return previous
                if outer_close and not (self._braces or self._wide_braces):
                    self._diagnostic = "other"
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
        probe = candidate = self._probe + char
        separator = None
        extended = False
        if control is not None:
            # Delay a CR by one character. Only a real LF (or CRLF) goes
            # through the selectable path, with both characters charged.
            if char == "\n" and self._probe in ("", "\r"):
                control.write(self._probe)
                self._probe = ""
                self._await_prose = False
                return False
            start = probe.lstrip(_INDENT)
            if separator := _SOFT_BREAK.match(start):
                candidate = start[separator.end() :]
                if control.tell() + len(probe) - len(candidate) > _UI_MAX_LINE:
                    self._diagnostic = "other"
                    self._await_prose = self._eligible = False
                    self._probe = ""
                    return False
            partial = start in _BREAK_PREFIX
            if separator and separator["escaped"] and not separator["blank"]:
                partial = candidate in _BREAK_PREFIX
            if len(probe) <= 64 and partial:
                self._probe = probe
                return True
            extended = bool(separator) or start != probe.lstrip(" \t")
        opt_out = control is not None and control.getvalue() == _UI_NONE
        if opt_out and not separator and char != "\n":
            # No JSON payload, so even one word or a number can be an answer.
            # Reprocess the first character to filter any second private control.
            if char in _INDENT:
                if len(self._probe) < 64:
                    self._probe += char
                return True
            self._control = None
            self._await_prose = self._eligible = False
            self._line_start = True
            self._literal(self._probe, output)
            self._probe = ""
            return False
        if control is None and not self._probe and char in " \t\r\n":
            self._hold(char)
            return True
        text = candidate.lstrip(_INDENT if extended else " \t")
        if len(probe) <= 64 and (
            not text or _PROSE_PREFIX.fullmatch(text) or _MD_PREFIX.fullmatch(text)
        ):
            self._probe = probe
            return True

        self._await_prose = False
        self._probe = ""
        if _PROSE_START.fullmatch(text) or _MD_START.fullmatch(text):
            if control is not None and not _closed_envelope(control.getvalue(), strict=extended):
                self._diagnostic = "other"
                self._eligible = False
                return False
            self._control = None
            self._eligible = False
            self._line_start = True
            if separator and separator["blank"]:
                self._hold("\n" if separator["blank"] == r"\n" else "\r\n")
            self._literal(candidate, output)
            return True

        if control is None:
            # No complete envelope to resume scanning after a missing closer.
            self._suppress_tail = True
            return True
        self._diagnostic = "ambiguous" if probe.strip() else "other"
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

    @property
    def control_diagnostic(self) -> str:
        if self._diagnostic == "incomplete":
            return "incomplete" if self._control is not None or self._await_prose else "other"
        if self._control is not None and self._diagnostic in ("no_body", "ambiguous"):
            if not _closed_envelope(self._control.getvalue(), strict=True):
                return "other"
            if self._probe.strip() and not _SOFT_BREAK.fullmatch(self._probe.strip()):
                return "ambiguous"
        if self.choice is not None and resolve_interactive(self.choice, None) is None:
            return "other"
        return self._diagnostic


class PresentationParser:
    """Select at most once from the caller's trusted candidates.

    Legacy markers are considered only on the first line. Interactive controls
    stay private even when repeated, malformed or truncated.
    The caller separately verifies the outcome, body and absence of tool calls.
    """

    def __init__(self, choices: tuple[str, ...], *, guard_legacy: bool = False) -> None:
        self.choice: str | None = None
        self._guard_legacy = guard_legacy
        self._discard_line = False
        self.saw_legacy = False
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

        if self._discard_line:
            if "\n" not in chunk:
                return ""
            self._pending = None
            return chunk.partition("\n")[2]

        if len(pending) < len(_PREFIX):
            prefix = pending + chunk[: len(_PREFIX) - len(pending)]
            if not _PREFIX.startswith(prefix):
                return self.finish() + chunk

        room = _MAX_LINE - len(pending)
        end = chunk.find("\n", 0, room)
        if self._guard_legacy and len(pending) + len(chunk) >= len(_PREFIX):
            self.saw_legacy = True
            # A body without a separating LF cannot grant the legacy view.
            # Decide within the same bounded prefix for whole and split chunks.
            inline = _INLINE_VIEW.match(pending + chunk[:room])
            if inline:
                self._pending = None
                return chunk[inline.end() - len(pending) :]
        if end < 0:
            if len(chunk) >= room:
                if self._guard_legacy:
                    self._discard_line = True
                    self._pending = ""
                    return self.feed(chunk)
                return self.finish() + chunk
            self._pending = pending + chunk
            return ""

        self._pending = None
        match = _HEADER.fullmatch(pending + chunk[:end])
        if match is None:
            echo = _CATALOG_ECHO.match(pending + chunk[:end])
            if echo and echo[1] in self._choices:
                return (pending + chunk)[echo.end() :]
            if self._guard_legacy:
                return chunk[end + 1 :]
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
        return "" if self._guard_legacy and self.saw_legacy else pending or ""


def split_presentation(text: str, choices: tuple[str, ...]) -> tuple[str, str | None]:
    """Use the streaming decision verbatim for a complete model response."""
    parser = PresentationParser(choices)
    body = parser.feed(text) + parser.finish()
    return body, parser.choice


class CoachOutputParser:
    """Filter both private formats, but grant only the negotiated format."""

    def __init__(self, choices: tuple[str, ...]) -> None:
        self._interactive = is_interactive_choices(choices)
        self._legacy = PresentationParser(
            ("none",) if self._interactive else choices, guard_legacy=True
        )
        self._ui = _InteractiveParser()
        self._after_ui: str | None = ""
        self._mixed = False
        self._visible = False
        self._leading = ""

    @property
    def choice(self) -> str | None:
        if not self._visible or self._mixed:
            return None
        if self._interactive:
            return None if self._legacy.saw_legacy else self._ui.choice
        return None if self._ui.saw_control else self._legacy.choice

    @property
    def saw_control(self) -> bool:
        """Do not recover a table after an explicit opt-out or a rejected control."""
        return self._ui.saw_control or self._legacy.saw_legacy

    @property
    def empty_reason(self) -> str:
        if self.saw_control:
            return "CONTROL_NO_BODY"
        return "NO_VISIBLE_TEXT"

    @property
    def control_diagnostic(self) -> str | None:
        """Coarse cause for CONTROL_NO_BODY after finish, never a wire fragment."""
        if self._visible or not self.saw_control:
            return None
        if self._mixed or self._legacy.saw_legacy:
            return "other"
        return self._ui.control_diagnostic

    def _strip_stacked_views(self, body: str, *, final: bool) -> str:
        # The legacy first-line parser has already passed the UI header through.
        # Check only the newly exposed leading lines, never scan prose or code.
        if self._after_ui is None or (not body and not final):
            return body
        if not self._ui.leading_control:
            self._after_ui = None
            return body
        text = self._after_ui + body
        self._after_ui = None
        pos = 0
        while pos < len(text):
            end = text.find("\n", pos, pos + _MAX_LINE)
            line = text[pos : end if end >= 0 else pos + _MAX_LINE]
            if end < 0:
                if len(line) == _MAX_LINE:
                    return text[pos:]
                if not final and (_PREFIX.startswith(line) or line.startswith(_PREFIX)):
                    self._after_ui = line
                    return ""
                if final and line.startswith(_PREFIX) and "]]" not in line:
                    self._mixed = True
                    return ""
            if not _HEADER.fullmatch(line):
                return text[pos:]
            self._mixed = True
            if end < 0:
                return ""
            pos = end + 1
        if not final:
            self._after_ui = ""
        return ""

    def _publish(self, body: str, *, final: bool = False) -> str:
        body = self._strip_stacked_views(body, final=final)
        if self._visible:
            return body
        if not has_visible_content(body):
            self._leading += body[: _UI_MAX_LINE - len(self._leading)]
            return ""
        self._visible = True
        prefix, self._leading = self._leading, ""
        return prefix + body

    def feed(self, chunk: str) -> str:
        return self._publish(self._ui.feed(self._legacy.feed(chunk)))

    def finish(self) -> str:
        body = self._publish(self._ui.feed(self._legacy.finish()) + self._ui.finish(), final=True)
        # Whitespace is presentation, never a successful answer. Preserve the
        # existing whitespace transcript contract, without hidden glyphs.
        if not self._visible and self._leading.isspace():
            body, self._leading = self._leading, ""
        return body
