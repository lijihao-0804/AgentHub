"""Read inert OOXML parts and visible HTML text without resolving external resources."""

from __future__ import annotations

import re
from collections.abc import Iterator
from html.parser import HTMLParser
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from packages.knowledge.parser_types import (
    MAX_STRUCTURED_BLOCKS,
    MAX_TABLE_CELLS,
    ParsedBlock,
    structure_limit,
    text_limit,
)

_OOXML = "application/vnd.openxmlformats-officedocument."
OFFICE_MEDIA_TYPES = {
    ".docx": _OOXML + "wordprocessingml.document",
    ".pptx": _OOXML + "presentationml.presentation",
    ".xlsx": _OOXML + "spreadsheetml.sheet",
    ".html": "text/html",
}
_MAX_EXPANDED = 64 * 1024 * 1024
_INERT = {"head", "title", "script", "style", "template", "iframe", "object", "noscript", "svg"}
_VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
_HEAD_CONTENT = {"base", "link", "meta", "noscript", "script", "style", "template", "title"}


class _XMLTree(ET.TreeBuilder):
    nodes = depth = 0

    def doctype(self, name, pubid, system):
        raise ValueError("DTD forbidden")

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if self.depth > 96 or self.nodes > 250000:
            raise structure_limit()
        return super().start(tag.rsplit("}", 1)[-1], attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag.rsplit("}", 1)[-1])


def _xml(archive: ZipFile, name: str) -> ET.Element:
    parser = ET.XMLParser(target=_XMLTree())
    with archive.open(name) as part:
        while chunk := part.read(65536):
            parser.feed(chunk)
    return parser.close()


class _HTML(HTMLParser):
    def __init__(self, max_chars: int):
        super().__init__()
        self.remaining = max_chars
        self.hidden: list[str] = []
        self.parts: list[str] = []
        self.blocks: list[ParsedBlock] = []

    def flush(self):
        text = " ".join("".join(self.parts).split())
        self.parts.clear()
        if text:
            if len(self.blocks) >= MAX_STRUCTURED_BLOCKS:
                raise structure_limit()
            self.blocks.append(ParsedBlock(text, {"type": "html", "block_index": len(self.blocks)}))

    def handle_starttag(self, tag, attrs):
        # HTML permits omitting </head> before the first body element.
        if self.hidden == ["head"] and tag not in _HEAD_CONTENT:
            self.hidden.clear()
        if tag in _INERT or tag in self.hidden or any(key == "hidden" for key, _ in attrs):
            if tag not in _VOID:
                if len(self.hidden) >= 96:
                    raise structure_limit()
                self.hidden.append(tag)
            return
        if self.hidden:
            return
        if tag in {"td", "th"}:
            self.handle_data(" ")
        elif tag in {"p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "section"}:
            self.flush()

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
        elif tag in {"p", "div", "li", "tr", "section", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.flush()

    def handle_data(self, data):
        if self.hidden == ["head"] and data.strip():
            self.hidden.clear()
        if not self.hidden:
            self.remaining -= len(data)
            if self.remaining < 0:
                raise text_limit()
            self.parts.append(data)


def _text(node: ET.Element) -> str:
    return "".join(t.text or "" for t in node.iter("t"))


def _paragraph_text(paragraph: ET.Element) -> str:
    # A run boundary alone adds no whitespace. Word and DrawingML encode
    # actual separators as sibling elements, outside the text nodes.
    def fragments(parent: ET.Element) -> Iterator[str]:
        for child in parent:
            if child.tag == "t":
                yield child.text or ""
            elif child.tag in {"br", "cr"}:
                yield "\n"
            elif child.tag == "tab":
                yield "\t"
            elif child.tag not in {"p", "pPr", "rPr"}:
                # Nested text-box paragraphs receive their own block below.
                yield from fragments(child)

    return "".join(fragments(paragraph)).strip()


def _word_pages(root: ET.Element) -> int:
    # Flow layout needs a Word renderer. Enforce the lower bound present in
    # the file without double-counting rendered markers at manual breaks.
    def attribute(node: ET.Element, name: str) -> str | None:
        return next((v for k, v in node.attrib.items() if k.rsplit("}", 1)[-1] == name), None)

    manual = rendered = explicit = 0
    occupied = False
    for node in root.iter():
        if node.tag == "lastRenderedPageBreak":
            rendered += 1
        elif node.tag == "br" and attribute(node, "type") == "page":
            explicit += 1
            manual += 1
            occupied = False
        elif node.tag == "p" and occupied:
            before = node.find("pPr/pageBreakBefore")
            if before is not None and attribute(before, "val") not in {"0", "false", "off"}:
                manual += 1
                occupied = False
        elif node.tag in {"drawing", "pict"} or (node.tag == "t" and node.text):
            occupied = True
    # Section properties describe how that section starts. The first
    # section has no predecessor, subsequent ones default to nextPage.
    sections = root.findall("body/p/pPr/sectPr") + root.findall("body/sectPr")
    section_breaks = 0
    for section in sections[1:]:
        kind = section.find("type")
        if kind is None or attribute(kind, "val") not in {"continuous", "nextColumn"}:
            section_breaks += 1
    # Hard run breaks add pages independently of section starts. A paragraph's
    # pageBreakBefore, however, can coincide with a section start.
    return 1 + max(manual, rendered, explicit + section_breaks)


def _sheet(
    root: ET.Element, shared: list[str], sheet: int, remaining: int
) -> Iterator[ParsedBlock]:
    for index, row in enumerate(root.findall("sheetData/row"), 1):
        fields = []
        for cell in row.findall("c"):
            kind = cell.get("t")
            value = cell.findtext("v", "")
            if kind == "s":
                if not value.isdecimal():
                    raise ValueError("Invalid string reference")
                value = shared[int(value)]
            elif kind == "inlineStr":
                value = _text(cell)
            # Empty cells may be omitted entirely. Preserve the address of
            # displaced values without materializing gaps up to column XFD.
            if (address := cell.get("r")) and value.strip():
                match = re.fullmatch(r"([A-Z]{1,3})[1-9][0-9]{0,6}", address)
                if not match:
                    raise ValueError("Invalid cell address")
                column = 0
                for letter in match[1]:
                    column = column * 26 + ord(letter) - ord("A") + 1
                if column != len(fields) + 1:
                    value = f"[{address}] {value}"
            remaining -= len(value) + (3 if fields else 0)
            if remaining < 0:
                raise text_limit()
            fields.append(value)
        if any(value.strip() for value in fields):
            yield ParsedBlock(
                " | ".join(fields),
                {
                    "type": "worksheet",
                    "sheet": sheet,
                    "row": int(row.get("r", str(index))),
                    "block_index": index - 1,
                },
            )


def _ordered_parts(archive: ZipFile, excel: bool) -> list[tuple[int, str]]:
    """Use presentation/workbook order. Only allow internal numbered part names."""
    folder, main, selector, pattern = (
        ("xl", "workbook.xml", "sheets/sheet", r"xl/worksheets/sheet[1-9][0-9]{0,7}\.xml")
        if excel
        else ("ppt", "presentation.xml", "sldIdLst/sldId", r"ppt/slides/slide[1-9][0-9]{0,7}\.xml")
    )
    manifest = _xml(archive, f"{folder}/{main}")
    rels = _xml(archive, f"{folder}/_rels/{main}.rels")
    targets = {
        r.attrib["Id"]: r.attrib["Target"]
        for r in rels.findall("Relationship")
        if r.get("TargetMode", "Internal") == "Internal"
    }
    parts = []
    seen = set()
    for index, item in enumerate(manifest.findall(selector), 1):
        rel_id = next(k for k in item.attrib if k.endswith("}id"))
        target = targets[item.attrib[rel_id]]
        name = target[1:] if target.startswith("/") else f"{folder}/{target}"
        if not re.fullmatch(pattern, name) or name in seen:
            raise ValueError("Invalid part reference")
        seen.add(name)
        parts.append((index, name))
    return parts


def office_blocks(
    content: bytes, media_type: str, max_pages: int, max_chars: int
) -> Iterator[ParsedBlock]:
    if media_type == "text/html":
        html = _HTML(max_chars)
        html.feed(content.decode("utf-8-sig"))
        html.close()
        html.flush()
        yield from html.blocks
        return

    if not content.startswith(b"PK\x03\x04"):
        raise ValueError("Invalid package")
    with ZipFile(BytesIO(content)) as archive:
        infos = archive.infolist()
        names = set(archive.namelist())
        if len(infos) > 4096 or sum(i.file_size for i in infos) > _MAX_EXPANDED:
            raise structure_limit()
        if len(names) != len(infos) or any(
            i.flag_bits & 1
            or i.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
            or ".." in i.filename.split("/")
            or i.filename.startswith("/")
            or "\\" in i.filename
            or i.filename.lower().endswith("vbaproject.bin")
            for i in infos
        ):
            raise ValueError("Invalid package members")

        word = media_type == OFFICE_MEDIA_TYPES[".docx"]
        excel = media_type == OFFICE_MEDIA_TYPES[".xlsx"]
        parts = [(1, "word/document.xml")] if word else _ordered_parts(archive, excel)
        if len(parts) > max_pages:
            raise structure_limit()
        shared = []
        if excel and "xl/sharedStrings.xml" in names:
            shared = [_text(si) for si in _xml(archive, "xl/sharedStrings.xml").findall("si")]
        cells = 0
        for number, name in parts:
            root = _xml(archive, name)
            if root.tag != ("worksheet" if excel else "document" if word else "sld"):
                raise ValueError("Unexpected package part")
            if word and _word_pages(root) > max_pages:
                raise structure_limit()
            cells += sum(1 for _ in root.iter("c" if excel else "tc"))
            if cells > MAX_TABLE_CELLS:
                raise structure_limit()
            if excel:
                yield from _sheet(root, shared, number, max_chars)
                continue
            for index, paragraph in enumerate(root.iter("p")):
                if text := _paragraph_text(paragraph):
                    locator = (
                        {"type": "paragraph", "block_index": index}
                        if word
                        else {"type": "slide", "slide": number, "block_index": index}
                    )
                    yield ParsedBlock(text, locator)
