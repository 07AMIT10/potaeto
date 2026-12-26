"""Paper acquisition: identifier triage, upload validation and fetch routes.

Network access is deliberately narrow: only allowlisted HTTPS hosts are
contacted (arXiv, Crossref, OpenAlex), every response is bounded and streamed
against a byte cap, and callers may inject an ``httpx.AsyncClient`` (tests use
``httpx.MockTransport``). PDFs are mandatory for the pipeline because figure
and equation crops always come from the rendered PDF; structured HTML/XML
sources are saved alongside the PDF whenever available.
"""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import httpx

from app.modules.papers.settings import PaperLimits
from app.modules.papers.storage import PaperPaths, atomic_write_bytes

ALLOWED_HOSTS = frozenset(
    {
        "arxiv.org",
        "export.arxiv.org",
        "api.crossref.org",
        "api.openalex.org",
    }
)
METADATA_TIMEOUT_SEC = 15.0
DOWNLOAD_TIMEOUT_SEC = 60.0
MAX_METADATA_BYTES = 4 * 1024 * 1024
MAX_REDIRECTS = 3

_ARXIV_NEW_RE = re.compile(r"(?<![0-9.])(\d{4}\.\d{4,5})(?:v\d+)?(?![0-9])")
_ARXIV_OLD_RE = re.compile(
    r"(?<![A-Za-z0-9])([a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?(?![0-9])"
)
_DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"<>]+", re.IGNORECASE)
_PMC_RE = re.compile(r"\bPMC\d{4,10}\b", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")
_WS_RE = re.compile(r"\s+")


class PaperAcquireError(RuntimeError):
    """Raised when an input cannot be validated or fetched."""


def _normalize_ws(value: Any) -> str:
    return _WS_RE.sub(" ", str(value or "")).strip()


def _paper_rel(paths: PaperPaths, paper_id: str, target: Path) -> str:
    """Path relative to the paper directory (e.g. ``source/source.pdf``)."""
    try:
        return target.resolve().relative_to(paths.paper_dir(paper_id)).as_posix()
    except ValueError:
        return paths.relative(target)


# ── identifier triage ────────────────────────────────────────────────


def extract_identifiers(raw: str) -> dict[str, str]:
    """Classify user input as arXiv, DOI, PMC or unknown.

    Returns ``{kind: "arxiv"|"doi"|"pmc"|"unknown", value, url}``.
    """
    text = str(raw or "").strip()
    if not text:
        return {"kind": "unknown", "value": "", "url": ""}

    # arXiv: explicit prefix or arxiv.org URL / bare new-style or old-style id.
    lower = text.lower()
    if "arxiv.org/" in lower:
        path = urlparse(text if "://" in text else f"https://{text}").path
        match = _ARXIV_NEW_RE.search(path) or _ARXIV_OLD_RE.search(path)
        if match:
            ident = match.group(1)
            return {
                "kind": "arxiv",
                "value": ident,
                "url": f"https://arxiv.org/abs/{ident}",
            }
    core = text
    if lower.startswith("arxiv:"):
        core = text.split(":", 1)[1].strip()
    core = core.strip()
    match = _ARXIV_NEW_RE.fullmatch(core) or _ARXIV_OLD_RE.fullmatch(core)
    if match:
        ident = match.group(1)
        return {
            "kind": "arxiv",
            "value": ident,
            "url": f"https://arxiv.org/abs/{ident}",
        }

    # DOI URL or bare DOI.
    doi_candidate = ""
    if "doi.org/" in lower:
        doi_candidate = text.split("doi.org/", 1)[1].strip()
    elif lower.startswith("doi:"):
        doi_candidate = text[4:].strip()
    else:
        doi_match = _DOI_RE.search(text)
        if doi_match:
            doi_candidate = doi_match.group(0)
    if doi_candidate:
        doi_candidate = doi_candidate.rstrip(".,;)]}>'\"")
        if _DOI_RE.fullmatch(doi_candidate):
            return {
                "kind": "doi",
                "value": doi_candidate,
                "url": f"https://doi.org/{doi_candidate}",
            }

    # PMC id or URL.
    if "pmc" in lower:
        match = _PMC_RE.search(text)
        if match:
            value = match.group(0).upper()
            return {
                "kind": "pmc",
                "value": value,
                "url": f"https://www.ncbi.nlm.nih.gov/pmc/articles/{value}/",
            }

    return {"kind": "unknown", "value": text, "url": ""}


# ── upload validation ────────────────────────────────────────────────


_ARXIV_STAMP_RE = re.compile(r"arXiv:(\d{4}\.\d{4,5})(?:v\d+)?", re.IGNORECASE)
_BAD_TITLE_RE = re.compile(
    r"^(arxiv:|untitled|microsoft word|unknown|paper\s*$)", re.IGNORECASE
)


def _title_looks_valid(title: str) -> bool:
    clean = _normalize_ws(title)
    if len(clean) < 4 or len(clean) > 320:
        return False
    if _BAD_TITLE_RE.search(clean) or _ARXIV_STAMP_RE.search(clean):
        return False
    if re.search(r"\.(docx?|pdf|tex|dvi)$", clean, re.IGNORECASE):
        return False
    if clean.lower() in {"research paper", "article", "manuscript"}:
        return False
    return True


def _pdf_metadata_from_bytes(data: bytes) -> dict[str, Any]:
    """Best-effort metadata extraction for an uploaded PDF (bounded)."""
    meta: dict[str, Any] = {
        "title": "",
        "authors": [],
        "year": "",
        "year_source": "",
        "pdf_date_year": "",
        "doi": "",
        "arxiv_id": "",
    }
    try:
        try:
            import pymupdf as fitz  # type: ignore
        except Exception:  # pragma: no cover - older fitz shim
            import fitz  # type: ignore
        doc = fitz.open(stream=data, filetype="pdf")
        try:
            info = doc.metadata or {}
            title = _normalize_ws(info.get("title") or "")
            author_raw = str(info.get("author") or "")
            authors = [
                _normalize_ws(part)
                for part in re.split(r"[;,]+", author_raw)
                if _normalize_ws(part)
            ]
            created = str(info.get("creationDate") or "")
            year_match = re.search(r"(19|20)\d{2}", created)
            year = year_match.group(0) if year_match else ""
            doi = ""
            arxiv_id = ""
            first_page_lines: list[tuple[float, float, str]] = []
            for page_index in range(min(2, doc.page_count)):
                page = doc.load_page(page_index)
                page_text = page.get_text("text") or ""
                doi_match = _DOI_RE.search(page_text)
                if doi_match and not doi:
                    doi = doi_match.group(0).rstrip(".,;)]}>'\"")
                stamp = _ARXIV_STAMP_RE.search(page_text) or _ARXIV_STAMP_RE.search(
                    str(info.get("title") or "")
                )
                if stamp and not arxiv_id:
                    arxiv_id = stamp.group(1)
                if page_index == 0:
                    try:
                        blocks = page.get_text("dict").get("blocks", [])
                    except Exception:
                        blocks = []
                    for block in blocks:
                        if not isinstance(block, dict):
                            continue
                        for line in block.get("lines", []) or []:
                            spans = line.get("spans", []) or []
                            parts = []
                            sizes = []
                            for span in spans:
                                text = _normalize_ws(span.get("text") or "")
                                if text:
                                    parts.append(text)
                                    sizes.append(float(span.get("size") or 0))
                            line_text = _normalize_ws(" ".join(parts))
                            if not line_text:
                                continue
                            bbox = line.get("bbox") or (0, 0, 0, 0)
                            first_page_lines.append(
                                (
                                    round(float(bbox[1]), 1),
                                    max(sizes) if sizes else 0.0,
                                    line_text,
                                )
                            )
            if not _title_looks_valid(title):
                # Pick the largest-font top-of-page line(s), skipping journal /
                # arXiv stamps and page furniture.
                if first_page_lines:
                    usable = [
                        (y, size, text)
                        for y, size, text in first_page_lines
                        if not _ARXIV_STAMP_RE.search(text)
                        and not _BAD_TITLE_RE.search(text)
                        and not text.lower().startswith("published as")
                        and not text.lower().startswith("preprint")
                    ]
                    max_size = max(
                        (size for _y, size, _t in usable),
                        default=max(size for _y, size, _t in first_page_lines),
                    )
                    candidates = sorted(
                        [
                            (y, size, text)
                            for y, size, text in usable
                            if size >= max_size * 0.92
                        ],
                        key=lambda item: (item[0], -item[1]),
                    )
                    chosen: list[str] = []
                    last_y = None
                    for y, _size, text in candidates[:3]:
                        if last_y is not None and y - last_y > 42:
                            break
                        if _title_looks_valid(text):
                            chosen.append(text)
                            last_y = y
                        if len(chosen) >= 2 and sum(len(c) for c in chosen) > 90:
                            break
                    if chosen:
                        title = " ".join(chosen)[:320]
            if not authors and first_page_lines:
                # Use author-like lines between the title and the abstract.
                author_lines = []
                title_clean = title.lower()
                seen_title = False
                for y, size, text in sorted(first_page_lines, key=lambda i: i[0]):
                    low = text.lower()
                    if low and low in title_clean:
                        seen_title = True
                        continue
                    if not seen_title:
                        continue
                    if re.search(r"\babstract\b|\bintroduction\b|\barxiv:", low):
                        break
                    if 6 <= size <= 15 and 2 <= len(text) <= 220 and not _ARXIV_STAMP_RE.search(text):
                        if re.search(r"[A-Za-z]", text) and not re.search(r"\d{4}\b", text):
                            author_lines.append(text)
                    if len(author_lines) >= 4:
                        break
                if author_lines:
                    joined = " ".join(author_lines)
                    if "," in joined or " and " in joined or "·" in joined:
                        authors = [
                            _normalize_ws(part)
                            for part in re.split(r",| and |·", joined)
                            if _normalize_ws(part)
                        ][:20]
                    else:
                        for line in author_lines:
                            low = line.lower()
                            if re.search(
                                r"\b(microsoft|google|research|university|institute|college|lab|laboratory|inc\.?|corp|school|department)\b|@",
                                low,
                            ):
                                continue
                            words = line.split()
                            if 2 <= len(words) <= 5 and all(
                                re.match(r"^[A-Z][A-Za-z.'-]*$", w) for w in words
                            ):
                                authors.append(line)
                        authors = authors[:20]
            if not _title_looks_valid(title):
                title = ""
            meta.update(
                {
                    "title": title,
                    "authors": authors,
                    "year": year,
                    "year_source": "pdf_date" if year else "",
                    "pdf_date_year": year,
                    "doi": doi,
                    "arxiv_id": arxiv_id,
                }
            )
        finally:
            doc.close()
    except Exception:
        # Metadata is best-effort; validation already succeeded on %PDF-.
        return meta
    return meta


async def enrich_uploaded_metadata(
    metadata: dict[str, Any], *, timeout: float = METADATA_TIMEOUT_SEC
) -> dict[str, Any]:
    """Best-effort arXiv metadata enrichment for an uploaded arXiv PDF."""
    meta = dict(metadata or {})
    arxiv_id = str(meta.get("arxiv_id") or "").strip()
    if not arxiv_id:
        return meta
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout), follow_redirects=False
        ) as client:
            fetched = await _arxiv_metadata(client, arxiv_id, [])
    except Exception:  # noqa: BLE001 - upload must not fail on metadata network
        return meta
    for key in ("title", "abstract", "year", "venue", "doi"):
        value = fetched.get(key)
        if value and (key != "title" or not _title_looks_valid(str(meta.get("title") or ""))):
            meta[key] = value
            if key == "year":
                meta["year_source"] = "arxiv"
        elif value and key == "title" and not meta.get(key):
            meta[key] = value
    if fetched.get("title"):
        meta["title"] = fetched["title"]
    if fetched.get("year"):
        meta["year"] = fetched["year"]
        meta["year_source"] = "arxiv"
    if fetched.get("authors"):
        meta["authors"] = list(fetched["authors"])
    if fetched.get("categories"):
        meta["categories"] = list(fetched["categories"])
    meta["arxiv_id"] = arxiv_id
    return meta


def store_uploaded_pdf(
    data: bytes,
    paths: PaperPaths,
    paper_id: str,
    *,
    max_bytes: int,
) -> dict[str, Any]:
    """Validate an uploaded PDF and write it to ``source/source.pdf``."""
    if not isinstance(data, (bytes, bytearray)):
        raise PaperAcquireError("uploaded PDF must be bytes")
    raw = bytes(data)
    if not raw:
        raise PaperAcquireError("uploaded file is empty; expected a PDF")
    limit = int(max_bytes or PaperLimits().max_pdf_bytes)
    if limit <= 0:
        limit = PaperLimits().max_pdf_bytes
    if len(raw) > limit:
        raise PaperAcquireError(
            f"PDF is too large ({len(raw)} bytes; cap is {limit} bytes)"
        )
    head = raw[:1024].lstrip(b"\xef\xbb\xbf \t\r\n")
    if not head.startswith(b"%PDF-"):
        raise PaperAcquireError(
            "uploaded file is not a PDF (missing %PDF- header)"
        )
    target = paths.source_pdf_path(paper_id)
    atomic_write_bytes(target, raw)
    sha = hashlib.sha256(raw).hexdigest()
    return {
        "pdf_sha256": sha,
        "pdf_relpath": _paper_rel(paths, paper_id, target),
        "size_bytes": len(raw),
        "metadata": _pdf_metadata_from_bytes(raw),
    }


# ── bounded network helpers ──────────────────────────────────────────


def _validate_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise PaperAcquireError(f"refusing non-HTTPS URL: {parsed.scheme or 'none'}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise PaperAcquireError(f"host {host!r} is not in the paper allowlist")
    if parsed.username or parsed.password or parsed.port not in (None, 443):
        raise PaperAcquireError("refusing URL with credentials or odd port")
    return url


async def _fetch_limited(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
    timeout: float,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """GET ``url`` with manual redirect checking and a streaming byte cap."""
    current = _validate_url(url)
    for _ in range(MAX_REDIRECTS + 1):
        try:
            async with client.stream(
                "GET",
                current,
                headers=headers,
                follow_redirects=False,
                timeout=httpx.Timeout(timeout),
            ) as response:
                status = int(response.status_code)
                resp_headers = {k.lower(): v for k, v in response.headers.items()}
                if status in (301, 302, 303, 307, 308):
                    location = resp_headers.get("location")
                    if not location:
                        raise PaperAcquireError(
                            f"redirect from {urlparse(current).hostname} had no Location"
                        )
                    current = _validate_url(urljoin(current, location))
                    continue
                if status < 200 or status >= 300:
                    return status, resp_headers, b""
                declared = resp_headers.get("content-length")
                if declared:
                    try:
                        if int(declared) > max_bytes:
                            raise PaperAcquireError(
                                f"response exceeds cap ({declared} > {max_bytes} bytes)"
                            )
                    except ValueError:
                        pass
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise PaperAcquireError(
                            f"response exceeded the {max_bytes} byte cap"
                        )
                    chunks.append(chunk)
                return status, resp_headers, b"".join(chunks)
        except PaperAcquireError:
            raise
        except httpx.HTTPError as exc:
            raise PaperAcquireError(
                f"network error fetching {urlparse(current).hostname}: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
    raise PaperAcquireError("too many redirects while fetching paper resource")


# ── metadata parsing ─────────────────────────────────────────────────

_ATOM = "{http://www.w3.org/2005/Atom}"
_ARXIV_NS = "{http://arxiv.org/schemas/atom}"


def _strip_tags(value: str) -> str:
    return _normalize_ws(re.sub(r"<[^>]+>", " ", str(value or "")))


def _parse_arxiv_atom(xml_bytes: bytes, fallback_id: str) -> dict[str, Any]:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise PaperAcquireError(f"invalid arXiv metadata XML: {exc}") from exc
    entry = root.find(f"{_ATOM}entry")
    if entry is None:
        raise PaperAcquireError("arXiv metadata response contained no entry")
    entry_id = _normalize_ws(entry.findtext(f"{_ATOM}id") or "")
    arxiv_version = ""
    version_match = re.search(
        r"(\d{4}\.\d{4,5}v\d+|[a-z\-]+(?:\.[A-Z]{2})?/\d{7}v\d+)",
        entry_id,
        re.IGNORECASE,
    )
    if version_match:
        arxiv_version = version_match.group(1)
    title = _normalize_ws(entry.findtext(f"{_ATOM}title") or "")
    abstract = _normalize_ws(entry.findtext(f"{_ATOM}summary") or "")
    authors = [
        _normalize_ws(name.text or "")
        for name in entry.findall(f"{_ATOM}author/{_ATOM}name")
        if _normalize_ws(name.text or "")
    ]
    published = (
        entry.findtext(f"{_ATOM}published")
        or entry.findtext(f"{_ATOM}updated")
        or ""
    )
    year_match = _YEAR_RE.search(published)
    year = year_match.group(0) if year_match else ""
    doi = _normalize_ws(entry.findtext(f"{_ARXIV_NS}doi") or "")
    journal_ref = _normalize_ws(entry.findtext(f"{_ARXIV_NS}journal_ref") or "")
    if not doi:
        doi_match = _DOI_RE.search(abstract)
        if doi_match:
            doi = doi_match.group(0).rstrip(".,;)]}>'\"")
    categories = []
    for cat in entry.findall(f"{_ATOM}category"):
        term = _normalize_ws(cat.get("term") or "")
        if term and term not in categories:
            categories.append(term)
    return {
        "title": title,
        "authors": authors,
        "abstract": abstract,
        "year": year,
        "venue": journal_ref,
        "doi": doi,
        "arxiv_id": fallback_id,
        "arxiv_version": arxiv_version,
        "categories": categories,
    }


def _openalex_abstract(inverted: Any) -> str:
    if not isinstance(inverted, dict):
        return ""
    positions: dict[int, str] = {}
    for word, indexes in inverted.items():
        if not isinstance(indexes, list):
            continue
        for idx in indexes:
            if isinstance(idx, int):
                positions[idx] = str(word)
    if not positions:
        return ""
    return _normalize_ws(" ".join(positions[i] for i in sorted(positions)))


def _parse_openalex_work(work: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(work, dict):
        return {}
    title = _normalize_ws(work.get("title") or work.get("display_name") or "")
    authors: list[str] = []
    for authorship in work.get("authorships") or []:
        if not isinstance(authorship, dict):
            continue
        author = authorship.get("author") or {}
        name = _normalize_ws(
            (author.get("display_name") if isinstance(author, dict) else "") or ""
        )
        if name and name not in authors:
            authors.append(name)
    year = work.get("publication_year")
    location = work.get("primary_location") or {}
    source = location.get("source") if isinstance(location, dict) else {}
    venue = _normalize_ws(
        (source.get("display_name") if isinstance(source, dict) else "") or ""
    )
    doi_raw = str(work.get("doi") or "")
    doi = doi_raw.replace("https://doi.org/", "").strip()
    categories: list[str] = []
    for topic in work.get("topics") or []:
        if isinstance(topic, dict):
            label = _normalize_ws(topic.get("display_name") or "")
            if label and label not in categories:
                categories.append(label)
    for concept in work.get("concepts") or []:
        if isinstance(concept, dict):
            label = _normalize_ws(concept.get("display_name") or "")
            if label and label not in categories:
                categories.append(label)
    return {
        "title": title,
        "authors": authors,
        "abstract": _openalex_abstract(work.get("abstract_inverted_index")),
        "year": str(year) if year else "",
        "venue": venue,
        "doi": doi,
        "categories": categories[:10],
    }


def _parse_crossref_message(message: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(message, dict):
        return {}
    titles = message.get("title") or []
    title = _normalize_ws(titles[0] if isinstance(titles, list) and titles else "")
    authors: list[str] = []
    for author in message.get("author") or []:
        if not isinstance(author, dict):
            continue
        given = _normalize_ws(author.get("given") or "")
        family = _normalize_ws(author.get("family") or "")
        name = _normalize_ws(f"{given} {family}".strip()) or _normalize_ws(
            author.get("name") or ""
        )
        if name:
            authors.append(name)
    year = ""
    for field in ("published", "issued", "published-print", "published-online"):
        value = message.get(field)
        parts = (
            (value.get("date-parts") if isinstance(value, dict) else None) or []
        )
        if parts and isinstance(parts[0], list) and parts[0]:
            year = str(parts[0][0])
            break
    venue = ""
    containers = message.get("container-title") or []
    if isinstance(containers, list) and containers:
        venue = _normalize_ws(containers[0])
    doi = _normalize_ws(message.get("DOI") or "")
    categories = [
        _normalize_ws(subject)
        for subject in (message.get("subject") or [])
        if _normalize_ws(subject)
    ]
    return {
        "title": title,
        "authors": authors,
        "abstract": _strip_tags(message.get("abstract") or ""),
        "year": year,
        "venue": venue,
        "doi": doi,
        "categories": categories[:10],
    }


def _empty_metadata() -> dict[str, Any]:
    return {
        "title": "",
        "authors": [],
        "abstract": "",
        "year": "",
        "venue": "",
        "doi": "",
        "arxiv_id": "",
        "categories": [],
    }


def _merge_metadata(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in (extra or {}).items():
        if key not in out:
            out[key] = value
        elif isinstance(value, list):
            existing = list(out.get(key) or [])
            for item in value:
                if item and item not in existing:
                    existing.append(item)
            out[key] = existing
        elif not out.get(key) and value:
            out[key] = value
    for key in ("authors", "categories"):
        if not isinstance(out.get(key), list):
            out[key] = []
    for key in ("title", "abstract", "year", "venue", "doi", "arxiv_id"):
        out[key] = _normalize_ws(out.get(key) or "")
    return out


# ── acquisition routes ───────────────────────────────────────────────


async def _arxiv_metadata(
    client: httpx.AsyncClient, arxiv_id: str, warnings: list[str]
) -> dict[str, Any]:
    meta = _empty_metadata()
    meta["arxiv_id"] = arxiv_id
    api_url = f"https://export.arxiv.org/api/query?id_list={quote(arxiv_id)}"
    try:
        status, _headers, body = await _fetch_limited(
            client,
            api_url,
            max_bytes=MAX_METADATA_BYTES,
            timeout=METADATA_TIMEOUT_SEC,
        )
        if status == 200 and body:
            parsed = _parse_arxiv_atom(body, arxiv_id)
            return _merge_metadata(meta, parsed)
        warnings.append(f"arXiv metadata API returned HTTP {status}")
    except PaperAcquireError as exc:
        warnings.append(f"arXiv metadata unavailable: {exc}")
    # Optional OpenAlex fallback.
    openalex_url = (
        "https://api.openalex.org/works/https://doi.org/10.48550/arXiv."
        f"{arxiv_id}"
    )
    try:
        status, _headers, body = await _fetch_limited(
            client,
            openalex_url,
            max_bytes=MAX_METADATA_BYTES,
            timeout=METADATA_TIMEOUT_SEC,
        )
        if status == 200 and body:
            import json

            parsed = _parse_openalex_work(json.loads(body.decode("utf-8")))
            parsed["arxiv_id"] = arxiv_id
            return _merge_metadata(meta, parsed)
    except (PaperAcquireError, ValueError):
        pass
    return meta


async def _save_pdf_download(
    client: httpx.AsyncClient,
    pdf_url: str,
    paths: PaperPaths,
    paper_id: str,
    *,
    max_bytes: int,
    warnings: list[str],
) -> dict[str, Any]:
    status, _headers, body = await _fetch_limited(
        client,
        pdf_url,
        max_bytes=max_bytes,
        timeout=DOWNLOAD_TIMEOUT_SEC,
        headers={"Accept": "application/pdf,*/*"},
    )
    if status != 200 or not body:
        raise PaperAcquireError(
            f"could not download PDF from {urlparse(pdf_url).hostname} "
            f"(HTTP {status})"
        )
    head = body[:1024].lstrip(b"\xef\xbb\xbf \t\r\n")
    if not head.startswith(b"%PDF-"):
        raise PaperAcquireError(
            f"response from {urlparse(pdf_url).hostname} was not a PDF"
        )
    target = paths.source_pdf_path(paper_id)
    atomic_write_bytes(target, body)
    sha = hashlib.sha256(body).hexdigest()
    return {
        "pdf_sha256": sha,
        "pdf_relpath": _paper_rel(paths, paper_id, target),
        "size_bytes": len(body),
    }


_LATEXML_ERROR_MARKERS = (
    "no html for",
    "conversion failed",
    "latexmk error",
    "latexml error",
    "cannot convert",
    "html version is not available",
    "document could not be converted",
    "failed to convert",
    "unavailable for this paper",
    "404 not found",
    "article not found",
    "access denied",
    "just a moment",
)


def _looks_like_valid_arxiv_html(body: bytes, content_type: str) -> bool:
    """Reject non-HTML payloads and HTTP-200 LaTeXML conversion error pages."""
    if not body or "pdf" in content_type.lower():
        return False
    head = body[:4096].lower()
    if not any(tag in head for tag in (b"<html", b"<body", b"<article", b"<section")):
        return False
    sample = body[:16384].decode("utf-8", errors="ignore").lower()
    has_ltx_doc = "ltx_document" in sample
    ltx_sections = sample.count("ltx_section")
    has_error = any(marker in sample for marker in _LATEXML_ERROR_MARKERS)
    if has_error and not (has_ltx_doc and ltx_sections >= 2 and len(body) >= 10000):
        return False
    has_structure = any(
        marker in sample
        for marker in ("ltx_document", "ltx_section", "ltx_abstract", "ltx_p", "<article", "<p")
    )
    return has_structure


async def _try_fetch_arxiv_html(
    client: httpx.AsyncClient,
    arxiv_id: str,
    fetch_id: str,
    paths: PaperPaths,
    paper_id: str,
    *,
    max_bytes: int,
    warnings: list[str],
) -> str | None:
    """Fetch arXiv HTML5 source, falling back to unversioned ID on 404."""
    candidates = [fetch_id]
    if fetch_id != arxiv_id:
        candidates.append(arxiv_id)
    for candidate in candidates:
        html_url = f"https://arxiv.org/html/{quote(candidate)}"
        try:
            status, headers, body = await _fetch_limited(
                client,
                html_url,
                max_bytes=max_bytes,
                timeout=METADATA_TIMEOUT_SEC,
                headers={"Accept": "text/html,application/xhtml+xml"},
            )
            content_type = headers.get("content-type", "").lower()
            if status == 200 and _looks_like_valid_arxiv_html(body, content_type):
                target = paths.source_html_path(paper_id)
                atomic_write_bytes(target, body)
                return _paper_rel(paths, paper_id, target)
            if status == 200:
                warnings.append("arXiv HTML looked like a conversion error page; using PDF")
                return None
            if status not in (404, 406):
                warnings.append(f"arXiv HTML unavailable (HTTP {status}); using PDF")
                return None
        except PaperAcquireError as exc:
            warnings.append(f"arXiv HTML unavailable: {exc}")
            return None
    return None


async def _acquire_arxiv(
    client: httpx.AsyncClient,
    arxiv_id: str,
    paths: PaperPaths,
    paper_id: str,
    *,
    max_pdf_bytes: int,
    warnings: list[str],
) -> dict[str, Any]:
    metadata = await _arxiv_metadata(client, arxiv_id, warnings)
    pinned_id = str(metadata.get("arxiv_version") or "").strip() or arxiv_id
    html_relpath = await _try_fetch_arxiv_html(
        client,
        arxiv_id,
        pinned_id,
        paths,
        paper_id,
        max_bytes=max_pdf_bytes,
        warnings=warnings,
    )
    source_format = "arxiv_html" if html_relpath else "pdf"
    try:
        pdf_info = await _save_pdf_download(
            client,
            f"https://arxiv.org/pdf/{quote(pinned_id)}",
            paths,
            paper_id,
            max_bytes=max_pdf_bytes,
            warnings=warnings,
        )
    except PaperAcquireError:
        if pinned_id == arxiv_id:
            raise
        pdf_info = await _save_pdf_download(
            client,
            f"https://arxiv.org/pdf/{quote(arxiv_id)}",
            paths,
            paper_id,
            max_bytes=max_pdf_bytes,
            warnings=warnings,
        )
    return {
        "metadata": metadata,
        "source_kind": "arxiv",
        "source_ref": arxiv_id,
        "source_url": f"https://arxiv.org/abs/{arxiv_id}",
        "source_format": source_format,
        "pdf_relpath": pdf_info["pdf_relpath"],
        "html_relpath": html_relpath,
        "xml_relpath": None,
        "pdf_sha256": pdf_info["pdf_sha256"],
        "warnings": warnings,
    }


def _doi_pdf_candidates(
    crossref_message: dict[str, Any] | None,
    openalex_work: dict[str, Any] | None,
) -> list[str]:
    urls: list[str] = []

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if not text:
            return
        host = (urlparse(text).hostname or "").lower()
        if host in ALLOWED_HOSTS and urlparse(text).scheme == "https":
            if text not in urls:
                urls.append(text)

    if isinstance(crossref_message, dict):
        for link in crossref_message.get("link") or []:
            if isinstance(link, dict):
                ctype = str(link.get("content-type") or "").lower()
                if "pdf" in ctype or not ctype:
                    add(link.get("URL"))
        resource = crossref_message.get("resource") or {}
        if isinstance(resource, dict):
            add(resource.get("primary", {}).get("URL") if isinstance(resource.get("primary"), dict) else "")
    if isinstance(openalex_work, dict):
        locations = [openalex_work.get("best_oa_location"), openalex_work.get("primary_location")]
        locations.extend(openalex_work.get("locations") or [])
        for loc in locations:
            if not isinstance(loc, dict):
                continue
            add(loc.get("pdf_url"))
        open_access = openalex_work.get("open_access") or {}
        if isinstance(open_access, dict):
            add(open_access.get("oa_url"))
    return urls


async def _acquire_doi(
    client: httpx.AsyncClient,
    doi: str,
    paths: PaperPaths,
    paper_id: str,
    *,
    max_pdf_bytes: int,
    warnings: list[str],
) -> dict[str, Any]:
    metadata = _empty_metadata()
    metadata["doi"] = doi
    crossref_message: dict[str, Any] | None = None
    openalex_work: dict[str, Any] | None = None
    try:
        status, _h, body = await _fetch_limited(
            client,
            f"https://api.crossref.org/works/{quote(doi, safe='/')}",
            max_bytes=MAX_METADATA_BYTES,
            timeout=METADATA_TIMEOUT_SEC,
        )
        if status == 200 and body:
            import json

            payload = json.loads(body.decode("utf-8"))
            message = payload.get("message") if isinstance(payload, dict) else None
            if isinstance(message, dict):
                crossref_message = message
                metadata = _merge_metadata(metadata, _parse_crossref_message(message))
        else:
            warnings.append(f"Crossref metadata returned HTTP {status}")
    except (PaperAcquireError, ValueError) as exc:
        warnings.append(f"Crossref metadata unavailable: {exc}")

    # OpenAlex always queried to enrich metadata/open-access links when Crossref
    # fails or yields no allowlisted PDF.
    need_openalex = not metadata.get("title") or not _doi_pdf_candidates(
        crossref_message, None
    )
    if need_openalex:
        try:
            status, _h, body = await _fetch_limited(
                client,
                f"https://api.openalex.org/works/https://doi.org/{quote(doi, safe='/:')}",
                max_bytes=MAX_METADATA_BYTES,
                timeout=METADATA_TIMEOUT_SEC,
            )
            if status == 200 and body:
                import json

                work = json.loads(body.decode("utf-8"))
                if isinstance(work, dict):
                    openalex_work = work
                    parsed = _parse_openalex_work(work)
                    if not parsed.get("doi"):
                        parsed["doi"] = doi
                    metadata = _merge_metadata(metadata, parsed)
            else:
                warnings.append(f"OpenAlex metadata returned HTTP {status}")
        except (PaperAcquireError, ValueError) as exc:
            warnings.append(f"OpenAlex metadata unavailable: {exc}")

    candidates = _doi_pdf_candidates(crossref_message, openalex_work)
    # Some records expose an arXiv id we can route through the allowed arXiv host.
    arxiv_id = ""
    if isinstance(openalex_work, dict):
        for loc in [openalex_work.get("best_oa_location"), openalex_work.get("primary_location")] + list(openalex_work.get("locations") or []):
            if isinstance(loc, dict):
                landing = str(loc.get("landing_page_url") or loc.get("pdf_url") or "")
                match = re.search(r"arxiv\.org/(?:abs|pdf)/([0-9]{4}\.[0-9]{4,5})", landing)
                if match:
                    arxiv_id = match.group(1)
                    break
        ids = openalex_work.get("ids") or {}
        if not arxiv_id and isinstance(ids, dict):
            arxiv_pages = str(ids.get("arxiv") or "")
            match = _ARXIV_NEW_RE.search(arxiv_pages)
            if match:
                arxiv_id = match.group(1)

    html_relpath: str | None = None
    source_format = "pdf"
    if arxiv_id:
        metadata["arxiv_id"] = metadata.get("arxiv_id") or arxiv_id
        html_relpath = await _try_fetch_arxiv_html(
            client,
            arxiv_id,
            arxiv_id,
            paths,
            paper_id,
            max_bytes=max_pdf_bytes,
            warnings=warnings,
        )
        if html_relpath:
            source_format = "arxiv_html"

    pdf_info: dict[str, Any] | None = None
    last_error = ""
    for pdf_url in candidates:
        try:
            pdf_info = await _save_pdf_download(
                client,
                pdf_url,
                paths,
                paper_id,
                max_bytes=max_pdf_bytes,
                warnings=warnings,
            )
            break
        except PaperAcquireError as exc:
            last_error = str(exc)
            warnings.append(f"open-access PDF candidate failed: {exc}")
    if pdf_info is None and arxiv_id:
        try:
            pdf_info = await _save_pdf_download(
                client,
                f"https://arxiv.org/pdf/{quote(arxiv_id)}",
                paths,
                paper_id,
                max_bytes=max_pdf_bytes,
                warnings=warnings,
            )
            metadata["arxiv_id"] = metadata.get("arxiv_id") or arxiv_id
        except PaperAcquireError as exc:
            last_error = str(exc)
    if pdf_info is None:
        detail = f" ({last_error})" if last_error else ""
        raise PaperAcquireError(
            f"no allowlisted open-access PDF found for DOI {doi}{detail}; "
            "provide an arXiv/PMC ID or upload the PDF"
        )
    return {
        "metadata": metadata,
        "source_kind": "doi",
        "source_ref": doi,
        "source_url": f"https://doi.org/{doi}",
        "source_format": source_format,
        "pdf_relpath": pdf_info["pdf_relpath"],
        "html_relpath": html_relpath,
        "xml_relpath": None,
        "pdf_sha256": pdf_info["pdf_sha256"],
        "warnings": warnings,
    }


async def _acquire_pmc(
    client: httpx.AsyncClient,
    pmc_id: str,
    paths: PaperPaths,
    paper_id: str,
    *,
    max_pdf_bytes: int,
    warnings: list[str],
) -> dict[str, Any]:
    metadata = _empty_metadata()
    work: dict[str, Any] | None = None
    try:
        status, _h, body = await _fetch_limited(
            client,
            f"https://api.openalex.org/works?filter=pmcid:{quote(pmc_id)}",
            max_bytes=MAX_METADATA_BYTES,
            timeout=METADATA_TIMEOUT_SEC,
        )
        if status == 200 and body:
            import json

            payload = json.loads(body.decode("utf-8"))
            results = payload.get("results") if isinstance(payload, dict) else None
            if isinstance(results, list) and results and isinstance(results[0], dict):
                work = results[0]
                metadata = _merge_metadata(metadata, _parse_openalex_work(work))
        else:
            warnings.append(f"OpenAlex metadata returned HTTP {status}")
    except (PaperAcquireError, ValueError) as exc:
        warnings.append(f"OpenAlex metadata unavailable: {exc}")

    # JATS XML lives on NCBI hosts that are intentionally not allowlisted; we
    # only fetch PDFs hosted on allowlisted mirrors if metadata exposes one.
    for candidate in _doi_pdf_candidates(None, work):
        try:
            pdf_info = await _save_pdf_download(
                client,
                candidate,
                paths,
                paper_id,
                max_bytes=max_pdf_bytes,
                warnings=warnings,
            )
            return {
                "metadata": metadata,
                "source_kind": "pmc",
                "source_ref": pmc_id,
                "source_url": f"https://www.ncbi.nlm.nih.gov/pmc/articles/{pmc_id}/",
                "source_format": "pdf",
                "pdf_relpath": pdf_info["pdf_relpath"],
                "html_relpath": None,
                "xml_relpath": None,
                "pdf_sha256": pdf_info["pdf_sha256"],
                "warnings": warnings,
            }
        except PaperAcquireError as exc:
            warnings.append(f"PMC PDF candidate failed: {exc}")
    raise PaperAcquireError(
        f"could not fetch an allowlisted PDF/JATS source for {pmc_id}; "
        "upload the PDF directly"
    )


async def acquire_paper(
    raw_input: str,
    paths: PaperPaths,
    paper_id: str,
    *,
    settings: Any = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Acquire metadata + PDF (+ optional HTML/XML) for a paper input."""
    ident = extract_identifiers(raw_input)
    kind = ident["kind"]
    value = ident["value"]
    if kind == "unknown":
        raise PaperAcquireError(
            "unrecognized paper input; provide an arXiv ID/URL, DOI, PMC ID, "
            "or upload a PDF"
        )
    max_pdf_bytes = int(
        getattr(settings, "paper_max_pdf_bytes", 0)
        or PaperLimits().max_pdf_bytes
    )
    if max_pdf_bytes <= 0:
        max_pdf_bytes = PaperLimits().max_pdf_bytes
    paths.ensure()
    paths.paper_dir(paper_id)
    warnings: list[str] = []
    own_client = client is None
    http_client = client or httpx.AsyncClient(
        timeout=httpx.Timeout(DOWNLOAD_TIMEOUT_SEC),
        follow_redirects=False,
    )
    try:
        if kind == "arxiv":
            return await _acquire_arxiv(
                http_client,
                value,
                paths,
                paper_id,
                max_pdf_bytes=max_pdf_bytes,
                warnings=warnings,
            )
        if kind == "doi":
            return await _acquire_doi(
                http_client,
                value,
                paths,
                paper_id,
                max_pdf_bytes=max_pdf_bytes,
                warnings=warnings,
            )
        return await _acquire_pmc(
            http_client,
            value,
            paths,
            paper_id,
            max_pdf_bytes=max_pdf_bytes,
            warnings=warnings,
        )
    finally:
        if own_client:
            await http_client.aclose()


__all__ = [
    "ALLOWED_HOSTS",
    "PaperAcquireError",
    "acquire_paper",
    "enrich_uploaded_metadata",
    "extract_identifiers",
    "store_uploaded_pdf",
]
