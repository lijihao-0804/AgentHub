"""Local layout and OCR. All native code runs inside the killable parser child."""

from collections.abc import Iterator
from contextlib import ExitStack, closing
from io import BytesIO
from math import ceil
from typing import Any

from packages.knowledge.parser_types import DocumentParseError, ParsedBlock, structure_limit


def _ocr_page(page: Any, engine: Any) -> str:
    # Measure with the same renderer used for allocation, including page rotation.
    scale = 200 / 72
    width, height = (ceil(v * scale) for v in page.get_size())
    if min(width, height) < 1 or max(width, height) > 10000 or width * height > 16000000:
        raise structure_limit()
    with closing(page.render(scale=scale, grayscale=True)) as bitmap, bitmap.to_pil() as image:
        engine.SetImage(image)
        return engine.GetUTF8Text().strip()


def _boxes(container: Any) -> Iterator[str]:
    from pdfminer.layout import LTFigure, LTTextContainer

    for item in container:
        if isinstance(item, LTTextContainer):
            if text := item.get_text().strip():
                yield text
        elif isinstance(item, LTFigure):
            yield from _boxes(item)


def layout_blocks(content: bytes, max_pages: int, language: str | None) -> Iterator[ParsedBlock]:
    from pdfminer.high_level import extract_pages
    from pdfminer.layout import LAParams

    if not content.startswith(b"%PDF-"):
        raise ValueError("Invalid PDF")
    with ExitStack() as stack:
        renderer = engine = None
        pages = extract_pages(
            BytesIO(content),
            maxpages=max_pages + 1,
            laparams=LAParams(boxes_flow=0.5, all_texts=True),
        )
        for number, page in enumerate(pages, 1):
            if number > max_pages:
                raise DocumentParseError("RESOURCE_LIMIT_EXCEEDED", "PDF page limit exceeded.")
            found = False
            for index, text in enumerate(_boxes(page)):
                found = True
                yield ParsedBlock(
                    text,
                    {
                        "type": "page",
                        "page": number,
                        "block_index": index,
                        "block_kind": "text",
                    },
                )
            if not found and language:
                if renderer is None:
                    import pypdfium2
                    from tesserocr import PyTessBaseAPI

                    renderer = stack.enter_context(closing(pypdfium2.PdfDocument(content)))
                    if len(renderer) > max_pages:
                        raise structure_limit()
                    engine = stack.enter_context(PyTessBaseAPI(lang=language))
                    # Tesseract can initialize successfully with only a subset
                    # of the requested models. Do not silently lose a language.
                    if not set(language.split("+")).issubset(engine.GetLoadedLanguages()):
                        raise DocumentParseError(
                            "PARSE_FAILED", "A configured OCR language is unavailable."
                        )
                with closing(renderer[number - 1]) as raster_page:
                    text = _ocr_page(raster_page, engine)
                if text:
                    yield ParsedBlock(
                        text,
                        {"type": "page", "page": number, "block_index": 0, "block_kind": "ocr"},
                    )
