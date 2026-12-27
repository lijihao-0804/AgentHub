"""Killable, provider-neutral document parsing contracts and adapters."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from io import BytesIO
from pathlib import Path
from typing import BinaryIO, Protocol

from packages.knowledge.adapters.office import OFFICE_MEDIA_TYPES, office_blocks
from packages.knowledge.adapters.pdf_layout import layout_blocks
from packages.knowledge.blob_store import LocalBlobStore
from packages.knowledge.mineru_parser import mineru_blocks
from packages.knowledge.parser_types import (
    MAX_STRUCTURED_BLOCKS,
    MAX_TABLE_CELLS,
    DocumentParseError,
    ParsedBlock,
    ParsedDocument,
    structure_limit,
    text_limit,
)
from packages.knowledge.table_parser import delimited_blocks, table_continuations

_PROJECT_ROOT = str(Path(__file__).resolve().parents[2])


class DocumentParser(Protocol):
    async def parse(self, content: bytes, *, media_type: str) -> ParsedDocument: ...


def _structured_document(blocks: Iterable[ParsedBlock], max_chars: int) -> ParsedDocument:
    collected = []
    chars = cells = 0
    for block in blocks:
        chars += len(block.text)
        if chars > max_chars:
            raise text_limit()
        cells += len(block.locator.get("cells", ()))
        if len(collected) >= MAX_STRUCTURED_BLOCKS or cells > MAX_TABLE_CELLS:
            raise structure_limit()
        # JSON escapes can introduce NULs or lone surrogates even after UTF-8 decoding.
        if "\x00" in block.text:
            raise DocumentParseError("PARSE_FAILED", "The parsed text contains invalid characters.")
        try:
            block.text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise DocumentParseError(
                "PARSE_FAILED", "The parsed text is not valid Unicode."
            ) from exc
        collected.append(block)
    if not collected:
        raise DocumentParseError("PARSE_FAILED", "The document contains no usable text or cells.")
    return ParsedDocument(tuple(collected))


def _parse_content(
    content: bytes,
    media_type: str,
    *,
    max_pdf_pages: int,
    max_parsed_chars: int,
    office_enabled: bool = False,
    pdf_mode: str = "plain",
    ocr_language: str = "eng",
) -> ParsedDocument:
    if (office_enabled and media_type in OFFICE_MEDIA_TYPES.values()) or (
        media_type == "application/pdf" and pdf_mode != "plain"
    ):
        try:
            blocks_iter = (
                layout_blocks(
                    content, max_pdf_pages, ocr_language if pdf_mode == "layout_ocr" else None
                )
                if media_type == "application/pdf"
                else office_blocks(content, media_type, max_pdf_pages, max_parsed_chars)
            )
            return _structured_document(blocks_iter, max_parsed_chars)
        except DocumentParseError:
            raise
        except Exception as exc:
            raise DocumentParseError("PARSE_FAILED", "The document could not be parsed.") from exc

    if media_type in {
        "text/plain",
        "text/markdown",
        "text/csv",
        "text/tab-separated-values",
        "application/json",
    }:
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise DocumentParseError("PARSE_FAILED", "The text file is not valid UTF-8.") from exc
        if "\x00" in text:
            raise DocumentParseError("PARSE_FAILED", "The text file contains invalid characters.")
        if media_type == "application/json":
            return _structured_document(
                table_continuations(
                    mineru_blocks(text, max_pages=max_pdf_pages, max_chars=max_parsed_chars),
                    max_parsed_chars,
                ),
                max_parsed_chars,
            )
        if media_type in {"text/csv", "text/tab-separated-values"}:
            return _structured_document(
                delimited_blocks(
                    text,
                    delimiter="," if media_type == "text/csv" else "\t",
                    max_chars=max_parsed_chars,
                ),
                max_parsed_chars,
            )
        if len(text) > max_parsed_chars:
            raise text_limit()
        if not text.strip():
            raise DocumentParseError("PARSE_FAILED", "The document contains no usable text.")
        return ParsedDocument(
            blocks=(
                ParsedBlock(
                    text=text,
                    locator={"type": "text_range", "char_start": 0, "char_end": len(text)},
                ),
            )
        )

    if media_type != "application/pdf":
        raise DocumentParseError("UNSUPPORTED_FILE", "The document type is not supported.")

    try:
        from pypdf import PdfReader

        reader = PdfReader(BytesIO(content), strict=False)
        if len(reader.pages) > max_pdf_pages:
            raise DocumentParseError(
                "RESOURCE_LIMIT_EXCEEDED", "The PDF exceeds the configured page limit."
            )
        blocks: list[ParsedBlock] = []
        parsed_chars = 0
        for page_number, page in enumerate(reader.pages, start=1):
            page_text = page.extract_text() or ""
            if "\x00" in page_text:
                raise DocumentParseError("PARSE_FAILED", "The PDF contains invalid characters.")
            page_text.encode("utf-8")
            parsed_chars += len(page_text)
            if parsed_chars > max_parsed_chars:
                raise DocumentParseError(
                    "RESOURCE_LIMIT_EXCEEDED",
                    "The parsed document exceeds the configured limit.",
                )
            if page_text.strip():
                blocks.append(
                    ParsedBlock(
                        text=page_text,
                        locator={"type": "page", "page": page_number},
                    )
                )
    except DocumentParseError:
        raise
    except Exception as exc:
        raise DocumentParseError("PARSE_FAILED", "The PDF could not be parsed.") from exc

    if not blocks:
        raise DocumentParseError(
            "PARSE_FAILED",
            "The PDF contains no extractable text. Upload a MinerU content list for scanned pages.",
        )
    return ParsedDocument(blocks=tuple(blocks))


class ProcessDocumentParser:
    """Run untrusted parsing in a killable subprocess."""

    def __init__(
        self,
        *,
        timeout_seconds: float,
        max_pdf_pages: int,
        max_parsed_chars: int,
        max_input_bytes: int = 10 * 1024 * 1024,
        office_enabled: bool = False,
        pdf_mode: str = "plain",
        ocr_language: str = "eng",
    ) -> None:
        if pdf_mode not in ("plain", "layout", "layout_ocr") or not re.fullmatch(
            r"[A-Za-z0-9_]{1,32}(?:[+][A-Za-z0-9_]{1,32}){0,3}", ocr_language
        ):
            raise ValueError("Invalid PDF parser configuration")
        self.max_input_bytes = max_input_bytes
        self.office_enabled = office_enabled
        self.pdf_mode = pdf_mode
        self.ocr_language = ocr_language
        self.timeout_seconds = timeout_seconds
        self.max_pdf_pages = max_pdf_pages
        self.max_parsed_chars = max_parsed_chars

    async def parse(self, content: bytes, *, media_type: str) -> ParsedDocument:
        return await asyncio.to_thread(self._parse, content, media_type)

    async def parse_blob(
        self, store: LocalBlobStore, blob_key: str, *, media_type: str
    ) -> ParsedDocument:
        # The file handle pins the same validated file through subprocess startup.
        # No bytearray, full parent copy, or second staging file in the worker.
        def parse_local() -> ParsedDocument:
            with store.open_reader(blob_key) as source:
                return self._parse(source, media_type)

        return await asyncio.to_thread(parse_local)

    def _parse(self, content: bytes | BinaryIO, media_type: str) -> ParsedDocument:
        size = len(content) if isinstance(content, bytes) else os.fstat(content.fileno()).st_size
        if size > self.max_input_bytes:
            raise DocumentParseError("RESOURCE_LIMIT_EXCEEDED", "Document byte limit exceeded.")
        # Avoid propagating provider credentials to native document libraries.
        allowed = {
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "TEMP",
            "TMP",
            "TMPDIR",
            "LANG",
            "LC_ALL",
            "TESSDATA_PREFIX",
            "LD_LIBRARY_PATH",
        }
        env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
        env.update(
            PYTHONPATH=_PROJECT_ROOT,
            PYTHONNOUSERSITE="1",
            OMP_THREAD_LIMIT="1",
            OPENBLAS_NUM_THREADS="1",
        )
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "document"
            result_path = Path(directory) / "result"
            if isinstance(content, bytes):
                input_path.write_bytes(content)
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "packages.knowledge.parser_child",
                    os.fspath(input_path) if isinstance(content, bytes) else "-",
                    os.fspath(result_path),
                    media_type,
                    str(self.max_pdf_pages),
                    str(self.max_parsed_chars),
                    "1" if self.office_enabled else "0",
                    self.pdf_mode,
                    self.ocr_language,
                    str(self.timeout_seconds),
                    str(size),
                ],
                cwd=_PROJECT_ROOT,
                env=env,
                start_new_session=os.name == "posix",
                stdin=subprocess.DEVNULL if isinstance(content, bytes) else content,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                process.wait(timeout=self.timeout_seconds)
            except subprocess.TimeoutExpired as exc:
                if os.name == "posix":
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    # Closing the child's last Job handle also stops its descendants.
                    process.kill()
                process.wait(timeout=2)
                raise DocumentParseError(
                    "PARSE_TIMEOUT", "Document parsing exceeded the time limit."
                ) from exc
            if process.returncode != 0:
                raise DocumentParseError("PARSE_FAILED", "The document could not be parsed.")
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise DocumentParseError(
                    "PARSE_FAILED", "The document could not be parsed."
                ) from exc

        if not result.get("ok"):
            raise DocumentParseError(result["code"], result["message"])
        return ParsedDocument(
            blocks=tuple(
                ParsedBlock(text=item["text"], locator=dict(item["locator"]))
                for item in result["blocks"]
            )
        )


__all__ = [
    "DocumentParseError",
    "DocumentParser",
    "ParsedBlock",
    "ParsedDocument",
    "ProcessDocumentParser",
]
