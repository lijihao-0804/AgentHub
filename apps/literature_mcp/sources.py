"""Additional scholarly sources and pure research utilities for Literature MCP.

Covers:
- arXiv Atom API search, single-paper lookup, and HTML full-text section extraction
- Europe PMC JSON API search (biomedical / life sciences)
- Deterministic BibTeX formatting (zero-hallucination export)
- Deterministic citation verification (title / DOI / year / author reconciliation)
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx2

from apps.literature_mcp.openalex import (
    CONNECT_TIMEOUT_SECONDS,
    MAX_RESPONSE_BYTES,
    REQUEST_TIMEOUT_SECONDS,
    OpenAlexError,
    normalize_doi,
)
from apps.literature_mcp.outbound_proxy import PinnedHttpProxyTransport
from packages.core.network_address import is_strict_global_address

MAX_PDF_REDIRECTS = 5
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_ACCESS_RESTRICTED_STATUSES = frozenset({401, 402, 403, 451})
_ALLOWED_DIRECT_PDF_HOSTS = frozenset(
    {
        "proceedings.mlr.press",
        "openaccess.thecvf.com",
        "proceedings.neurips.cc",
    }
)
DnsResolver = Callable[[str, int], Sequence[str]]


class OutboundPolicyError(Exception):
    """Raised when an outbound scholarly URL violates SSRF or redirect policy."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _default_dns_resolver(host: str, port: int) -> tuple[str, ...]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        ip = str(sockaddr[0]).split("%", 1)[0]
        if ip not in ips:
            ips.append(ip)
    return tuple(ips)


def validate_outbound_url(
    url: str,
    *,
    dns_resolver: DnsResolver | None = None,
) -> tuple[str, str, tuple[str, ...]]:
    """Validate scheme, host, and every resolved IP against strict global egress rules."""

    cleaned = (url or "").strip()
    if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise OutboundPolicyError("OUTBOUND_URL_INVALID", "Malformed outbound URL.")
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise OutboundPolicyError("OUTBOUND_SCHEME_BLOCKED", f"Scheme {scheme!r} is not allowed.")
    if parsed.username is not None or parsed.password is not None:
        raise OutboundPolicyError("OUTBOUND_USERINFO_BLOCKED", "URL credentials are not allowed.")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise OutboundPolicyError("OUTBOUND_HOST_BLOCKED", "URL host is required.")
    if host in {"localhost"} or host.endswith(".localhost") or host.endswith(".local"):
        raise OutboundPolicyError("OUTBOUND_HOST_BLOCKED", f"Host {host!r} is blocked.")
    port = parsed.port or (443 if scheme == "https" else 80)

    resolved_ips: list[str] = []
    try:
        literal = ipaddress.ip_address(host.split("%", 1)[0])
        resolved_ips = [str(literal)]
    except ValueError:
        resolver = dns_resolver or _default_dns_resolver
        try:
            resolved_ips = [str(ip).split("%", 1)[0] for ip in resolver(host, port)]
        except OSError:
            raise OutboundPolicyError(
                "OUTBOUND_DNS_FAILED", f"Could not resolve {host!r}."
            ) from None
    if not resolved_ips:
        raise OutboundPolicyError("OUTBOUND_DNS_FAILED", f"No addresses resolved for {host!r}.")
    for ip_str in resolved_ips:
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError:
            raise OutboundPolicyError(
                "OUTBOUND_IP_BLOCKED", "Invalid resolved IP address."
            ) from None
        if not is_strict_global_address(addr):
            raise OutboundPolicyError(
                "OUTBOUND_IP_BLOCKED",
                f"Resolved address for {host!r} is not globally routable.",
            )
    return cleaned, host, tuple(resolved_ips)

ARXIV_API_URL = "https://export.arxiv.org/api/query"
ARXIV_HTML_BASE_URL = "https://arxiv.org/html"
EUROPEPMC_API_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
ELSEVIER_ARTICLE_DOI_URL = "https://api.elsevier.com/content/article/doi"
CROSSREF_WORKS_URL = "https://api.crossref.org/works"
UNPAYWALL_API_URL = "https://api.unpaywall.org/v2"
MAX_PDF_BYTES = 50 * 1024 * 1024  # 50 MiB hard cap
DEFAULT_DOWNLOAD_DIR = ".agenthub/papers"
MAX_WORKSPACE_PDF_BYTES = 512 * 1024 * 1024
MAX_WORKSPACE_PDF_FILES = 256


def workspace_download_dir(workspace: str) -> Path:
    """Only a trusted workspace can select a namespace under the configured root."""
    if not workspace.strip() or workspace.lower() == "default":
        raise OpenAlexError("Trusted workspace required for PDF downloads.")
    root = Path(os.environ.get("LITERATURE_MCP_DOWNLOAD_DIR", "").strip() or DEFAULT_DOWNLOAD_DIR)
    return root.resolve() / hashlib.sha256(workspace.encode()).hexdigest()


def _save_pdf(directory: Path, filename: str, data: bytes) -> Path:
    # The deployment owns the root. Never resolve the destination through
    # an existing link, nor follow a workspace junction to a different store.
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.is_junction() or directory.resolve() != directory:
        raise OpenAlexError("Invalid PDF storage directory.")
    dest = directory / filename
    lock = directory / ".quota.lock"
    if dest.is_symlink() or lock.is_symlink():
        raise OpenAlexError("Invalid PDF storage target.")
    # Serialize the byte/file budget check and atomic rename across workers.
    # Closing the descriptor releases the lock even on a failed write.
    with lock.open("a+b") as guard:
        if os.name == "nt":
            import msvcrt

            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        used, count = len(data), 1
        for entry in directory.iterdir():
            if entry in (lock, dest):
                continue
            used += entry.lstat().st_size
            count += 1
        if (
            len(data) > MAX_PDF_BYTES
            or used > MAX_WORKSPACE_PDF_BYTES
            or count > MAX_WORKSPACE_PDF_FILES
            or shutil.disk_usage(directory).free < len(data) + MAX_PDF_BYTES
        ):
            raise OpenAlexError("PDF storage quota exceeded.")
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".pdf_", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(tmp_fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp_name, dest)
        finally:
            Path(tmp_name).unlink(missing_ok=True)
    return dest


_IEEE_ARNUMBER_RE = re.compile(r"/document/(\d+)")


@dataclass(frozen=True, slots=True)
class InstitutionalAccessConfig:
    """Optional institutional subscription settings (campus IP / Elsevier API / EZproxy)."""

    institution_name: str = ""
    elsevier_api_key: str = ""
    elsevier_inst_token: str = ""
    ezproxy_prefix: str = ""
    vpn_portal_url: str = ""

    @classmethod
    def from_env(cls) -> InstitutionalAccessConfig:
        return cls(
            institution_name=os.environ.get("LITERATURE_MCP_INSTITUTION_NAME", "").strip(),
            elsevier_api_key=os.environ.get("LITERATURE_MCP_ELSEVIER_API_KEY", "").strip(),
            elsevier_inst_token=os.environ.get("LITERATURE_MCP_ELSEVIER_INST_TOKEN", "").strip(),
            ezproxy_prefix=os.environ.get("LITERATURE_MCP_EZPROXY_PREFIX", "").strip(),
            vpn_portal_url=os.environ.get("LITERATURE_MCP_VPN_PORTAL", "").strip(),
        )


def build_institutional_access_hint(
    *,
    doi: str | None,
    url: str | None,
    config: InstitutionalAccessConfig,
) -> dict[str, Any]:
    """Build a structured institutional access hint (EZproxy URL / CARSI / campus VPN)."""

    target_url = f"https://doi.org/{doi}" if doi else (url or "")
    proxied_url: str | None = None
    if config.ezproxy_prefix and target_url:
        prefix = config.ezproxy_prefix
        encoded_target = urllib.parse.quote(target_url, safe="")
        if "?" in prefix and prefix.endswith("="):
            proxied_url = f"{prefix}{encoded_target}"
        elif "?" in prefix:
            proxied_url = f"{prefix}&url={encoded_target}"
        else:
            proxied_url = f"{prefix}?url={encoded_target}"
    return {
        "institution": config.institution_name or None,
        "elsevier_api_configured": bool(config.elsevier_api_key),
        "elsevier_inst_token_configured": bool(config.elsevier_inst_token),
        "proxied_url": proxied_url,
        "vpn_portal_url": config.vpn_portal_url or None,
        "target_url": target_url or None,
    }

_ARXIV_ID_RE = re.compile(r"^[0-9]{4}\.[0-9]{4,5}(v\d+)?$|^[a-z\-]+/[0-9]{7}(v\d+)?$", re.I)
_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}


def parse_arxiv_id(paper_id: str) -> str:
    """Normalize ``arxiv:2406.12045`` or ``2406.12045v1`` into a safe arXiv ID."""

    raw = paper_id.strip()
    if raw.lower().startswith("arxiv:"):
        raw = raw[6:].strip()
    if not _ARXIV_ID_RE.match(raw):
        raise OpenAlexError("arxiv paper_id must look like 'arxiv:2406.12045'.")
    return raw


def parse_arxiv_atom(xml_text: str) -> list[dict[str, Any]]:
    """Parse an arXiv Atom XML feed into normalized ``PAPER_SCHEMA`` records."""

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        raise OpenAlexError("arXiv returned unreadable XML.") from None

    papers: list[dict[str, Any]] = []
    for entry in root.findall("atom:entry", _ATOM_NS):
        id_text = (entry.findtext("atom:id", default="", namespaces=_ATOM_NS) or "").strip()
        raw_id = id_text.rsplit("/abs/", 1)[-1].strip() if "/abs/" in id_text else ""
        if not raw_id:
            continue
        title = re.sub(
            r"\s+",
            " ",
            entry.findtext("atom:title", default="", namespaces=_ATOM_NS) or "",
        ).strip()
        if not title:
            continue
        abstract = re.sub(
            r"\s+",
            " ",
            entry.findtext("atom:summary", default="", namespaces=_ATOM_NS) or "",
        ).strip() or None
        published = (
            entry.findtext("atom:published", default="", namespaces=_ATOM_NS) or ""
        ).strip()
        year = int(published[:4]) if len(published) >= 4 and published[:4].isdigit() else None
        authors = [
            re.sub(
                r"\s+", " ", a.findtext("atom:name", default="", namespaces=_ATOM_NS) or ""
            ).strip()
            for a in entry.findall("atom:author", _ATOM_NS)
        ]
        authors = [a for a in authors if a]
        doi_raw = entry.findtext("arxiv:doi", default=None, namespaces=_ATOM_NS)
        doi = normalize_doi(doi_raw) or f"10.48550/arXiv.{raw_id.split('v')[0]}"
        primary_cat = entry.find("arxiv:primary_category", _ATOM_NS)
        cat_term = primary_cat.attrib.get("term") if primary_cat is not None else None
        venue = f"arXiv:{cat_term}" if cat_term else "arXiv"
        papers.append(
            {
                "paper_id": f"arxiv:{raw_id}",
                "title": title,
                "authors": authors,
                "year": year,
                "venue": venue,
                "doi": doi,
                "abstract": abstract,
                "url": f"https://arxiv.org/abs/{raw_id}",
                "citation_count": None,
            }
        )
    return papers


class _SectionHTMLParser(HTMLParser):
    """Lightweight HTML-to-sections extractor for arXiv HTML papers."""

    def __init__(self) -> None:
        super().__init__()
        self._in_heading = False
        self._in_skip = 0
        self._current_heading = "Introduction"
        self._heading_buf: list[str] = []
        self._body_buf: list[str] = []
        self.sections: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        low = tag.lower()
        if low in ("script", "style", "nav", "header", "footer"):
            self._in_skip += 1
        elif self._in_skip == 0 and low in ("h1", "h2", "h3"):
            self._flush()
            self._in_heading = True
            self._heading_buf = []

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in ("script", "style", "nav", "header", "footer") and self._in_skip > 0:
            self._in_skip -= 1
        elif low in ("h1", "h2", "h3") and self._in_heading:
            self._in_heading = False
            heading = re.sub(r"\s+", " ", "".join(self._heading_buf)).strip()
            if heading:
                self._current_heading = heading

    def handle_data(self, data: str) -> None:
        if self._in_skip > 0:
            return
        if self._in_heading:
            self._heading_buf.append(data)
        else:
            self._body_buf.append(data)

    def _flush(self) -> None:
        text = re.sub(r"\s+", " ", "".join(self._body_buf)).strip()
        if text:
            self.sections.append((self._current_heading, text))
        self._body_buf = []

    def finalize(self) -> list[tuple[str, str]]:
        self._flush()
        return self.sections


def extract_html_sections(
    html: str,
    *,
    requested_sections: Sequence[str] | None = None,
    max_chars_per_section: int = 1800,
    max_sections: int = 8,
) -> list[dict[str, str]]:
    """Extract clean, bounded paper sections from HTML."""

    parser = _SectionHTMLParser()
    parser.feed(html)
    raw_sections = parser.finalize()
    filters = [s.strip().lower() for s in (requested_sections or ()) if s.strip()]

    out: list[dict[str, str]] = []
    for heading, body in raw_sections:
        if len(body) < 40:
            continue
        if filters and not any(f in heading.lower() for f in filters):
            continue
        clipped = body[:max_chars_per_section]
        if len(body) > max_chars_per_section:
            clipped = clipped.rstrip() + " ..."
        out.append({"heading": heading, "text": clipped})
        if len(out) >= max_sections:
            break
    return out


def format_bibtex(paper: Mapping[str, Any]) -> str:
    """Deterministically format a verified paper record as BibTeX."""

    authors = [str(a).strip() for a in (paper.get("authors") or []) if str(a).strip()]
    first_surname = (
        re.sub(r"[^a-zA-Z0-9]", "", authors[0].split()[-1]).lower()
        if authors
        else "unknown"
    )
    year = paper.get("year")
    year_str = str(year) if isinstance(year, int) else "nd"
    title = str(paper.get("title") or "").strip()
    first_word = next(
        (w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}", title)),
        "paper",
    )
    cite_key = f"{first_surname}{year_str}{first_word}"
    venue = str(paper.get("venue") or "").strip()
    is_arxiv = venue.lower().startswith("arxiv") or str(paper.get("paper_id") or "").startswith(
        "arxiv:"
    )
    entry_type = "misc" if is_arxiv else "article"

    fields: list[tuple[str, str]] = [
        ("title", f"{{{title}}}"),
    ]
    if authors:
        fields.append(("author", " and ".join(authors)))
    if isinstance(year, int):
        fields.append(("year", str(year)))
    if venue:
        fields.append(("howpublished" if is_arxiv else "journal", venue))
    if paper.get("doi"):
        fields.append(("doi", str(paper["doi"])))
    if paper.get("url"):
        fields.append(("url", str(paper["url"])))

    body = ",\n".join(f"  {k} = {{{v}}}" for k, v in fields)
    return f"@{entry_type}{{{cite_key},\n{body}\n}}"


def _norm_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def _title_similarity(a: str, b: str) -> float:
    ta = set(_norm_text(a).split())
    tb = set(_norm_text(b).split())
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def verify_single_citation(
    claimed: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Reconcile a claimed citation against real retrieved paper records."""

    claimed_title = str(claimed.get("title") or "").strip()
    claimed_doi = normalize_doi(claimed.get("doi")) if claimed.get("doi") else None
    claimed_year = claimed.get("year") if isinstance(claimed.get("year"), int) else None
    claimed_authors = [
        str(a).strip().lower() for a in (claimed.get("authors") or []) if str(a).strip()
    ]

    best: Mapping[str, Any] | None = None
    best_sim = 0.0
    for cand in candidates:
        cand_doi = normalize_doi(cand.get("doi")) if cand.get("doi") else None
        if claimed_doi and cand_doi and claimed_doi.lower() == cand_doi.lower():
            best = cand
            best_sim = 1.0
            break
        sim = _title_similarity(claimed_title, str(cand.get("title") or ""))
        if sim > best_sim:
            best_sim = sim
            best = cand

    if best is None or best_sim < 0.45:
        return {
            "claimed_title": claimed_title,
            "status": "NOT_FOUND",
            "title_similarity": round(best_sim, 3),
            "mismatches": ["no_matching_paper_in_source"],
            "matched_paper": None,
        }

    mismatches: list[str] = []
    actual_year = best.get("year")
    if claimed_year is not None and actual_year is not None and claimed_year != actual_year:
        mismatches.append(f"year_mismatch:claimed={claimed_year},actual={actual_year}")
    actual_doi = normalize_doi(best.get("doi")) if best.get("doi") else None
    if claimed_doi and actual_doi and claimed_doi.lower() != actual_doi.lower():
        mismatches.append(f"doi_mismatch:claimed={claimed_doi},actual={actual_doi}")
    elif claimed_doi and not actual_doi:
        mismatches.append("doi_unverified_in_source")
    if claimed_authors:
        actual_authors_lower = " ".join(str(a).lower() for a in (best.get("authors") or []))
        if not any(
            ca.split()[-1] in actual_authors_lower for ca in claimed_authors if ca.split()
        ):
            mismatches.append("author_mismatch")

    status = "VERIFIED" if not mismatches and best_sim >= 0.70 else "PARTIAL_MISMATCH"
    if best_sim < 0.70 and "title_partial_match" not in mismatches:
        mismatches.append(f"title_partial_match:similarity={best_sim:.2f}")

    return {
        "claimed_title": claimed_title,
        "status": status,
        "title_similarity": round(best_sim, 3),
        "mismatches": mismatches,
        "matched_paper": {
            "paper_id": best.get("paper_id"),
            "title": best.get("title"),
            "authors": list(best.get("authors") or []),
            "year": actual_year,
            "venue": best.get("venue"),
            "doi": actual_doi,
            "url": best.get("url"),
        },
    }


def normalize_europepmc_result(payload: Mapping[str, Any]) -> tuple[int, list[dict[str, Any]]]:
    """Normalize a Europe PMC REST search JSON payload into ``PAPER_SCHEMA`` records."""

    hit_count = int(payload.get("hitCount") or 0)
    raw_list = (payload.get("resultList") or {}).get("result") or []
    papers: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, Mapping):
            continue
        title = str(item.get("title") or "").strip().rstrip(".")
        if not title:
            continue
        pmid = str(item.get("pmid") or "").strip()
        pmcid = str(item.get("pmcid") or "").strip()
        ident = pmcid or pmid or str(item.get("id") or "").strip()
        if not ident:
            continue
        author_str = str(item.get("authorString") or "").strip()
        authors = [a.strip().rstrip(".") for a in author_str.split(",") if a.strip()][:12]
        year_raw = item.get("pubYear")
        year = int(year_raw) if isinstance(year_raw, str) and year_raw.isdigit() else None
        doi = normalize_doi(item.get("doi"))
        venue = str(item.get("journalTitle") or "").strip() or None
        abstract = str(item.get("abstractText") or "").strip() or None
        cites = item.get("citedByCount")
        citation_count = cites if isinstance(cites, int) and not isinstance(cites, bool) else None
        url = (
            f"https://europepmc.org/article/PMC/{pmcid}"
            if pmcid
            else f"https://europepmc.org/article/MED/{pmid}"
            if pmid
            else None
        )
        papers.append(
            {
                "paper_id": f"epmc:{ident}",
                "title": title,
                "authors": authors,
                "year": year,
                "venue": venue,
                "doi": doi,
                "abstract": abstract,
                "url": url,
                "citation_count": citation_count,
            }
        )
    return hit_count, papers


_ACL_LEGACY_ID_RE = re.compile(r"^[a-z]\d{2}-\d{4}$", re.I)


def _format_acl_anthology_id(raw_id: str) -> str:
    """ACL Anthology legacy IDs like N19-1423 are uppercase in PDF URLs."""

    cleaned = raw_id.strip()
    if _ACL_LEGACY_ID_RE.match(cleaned):
        return cleaned.upper()
    return cleaned


def build_one_click_download_links(
    *,
    doi: str | None,
    ieee_arnumber: str | None = None,
    oa_pdf_url: str | None = None,
    paper_url: str | None = None,
) -> list[dict[str, str]]:
    """Build direct 1-click browser download links for publishers that require browser/CAPTCHA."""

    links: list[dict[str, str]] = []
    if oa_pdf_url:
        links.append({"label": "Open Access PDF", "url": oa_pdf_url})
    if doi:
        low = doi.lower()
        if low.startswith("10.1038/"):
            suffix = doi.split("/", 1)[1]
            links.append(
                {"label": "Nature Direct PDF", "url": f"https://www.nature.com/articles/{suffix}.pdf"}
            )
        elif low.startswith("10.1007/"):
            links.append(
                {
                    "label": "Springer Direct PDF",
                    "url": f"https://link.springer.com/content/pdf/{doi}.pdf",
                }
            )
        elif low.startswith("10.1109/"):
            if ieee_arnumber:
                links.append(
                    {
                        "label": "IEEE Xplore PDF Viewer",
                        "url": f"https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber={ieee_arnumber}",
                    }
                )
        elif low.startswith("10.1021/"):
            links.append({"label": "ACS Direct PDF", "url": f"https://pubs.acs.org/doi/pdf/{doi}"})
        elif low.startswith("10.1002/"):
            links.append(
                {
                    "label": "Wiley Direct PDF",
                    "url": f"https://onlinelibrary.wiley.com/doi/pdfdirect/{doi}?download=true",
                }
            )
        elif low.startswith("10.1126/"):
            links.append(
                {"label": "Science Direct PDF", "url": f"https://www.science.org/doi/pdf/{doi}"}
            )
        elif low.startswith("10.1145/"):
            links.append({"label": "ACM DL Direct PDF", "url": f"https://dl.acm.org/doi/pdf/{doi}"})
        elif low.startswith("10.18653/v1/"):
            acl_id = _format_acl_anthology_id(doi.split("10.18653/v1/", 1)[1])
            links.append(
                {"label": "ACL Anthology PDF", "url": f"https://aclanthology.org/{acl_id}.pdf"}
            )
        elif low.startswith("10.1101/"):
            links.append(
                {
                    "label": "bioRxiv Direct PDF",
                    "url": f"https://www.biorxiv.org/content/{doi}v1.full.pdf",
                }
            )
            links.append(
                {
                    "label": "medRxiv Direct PDF",
                    "url": f"https://www.medrxiv.org/content/{doi}v1.full.pdf",
                }
            )
        elif low.startswith("10.1039/"):
            links.append(
                {"label": "RSC Article Page (CARSI / VPN)", "url": f"https://doi.org/{doi}"}
            )
        elif low.startswith("10.26434/"):
            links.append(
                {"label": "ChemRxiv Preprint Page", "url": f"https://doi.org/{doi}"}
            )
        links.append({"label": "DOI Landing Page (CARSI / VPN)", "url": f"https://doi.org/{doi}"})
    if paper_url and "openreview.net/forum?id=" in paper_url:
        or_id = paper_url.split("openreview.net/forum?id=", 1)[1].split("&", 1)[0]
        links.insert(
            0, {"label": "OpenReview Direct PDF", "url": f"https://openreview.net/pdf?id={or_id}"}
        )
    elif not doi and paper_url:
        links.append({"label": "Paper Landing Page", "url": paper_url})
    return links


class _PinnedOutboundTransport(httpx2.AsyncBaseTransport):
    """Send to an already-validated IP while preserving Host and origin TLS identity."""

    def __init__(
        self,
        *,
        pinned_ip: str,
        original_host: str,
        inner: httpx2.AsyncBaseTransport | None = None,
        proxy: httpx2.Proxy | None = None,
    ) -> None:
        self._pinned_ip = pinned_ip
        self._original_host = original_host.encode("idna").decode("ascii")
        self._http_proxy = proxy is not None and proxy.url.scheme in {"http", "https"}
        if self._http_proxy:
            assert proxy is not None
            self._inner = PinnedHttpProxyTransport(proxy, self._original_host)
        else:
            self._inner = inner or httpx2.AsyncHTTPTransport(proxy=proxy)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        target_host = f"[{self._pinned_ip}]" if ":" in self._pinned_ip else self._pinned_ip
        pinned_url = request.url.copy_with(host=target_host)
        headers = request.headers.copy()
        headers["host"] = request.url.netloc.decode("ascii")
        extensions = dict(request.extensions)
        if request.url.scheme == "https" and not self._http_proxy:
            extensions["sni_hostname"] = self._original_host
        pinned_request = httpx2.Request(
            method=request.method,
            url=pinned_url,
            headers=headers,
            stream=request.stream,
            extensions=extensions,
        )
        return await self._inner.handle_async_request(pinned_request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _environment_proxy(url: httpx2.URL) -> httpx2.Proxy | None:
    if urllib.request.proxy_bypass(url.netloc.decode("ascii")):
        return None
    proxies = urllib.request.getproxies()
    value = proxies.get(url.scheme) or proxies.get("all")
    if not value:
        return None
    return httpx2.Proxy(value if "://" in value else f"http://{value}")


class ExternalScholarlySources:
    """Live HTTP access for arXiv, Europe PMC, and Elsevier Institutional API."""

    def __init__(
        self,
        *,
        user_agent: str = "agenthub-literature-mcp/0.2.0",
        institutional: InstitutionalAccessConfig | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        dns_resolver: DnsResolver | None = None,
    ) -> None:
        self._user_agent = user_agent
        self.institutional = institutional or InstitutionalAccessConfig.from_env()
        self._transport = transport
        self._dns_resolver = dns_resolver

    async def _safe_stream_get(
        self,
        url: str,
        *,
        method: str = "GET",
        params: Mapping[str, str] | None = None,
        extra_headers: Mapping[str, str] | None = None,
        trust_env: bool = True,
        timeout: httpx2.Timeout | None = None,
        max_bytes: int = MAX_RESPONSE_BYTES,
        max_redirects: int = MAX_PDF_REDIRECTS,
    ) -> tuple[int, str, bytes, str]:
        """Perform a hop-by-hop SSRF-validated, IP-pinned, size-bounded HTTP request."""

        req_timeout = timeout or httpx2.Timeout(
            connect=CONNECT_TIMEOUT_SECONDS,
            read=REQUEST_TIMEOUT_SECONDS,
            write=REQUEST_TIMEOUT_SECONDS,
            pool=CONNECT_TIMEOUT_SECONDS,
        )
        default_headers = {"User-Agent": self._user_agent}
        headers = {**default_headers, **dict(extra_headers or {})}
        current_url = url
        previous_origin: tuple[str, bytes, int | None] | None = None

        for hop in range(max_redirects + 1):
            validated_url, host, ips = validate_outbound_url(
                current_url, dns_resolver=self._dns_resolver
            )
            origin_url = httpx2.URL(validated_url)
            origin = (origin_url.scheme, origin_url.raw_host, origin_url.port)
            if previous_origin is not None and origin != previous_origin:
                headers = default_headers
            previous_origin = origin
            if self._transport is not None:
                hop_transport: httpx2.AsyncBaseTransport = self._transport
            else:
                hop_transport = _PinnedOutboundTransport(
                    pinned_ip=ips[0],
                    original_host=host,
                    proxy=_environment_proxy(origin_url) if trust_env else None,
                )
            async with httpx2.AsyncClient(
                timeout=req_timeout,
                headers=headers,
                follow_redirects=False,
                trust_env=False,
                transport=hop_transport,
            ) as client:
                async with client.stream(
                    method, validated_url, params=params if hop == 0 else None
                ) as resp:
                    status = resp.status_code
                    if status in _REDIRECT_STATUS_CODES:
                        location = resp.headers.get("location")
                        if not location:
                            return status, validated_url, b"", resp.headers.get("content-type", "")
                        if hop >= max_redirects:
                            raise OutboundPolicyError(
                                "OUTBOUND_TOO_MANY_REDIRECTS",
                                f"Exceeded redirect limit ({max_redirects}).",
                            )
                        current_url = urllib.parse.urljoin(validated_url, location.strip())
                        continue

                    if method.upper() == "HEAD":
                        return status, validated_url, b"", resp.headers.get("content-type", "")
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            raise OverflowError(f"Response exceeded {max_bytes} bytes.")
                        chunks.append(chunk)
                    return (
                        status,
                        validated_url,
                        b"".join(chunks),
                        resp.headers.get("content-type", ""),
                    )

        raise OutboundPolicyError(
            "OUTBOUND_TOO_MANY_REDIRECTS", f"Exceeded redirect limit ({max_redirects})."
        )

    async def _get_bytes(
        self,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        extra_headers: Mapping[str, str] | None = None,
        trust_env: bool = True,
    ) -> bytes:
        try:
            status, _final_url, data, _ctype = await self._safe_stream_get(
                url,
                params=params,
                extra_headers=extra_headers,
                trust_env=trust_env,
                max_bytes=MAX_RESPONSE_BYTES,
            )
        except OutboundPolicyError as exc:
            raise OpenAlexError(f"Outbound target blocked ({exc.code}).") from None
        except OverflowError:
            raise OpenAlexError("The external scholarly source returned too much data.") from None
        except httpx2.TimeoutException:
            raise OpenAlexError("The external scholarly source timed out.") from None
        except httpx2.HTTPError:
            raise OpenAlexError("The external scholarly source could not be reached.") from None

        if status == 429:
            raise OpenAlexError("The external scholarly source is rate limiting requests.")
        if status >= 400:
            raise OpenAlexError(f"The external scholarly source returned HTTP {status}.")
        return data

    async def search_arxiv(
        self,
        query: str,
        *,
        category: str | None = None,
        sort_by: str = "relevance",
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        cleaned = query.strip()
        if not cleaned:
            raise OpenAlexError("query must not be empty.")
        safe_limit = max(1, min(20, limit))
        search_q = f"all:{cleaned}"
        if category and category.strip():
            search_q = f"({search_q}) AND cat:{category.strip()}"
        arxiv_sort = "submittedDate" if sort_by == "submittedDate" else "relevance"
        raw = await self._get_bytes(
            ARXIV_API_URL,
            params={
                "search_query": search_q,
                "start": "0",
                "max_results": str(safe_limit),
                "sortBy": arxiv_sort,
                "sortOrder": "descending",
            },
        )
        return parse_arxiv_atom(raw.decode("utf-8", errors="replace"))[:safe_limit]

    async def get_arxiv_paper(self, arxiv_id: str) -> dict[str, Any]:
        safe_id = parse_arxiv_id(arxiv_id)
        raw = await self._get_bytes(ARXIV_API_URL, params={"id_list": safe_id})
        papers = parse_arxiv_atom(raw.decode("utf-8", errors="replace"))
        if not papers:
            raise OpenAlexError(f"No arXiv paper found for {safe_id!r}.")
        return papers[0]

    async def fetch_arxiv_sections(
        self,
        arxiv_id: str,
        *,
        requested_sections: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        safe_id = parse_arxiv_id(arxiv_id)
        try:
            raw = await self._get_bytes(f"{ARXIV_HTML_BASE_URL}/{safe_id}")
            sections = extract_html_sections(
                raw.decode("utf-8", errors="replace"),
                requested_sections=requested_sections,
            )
            return {
                "paper_id": f"arxiv:{safe_id}",
                "fulltext_available": bool(sections),
                "sections": sections,
            }
        except OpenAlexError:
            return {
                "paper_id": f"arxiv:{safe_id}",
                "fulltext_available": False,
                "sections": [],
            }

    async def search_europepmc(
        self,
        query: str,
        *,
        year_from: int | None = None,
        year_to: int | None = None,
        limit: int = 10,
    ) -> tuple[int, list[dict[str, Any]]]:
        q = query.strip()
        if not q:
            raise OpenAlexError("query must not be empty.")
        if year_from is not None and year_to is not None:
            q = f"({q}) AND (PUB_YEAR:[{year_from} TO {year_to}])"
        elif year_from is not None:
            q = f"({q}) AND (PUB_YEAR:[{year_from} TO 2100])"
        elif year_to is not None:
            q = f"({q}) AND (PUB_YEAR:[1900 TO {year_to}])"
        safe_limit = max(1, min(20, limit))
        raw = await self._get_bytes(
            EUROPEPMC_API_URL,
            params={
                "query": q,
                "format": "json",
                "resultType": "core",
                "pageSize": str(safe_limit),
            },
        )
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise OpenAlexError("Europe PMC returned invalid JSON.") from None
        total, papers = normalize_europepmc_result(data)
        return total, papers[:safe_limit]

    async def fetch_elsevier_fulltext(
        self,
        doi: str,
        *,
        requested_sections: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Fetch ScienceDirect full-text via Elsevier API (campus IP / INST_TOKEN)."""

        clean_doi = normalize_doi(doi)
        if not clean_doi or not self.institutional.elsevier_api_key:
            return {
                "fulltext_available": False,
                "source": "elsevier",
                "sections": [],
            }
        headers = {
            "X-ELS-APIKey": self.institutional.elsevier_api_key,
            "Accept": "application/json",
        }
        if self.institutional.elsevier_inst_token:
            headers["X-ELS-Insttoken"] = self.institutional.elsevier_inst_token
        bypass_proxy = (
            os.environ.get("LITERATURE_MCP_ELSEVIER_BYPASS_PROXY", "true").strip().lower()
            not in ("0", "false", "no")
        )
        try:
            raw = await self._get_bytes(
                f"{ELSEVIER_ARTICLE_DOI_URL}/{urllib.parse.quote(clean_doi, safe='/')}",
                params={"view": "FULL"},
                extra_headers=headers,
                trust_env=not bypass_proxy,
            )
            payload = json.loads(raw.decode("utf-8"))
        except (OpenAlexError, ValueError):
            return {
                "fulltext_available": False,
                "source": "elsevier",
                "sections": [],
            }
        resp_obj = payload.get("full-text-retrieval-response") or {}
        original = str(resp_obj.get("originalText") or "").strip()
        if not original:
            return {
                "fulltext_available": False,
                "source": "elsevier",
                "sections": [],
            }
        filters = [s.strip().lower() for s in (requested_sections or ()) if s.strip()]
        chunks = [p.strip() for p in re.split(r"\n{2,}", original) if len(p.strip()) >= 40]
        if len(chunks) <= 1 and len(original) > 1800:
            chunks = [original[i : i + 1800] for i in range(0, min(len(original), 14400), 1800)]
        sections: list[dict[str, str]] = []
        for idx, chunk in enumerate(chunks[:8], start=1):
            heading = f"Section {idx}"
            if filters and not any(f in chunk.lower() for f in filters):
                continue
            sections.append({"heading": heading, "text": chunk[:1800]})
        return {
            "fulltext_available": bool(sections),
            "source": "elsevier",
            "sections": sections,
        }

    async def resolve_crossref(
        self,
        *,
        doi: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any] | None:
        """Resolve paper metadata & official publisher PDF links via CrossRef."""

        clean_doi = normalize_doi(doi) if doi else None
        bypass_proxy = (
            os.environ.get("LITERATURE_MCP_ELSEVIER_BYPASS_PROXY", "true").strip().lower()
            not in ("0", "false", "no")
        )
        msg: Mapping[str, Any] | None = None
        if clean_doi:
            url = f"{CROSSREF_WORKS_URL}/{urllib.parse.quote(clean_doi, safe='/')}"
            for use_trust_env in (not bypass_proxy, bypass_proxy):
                try:
                    raw = await self._get_bytes(url, trust_env=use_trust_env)
                    data = json.loads(raw.decode("utf-8"))
                    candidate = data.get("message")
                    if isinstance(candidate, Mapping):
                        msg = candidate
                        break
                except (OpenAlexError, ValueError):
                    continue
        elif title and title.strip():
            params = {"query.title": title.strip(), "rows": "3"}
            for use_trust_env in (not bypass_proxy, bypass_proxy):
                try:
                    raw = await self._get_bytes(
                        CROSSREF_WORKS_URL, params=params, trust_env=use_trust_env
                    )
                    data = json.loads(raw.decode("utf-8"))
                    items = (data.get("message") or {}).get("items") or []
                    best_item: Mapping[str, Any] | None = None
                    best_sim = 0.0
                    for item in items:
                        if not isinstance(item, Mapping):
                            continue
                        t_list = item.get("title") or []
                        t_str = str(t_list[0]) if t_list else ""
                        sim = _title_similarity(title.strip(), t_str)
                        if sim > best_sim:
                            best_sim = sim
                            best_item = item
                    if best_item is not None and best_sim >= 0.55:
                        msg = best_item
                        break
                except (OpenAlexError, ValueError):
                    continue

        if msg is None:
            return None
        titles = msg.get("title") or []
        resolved_title = str(titles[0]).strip() if titles else ""
        resolved_doi = normalize_doi(msg.get("DOI")) or clean_doi
        journals = msg.get("container-title") or []
        journal = str(journals[0]).strip() if journals else None
        year: int | None = None
        for date_key in ("published-print", "published-online", "issued", "created"):
            parts = ((msg.get(date_key) or {}).get("date-parts") or [[]])[0]
            if parts and isinstance(parts[0], int):
                year = parts[0]
                break
        pdf_urls: list[str] = []
        for link in msg.get("link") or []:
            if not isinstance(link, Mapping):
                continue
            ctype = str(link.get("content-type") or "").lower()
            l_url = str(link.get("URL") or "").strip()
            is_pdf_link = "pdf" in ctype or l_url.lower().endswith(".pdf")
            if l_url and is_pdf_link and l_url not in pdf_urls:
                pdf_urls.append(l_url)
        return {
            "title": resolved_title,
            "doi": resolved_doi,
            "year": year,
            "journal": journal,
            "pdf_urls": pdf_urls,
        }

    async def lookup_unpaywall_pdf(self, doi: str) -> str | None:
        """Query Unpaywall for a legal Green/Gold Open Access PDF URL."""

        clean_doi = normalize_doi(doi)
        if not clean_doi:
            return None
        email = os.environ.get("LITERATURE_MCP_MAILTO", "agenthub@example.com").strip()
        url = f"{UNPAYWALL_API_URL}/{urllib.parse.quote(clean_doi, safe='/')}"
        for use_trust_env in (False, True):
            try:
                raw = await self._get_bytes(url, params={"email": email}, trust_env=use_trust_env)
                data = json.loads(raw.decode("utf-8"))
                best = data.get("best_oa_location") or {}
                pdf_url = best.get("url_for_pdf")
                if isinstance(pdf_url, str) and pdf_url.strip():
                    return pdf_url.strip()
                for loc in data.get("oa_locations") or []:
                    if isinstance(loc, Mapping) and isinstance(loc.get("url_for_pdf"), str):
                        cand = loc["url_for_pdf"].strip()
                        if cand:
                            return cand
                return None
            except (OpenAlexError, ValueError):
                continue
        return None

    async def resolve_ieee_arnumber(self, doi: str) -> str | None:
        """Resolve an IEEE DOI (10.1109/...) redirect URL to its numeric arnumber."""

        clean_doi = normalize_doi(doi)
        if not clean_doi or not clean_doi.lower().startswith("10.1109/"):
            return None
        timeout = httpx2.Timeout(connect=8.0, read=15.0, write=10.0, pool=8.0)
        for trust_env in (False, True):
            try:
                _status, final_url, _data, _ctype = await self._safe_stream_get(
                    f"https://doi.org/{clean_doi}",
                    method="HEAD",
                    trust_env=trust_env,
                    timeout=timeout,
                    max_bytes=0,
                    max_redirects=MAX_PDF_REDIRECTS,
                )
                m = _IEEE_ARNUMBER_RE.search(final_url)
                if m:
                    return m.group(1)
            except (OutboundPolicyError, OverflowError, httpx2.HTTPError):
                continue
        return None

    async def download_paper_pdf(
        self,
        *,
        doi: str | None = None,
        title: str | None = None,
        paper_id: str | None = None,
        download_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """Resolve a paper by DOI/title/paper_id and download its PDF via OA or campus IP."""

        # A caller must explicitly supply the destination. The MCP server
        # derives it exclusively from its authenticated execution context.
        if download_dir is None:
            raise OpenAlexError("A workspace PDF directory is required.")
        target_dir = Path(download_dir).absolute()

        resolved_title = (title or "").strip()
        resolved_doi = normalize_doi(doi) if doi else None
        resolved_year: int | None = None
        resolved_journal: str | None = None
        ieee_arnumber: str | None = None
        oa_pdf_url: str | None = None
        candidates: list[tuple[str, dict[str, str], bool]] = []  # (url, headers, bypass_proxy)

        bypass_proxy = (
            os.environ.get("LITERATURE_MCP_ELSEVIER_BYPASS_PROXY", "true").strip().lower()
            not in ("0", "false", "no")
        )

        # 1. Direct arXiv or Europe PMC paper_id
        if paper_id and paper_id.strip().lower().startswith("arxiv:"):
            aid = parse_arxiv_id(paper_id.strip())
            candidates.append((f"https://arxiv.org/pdf/{aid}.pdf", {}, False))
            candidates.append((f"https://arxiv.org/pdf/{aid}.pdf", {}, True))
            if not resolved_title:
                try:
                    ap = await self.get_arxiv_paper(paper_id.strip())
                    resolved_title = ap.get("title") or aid
                    resolved_year = ap.get("year")
                    resolved_doi = ap.get("doi")
                except OpenAlexError:
                    resolved_title = aid
        elif paper_id and paper_id.strip().lower().startswith("epmc:pmc"):
            pmcid = paper_id.strip().split(":", 1)[1].upper()
            u = f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={pmcid}&blobtype=pdf"
            candidates.append((u, {}, False))
            candidates.append((u, {}, True))
        elif paper_id and paper_id.strip().lower().startswith("openreview:"):
            or_id = paper_id.strip().split(":", 1)[1]
            u = f"https://openreview.net/pdf?id={urllib.parse.quote(or_id, safe='')}"
            candidates.append((u, {}, False))
            candidates.append((u, {}, True))
        elif paper_id:
            parsed_pid = urllib.parse.urlsplit(paper_id.strip())
            pid_host = (parsed_pid.hostname or "").lower()
            if parsed_pid.scheme in {"http", "https"} and pid_host == "openreview.net":
                qs = urllib.parse.parse_qs(parsed_pid.query)
                or_ids = qs.get("id")
                if or_ids and or_ids[0].strip():
                    quoted_or = urllib.parse.quote(or_ids[0].strip(), safe="")
                    u = f"https://openreview.net/pdf?id={quoted_or}"
                    candidates.append((u, {}, False))
                    candidates.append((u, {}, True))
            elif parsed_pid.scheme in {"http", "https"} and pid_host in _ALLOWED_DIRECT_PDF_HOSTS:
                u = paper_id.strip()
                if u.endswith(".html"):
                    u = u[:-5] + ".pdf"
                candidates.append((u, {}, False))
                candidates.append((u, {}, True))

        # 2. CrossRef resolution by DOI or title
        if resolved_doi or resolved_title:
            cr = await self.resolve_crossref(doi=resolved_doi, title=resolved_title)
            if cr is not None:
                resolved_title = cr["title"] or resolved_title
                resolved_doi = cr["doi"] or resolved_doi
                resolved_year = cr["year"] or resolved_year
                resolved_journal = cr["journal"]
                for u in cr["pdf_urls"]:
                    candidates.append((u, {}, bypass_proxy))

        # 3. Canonical publisher PDF URLs (Nature / Springer / IEEE / ACL / arXiv / Elsevier)
        if resolved_doi:
            low_doi = resolved_doi.lower()
            if low_doi.startswith("10.1038/"):
                suffix = resolved_doi.split("/", 1)[1]
                u = f"https://www.nature.com/articles/{suffix}.pdf"
                if not any(c[0] == u for c in candidates):
                    candidates.append((u, {}, bypass_proxy))
            elif low_doi.startswith("10.1007/"):
                u = f"https://link.springer.com/content/pdf/{resolved_doi}.pdf"
                if not any(c[0] == u for c in candidates):
                    candidates.append((u, {}, bypass_proxy))
            elif low_doi.startswith("10.1109/"):
                ieee_arnumber = await self.resolve_ieee_arnumber(resolved_doi)
                if ieee_arnumber:
                    u = f"https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber={ieee_arnumber}&ref="
                    candidates.append((u, {}, bypass_proxy))
            elif low_doi.startswith("10.18653/v1/"):
                acl_id = _format_acl_anthology_id(resolved_doi.split("10.18653/v1/", 1)[1])
                u = f"https://aclanthology.org/{acl_id}.pdf"
                candidates.append((u, {}, False))
                candidates.append((u, {}, True))
            elif low_doi.startswith("10.1101/"):
                for host in ("www.biorxiv.org", "www.medrxiv.org"):
                    u = f"https://{host}/content/{resolved_doi}v1.full.pdf"
                    candidates.append((u, {}, False))
                    candidates.append((u, {}, True))
            elif "arxiv." in low_doi:
                aid = low_doi.split("arxiv.", 1)[-1]
                u = f"https://arxiv.org/pdf/{aid}.pdf"
                candidates.append((u, {}, False))
                candidates.append((u, {}, True))
            elif low_doi.startswith("10.1016/") and self.institutional.elsevier_api_key:
                hdrs = {
                    "X-ELS-APIKey": self.institutional.elsevier_api_key,
                    "Accept": "application/pdf",
                }
                if self.institutional.elsevier_inst_token:
                    hdrs["X-ELS-Insttoken"] = self.institutional.elsevier_inst_token
                u = f"{ELSEVIER_ARTICLE_DOI_URL}/{urllib.parse.quote(resolved_doi, safe='/')}"
                candidates.append((u, hdrs, bypass_proxy))

            # 4. Unpaywall legal OA PDF fallback (catches author preprints / institutional repos)
            oa_pdf_url = await self.lookup_unpaywall_pdf(resolved_doi)
            if oa_pdf_url and not any(c[0] == oa_pdf_url for c in candidates):
                candidates.append((oa_pdf_url, {}, False))
                candidates.append((oa_pdf_url, {}, True))

        timeout = httpx2.Timeout(connect=10.0, read=45.0, write=15.0, pool=10.0)
        diagnostics: list[dict[str, Any]] = []
        saw_access_restricted = False
        saw_policy_blocked = False
        for url, extra_hdrs, use_bypass in candidates:
            host = (urllib.parse.urlsplit(url).hostname or "").lower()
            headers = {
                "Accept": "application/pdf,*/*",
                **extra_hdrs,
            }
            try:
                status, final_url, data, content_type = await self._safe_stream_get(
                    url,
                    extra_headers=headers,
                    trust_env=not use_bypass,
                    timeout=timeout,
                    max_bytes=MAX_PDF_BYTES,
                    max_redirects=MAX_PDF_REDIRECTS,
                )
            except OutboundPolicyError as exc:
                saw_policy_blocked = True
                diagnostics.append({"host": host, "reason": "POLICY_BLOCKED", "code": exc.code})
                continue
            except OverflowError:
                diagnostics.append({"host": host, "reason": "SIZE_EXCEEDED"})
                continue
            except httpx2.TimeoutException:
                diagnostics.append({"host": host, "reason": "TIMEOUT"})
                continue
            except httpx2.HTTPError:
                diagnostics.append({"host": host, "reason": "NETWORK_ERROR"})
                continue

            if status in _ACCESS_RESTRICTED_STATUSES:
                saw_access_restricted = True
                diagnostics.append(
                    {"host": host, "reason": "ACCESS_RESTRICTED", "http_status": status}
                )
                continue
            if status != 200:
                diagnostics.append({"host": host, "reason": "HTTP_ERROR", "http_status": status})
                continue
            if not data.startswith(b"%PDF-"):
                is_html = "html" in content_type.lower() or data[:64].lstrip().lower().startswith(
                    (b"<!doctype", b"<html")
                )
                if is_html:
                    saw_access_restricted = True
                    diagnostics.append({"host": host, "reason": "PAYWALL_OR_HTML"})
                else:
                    diagnostics.append({"host": host, "reason": "INVALID_BODY"})
                continue

            content_sha = hashlib.sha256(data).hexdigest()
            filename = build_safe_pdf_filename(
                title=resolved_title,
                doi=resolved_doi,
                year=resolved_year,
                paper_id=paper_id,
                content_sha256=content_sha,
            )
            try:
                dest = _save_pdf(target_dir, filename, data)
            except OSError:
                raise OpenAlexError("PDF storage is unavailable.") from None
            return {
                "status": "DOWNLOADED",
                "title": resolved_title or filename,
                "doi": resolved_doi,
                "year": resolved_year,
                "journal": resolved_journal,
                "source_url": final_url,
                "saved_path": str(dest),
                "size_bytes": len(data),
                "sha256": content_sha,
            }

        if not candidates:
            failure_status = "NO_CANDIDATES"
        elif saw_access_restricted:
            failure_status = "ACCESS_REQUIRED"
        elif saw_policy_blocked and all(d.get("reason") == "POLICY_BLOCKED" for d in diagnostics):
            failure_status = "POLICY_BLOCKED"
        else:
            failure_status = "DOWNLOAD_FAILED"

        return {
            "status": failure_status,
            "title": resolved_title or None,
            "doi": resolved_doi,
            "year": resolved_year,
            "journal": resolved_journal,
            "saved_path": None,
            "size_bytes": 0,
            "diagnostics": diagnostics[:10],
            "one_click_links": build_one_click_download_links(
                doi=resolved_doi,
                ieee_arnumber=ieee_arnumber,
                oa_pdf_url=oa_pdf_url,
            ),
            "institutional_access": build_institutional_access_hint(
                doi=resolved_doi,
                url=f"https://doi.org/{resolved_doi}" if resolved_doi else None,
                config=self.institutional,
            ),
        }


def build_safe_pdf_filename(
    *,
    title: str | None = None,
    doi: str | None = None,
    year: int | None = None,
    paper_id: str | None = None,
    content_sha256: str | None = None,
) -> str:
    """Create a filesystem-safe, collision-resistant PDF filename."""

    base = (title or doi or paper_id or "paper").strip()
    slug = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "_", base).strip("_")[:72] or "paper"
    prefix = f"{year}_" if isinstance(year, int) else ""
    stable_key = (normalize_doi(doi or "") or (paper_id or "").strip() or "").lower()
    if stable_key:
        suffix = "_" + hashlib.sha256(stable_key.encode("utf-8")).hexdigest()[:8]
    elif content_sha256:
        suffix = "_" + content_sha256[:8]
    else:
        suffix = ""
    return f"{prefix}{slug}{suffix}.pdf"


__all__ = [
    "DEFAULT_DOWNLOAD_DIR",
    "ExternalScholarlySources",
    "InstitutionalAccessConfig",
    "build_institutional_access_hint",
    "build_one_click_download_links",
    "build_safe_pdf_filename",
    "extract_html_sections",
    "format_bibtex",
    "normalize_europepmc_result",
    "parse_arxiv_atom",
    "parse_arxiv_id",
    "verify_single_citation",
]
