"""Synthetic bilingual scans. Uses installed OCR language data only."""

import os
import random
from pathlib import Path

import pytest

from packages.knowledge.adapters.office import OFFICE_MEDIA_TYPES
from packages.knowledge.parser import ProcessDocumentParser

LINES = ("订单编号 ORBIT 2026", "发货日期 MAY 18", "北京仓库 CODE 7842")


def compact(text):
    return "".join(text.split())


def errors(a, b):
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        new = [i]
        for j, y in enumerate(b, 1):
            new.append(min(row[j] + 1, new[-1] + 1, row[j - 1] + (x != y)))
        row = new
    return row[-1]


@pytest.mark.asyncio
async def test_noisy_bilingual_scans(tmp_path):
    font = Path(os.getenv("RAG06_CJK_FONT", "C:/Windows/Fonts/msyh.ttc"))
    prefix = Path(os.getenv("TESSDATA_PREFIX", ""))
    if not font.is_file() or not all(
        (prefix / f"{lang}.traineddata").is_file() for lang in ("chi_sim", "eng")
    ):
        pytest.skip("requires local CJK font and Tesseract models")
    for module in ("docx", "PIL", "tesserocr", "pdfminer", "pypdfium2"):
        pytest.importorskip(module)
    from docx import Document
    from docx.shared import Inches
    from PIL import Image, ImageDraw, ImageFilter, ImageFont

    parser = ProcessDocumentParser(
        timeout_seconds=35,
        max_pdf_pages=4,
        max_parsed_chars=3000,
        office_enabled=True,
        pdf_mode="layout_ocr",
        ocr_language="chi_sim+eng",
    )
    expected = compact("".join(LINES))
    images = []
    for level, noise in enumerate((0, 0.012, 0.055, 0.12)):
        image = Image.new("RGB", (1300, 510), "white")
        draw = ImageDraw.Draw(image)
        for i, line in enumerate(LINES):
            draw.text(
                (90, 35 + i * 145), line, font=ImageFont.truetype(str(font), 76), fill="black"
            )
        if level:
            rng = random.Random(42)
            for _ in range(int(image.width * image.height * noise)):
                draw.point(
                    (rng.randrange(image.width), rng.randrange(image.height)),
                    fill=rng.choice(("black", "white")),
                )
            image = image.rotate((6 if level == 3 else level * 1.2), fillcolor="white").filter(
                ImageFilter.GaussianBlur(level * 0.8)
            )
        images.append(image)
    pdf = tmp_path / "mixed.pdf"
    images[0].save(pdf, save_all=True, append_images=images[1:], resolution=200)
    result = await parser.parse(pdf.read_bytes(), media_type="application/pdf")
    for page in range(1, 5):
        blocks = [b for b in result.blocks if b.locator["page"] == page]
        assert blocks and all(b.locator["block_kind"] == "ocr" for b in blocks)
        actual = compact("".join(b.text for b in blocks))
        print(
            "page",
            page,
            "edits",
            errors(expected, actual),
            "of",
            len(expected),
            "exact lines",
            sum(compact(x) in actual for x in LINES),
        )
        if page == 1:
            assert "ORBIT" in actual and "订单" in actual
    png = tmp_path / "scan.png"
    images[1].save(png)
    doc = Document()
    doc.add_paragraph("样本 SAMPLE")
    doc.add_picture(str(png), width=Inches(6))
    path = tmp_path / "mixed.docx"
    doc.save(path)
    result = await parser.parse(path.read_bytes(), media_type=OFFICE_MEDIA_TYPES[".docx"])
    native = compact("".join(b.text for b in result.blocks))
    assert "样本SAMPLE" in native
    print("docx embedded image lines", sum(compact(x) in native for x in LINES))


@pytest.mark.asyncio
async def test_local_word_exports():
    from packages.knowledge.parser import DocumentParseError

    if not os.getenv("RAG06_WORD_EXPORTS"):
        pytest.skip("optional synthetic Word export pair")
    root = Path(os.environ["RAG06_WORD_EXPORTS"])
    parser = ProcessDocumentParser(
        timeout_seconds=35,
        max_pdf_pages=2,
        max_parsed_chars=3000,
        office_enabled=True,
        pdf_mode="layout_ocr",
        ocr_language="chi_sim+eng",
    )
    with pytest.raises(DocumentParseError) as exc:
        await parser.parse((root / "sample.doc").read_bytes(), media_type="application/msword")
    assert exc.value.code == "UNSUPPORTED_FILE"
    result = await parser.parse((root / "sample.pdf").read_bytes(), media_type="application/pdf")
    native = compact("".join(b.text for b in result.blocks))
    print(
        "Word PDF blocks",
        [(b.locator["block_kind"], len(b.text)) for b in result.blocks],
        "image lines",
        sum(compact(x) in native for x in LINES),
    )
    assert "样本SAMPLE" in native
    assert all(compact(x) in native for x in LINES)
    assert native.count("样本SAMPLE") == 1


def test_region_rejects_overlay_logo_tiles_and_outside_page():
    from types import SimpleNamespace

    from packages.knowledge.adapters.pdf_layout import _scan_region

    page = SimpleNamespace(width=100, height=100)
    native = [(10, 80, 90, 95)]
    scan = (10, 10, 90, 75)
    assert _scan_region(page, [scan], native) == scan
    for images in [[(10, 10, 90, 85)], [(10, 10, 20, 20)], [scan, scan], [(-1, 10, 90, 75)]]:
        assert _scan_region(page, images, native) is None


@pytest.mark.parametrize("failure", [True, False])
def test_empty_ocr_retries_once_then_restores_mode(monkeypatch, failure):
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock, call

    from packages.knowledge.adapters.pdf_layout import _recognize

    monkeypatch.setitem(
        sys.modules, "tesserocr", SimpleNamespace(PSM=SimpleNamespace(SINGLE_BLOCK=6))
    )
    engine = Mock()
    engine.GetPageSegMode.return_value = 3
    engine.GetUTF8Text.side_effect = [" ", RuntimeError("synthetic") if failure else "recovered"]
    if failure:
        with pytest.raises(RuntimeError, match="synthetic"):
            _recognize(None, engine)
    else:
        assert _recognize(None, engine) == "recovered"
    assert engine.SetPageSegMode.call_args_list == [call(6), call(3)]
    assert engine.GetUTF8Text.call_count == 2
