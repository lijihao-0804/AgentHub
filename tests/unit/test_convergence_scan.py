"""scan-v1 development fixture. All pixels and expected readings are generated here."""

import json
import sys
from contextlib import nullcontext
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pypdf import PdfReader, PdfWriter, Transformation

from packages.knowledge import parser_child
from packages.knowledge.adapters.pdf_layout import layout_blocks
from packages.knowledge.chunking import source_slice_locator
from packages.knowledge.parser import DocumentParseError, _parse_content
from tests.unit.test_rag06_parsing import pdf

_V1 = ("FLOW 42 L", "", "MASS 15 kg")


@pytest.fixture
def scan_v1():
    pytest.importorskip("pdfminer")
    pytest.importorskip("pypdfium2")
    pytest.importorskip("PIL", minversion="10.1")
    from PIL import Image, ImageDraw, ImageFont

    def build(*lines):
        pages = []
        for text in lines:
            image = Image.new("RGB", (1200, 400), "white")
            ImageDraw.Draw(image).text(
                (90, 80), text, font=ImageFont.load_default(size=96), fill="black"
            )
            pages.append(image)
        data = BytesIO()
        pages[0].save(data, "PDF", save_all=True, append_images=pages[1:], resolution=200)
        return data.getvalue()

    return build


@pytest.fixture
def recognize_v1(scan_v1, monkeypatch):
    """A two-template pixel reader, deliberately returning bogus text on white."""
    from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat

    seen = []
    templates = {}
    for label in (_V1[0], _V1[2]):
        sample = Image.new("L", (1200, 400), "white")
        ImageDraw.Draw(sample).text(
            (90, 80), label, font=ImageFont.load_default(size=96), fill="black"
        )
        templates[label] = sample.resize((300, 100))

    class Reader:
        def GetLoadedLanguages(self):
            return ["eng"]

        def SetImage(self, image):
            seen.append(image.size)
            self.sample = image.resize((300, 100))

        def GetUTF8Text(self):
            if self.sample.getextrema() == (255, 255):
                return "phantom"
            errors = {
                text: ImageStat.Stat(ImageChops.difference(template, self.sample)).mean[0]
                for text, template in templates.items()
            }
            winner = min(errors, key=errors.get)
            assert errors[winner] < 4 and max(errors.values()) > 5
            return winner

    monkeypatch.setitem(
        sys.modules, "tesserocr", SimpleNamespace(PyTessBaseAPI=lambda lang: nullcontext(Reader()))
    )
    return seen


def _parse(content, language="eng", limit=5):
    return _parse_content(
        content,
        "application/pdf",
        pdf_mode="layout_ocr",
        ocr_language=language,
        max_pdf_pages=limit,
        max_parsed_chars=512,
    )


def test_scan_v1_keeps_original_pages_and_source_offsets(scan_v1, recognize_v1):
    content = scan_v1(*_V1)
    assert not list(layout_blocks(content, 3, None))
    first, last = _parse(content).blocks
    assert (first.text, last.text) == (_V1[0], _V1[2])
    assert recognize_v1 == [(1200, 400), (1200, 400)]
    for page, block, value in ((1, first, "42 L"), (3, last, "15 kg")):
        start = block.text.index(value)
        loc = source_slice_locator(block, start, start + len(value))
        assert loc["page"] == page and loc["block_index"] == 0
        assert loc["block_kind"] == "ocr" and loc["bbox"] == [0, 0, 1000, 1000]
        assert _V1[page - 1][loc["char_start"] : loc["char_end"]] == value


def test_scan_v1_mixed_crop_has_original_page_coordinates(scan_v1, recognize_v1):
    writer = PdfWriter()
    writer.append(BytesIO(scan_v1("")))
    page = writer.add_page(PdfReader(BytesIO(pdf(native=True))).pages[0])
    image = PdfReader(BytesIO(scan_v1(_V1[2]))).pages[0]
    page.merge_transformed_page(image, Transformation().scale(0.5).translate(30, 60))
    data = BytesIO()
    writer.write(data)
    left, right, scan = _parse(data.getvalue()).blocks
    assert [b.text for b in (left, right, scan)] == ["Left", "Right", _V1[2]]
    assert all(b.locator["page"] == 2 for b in (left, right, scan))
    assert scan.locator["block_index"] == 2 and scan.locator["block_kind"] == "ocr"
    assert scan.locator["bbox"] == [100, 560, 820, 800]
    assert left.locator["bbox"][3] < scan.locator["bbox"][1]
    assert recognize_v1 == [(600, 200)]


def test_scan_v1_image_free_separator_keeps_page_number(scan_v1, recognize_v1):
    writer = PdfWriter()
    writer.append(BytesIO(scan_v1(_V1[0])))
    writer.add_blank_page(width=300, height=300)
    writer.append(BytesIO(scan_v1(_V1[2])))
    data = BytesIO()
    writer.write(data)
    assert [(b.locator["page"], b.text) for b in _parse(data.getvalue()).blocks] == [
        (1, _V1[0]),
        (3, _V1[2]),
    ]
    assert len(recognize_v1) == 2


def test_scan_v1_blank_needs_no_model_but_counts_toward_limits(scan_v1, monkeypatch):
    monkeypatch.setitem(sys.modules, "tesserocr", None)
    content = scan_v1("", "")
    assert not list(layout_blocks(content, 2, "eng"))
    with pytest.raises(DocumentParseError, match="no usable text"):
        _parse(content)
    with pytest.raises(DocumentParseError) as error:
        _parse(content, limit=1)
    assert error.value.code == "RESOURCE_LIMIT_EXCEEDED"
    native = _parse(pdf(native=True))
    assert [block.text for block in native.blocks] == ["Left", "Right"]


@pytest.mark.parametrize("fault", ["renderer", "engine", "language", "startup"])
def test_scan_v1_child_rejects_unavailable_ocr_without_partial_text(
    scan_v1, recognize_v1, tmp_path, monkeypatch, fault
):
    def startup(lang):
        raise RuntimeError("private-model-path")

    if fault == "renderer":
        monkeypatch.setitem(sys.modules, "pypdfium2", None)
    elif fault == "engine":
        monkeypatch.setitem(sys.modules, "tesserocr", None)
    elif fault == "startup":
        monkeypatch.setattr(sys.modules["tesserocr"], "PyTessBaseAPI", startup)
    writer = PdfWriter()
    writer.append(BytesIO(pdf(native=True)))
    writer.append(BytesIO(scan_v1(_V1[0])))
    source, output = tmp_path / "scan-v1.pdf", tmp_path / "result.json"
    writer.write(source)
    # This fixture injects OCR adapters in the pytest process. Never put
    # pytest itself in a child-only Job or change its process-wide rlimits.
    install_limits = Mock()
    monkeypatch.setattr(parser_child, "limit_child", install_limits)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "parser_child",
            str(source),
            str(output),
            "application/pdf",
            "2",
            "512",
            "0",
            "layout_ocr",
            "eng+missing",
            "10",
            str(source.stat().st_size),
        ],
    )
    parser_child.main()
    install_limits.assert_called_once_with(10.0)
    result = json.loads(output.read_text(encoding="utf-8"))
    assert set(result) == {"ok", "code", "message"}
    assert result["ok"] is False and result["code"] == "PARSE_FAILED"
    assert "OCR" in result["message"]
    assert all(token not in result["message"] for token in ("private", "Left", "missing"))
    assert not recognize_v1
