"""Local layout and OCR. All native code runs inside the killable parser child."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing
from io import BytesIO
from math import ceil, floor
from typing import Any

from packages.knowledge.parser_types import DocumentParseError, ParsedBlock, structure_limit


def _recognize(image: Any, engine: Any) -> str:
    engine.SetImage(image)
    text = engine.GetUTF8Text().strip()
    if text:
        return text
    # Automatic segmentation can discard a skewed scan entirely. Retry once
    # on the same pixels and restore the shared engine for the next page.
    from tesserocr import PSM

    mode = engine.GetPageSegMode()
    try:
        engine.SetPageSegMode(PSM.SINGLE_BLOCK)
        engine.SetImage(image)
        return engine.GetUTF8Text().strip()
    finally:
        engine.SetPageSegMode(mode)


def _ocr_page(page: Any, read: Callable[[Any], str], region: Any = None) -> str:
    # Measure with the same renderer used for allocation, including page rotation.
    scale = 200 / 72
    width, height = (ceil(v * scale) for v in page.get_size())
    if min(width, height) < 1 or max(width, height) > 10000 or width * height > 16000000:
        raise structure_limit()
    with closing(page.render(scale=scale, grayscale=True)) as bitmap, bitmap.to_pil() as image:
        if region is None:
            return read(image)
        left, bottom, right, top = region
        with image.crop(
            (left * scale, height - top * scale, right * scale, height - bottom * scale)
        ) as crop:
            return read(crop)


def _page_box(page: Any, bounds: tuple) -> list[int]:
    """Original page region in the same top-left 0..1000 space as MinerU."""
    left, bottom, right, top = bounds
    values = (
        floor(1000 * left / page.width),
        floor(1000 * (page.height - top) / page.height),
        ceil(1000 * right / page.width),
        ceil(1000 * (page.height - bottom) / page.height),
    )
    return [min(1000, max(0, value)) for value in values]


def _load_ocr(stack: ExitStack, language: str) -> Any:
    try:
        from tesserocr import PyTessBaseAPI

        engine = stack.enter_context(PyTessBaseAPI(lang=language))
        loaded = engine.GetLoadedLanguages()
    except (ImportError, OSError, RuntimeError):
        raise DocumentParseError("PARSE_FAILED", "The local OCR engine is unavailable.") from None
    # Tesseract can initialize with only a subset of the requested models.
    if not set(language.split("+")).issubset(loaded):
        raise DocumentParseError("PARSE_FAILED", "A configured OCR language is unavailable.")
    return engine


def _boxes(container: Any, images: list) -> Iterator[tuple[str, tuple]]:
    from pdfminer.layout import LTFigure, LTImage, LTTextContainer

    for item in container:
        if isinstance(item, LTTextContainer):
            if text := item.get_text().strip():
                yield text, item.bbox
        elif isinstance(item, LTFigure):
            yield from _boxes(item, images)
        elif isinstance(item, LTImage) and len(images) < 2:
            images.append(item.bbox)


def _scan_region(page: Any, images: list, native: list):
    # One substantial, separate scan only. Avoid logos, overlaid text layers
    # and unbounded OCR calls on tiled or image-heavy pages.
    if len(images) != 1:
        return None
    x, y, right, top = images[0]
    if not (0 <= x < right <= page.width and 0 <= y < top <= page.height):
        return None
    if (right - x) * (top - y) < 0.1 * page.width * page.height:
        return None
    if any(x < b and a < right and y < d and c < top for a, c, b, d in native):
        return None
    return images[0]


def layout_blocks(content: bytes, max_pages: int, language: str | None) -> Iterator[ParsedBlock]:
    from pdfminer.high_level import extract_pages
    from pdfminer.layout import LAParams

    if not content.startswith(b"%PDF-"):
        raise ValueError("Invalid PDF")
    with ExitStack() as stack:
        renderer = engine = None

        def read_scan(image: Any) -> str:
            nonlocal engine
            # Exclude uniform embedded scans and blank separator pages before
            # opening Tesseract. Retain the existing standalone vector PDF probe.
            low, high = image.getextrema()
            if low == high and (images or len(renderer) > 1):
                return ""
            if engine is None:
                assert language
                engine = _load_ocr(stack, language)
            return _recognize(image, engine)

        pages = extract_pages(
            BytesIO(content),
            maxpages=max_pages + 1,
            laparams=LAParams(boxes_flow=0.5, all_texts=True),
        )
        for number, page in enumerate(pages, 1):
            if number > max_pages:
                raise DocumentParseError("RESOURCE_LIMIT_EXCEEDED", "PDF page limit exceeded.")
            images, native = [], []
            for index, (text, bounds) in enumerate(_boxes(page, images)):
                native.append(bounds)
                yield ParsedBlock(
                    text,
                    {
                        "type": "page",
                        "page": number,
                        "block_index": index,
                        "block_kind": "text",
                        "bbox": _page_box(page, bounds),
                    },
                )
            region = _scan_region(page, images, native) if native and language else None
            if language and (not native or region is not None):
                if renderer is None:
                    try:
                        import pypdfium2
                    except (ImportError, OSError):
                        raise DocumentParseError(
                            "PARSE_FAILED", "The local OCR renderer is unavailable."
                        ) from None

                    renderer = stack.enter_context(closing(pypdfium2.PdfDocument(content)))
                    if len(renderer) > max_pages:
                        raise structure_limit()
                with closing(renderer[number - 1]) as raster_page:
                    if region is not None and any(
                        abs(a - b) > 0.01
                        for a, b in zip(
                            raster_page.get_size(), (page.width, page.height), strict=True
                        )
                    ):
                        continue
                    text = _ocr_page(raster_page, read_scan, region)
                if text:
                    yield ParsedBlock(
                        text,
                        {
                            "type": "page",
                            "page": number,
                            "block_index": len(native),
                            "block_kind": "ocr",
                            # The engine returns one text block per render, not
                            # word boxes. Never attribute a crop to the whole page.
                            "bbox": _page_box(page, region) if region else [0, 0, 1000, 1000],
                        },
                    )
