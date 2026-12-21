import os
import sys
from contextlib import nullcontext
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from packages.knowledge.adapters.office import OFFICE_MEDIA_TYPES
from packages.knowledge.parser import DocumentParseError, ProcessDocumentParser, _parse_content


def package(parts):
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        for name, xml in parts.items():
            archive.writestr(name, xml)
    return stream.getvalue()


def parser(**kwargs):
    return ProcessDocumentParser(timeout_seconds=15, max_pdf_pages=1, max_parsed_chars=80, **kwargs)


def presentation(excel):
    folder, main, selector, item, target = (
        ("xl", "workbook.xml", "sheets", "sheet", "worksheets/sheet2.xml")
        if excel
        else ("ppt", "presentation.xml", "sldIdLst", "sldId", "slides/slide2.xml")
    )
    return package(
        {
            f"{folder}/{main}": f'<root xmlns:r="urn:r"><{selector}>'
            f'<{item} r:id="a"/></{selector}></root>',
            f"{folder}/_rels/{main}.rels": f"<Relationships>"
            f'<Relationship Id="a" Target="{target}"/></Relationships>',
            f"{folder}/{target}": (
                '<worksheet><sheetData><row r="5"><c t="s"><v>0</v></c>'
                "<c><f>secret</f><v>7</v></c></row></sheetData></worksheet>"
                if excel
                else "<sld><p><t>Slide</t></p></sld>"
            ),
            "xl/sharedStrings.xml": "<sst><si><t>Label</t></si></sst>",
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extension,content,expected",
    [
        (
            ".docx",
            package(
                {
                    "word/document.xml": '<w:document xmlns:w="urn:w"><w:p>'
                    "<w:t>Hello</w:t><w:t>!</w:t></w:p></w:document>"
                }
            ),
            "Hello!",
        ),
        (".xlsx", presentation(True), "Label | 7"),
        (".pptx", presentation(False), "Slide"),
        (".html", b"<script>secret</script><p>safe &amp; sound</p>", "safe & sound"),
    ],
)
async def test_isolated_office(extension, content, expected):
    mime = OFFICE_MEDIA_TYPES[extension]
    with pytest.raises(DocumentParseError) as error:
        await parser().parse(content, media_type=mime)
    assert error.value.code == "UNSUPPORTED_FILE"
    result = await parser(office_enabled=True).parse(content, media_type=mime)
    assert [b.text for b in result.blocks] == [expected]
    if extension == ".xlsx":
        assert result.blocks[0].locator["row"] == 5
    if extension == ".pptx":
        assert result.blocks[0].locator["slide"] == 1


@pytest.mark.parametrize(
    "parts",
    [
        {
            "word/document.xml": '<!DOCTYPE document [<!ENTITY x "secret">]>'
            "<document><p><t>&x;</t></p></document>"
        },
        {"word/document.xml": "<document><p><t>secret</t></p></document>", "../bad": ""},
        {
            "word/document.xml": "<document><p><t>secret</t></p></document>",
            "word/vbaProject.bin": "",
        },
    ],
)
def test_reject_active_packages(parts):
    with pytest.raises(DocumentParseError) as error:
        _parse_content(
            package(parts),
            OFFICE_MEDIA_TYPES[".docx"],
            office_enabled=True,
            max_pdf_pages=1,
            max_parsed_chars=80,
        )
    assert error.value.code == "PARSE_FAILED"
    assert "secret" not in str(error.value)


def pdf(pages=1, native=False, *, commands=None):
    writer = PdfWriter()
    for _ in range(pages):
        page = writer.add_blank_page(width=300, height=300)
        if native:
            stream = DecodedStreamObject()
            stream.set_data(commands or b"BT /F1 10 Tf 10 250 Td (Left) Tj 180 0 Td (Right) Tj ET")
            page[NameObject("/Contents")] = writer._add_object(stream)
            font = DictionaryObject(
                {
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }
            )
            page[NameObject("/Resources")] = DictionaryObject(
                {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
            )
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.mark.asyncio
async def test_layout_subprocess_and_limits():
    pytest.importorskip("pdfminer")
    result = await parser(pdf_mode="layout").parse(pdf(native=True), media_type="application/pdf")
    assert [b.text for b in result.blocks] == ["Left", "Right"]
    for content, mime in [
        (pdf(2), "application/pdf"),
        (b"a" * 81, "text/html"),
        (b"x" * 4097, "text/html"),
    ]:
        with pytest.raises(DocumentParseError) as error:
            await parser(pdf_mode="layout", office_enabled=True, max_input_bytes=4096).parse(
                content, media_type=mime
            )
        assert error.value.code == "RESOURCE_LIMIT_EXCEEDED"


def test_local_ocr_only_on_empty_pages(monkeypatch):
    pytest.importorskip("pdfminer")
    pytest.importorskip("pypdfium2")
    images = []
    engine = SimpleNamespace(
        SetImage=lambda image: images.append(image.size),
        GetUTF8Text=lambda: "Recognized",
        GetLoadedLanguages=lambda: ["eng"],
    )
    monkeypatch.setitem(
        sys.modules, "tesserocr", SimpleNamespace(PyTessBaseAPI=lambda lang: nullcontext(engine))
    )
    for native in (True, False):
        result = _parse_content(
            pdf(native=native),
            "application/pdf",
            pdf_mode="layout_ocr",
            max_pdf_pages=1,
            max_parsed_chars=80,
        )
        assert result.blocks[0].text == ("Left" if native else "Recognized")
    assert images == [(834, 834)]
    with pytest.raises(DocumentParseError, match="OCR language") as error:
        _parse_content(
            pdf(),
            "application/pdf",
            pdf_mode="layout_ocr",
            ocr_language="chi_sim+eng",
            max_pdf_pages=1,
            max_parsed_chars=80,
        )
    assert error.value.code == "PARSE_FAILED"
    assert images == [(834, 834)]


def test_expansion_limit(monkeypatch):
    monkeypatch.setattr("packages.knowledge.adapters.office._MAX_EXPANDED", 5)
    with pytest.raises(DocumentParseError) as error:
        _parse_content(
            package({"word/document.xml": "<document/>"}),
            OFFICE_MEDIA_TYPES[".docx"],
            office_enabled=True,
            max_pdf_pages=1,
            max_parsed_chars=80,
        )
    assert error.value.code == "RESOURCE_LIMIT_EXCEEDED"


def test_parser_composition_and_ocr_guard():
    from packages.core.config.settings import Settings
    from packages.knowledge.adapters.pdf_layout import _ocr_page
    from packages.knowledge.composition import document_parser_from_settings

    settings = Settings(testing=True).model_copy(
        update={
            "knowledge_office_enabled": True,
            "knowledge_pdf_mode": "layout_ocr",
            "knowledge_ocr_language": "chi_sim+eng",
            "knowledge_max_upload_bytes": 32,
        }
    )
    configured = document_parser_from_settings(settings)
    assert configured.office_enabled and configured.pdf_mode == "layout_ocr"
    assert configured.ocr_language == "chi_sim+eng"
    assert configured.max_input_bytes == 32
    with pytest.raises(ValueError):
        parser(ocr_language="../bad")
    with pytest.raises(DocumentParseError) as error:
        _ocr_page(SimpleNamespace(get_size=lambda: (5000, 5000)), None)
    assert error.value.code == "RESOURCE_LIMIT_EXCEEDED"


def office_result(ext, content, *, pages=1, chars=160):
    return _parse_content(
        content,
        OFFICE_MEDIA_TYPES[ext],
        office_enabled=True,
        max_pdf_pages=pages,
        max_parsed_chars=chars,
    )


def test_office_separators_nested_paragraphs_and_page_limits():
    word = package(
        {
            "word/document.xml": (
                '<w:document xmlns:w="urn:w"><w:p><w:r><w:t>A</w:t><w:tab/><w:t>B</w:t>'
                '<w:br/><w:t>C</w:t><w:br w:type="page"/><w:lastRenderedPageBreak/>'
                "<w:t>D</w:t><w:txbxContent><w:p><w:t>Box</w:t></w:p></w:txbxContent>"
                "</w:r></w:p></w:document>"
            )
        }
    )
    with pytest.raises(DocumentParseError) as error:
        office_result(".docx", word)
    assert error.value.code == "RESOURCE_LIMIT_EXCEEDED"
    assert [b.text for b in office_result(".docx", word, pages=2).blocks] == ["A\tB\nC\nD", "Box"]
    with pytest.raises(DocumentParseError) as error:
        office_result(".docx", word, pages=2, chars=9)
    assert error.value.code == "RESOURCE_LIMIT_EXCEEDED"


def test_html_omitted_head_end_and_nested_hidden_sections():
    html = (
        b"<head><title>Title</title><meta charset=utf-8><body>"
        b"<p>First</p><div hidden><div>private</div>still private</div>"
        b"<template><template>inner</template>outer</template>"
        b"<img hidden src='unread'><p>Last</p></body>"
    )
    assert [b.text for b in office_result(".html", html).blocks] == ["First", "Last"]
    implicit = b"<head><title>Title</title>Text <b>remaining</b>"
    assert office_result(".html", implicit).blocks[0].text == "Text remaining"


@pytest.mark.parametrize("flag", ["0", "false", "off", "1"])
def test_word_paragraph_pagination(flag):
    content = package(
        {
            "word/document.xml": (
                '<w:document xmlns:w="urn:w"><w:p><w:pPr><w:pageBreakBefore/></w:pPr>'
                "<w:t>One</w:t></w:p><w:p><w:pPr>"
                f'<w:pageBreakBefore w:val="{flag}"/></w:pPr><w:t>Two</w:t></w:p></w:document>'
            )
        }
    )
    if flag == "1":
        with pytest.raises(DocumentParseError) as error:
            office_result(".docx", content)
        assert error.value.code == "RESOURCE_LIMIT_EXCEEDED"
    else:
        assert [b.text for b in office_result(".docx", content).blocks] == ["One", "Two"]


def test_sparse_sheet_does_not_shift_values_under_another_heading():
    with ZipFile(BytesIO(presentation(True))) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    parts["xl/worksheets/sheet2.xml"] = (
        '<worksheet><sheetData><row r="2"><c r="A2"><v>2026</v></c>'
        '<c r="C2"><v>30</v></c></row><row r="3"><c r="XFD3"><v>99</v></c>'
        "</row></sheetData></worksheet>"
    )
    content = package(parts)
    blocks = office_result(".xlsx", content).blocks
    assert [b.text for b in blocks] == ["2026 | [C2] 30", "[XFD3] 99"]
    with pytest.raises(DocumentParseError) as error:
        office_result(".xlsx", content, chars=15)
    assert error.value.code == "RESOURCE_LIMIT_EXCEEDED"


@pytest.mark.asyncio
@pytest.mark.parametrize("ext", [".docx", ".pptx", ".xlsx"])
async def test_real_office_writers_through_parser_child(ext):
    if ext == ".docx":
        doc = pytest.importorskip("docx").Document()
        doc.add_paragraph("North\tSouth\n2025")
        doc.add_page_break()
        doc.add_paragraph("Second page")
        expected = ["North\tSouth\n2025", "Second page"]
    elif ext == ".pptx":
        pptx = pytest.importorskip("pptx")
        doc = pptx.Presentation()
        for text in ("Left\vRight", "Next"):
            slide = doc.slides.add_slide(doc.slide_layouts[6])
            slide.shapes.add_textbox(0, 0, 1000000, 1000000).text = text
        expected = ["Left\nRight", "Next"]
    else:
        doc = pytest.importorskip("openpyxl").Workbook()
        doc.active.append(["Year", "Revenue", "Costs"])
        doc.active.append([2026, None, 30])
        doc.create_sheet("Second").append(["Next"])
        expected = ["Year | Revenue | Costs", "2026 | [C2] 30", "Next"]
    stream = BytesIO()
    doc.save(stream)
    mime = OFFICE_MEDIA_TYPES[ext]
    with pytest.raises(DocumentParseError) as error:
        await parser(office_enabled=True).parse(stream.getvalue(), media_type=mime)
    assert error.value.code == "RESOURCE_LIMIT_EXCEEDED"
    configured = ProcessDocumentParser(
        timeout_seconds=30, max_pdf_pages=2, max_parsed_chars=256, office_enabled=True
    )
    result = await configured.parse(stream.getvalue(), media_type=mime)
    assert [b.text for b in result.blocks] == expected
    if ext != ".docx":
        assert result.blocks[-1].locator["slide" if ext == ".pptx" else "sheet"] == 2


@pytest.mark.asyncio
async def test_two_columns_keep_reading_order_despite_interleaved_drawing():
    pytest.importorskip("pdfminer")
    commands = " ".join(
        f"BT /F1 10 Tf {x} {250 - i * 12} Td ({name}{i}) Tj ET"
        for i in range(3)
        for x, name in ((10, "Left"), (175, "Right"))
    )
    result = await parser(pdf_mode="layout").parse(
        pdf(native=True, commands=commands.encode("ascii")), media_type="application/pdf"
    )
    assert [b.text for b in result.blocks] == ["Left0\nLeft1\nLeft2", "Right0\nRight1\nRight2"]
    assert [b.locator["block_index"] for b in result.blocks] == [0, 1]


@pytest.mark.asyncio
async def test_real_english_ocr_in_child_on_mixed_native_and_scanned_pages():
    # Use only a preinstalled local language pack. Never fetch data in a test.
    prefix = os.environ.get("TESSDATA_PREFIX")
    if not prefix or not (Path(prefix) / "eng.traineddata").is_file():
        pytest.skip("TESSDATA_PREFIX with eng.traineddata required")
    if not all(find_spec(name) for name in ("pdfminer", "pypdfium2", "tesserocr")):
        pytest.skip("requires the OCR extra")
    pytest.importorskip("PIL", minversion="10.1")
    from PIL import Image, ImageDraw, ImageFont

    scan = BytesIO()
    with Image.new("RGB", (1200, 360), "white") as image:
        ImageDraw.Draw(image).text(
            (90, 95), "ORBIT 2026", font=ImageFont.load_default(size=120), fill="black"
        )
        image.save(scan, "PDF", resolution=200.0)
    writer = PdfWriter()
    writer.append(BytesIO(pdf(native=True)))
    writer.append(BytesIO(scan.getvalue()))
    combined = BytesIO()
    writer.write(combined)
    configured = ProcessDocumentParser(
        timeout_seconds=30, max_pdf_pages=2, max_parsed_chars=80, pdf_mode="layout_ocr"
    )
    result = await configured.parse(combined.getvalue(), media_type="application/pdf")
    assert [(b.text, b.locator["page"], b.locator["block_kind"]) for b in result.blocks] == [
        ("Left", 1, "text"),
        ("Right", 1, "text"),
        ("ORBIT 2026", 2, "ocr"),
    ]
    if not (Path(prefix) / "rag06missing.traineddata").exists():
        partial = parser(pdf_mode="layout_ocr", ocr_language="eng+rag06missing")
        with pytest.raises(DocumentParseError) as error:
            await partial.parse(scan.getvalue(), media_type="application/pdf")
        assert error.value.code == "PARSE_FAILED"


@pytest.mark.asyncio
async def test_chinese_scan_in_parser_child():
    prefix = os.getenv("TESSDATA_PREFIX")
    font = Path(os.getenv("RAG06_CJK_FONT", "C:/Windows/Fonts/msyh.ttc"))
    if not prefix or not (Path(prefix) / "chi_sim.traineddata").is_file() or not font.is_file():
        pytest.skip("requires local chi_sim and a Chinese font")
    for module in ("pdfminer", "pypdfium2", "tesserocr", "PIL"):
        pytest.importorskip(module)
    from PIL import Image, ImageDraw, ImageFont

    scan = BytesIO()
    with Image.new("RGB", (1200, 360), "white") as image:
        ImageDraw.Draw(image).text(
            (90, 90), "中国人民银行", font=ImageFont.truetype(str(font), 110), fill="black"
        )
        image.save(scan, "PDF", resolution=200.0)
    result = await parser(pdf_mode="layout_ocr", ocr_language="chi_sim").parse(
        scan.getvalue(), media_type="application/pdf"
    )
    (block,) = result.blocks
    assert "".join(block.text.split()) == "中国人民银行"
    assert block.locator["page"] == 1 and block.locator["block_kind"] == "ocr"


def test_word_distinct_manual_and_section_breaks():
    content = package(
        {
            "word/document.xml": (
                '<document><body><p><t>A</t><br type="page"/><t>B</t></p>'
                "<p><pPr><sectPr/></pPr><t>C</t></p><p><t>D</t></p><sectPr/></body></document>"
            )
        }
    )
    with pytest.raises(DocumentParseError) as error:
        office_result(".docx", content, pages=2)
    assert error.value.code == "RESOURCE_LIMIT_EXCEEDED"
    assert office_result(".docx", content, pages=3).blocks
