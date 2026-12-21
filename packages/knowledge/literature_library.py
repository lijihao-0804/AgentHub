"""Governed literature library (Zotero-inspired) & PaperQA2-style RAG bridge.

Architectural guarantees (AGENTS.md):
- Strict workspace isolation: every saved paper and RAG section chunk is scoped
  by ``workspace_id`` and never leaks across workspaces.
- Reuses AgentHub's ``KnowledgeService.upload_document`` (with ``knowledge_create``
  / ``knowledge_edit`` RBAC, ``append_audit``, and ``ChunkingStrategy.STRUCTURAL``)
  when ingesting into a workspace ``KnowledgeBase``.
- Historical revisions are preserved on re-ingestion (same ``document_id``).
- Provides deterministic section-level PaperQA2-style retrieval with exact
  ``[paper_id | section]`` provenance locators.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections import Counter
from collections.abc import AsyncIterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from functools import wraps
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import UUID, uuid4

from packages.core.config.settings import Settings
from packages.core.execution_context.models import WorkspaceExecutionContext
from packages.knowledge.blob_store import BlobStore
from packages.knowledge.chunking_policy import ChunkingStrategy
from packages.knowledge.queue import IngestionQueue
from packages.knowledge.research_profiles import RESEARCH_SOURCE_PROFILES, get_research_profile
from packages.knowledge.services import KnowledgeService


class ReadingStatus(StrEnum):
    TO_READ = "to_read"
    READING = "reading"
    READ = "read"


ALLOWED_READING_STATUSES = frozenset(s.value for s in ReadingStatus)

_TAXONOMY_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "agent-evaluation",
        "benchmark",
        ("tau-bench", "benchmark", "agent evaluation", "pass^k", "inspect ai", "trajectory"),
    ),
    (
        "kv-cache-inference",
        "systems",
        ("kv cache", "pagedattention", "kvquant", "quantization", "long-context", "serving"),
    ),
    (
        "rag-knowledge",
        "framework",
        ("retrieval-augmented", "rag", "citation grounding", "paperqa", "rerank"),
    ),
    (
        "clinical-ai",
        "survey",
        ("clinical", "medical", "ehr", "biomedical", "pubmed", "systematic review"),
    ),
)


def classify_paper_taxonomy(
    paper: Mapping[str, Any],
    *,
    research_profile: str | None = None,
) -> dict[str, Any]:
    """Deterministically suggest Zotero-style collection, method category, and tags."""

    haystack = " ".join(
        [
            str(paper.get("title") or ""),
            str(paper.get("abstract") or ""),
            str(paper.get("venue") or ""),
        ]
    ).lower()

    ordered_rules: list[tuple[str, str, tuple[str, ...]]] = []
    if research_profile:
        ordered_rules.extend(get_research_profile(research_profile).taxonomy_rules)
    for prof in RESEARCH_SOURCE_PROFILES.values():
        for rule in prof.taxonomy_rules:
            if rule not in ordered_rules:
                ordered_rules.append(rule)
    for rule in _TAXONOMY_RULES:
        if rule not in ordered_rules:
            ordered_rules.append(rule)

    collection = "general"
    method_category = "other"
    tags: list[str] = []

    for coll, mcat, keywords in ordered_rules:
        hits = [kw for kw in keywords if kw in haystack]
        if hits:
            if collection == "general":
                collection = coll
                method_category = mcat
            for kw in hits[:3]:
                tag = kw.replace(" ", "-")
                if tag not in tags:
                    tags.append(tag)

    year = paper.get("year")
    if isinstance(year, int):
        tags.append(f"year-{year}")
    return {
        "collection": collection,
        "method_category": method_category,
        "tags": tags[:6],
    }


@dataclass(frozen=True, slots=True)
class SavedPaperRecord:
    workspace_id: str
    paper_id: str
    title: str
    authors: tuple[str, ...]
    year: int | None
    venue: str | None
    doi: str | None
    url: str | None
    abstract: str | None
    collection: str
    method_category: str
    tags: tuple[str, ...]
    reading_status: str
    notes: str
    sections: tuple[dict[str, str], ...]
    rag_indexed: bool
    rag_document_id: str | None
    rag_knowledge_base_id: str | None
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "paper_id": self.paper_id,
            "title": self.title,
            "authors": list(self.authors),
            "year": self.year,
            "venue": self.venue,
            "doi": self.doi,
            "url": self.url,
            "abstract": self.abstract,
            "collection": self.collection,
            "method_category": self.method_category,
            "tags": list(self.tags),
            "reading_status": self.reading_status,
            "notes": self.notes,
            "sections_count": len(self.sections),
            "rag_indexed": self.rag_indexed,
            "rag_document_id": self.rag_document_id,
            "rag_knowledge_base_id": self.rag_knowledge_base_id,
            "updated_at": self.updated_at,
        }


def compile_paper_markdown(record: SavedPaperRecord) -> str:
    """Compile a saved paper + sections into structured Markdown for ChunkingStrategy.STRUCTURAL."""

    lines = [
        f"# {record.title}",
        "",
        f"- **Paper ID**: `{record.paper_id}`",
        f"- **Authors**: {', '.join(record.authors) if record.authors else 'Unknown'}",
        f"- **Year**: {record.year if record.year is not None else 'Unknown'}",
        f"- **Venue**: {record.venue or 'Unknown'}",
        f"- **DOI**: {record.doi or 'None'}",
        f"- **Collection**: `{record.collection}` | **Method**: `{record.method_category}`",
        f"- **Tags**: {', '.join(record.tags) if record.tags else 'None'}",
        f"- **Reading Status**: `{record.reading_status}`",
        "",
    ]
    if record.notes.strip():
        lines.extend(["## Researcher Notes", "", record.notes.strip(), ""])
    if record.abstract:
        lines.extend(["## Abstract", "", record.abstract.strip(), ""])
    for sec in record.sections:
        heading = str(sec.get("heading") or "Section").strip()
        text = str(sec.get("text") or "").strip()
        if text:
            lines.extend([f"## {heading}", "", text, ""])
    return "\n".join(lines).strip() + "\n"


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9\^]+|[\u4e00-\u9fff]+", text.lower())


class SaveRejected(ValueError):
    """A save was refused before committing any changes."""


class SaveOutcomeUnknown(RuntimeError):
    """No committed receipt could be verified after a save attempt."""


def _serialized(method):
    # All operations share one SQLite connection, including chunk commits.
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return locked


class LiteratureLibraryStore:
    """Workspace-scoped SQLite store for curated papers and section-level RAG chunks."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._lock = RLock()
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS paper_save_receipts (
                workspace_id TEXT NOT NULL,
                operation_id TEXT NOT NULL,
                request_hash TEXT NOT NULL,
                snapshot_json TEXT NOT NULL,
                PRIMARY KEY (workspace_id, operation_id)
            );
            CREATE TABLE IF NOT EXISTS saved_papers (
                workspace_id TEXT NOT NULL,
                paper_id TEXT NOT NULL,
                title TEXT NOT NULL,
                authors_json TEXT NOT NULL,
                year INTEGER,
                venue TEXT,
                doi TEXT,
                url TEXT,
                abstract TEXT,
                collection TEXT NOT NULL,
                method_category TEXT NOT NULL,
                tags_json TEXT NOT NULL,
                reading_status TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                sections_json TEXT NOT NULL DEFAULT '[]',
                rag_indexed INTEGER NOT NULL DEFAULT 0,
                rag_document_id TEXT,
                rag_knowledge_base_id TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (workspace_id, paper_id)
            );
            CREATE TABLE IF NOT EXISTS paper_rag_chunks (
                workspace_id TEXT NOT NULL,
                paper_id TEXT NOT NULL,
                chunk_index INTEGER NOT NULL,
                section_heading TEXT NOT NULL,
                locator TEXT NOT NULL,
                text TEXT NOT NULL,
                collection TEXT NOT NULL,
                method_category TEXT NOT NULL,
                reading_status TEXT NOT NULL,
                PRIMARY KEY (workspace_id, paper_id, chunk_index)
            );
            """
        )
        self._conn.commit()

    @_serialized
    def close(self) -> None:
        self._conn.close()

    @_serialized
    def get_save_receipt(
        self, *, workspace_id: str, operation_id: str, request_hash: str | None = None
    ) -> SavedPaperRecord | None:
        """Read the original committed result without touching the current paper."""
        if self._conn.in_transaction:
            raise SaveOutcomeUnknown("Cannot verify an uncommitted receipt.")
        return self._lookup_receipt(workspace_id, operation_id, request_hash)

    def _lookup_receipt(
        self, workspace_id: str, operation_id: str, request_hash: str | None
    ) -> SavedPaperRecord | None:
        row = self._conn.execute(
            "SELECT request_hash, snapshot_json FROM paper_save_receipts "
            "WHERE workspace_id = ? AND operation_id = ?",
            (workspace_id, operation_id),
        ).fetchone()
        if row is None:
            return None
        if request_hash is not None and row["request_hash"] != request_hash:
            raise SaveRejected("Operation ID already used for a different save.")
        try:
            record = self._row_to_record(json.loads(row["snapshot_json"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise SaveOutcomeUnknown("Invalid save receipt.") from exc
        if record.workspace_id != workspace_id:
            raise SaveOutcomeUnknown("Receipt workspace mismatch.")
        return record

    @_serialized
    def save_paper(
        self,
        *,
        workspace_id: str,
        paper: Mapping[str, Any],
        collection: str | None = None,
        method_category: str | None = None,
        tags: Sequence[str] | None = None,
        reading_status: str = ReadingStatus.TO_READ.value,
        notes: str = "",
        sections: Sequence[Mapping[str, str]] | None = None,
        research_profile: str | None = None,
        operation_id: str | None = None,
        request_hash: str | None = None,
    ) -> SavedPaperRecord:
        if reading_status not in ALLOWED_READING_STATUSES:
            raise SaveRejected(
                f"reading_status must be one of {sorted(ALLOWED_READING_STATUSES)}"
            )
        paper_id = str(paper.get("paper_id") or "").strip()
        title = str(paper.get("title") or "").strip()
        if not paper_id or not title:
            raise SaveRejected("paper_id and title are required to save a paper.")

        inferred = classify_paper_taxonomy(paper, research_profile=research_profile)
        final_collection = (collection or "").strip() or inferred["collection"]
        final_method = (method_category or "").strip() or inferred["method_category"]
        final_tags = sorted(
            {
                str(t).strip().lower()
                for t in (tags if tags is not None else inferred["tags"])
                if str(t).strip()
            }
        )
        clean_sections = [
            {"heading": str(s.get("heading") or "Section"), "text": str(s.get("text") or "")}
            for s in (sections or ())
            if str(s.get("text") or "").strip()
        ]

        if operation_id is None:
            operation_id = uuid4().hex
            request_hash = operation_id
        if request_hash is None:
            inputs = [
                dict(paper), collection, method_category, tags, reading_status,
                notes, clean_sections, research_profile,
            ]
            request_hash = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
        if self._conn.in_transaction:
            raise SaveOutcomeUnknown("Library connection has an outstanding transaction.")
        committing = False
        try:
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                previous = self._lookup_receipt(workspace_id, operation_id, request_hash)
                if previous is not None:
                    return previous

                existing = self.get_paper(workspace_id=workspace_id, paper_id=paper_id)
                if not clean_sections and existing is not None:
                    clean_sections = list(existing.sections)
                final_notes = notes.strip() or (existing.notes if existing else "")

                now = datetime.now(UTC).isoformat()
                row = self._conn.execute(
                    """
                    INSERT INTO saved_papers (
                        workspace_id, paper_id, title, authors_json, year, venue, doi, url,
                        abstract, collection, method_category, tags_json, reading_status, notes,
                        sections_json, rag_indexed, rag_document_id, rag_knowledge_base_id,
                        updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(workspace_id, paper_id) DO UPDATE SET
                        title=excluded.title,
                        authors_json=excluded.authors_json,
                        year=excluded.year,
                        venue=excluded.venue,
                        doi=excluded.doi,
                        url=excluded.url,
                        abstract=excluded.abstract,
                        collection=excluded.collection,
                        method_category=excluded.method_category,
                        tags_json=excluded.tags_json,
                        reading_status=excluded.reading_status,
                        notes=excluded.notes,
                        sections_json=excluded.sections_json,
                        updated_at=excluded.updated_at
                    RETURNING *
                    """,
                    (
                        workspace_id,
                        paper_id,
                        title,
                        json.dumps(list(paper.get("authors") or []), ensure_ascii=False),
                        paper.get("year") if isinstance(paper.get("year"), int) else None,
                        paper.get("venue"),
                        paper.get("doi"),
                        paper.get("url"),
                        paper.get("abstract"),
                        final_collection,
                        final_method,
                        json.dumps(final_tags, ensure_ascii=False),
                        reading_status,
                        final_notes,
                        json.dumps(clean_sections, ensure_ascii=False),
                        1 if (existing and existing.rag_indexed) else 0,
                        existing.rag_document_id if existing else None,
                        existing.rag_knowledge_base_id if existing else None,
                        now,
                    ),
                ).fetchone()
                snapshot = self._row_to_record(row)
                inserted = self._conn.execute(
                    "INSERT INTO paper_save_receipts VALUES (?, ?, ?, ?)",
                    (workspace_id, operation_id, request_hash, json.dumps(dict(row))),
                )
                if inserted.rowcount != 1:
                    raise SaveRejected("Save receipt was not recorded.")
                committing = True
            saved = self.get_paper(workspace_id=workspace_id, paper_id=paper_id)
            if saved == snapshot:
                return snapshot
        except Exception:
            if not committing:
                raise

        # A lost commit acknowledgement or a later edit cannot justify another write.
        try:
            receipt = self.get_save_receipt(
                workspace_id=workspace_id, operation_id=operation_id, request_hash=request_hash
            )
        except Exception as exc:
            raise SaveOutcomeUnknown("Save receipt unavailable.") from exc
        if receipt != snapshot:
            raise SaveOutcomeUnknown("Save receipt could not be verified.")
        return snapshot

    @_serialized
    def get_paper(self, *, workspace_id: str, paper_id: str) -> SavedPaperRecord | None:
        row = self._conn.execute(
            "SELECT * FROM saved_papers WHERE workspace_id = ? AND paper_id = ?",
            (workspace_id, paper_id),
        ).fetchone()
        return self._row_to_record(row) if row is not None else None

    @_serialized
    def list_papers(
        self,
        *,
        workspace_id: str,
        collection: str | None = None,
        method_category: str | None = None,
        reading_status: str | None = None,
        tag: str | None = None,
        limit: int = 50,
    ) -> list[SavedPaperRecord]:
        clauses = ["workspace_id = ?"]
        params: list[Any] = [workspace_id]
        if collection:
            clauses.append("collection = ?")
            params.append(collection.strip())
        if method_category:
            clauses.append("method_category = ?")
            params.append(method_category.strip())
        if reading_status:
            clauses.append("reading_status = ?")
            params.append(reading_status.strip())
        sql = (
            f"SELECT * FROM saved_papers WHERE {' AND '.join(clauses)} "
            f"ORDER BY updated_at DESC LIMIT ?"
        )
        params.append(max(1, min(100, limit)))
        rows = self._conn.execute(sql, params).fetchall()
        records = [self._row_to_record(r) for r in rows]
        if tag:
            t_low = tag.strip().lower()
            records = [r for r in records if t_low in r.tags]
        return records

    @_serialized
    def index_paper_chunks(
        self,
        *,
        workspace_id: str,
        paper_id: str,
        rag_document_id: str | None = None,
        rag_knowledge_base_id: str | None = None,
    ) -> dict[str, Any]:
        """Slice a saved paper into section-grounded RAG chunks with locators."""

        record = self.get_paper(workspace_id=workspace_id, paper_id=paper_id)
        if record is None:
            raise ValueError(f"Paper {paper_id!r} is not saved in workspace {workspace_id!r}.")

        chunks: list[tuple[str, str]] = []
        meta_block = (
            f"Title: {record.title}. Authors: {', '.join(record.authors)}. "
            f"Year: {record.year}. Venue: {record.venue}. DOI: {record.doi}. "
            f"Collection: {record.collection}. Method: {record.method_category}."
        )
        chunks.append(("Metadata", meta_block))
        if record.abstract:
            chunks.append(("Abstract", record.abstract.strip()))
        if record.notes.strip():
            chunks.append(("Researcher Notes", record.notes.strip()))
        for sec in record.sections:
            heading = str(sec.get("heading") or "Section").strip()
            text = str(sec.get("text") or "").strip()
            if text:
                chunks.append((heading, text))

        self._conn.execute(
            "DELETE FROM paper_rag_chunks WHERE workspace_id = ? AND paper_id = ?",
            (workspace_id, paper_id),
        )
        for idx, (heading, text) in enumerate(chunks):
            locator = f"[{record.paper_id} | {heading}]"
            self._conn.execute(
                """
                INSERT INTO paper_rag_chunks (
                    workspace_id, paper_id, chunk_index, section_heading, locator, text,
                    collection, method_category, reading_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    workspace_id,
                    paper_id,
                    idx,
                    heading,
                    locator,
                    text,
                    record.collection,
                    record.method_category,
                    record.reading_status,
                ),
            )
        self._conn.execute(
            """
            UPDATE saved_papers
            SET rag_indexed = 1,
                rag_document_id = COALESCE(?, rag_document_id),
                rag_knowledge_base_id = COALESCE(?, rag_knowledge_base_id),
                updated_at = ?
            WHERE workspace_id = ? AND paper_id = ?
            """,
            (
                rag_document_id,
                rag_knowledge_base_id,
                datetime.now(UTC).isoformat(),
                workspace_id,
                paper_id,
            ),
        )
        self._conn.commit()
        return {
            "paper_id": paper_id,
            "chunks_indexed": len(chunks),
            "sections_indexed": [h for h, _ in chunks],
            "rag_document_id": rag_document_id or record.rag_document_id,
            "rag_knowledge_base_id": rag_knowledge_base_id or record.rag_knowledge_base_id,
        }

    @_serialized
    def query_rag(
        self,
        *,
        workspace_id: str,
        query: str,
        collection: str | None = None,
        method_category: str | None = None,
        reading_status: str | None = None,
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        """PaperQA2-style section-level BM25 retrieval with exact [paper_id | section] locators."""

        clauses = ["c.workspace_id = ?"]
        params: list[Any] = [workspace_id]
        if collection:
            clauses.append("c.collection = ?")
            params.append(collection.strip())
        if method_category:
            clauses.append("c.method_category = ?")
            params.append(method_category.strip())
        if reading_status:
            clauses.append("c.reading_status = ?")
            params.append(reading_status.strip())
        rows = self._conn.execute(
            f"""
            SELECT c.paper_id, c.section_heading, c.locator, c.text,
                   c.collection, c.method_category, c.reading_status,
                   p.title, p.year, p.doi
            FROM paper_rag_chunks c
            JOIN saved_papers p
              ON p.workspace_id = c.workspace_id AND p.paper_id = c.paper_id
            WHERE {' AND '.join(clauses)}
            """,
            params,
        ).fetchall()
        if not rows:
            return []

        q_tokens = _tokenize(query)
        if not q_tokens:
            return []

        docs = [_tokenize(f"{r['title']} {r['section_heading']} {r['text']}") for r in rows]
        n_docs = len(docs)
        avg_dl = sum(len(d) for d in docs) / max(1, n_docs)
        df: Counter[str] = Counter()
        for d in docs:
            for tok in set(d):
                df[tok] += 1

        k1, b = 1.2, 0.75
        scored: list[tuple[float, sqlite3.Row]] = []
        for row, doc_tokens in zip(rows, docs, strict=True):
            tf = Counter(doc_tokens)
            dl = len(doc_tokens)
            score = 0.0
            for qt in set(q_tokens):
                freq = tf.get(qt, 0)
                if freq == 0:
                    continue
                idf = math.log(1.0 + (n_docs - df[qt] + 0.5) / (df[qt] + 0.5))
                score += idf * ((freq * (k1 + 1.0)) / (freq + k1 * (1.0 - b + b * dl / avg_dl)))
            if score > 0.0:
                scored.append((score, row))

        scored.sort(key=lambda item: item[0], reverse=True)
        return [
            {
                "paper_id": r["paper_id"],
                "title": r["title"],
                "year": r["year"],
                "doi": r["doi"],
                "section_heading": r["section_heading"],
                "locator": r["locator"],
                "collection": r["collection"],
                "method_category": r["method_category"],
                "score": round(score, 4),
                "snippet": r["text"],
            }
            for score, r in scored[: max(1, min(15, top_k))]
        ]

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> SavedPaperRecord:
        return SavedPaperRecord(
            workspace_id=str(row["workspace_id"]),
            paper_id=str(row["paper_id"]),
            title=str(row["title"]),
            authors=tuple(json.loads(row["authors_json"])),
            year=row["year"],
            venue=row["venue"],
            doi=row["doi"],
            url=row["url"],
            abstract=row["abstract"],
            collection=str(row["collection"]),
            method_category=str(row["method_category"]),
            tags=tuple(json.loads(row["tags_json"])),
            reading_status=str(row["reading_status"]),
            notes=str(row["notes"] or ""),
            sections=tuple(json.loads(row["sections_json"])),
            rag_indexed=bool(row["rag_indexed"]),
            rag_document_id=row["rag_document_id"],
            rag_knowledge_base_id=row["rag_knowledge_base_id"],
            updated_at=str(row["updated_at"]),
        )


async def _bytes_iter(data: bytes) -> AsyncIterable[bytes]:
    yield data


async def ingest_saved_paper_into_knowledge_base(
    *,
    session: Any,
    context: WorkspaceExecutionContext,
    knowledge_base_id: UUID,
    library: LiteratureLibraryStore,
    paper_id: str,
    blob_store: BlobStore,
    queue: IngestionQueue,
    knowledge_service: KnowledgeService | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Governed bridge: upload a saved paper into AgentHub's KnowledgeBase via KnowledgeService.

    Enforces workspace RBAC (``knowledge_create`` / ``knowledge_edit``), audit logging,
    ``ChunkingStrategy.STRUCTURAL``, and immutable DocumentRevision history.
    """

    workspace_id = str(context.workspace_id)
    record = library.get_paper(workspace_id=workspace_id, paper_id=paper_id)
    if record is None:
        raise ValueError(f"Paper {paper_id!r} not found in workspace literature library.")

    markdown_bytes = compile_paper_markdown(record).encode("utf-8")
    safe_slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", record.paper_id).strip("_") or "paper"
    filename = f"{safe_slug}.md"

    svc = knowledge_service or KnowledgeService()
    existing_doc_id = UUID(record.rag_document_id) if record.rag_document_id else None
    doc, rev, job = await svc.upload_document(
        session,
        context=context,
        knowledge_base_id=knowledge_base_id,
        filename=filename,
        media_type="text/markdown",
        chunks=_bytes_iter(markdown_bytes),
        document_id=existing_doc_id,
        blob_store=blob_store,
        queue=queue,
        chunking_strategy=ChunkingStrategy.STRUCTURAL,
        settings=settings,
    )
    local_idx = library.index_paper_chunks(
        workspace_id=workspace_id,
        paper_id=paper_id,
        rag_document_id=str(doc.id),
        rag_knowledge_base_id=str(knowledge_base_id),
    )
    return {
        **local_idx,
        "document_id": str(doc.id),
        "document_revision_id": str(rev.id),
        "ingestion_job_id": str(job.id),
        "filename": filename,
        "chunking_strategy": ChunkingStrategy.STRUCTURAL.value,
    }


__all__ = [
    "ALLOWED_READING_STATUSES",
    "LiteratureLibraryStore",
    "ReadingStatus",
    "SaveOutcomeUnknown",
    "SavedPaperRecord",
    "classify_paper_taxonomy",
    "compile_paper_markdown",
    "ingest_saved_paper_into_knowledge_base",
]
