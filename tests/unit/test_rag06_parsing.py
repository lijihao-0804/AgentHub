import sys
from contextlib import nullcontext
from io import BytesIO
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


def pdf(pages=1, native=False):
    writer = PdfWriter()
    for _ in range(pages):
        page = writer.add_blank_page(width=300, height=300)
        if native:
            stream = DecodedStreamObject()
            stream.set_data(b"BT /F1 10 Tf 10 250 Td (Left) Tj 180 0 Td (Right) Tj ET")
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
        SetImage=lambda image: images.append(image.size), GetUTF8Text=lambda: "Recognized"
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
