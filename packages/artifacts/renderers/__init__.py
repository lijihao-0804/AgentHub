"""Deterministic export renderers (Markdown, Word .docx, CSV) for artifacts."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote
from uuid import UUID

from packages.artifacts.renderers.csv import render_csv
from packages.artifacts.renderers.docx import render_docx
from packages.artifacts.renderers.markdown import render_markdown
from packages.artifacts.schemas import validate_artifact_content
from packages.core.errors.exceptions import AgentHubError

EXPORT_FORMAT_MD = "md"
EXPORT_FORMAT_DOCX = "docx"
EXPORT_FORMAT_CSV = "csv"
EXPORT_FORMATS = frozenset({EXPORT_FORMAT_MD, EXPORT_FORMAT_DOCX, EXPORT_FORMAT_CSV})

ARTIFACT_EXPORT_FORMAT_UNSUPPORTED = "ARTIFACT_EXPORT_FORMAT_UNSUPPORTED"

_MEDIA_TYPES = {
    EXPORT_FORMAT_MD: "text/markdown; charset=utf-8",
    EXPORT_FORMAT_DOCX: (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    ),
    EXPORT_FORMAT_CSV: "text/csv; charset=utf-8",
}

_SAFE_ASCII_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True, slots=True)
class RenderedExport:
    content: bytes
    media_type: str
    filename: str
    content_disposition: str


def _build_filenames(title: str, artifact_type: str, ext: str) -> tuple[str, str]:
    clean_title = " ".join(title.strip().split())[:80] or artifact_type.replace(".", "-")
    utf8_name = f"{clean_title}.{ext}"
    ascii_stem = _SAFE_ASCII_RE.sub("-", clean_title).strip("-.") or artifact_type.replace(".", "-")
    ascii_name = f"{ascii_stem[:60]}.{ext}"
    disposition = (
        f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(utf8_name)}'
    )
    return utf8_name, disposition


def render_artifact_export(
    artifact_type: str,
    title: str,
    content: dict[str, Any],
    *,
    fmt: str,
    artifact_id: UUID | str | None = None,
    created_at: datetime | None = None,
) -> RenderedExport:
    """Validate and deterministically render one artifact into md, docx, or csv."""
    normalized = fmt.strip().lower()
    if normalized not in EXPORT_FORMATS:
        raise AgentHubError(
            ARTIFACT_EXPORT_FORMAT_UNSUPPORTED,
            f"Unsupported export format '{fmt}'. Supported formats: csv, docx, md.",
            422,
        )
    validated = validate_artifact_content(artifact_type, content)
    filename, disposition = _build_filenames(title, artifact_type, normalized)

    if normalized == EXPORT_FORMAT_MD:
        payload = render_markdown(
            artifact_type,
            title,
            validated,
            artifact_id=artifact_id,
            created_at=created_at,
        ).encode("utf-8")
    elif normalized == EXPORT_FORMAT_DOCX:
        payload = render_docx(
            artifact_type,
            title,
            validated,
            artifact_id=artifact_id,
            created_at=created_at,
        )
    else:
        payload = render_csv(artifact_type, title, validated)

    return RenderedExport(
        content=payload,
        media_type=_MEDIA_TYPES[normalized],
        filename=filename,
        content_disposition=disposition,
    )


__all__ = [
    "ARTIFACT_EXPORT_FORMAT_UNSUPPORTED",
    "EXPORT_FORMATS",
    "EXPORT_FORMAT_CSV",
    "EXPORT_FORMAT_DOCX",
    "EXPORT_FORMAT_MD",
    "RenderedExport",
    "render_artifact_export",
]
