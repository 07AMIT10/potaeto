"""Paper pipeline orchestration service.

Owns the ``papers`` registry in ``potaeto.db``, the ``papers.db`` sidecar
graph, filesystem paths, the pinned paper LLM, ingestion/compilation
lifecycles, calibration calls, telemetry/insight boundaries and signed media
access. Heavy parsing/LLM/graph modules are imported lazily so the app boots
(and config endpoints answer) even before any paper work is attempted.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import quote

from app.db.repositories.base import new_id
from app.db.repositories.jobs import JobRepo
from app.modules.papers.repo import PaperRepo
from app.modules.papers.ir import new_id as new_ir_id
from app.modules.papers.ir import (
    normalize_ir,
    summarize_ir,
)
from app.modules.papers.llm import (
    PaperModelError,
    build_paper_llm,
)
from app.modules.papers.settings import (
    BRIDGE_MAX_BYTES,
    DEFAULT_MODEL,
    DEFAULT_PROVIDER,
    DEFAULT_VISION_MODEL,
    DEPTH_TIERS,
    EVENT_TYPES,
    PaperLimits,
)
from app.modules.papers.storage import PaperPaths, clean_id, resolve_papers_paths
from app.modules.papers.tokens import signer_from_settings

logger = logging.getLogger(__name__)

#: Debounce window before telemetry consolidation runs in the background.
CONSOLIDATION_DEBOUNCE_SEC = 1.5

#: Background job identity for the periodic paper telemetry consolidator.
CONSOLIDATION_JOB_KEY = "papers.consolidate.v1"
CONSOLIDATION_JOB_NAME = "Paper consolidation"
CONSOLIDATION_JOB_SCHEDULE = "*/30 * * * *"


class PaperNotFoundError(LookupError):
    """A paper, explainer, calibration, or IR was missing or foreign."""


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _cap_text(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _safe_slug(value: Any) -> str:
    from app.modules.papers.ir import slugify

    slug = slugify(value or "paper")
    return slug if slug and slug != "item" else "paper"


_ARXIV_ID_RE = re.compile(r"^(?:arxiv:)?(\d{2})(\d{2})\.\d{4,5}(?:v\d+)?$", re.IGNORECASE)


def _year_from_arxiv_id(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    match = _ARXIV_ID_RE.match(raw)
    if not match:
        return ""
    yy = int(match.group(1))
    mm = int(match.group(2))
    if not (1 <= mm <= 12):
        return ""
    return str(1900 + yy if yy >= 91 else 2000 + yy)


def _dedupe_strings(*buckets: Any) -> list[str]:
    out: list[str] = []
    for bucket in buckets:
        for item in _as_list(bucket):
            text = str(item or "").strip()
            if text and text not in out:
                out.append(text)
    return out


def _strip_path_fields(value: Any) -> Any:
    """Recursively remove filesystem path keys from tool-facing JSON."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if lowered.endswith("relpath") or lowered in {"path", "filepath"}:
                continue
            out[key] = _strip_path_fields(item)
        return out
    if isinstance(value, list):
        return [_strip_path_fields(item) for item in value]
    return value


class PaperService:
    """Coordinate the research-paper registry, graph and pipelines."""

    def __init__(
        self,
        app_db: sqlite3.Connection,
        settings: Any,
        *,
        paths: PaperPaths | None = None,
        graph: Any = None,
        llm: Any = None,
        registry: Any = None,
        task_engine: Any = None,
    ) -> None:
        self.app_db = app_db
        self.settings = settings
        self.paths = paths if paths is not None else resolve_papers_paths(settings)
        self.paths.ensure()
        self.repo = PaperRepo(app_db)
        self._graph = graph
        self._llm = llm
        self._registry = registry
        self._task_engine = task_engine
        self.tokens = signer_from_settings(settings)
        self._background_tasks: set[asyncio.Task] = set()
        self._consolidation_tasks: dict[str, asyncio.Task] = {}
        self._llm_lock = asyncio.Lock()
        self._config_error: str | None = None

    # ── lazy resources ───────────────────────────────────────────────

    @property
    def graph(self) -> Any:
        if self._graph is None:
            from app.modules.papers.graph import PapersGraph, connect_papers_db

            conn = connect_papers_db(self.paths.db_path)
            self._graph = PapersGraph(conn)
        return self._graph

    @property
    def registry(self) -> Any:
        if self._registry is None:
            from app.providers.registry import ProviderRegistry

            self._registry = ProviderRegistry.from_settings(self.settings)
        return self._registry

    def set_llm(self, llm: Any) -> None:
        """Inject an LLM client (tests or an alternative wired client)."""
        self._llm = llm
        self._config_error = None

    def set_task_engine(self, engine: Any) -> None:
        """Attach the app's TaskEngine for real DAG-backed jobs."""
        self._task_engine = engine

    async def ensure_llm(self, probe: bool = False) -> Any:
        if self._llm is not None:
            if probe:
                probe_fn = getattr(self._llm, "probe", None)
                if callable(probe_fn):
                    result = probe_fn()
                    if inspect.isawaitable(result):
                        await result
            return self._llm
        async with self._llm_lock:
            if self._llm is not None:
                return self._llm
            try:
                llm = await build_paper_llm(
                    self.settings, self.registry, probe=probe
                )
            except PaperModelError as exc:
                self._config_error = exc.message
                raise
            except Exception as exc:
                wrapped = PaperModelError(
                    "config_error",
                    "Paper model configuration failed: "
                    f"{type(exc).__name__}: {exc}. Check the provider API key "
                    "and POTAETO_PAPER_PROVIDER / POTAETO_PAPER_MODEL.",
                )
                self._config_error = wrapped.message
                raise wrapped from exc
            self._llm = llm
            self._config_error = None
            return self._llm

    async def preflight(self) -> dict[str, Any]:
        """Validate pinned provider/catalog resolution (no generation call)."""
        await self.ensure_llm(probe=False)
        return self.build_config()

    def build_config(self) -> dict[str, Any]:
        provider = (
            str(getattr(self.settings, "paper_provider", "") or "").strip()
            or DEFAULT_PROVIDER
        )
        text_model = (
            str(getattr(self.settings, "paper_model", "") or "").strip()
            or DEFAULT_MODEL
        )
        vision_model = (
            str(getattr(self.settings, "paper_vision_model", "") or "").strip()
            or DEFAULT_VISION_MODEL
        )
        limits = self._limits()
        config: dict[str, Any] = {
            "provider": provider,
            "text_model": text_model,
            "vision_model": vision_model,
            "configured": self._llm is not None,
            "caps": {
                "max_pdf_bytes": int(limits.max_pdf_bytes),
                "max_pages": int(limits.max_pages),
                "max_chunks": int(limits.max_chunks),
            },
        }
        if self._config_error:
            config["error"] = self._config_error
        return config

    def _limits(self) -> PaperLimits:
        defaults = PaperLimits()
        return PaperLimits(
            max_pdf_bytes=int(
                self._setting_positive("paper_max_pdf_bytes", defaults.max_pdf_bytes)
            ),
            max_pages=int(
                self._setting_positive("paper_max_pages", defaults.max_pages)
            ),
            max_chunks=int(
                self._setting_positive("paper_max_chunks", defaults.max_chunks)
            ),
            max_figures=int(
                self._setting_positive("paper_max_figures", defaults.max_figures)
            ),
            timeout_sec=defaults.timeout_sec,
            figure_dpi=defaults.figure_dpi,
            page_dpi=defaults.page_dpi,
            max_llm_figures=defaults.max_llm_figures,
            max_text_chars_for_llm=defaults.max_text_chars_for_llm,
        )

    def _setting_positive(self, name: str, default: int) -> int:
        try:
            value = int(getattr(self.settings, name, 0) or 0)
        except (TypeError, ValueError):
            value = 0
        return value if value > 0 else int(default)

    # ── registry CRUD ────────────────────────────────────────────────

    def paper_summary(self, row: dict[str, Any] | None) -> dict[str, Any]:
        row = row or {}
        meta = _as_dict(row.get("meta"))
        authors = row.get("authors")
        if not isinstance(authors, list):
            authors = []
        authors = [
            str(a).strip()
            for a in authors
            if str(a).strip()
        ]
        status = str(row.get("status") or "queued")
        explainer_id = row.get("explainer_id") or None
        try:
            progress = float(row.get("progress") or 0.0)
        except (TypeError, ValueError):
            progress = 0.0
        progress = max(0.0, min(1.0, progress))
        return {
            "id": str(row.get("id") or ""),
            "title": str(row.get("title") or ""),
            "authors": authors,
            "status": status,
            "stage": str(row.get("stage") or status),
            "progress": progress,
            "message": str(row.get("message") or ""),
            "error": row.get("error") or None,
            "source_kind": str(row.get("source_kind") or ""),
            "source_ref": str(row.get("source_ref") or ""),
            "source_format": str(meta.get("source_format") or ""),
            "quality_tier": str(meta.get("quality_tier") or ""),
            "warnings": _dedupe_strings(meta.get("warnings")),
            "last_failed_stage": meta.get("last_failed_stage") or None,
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
            "explainer_id": str(explainer_id) if explainer_id else None,
            "explainer_ready": bool(status == "ready" and explainer_id),
        }

    def create_paper(
        self,
        user_id: str,
        source_kind: str,
        source_ref: str,
        source_url: str = "",
        title: str = "",
        authors: list[str] | None = None,
        pdf_sha256: str | None = None,
        meta: dict[str, Any] | None = None,
        *,
        paper_id: str | None = None,
    ) -> dict[str, Any]:
        return self.repo.create(
            user_id,
            source_kind=source_kind,
            source_ref=source_ref,
            source_url=source_url,
            title=title,
            authors=authors,
            pdf_sha256=pdf_sha256,
            meta=meta,
            paper_id=paper_id,
        )

    def get_paper(
        self, paper_id: str, user_id: str | None = None
    ) -> dict[str, Any]:
        row = self.repo.get(paper_id)
        if row is None:
            raise PaperNotFoundError("paper not found")
        if user_id is not None and str(row.get("user_id")) != str(user_id):
            raise PaperNotFoundError("paper not found")
        return row

    def get_paper_summary(
        self, paper_id: str, user_id: str | None = None
    ) -> dict[str, Any]:
        return self.paper_summary(self.get_paper(paper_id, user_id))

    def list_papers(self, user_id: str) -> list[dict[str, Any]]:
        return [
            self.paper_summary(row) for row in self.repo.list_for_user(user_id)
        ]

    def update_paper(self, paper_id: str, **fields: Any) -> dict[str, Any]:
        return self.repo.update(paper_id, **fields)

    # ── creation / ingest launch ─────────────────────────────────────

    async def create_from_input(self, user_id: str, raw_input: str) -> dict[str, Any]:
        text = str(raw_input or "").strip()
        if not text:
            raise ValueError("input is required")
        from app.modules.papers import acquire

        ident = acquire.extract_identifiers(text)
        kind = str(ident.get("kind") or "unknown").strip().lower()
        value = str(ident.get("value") or "").strip()
        url = str(ident.get("url") or "").strip()
        if kind not in ("arxiv", "doi", "pmc") or not value:
            raise ValueError(
                "unrecognized paper input; provide an arXiv ID/URL, DOI, or PMC ID"
            )
        row = self.create_paper(
            user_id,
            kind,
            value,
            url,
            title="",
            authors=[],
            meta={"raw_input": text},
        )
        await self.start_ingest(row["id"], user_id)
        return self.paper_summary(self.get_paper(row["id"], user_id))

    async def create_from_upload(
        self,
        user_id: str,
        data: bytes,
        filename: str = "",
        title: str = "",
    ) -> dict[str, Any]:
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise ValueError("uploaded PDF is empty")
        raw = bytes(data)
        max_bytes = self._limits().max_pdf_bytes
        if len(raw) > max_bytes:
            raise ValueError(
                f"PDF is too large ({len(raw)} bytes; cap is {max_bytes} bytes)"
            )
        head = raw[:1024].lstrip(b"\xef\xbb\xbf \t\r\n")
        if not head.startswith(b"%PDF-"):
            raise ValueError("uploaded file is not a PDF (missing %PDF- header)")
        from app.modules.papers import acquire

        paper_id = new_id("p")
        try:
            stored = acquire.store_uploaded_pdf(
                raw, self.paths, paper_id, max_bytes=max_bytes
            )
        except Exception as exc:  # PaperAcquireError or validation failure
            if isinstance(exc, ValueError):
                raise
            raise ValueError(str(exc)) from exc
        metadata = _as_dict(stored.get("metadata"))
        try:
            metadata = await acquire.enrich_uploaded_metadata(metadata)
        except Exception:  # noqa: BLE001 - metadata enrichment is best effort
            metadata = _as_dict(stored.get("metadata"))
        authors = [
            str(a).strip()
            for a in _as_list(metadata.get("authors"))
            if str(a).strip()
        ]
        chosen_title = str(title or metadata.get("title") or "").strip()
        if not chosen_title and filename:
            chosen_title = Path(filename).stem.strip()[:200]
        meta_metadata = {
            key: metadata.get(key)
            for key in (
                "title",
                "authors",
                "year",
                "year_source",
                "pdf_date_year",
                "venue",
                "doi",
                "arxiv_id",
                "abstract",
                "categories",
            )
            if metadata.get(key) not in (None, "", [])
        }
        row = self.create_paper(
            user_id,
            "pdf",
            filename or paper_id,
            "",
            title=chosen_title,
            authors=authors,
            pdf_sha256=stored.get("pdf_sha256"),
            meta={
                "filename": filename or "",
                "metadata": meta_metadata,
                "size_bytes": stored.get("size_bytes"),
            },
            paper_id=paper_id,
        )
        await self.start_ingest(row["id"], user_id)
        return self.paper_summary(self.get_paper(row["id"], user_id))

    def _spawn_background(self, coro: Any, *, name: str | None = None) -> Any:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            logger.warning("papers: no running event loop; background task skipped")
            return None
        task = loop.create_task(coro, name=name)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def _run_ingest_background(self, paper_id: str, user_id: str) -> None:
        try:
            await self.run_ingest(paper_id, user_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("papers: background ingest failed for %s", paper_id)

    async def _run_compile_background(
        self,
        paper_id: str,
        user_id: str,
        calibration_id: str | None = None,
        include_journal: bool = False,
        explainer_id: str | None = None,
    ) -> None:
        try:
            await self.run_compile(
                paper_id,
                user_id,
                calibration_id,
                include_journal=include_journal,
                explainer_id=explainer_id,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("papers: background compile failed for %s", paper_id)

    async def start_ingest(self, paper_id: str, user_id: str) -> dict[str, Any]:
        self.get_paper(paper_id, user_id)
        engine = self._task_engine
        enqueue = getattr(engine, "enqueue_task", None)
        if callable(enqueue):
            dag = {
                "nodes": [
                    {
                        "id": "paper_ingest",
                        "type": "action",
                        "label": "Ingest paper",
                        "config": {
                            "tool_name": "paper_ingest",
                            "arguments": {
                                "paper_id": paper_id,
                                "user_id": user_id,
                            },
                        },
                    }
                ],
                "edges": [],
            }
            try:
                task = await enqueue(
                    f"Ingest paper {paper_id}",
                    dag=dag,
                    user_id=user_id,
                    metadata={"paper_id": paper_id, "kind": "paper_ingest"},
                )
                task_id = task.get("id") if isinstance(task, dict) else None
                return {
                    "paper_id": paper_id,
                    "task_id": task_id,
                    "queued": True,
                }
            except Exception:
                logger.exception(
                    "papers: task engine enqueue failed for ingest %s; "
                    "falling back to background task",
                    paper_id,
                )
        self._spawn_background(
            self._run_ingest_background(paper_id, user_id),
            name=f"paper-ingest-{paper_id}",
        )
        return {"paper_id": paper_id, "task_id": None, "queued": False}

    # ── ingest pipeline ──────────────────────────────────────────────

    def _load_ir_file(self, paper_id: str) -> dict[str, Any] | None:
        path = self.paths.ir_path(paper_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"paper IR could not be read: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("paper IR is invalid")  # noqa: TRY004
        return data

    def _try_load_ir(self, paper_id: str) -> dict[str, Any] | None:
        try:
            return self._load_ir_file(paper_id)
        except ValueError:
            logger.warning("papers: unreadable IR for %s", paper_id)
            return None

    def load_ir(self, paper_id: str, user_id: str | None = None) -> dict[str, Any]:
        if user_id is not None:
            self.get_paper(paper_id, user_id)
        ir = self._load_ir_file(paper_id)
        if ir is None:
            raise PaperNotFoundError("paper IR is not ready")
        return ir

    def _apply_fallback_metadata(
        self,
        ir: dict[str, Any],
        fallback: dict[str, Any],
        row: dict[str, Any],
    ) -> dict[str, Any]:
        meta = ir.setdefault("metadata", {})
        if not isinstance(meta, dict):
            meta = {}
            ir["metadata"] = meta
        fallback = _as_dict(fallback)
        row_meta = _as_dict(row.get("meta"))
        # Authoritative acquired metadata (arXiv/Crossref/OpenAlex) overrides
        # PDF-derived fields rather than merely filling blanks.
        for key in ("abstract", "venue", "doi", "arxiv_id"):
            val = fallback.get(key)
            if val is not None and str(val).strip():
                meta[key] = val
        # Year precedence: authoritative acquired year > arXiv-ID inferred year >
        # IR year not derived from PDF creationDate > PDF creationDate (last resort).
        fallback_year = str(fallback.get("year") or "").strip()
        fallback_year_source = str(fallback.get("year_source") or "").strip().lower()
        fallback_pdf_date_year = str(fallback.get("pdf_date_year") or "").strip()
        fallback_year_is_pdf_date = bool(fallback_year) and (
            fallback_year_source == "pdf_date"
            or (
                not fallback_year_source
                and bool(fallback_pdf_date_year)
                and fallback_year == fallback_pdf_date_year
            )
        )
        meta_year = str(meta.get("year") or "").strip()
        meta_year_source = str(meta.get("year_source") or "").strip().lower()
        meta_pdf_date_year = (
            str(meta.get("pdf_date_year") or "").strip() or fallback_pdf_date_year
        )
        meta_year_is_pdf_date = bool(meta_year) and (
            meta_year_source == "pdf_date"
            or (
                not meta_year_source
                and bool(meta_pdf_date_year)
                and meta_year == meta_pdf_date_year
            )
        )
        inferred_year = _year_from_arxiv_id(
            fallback.get("arxiv_id")
            or meta.get("arxiv_id")
            or row.get("source_ref")
            or row_meta.get("raw_input")
        )
        if fallback_year and not fallback_year_is_pdf_date:
            meta["year"] = fallback_year
            meta["year_source"] = fallback_year_source or "acquired"
        elif inferred_year:
            meta["year"] = inferred_year
            meta["year_source"] = "arxiv_id"
        elif meta_year and not meta_year_is_pdf_date:
            meta["year"] = meta_year
            if meta_year_source:
                meta["year_source"] = meta_year_source
        elif fallback_year:
            meta["year"] = fallback_year
            meta["year_source"] = "pdf_date"
        elif meta_year:
            meta["year"] = meta_year
            meta["year_source"] = meta_year_source or "pdf_date"
        if fallback_pdf_date_year and not str(meta.get("pdf_date_year") or "").strip():
            meta["pdf_date_year"] = fallback_pdf_date_year
        fallback_title = str(
            fallback.get("title") or row.get("title") or ""
        ).strip()
        current_title = str(meta.get("title") or "").strip()
        looks_like_stamp = bool(
            re.search(
                r"^arxiv:|arXiv:\d{4}\.\d{4,5}",
                current_title,
                re.IGNORECASE,
            )
        )
        if fallback_title and (not current_title or looks_like_stamp):
            meta["title"] = fallback_title
        if not _as_list(meta.get("authors")):
            authors = _as_list(fallback.get("authors")) or _as_list(
                row.get("authors")
            )
            if authors:
                meta["authors"] = [str(a) for a in authors if str(a).strip()]
        if not _as_list(meta.get("categories")) and fallback.get("categories"):
            meta["categories"] = _as_list(fallback["categories"])
        if not meta.get("pdf_sha256") and row.get("pdf_sha256"):
            meta["pdf_sha256"] = str(row["pdf_sha256"])
        if not meta.get("source_kind") and row.get("source_kind"):
            meta["source_kind"] = str(row["source_kind"])
        if not meta.get("source_ref") and row.get("source_ref"):
            meta["source_ref"] = str(row["source_ref"])
        return ir

    @staticmethod
    def _allowed_source_kind(value: Any, fallback: str = "url") -> str:
        kind = str(value or "").strip().lower()
        if kind in {"arxiv", "pdf", "doi", "pmc", "url"}:
            return kind
        return fallback if fallback in {"arxiv", "pdf", "doi", "pmc", "url"} else "url"

    async def run_ingest(
        self, paper_id: str, user_id: str | None = None
    ) -> dict[str, Any]:
        row = self.get_paper(paper_id, user_id)
        owner = str(user_id or row.get("user_id") or "")
        meta = dict(_as_dict(row.get("meta")))
        current_stage = "acquiring"
        try:
            self.update_paper(
                paper_id,
                status="acquiring",
                stage="acquiring",
                progress=0.05,
                message="Acquiring paper source",
                error=None,
            )
            acquired_meta: dict[str, Any] = dict(
                _as_dict(_as_dict(meta.get("metadata")))
            )
            source_pdf = self.paths.source_pdf_path(paper_id)
            source_html = self.paths.source_html_path(paper_id)
            source_xml = self.paths.source_xml_path(paper_id)
            has_source = (
                source_pdf.is_file()
                or source_html.is_file()
                or source_xml.is_file()
            )
            if not has_source:
                from app.modules.papers import acquire

                raw_input = (
                    meta.get("raw_input")
                    or row.get("source_url")
                    or row.get("source_ref")
                    or paper_id
                )
                acquired = await acquire.acquire_paper(
                    str(raw_input),
                    self.paths,
                    paper_id,
                    settings=self.settings,
                )
                acquired_meta = dict(_as_dict(acquired.get("metadata")))
                warnings = _dedupe_strings(acquired.get("warnings"))
                meta["acquire_warnings"] = warnings
                meta["source_format"] = acquired.get("source_format") or ""
                if acquired.get("source_kind"):
                    kind = self._allowed_source_kind(
                        acquired.get("source_kind"), row.get("source_kind") or "url"
                    )
                else:
                    kind = row.get("source_kind") or "url"
                authors = [
                    str(a)
                    for a in _as_list(acquired_meta.get("authors"))
                    if str(a).strip()
                ]
                clean_acquired_meta = {
                    k: v
                    for k, v in acquired_meta.items()
                    if v not in (None, "", [])
                }
                meta["metadata"] = clean_acquired_meta
                self.update_paper(
                    paper_id,
                    title=str(
                        acquired_meta.get("title") or row.get("title") or ""
                    ),
                    authors=authors or row.get("authors") or [],
                    source_kind=kind,
                    source_ref=str(
                        acquired.get("source_ref") or row.get("source_ref") or ""
                    ),
                    source_url=str(
                        acquired.get("source_url") or row.get("source_url") or ""
                    ),
                    pdf_sha256=acquired.get("pdf_sha256")
                    or row.get("pdf_sha256"),
                    meta=meta,
                )
                row = self.get_paper(paper_id, owner)
                has_source = (
                    source_pdf.is_file()
                    or source_html.is_file()
                    or source_xml.is_file()
                )
            if not has_source:
                raise RuntimeError(
                    "paper has no source files (PDF/HTML/XML) after acquisition"
                )

            # Parsing: source-first when structured HTML/XML is present.
            current_stage = "parsing"
            self.update_paper(
                paper_id,
                status="parsing",
                stage="parsing",
                progress=0.25,
                message="Parsing paper structure and crops",
            )
            limits = self._limits()
            from app.modules.papers import parser_pdf, parser_source

            pdf_ir: dict[str, Any] | None = None
            source_ir: dict[str, Any] | None = None
            parse_warnings: list[str] = []
            if source_pdf.is_file():
                pdf_ir = await parser_pdf.parse_pdf(
                    source_pdf,
                    self.paths,
                    paper_id,
                    limits=limits,
                    render_pages=True,
                )
                parse_warnings.extend(
                    _dedupe_strings(_as_dict(pdf_ir.get("source")).get("warnings"))
                )
            if source_html.is_file():
                try:
                    html = source_html.read_text(encoding="utf-8", errors="replace")
                    source_ir = parser_source.parse_arxiv_html(html, paper_id=paper_id)
                except Exception as exc:
                    logger.warning(
                        "papers: HTML source parse failed for %s: %s", paper_id, exc
                    )
                    parse_warnings.append(f"html_parse_failed: {exc}")
                    source_ir = None
            elif source_xml.is_file():
                try:
                    source_ir = parser_source.parse_jats_xml(
                        source_xml.read_bytes(), paper_id=paper_id
                    )
                except Exception as exc:
                    logger.warning(
                        "papers: XML source parse failed for %s: %s", paper_id, exc
                    )
                    parse_warnings.append(f"xml_parse_failed: {exc}")
                    source_ir = None
            if source_ir is not None and pdf_ir is not None:
                try:
                    ir = parser_source.merge_source_and_pdf(
                        source_ir, pdf_ir, paper_id=paper_id
                    )
                except Exception as exc:
                    logger.warning(
                        "papers: source/PDF merge failed for %s: %s", paper_id, exc
                    )
                    parse_warnings.append(f"source_merge_failed: {exc}")
                    ir = pdf_ir
            elif source_ir is not None:
                ir = source_ir
            elif pdf_ir is not None:
                ir = pdf_ir
            else:
                raise RuntimeError("no paper source or PDF available to parse")
            ir = normalize_ir(ir)
            ir["paper_id"] = paper_id
            if not ir.get("user_id"):
                ir["user_id"] = owner
            ir = self._apply_fallback_metadata(ir, acquired_meta, row)

            # Multimodal enrichment.
            current_stage = "analyzing"
            self.update_paper(
                paper_id,
                status="analyzing",
                stage="analyzing",
                progress=0.45,
                message="Analyzing figures, tables, equations, and claims",
            )
            llm = await self.ensure_llm()
            from app.modules.papers import multimodal

            enrich_kwargs: dict[str, Any] = {
                "paper_id": paper_id,
                "limits": limits,
            }
            try:
                sig = inspect.signature(multimodal.enrich_paper_ir)
                if "progress_cb" in sig.parameters:
                    def _progress_cb(fraction: float, msg: str = "") -> None:
                        try:
                            scaled = 0.45 + 0.39 * max(0.0, min(1.0, float(fraction)))
                            self.update_paper(
                                paper_id,
                                stage="analyzing",
                                progress=round(scaled, 3),
                                message=str(msg or "Analyzing figures, tables, equations, and claims"),
                            )
                        except Exception:
                            pass

                    enrich_kwargs["progress_cb"] = _progress_cb
            except (TypeError, ValueError):
                pass
            ir = await multimodal.enrich_paper_ir(
                ir,
                llm,
                self.paths,
                **enrich_kwargs,
            )
            # Enrichment adds structural/prereq/equation/symbol/glossary
            # fields; re-run canonicalization so they share the same ids,
            # quote grounding and placeholder cleanup as parser output.
            ir = normalize_ir(ir)
            ir["paper_id"] = paper_id
            if not ir.get("user_id"):
                ir["user_id"] = owner
            ir = self._apply_fallback_metadata(ir, acquired_meta, row)

            ir_path = self.paths.ir_path(paper_id)
            self.paths.atomic_write_text(
                ir_path, json.dumps(ir, ensure_ascii=False, indent=2)
            )

            # Graph indexing.
            current_stage = "graph"
            self.update_paper(
                paper_id,
                stage="graph",
                progress=0.85,
                message="Indexing paper knowledge graph",
            )
            ingest_result = self.graph.ingest_ir(ir, user_id=owner)

            ir_meta = _as_dict(ir.get("metadata"))
            ir_source = _as_dict(ir.get("source"))
            summary = summarize_ir(ir)
            warnings = _dedupe_strings(
                parse_warnings,
                ir_source.get("warnings"),
                _as_dict(ir.get("provenance")).get("warnings"),
                meta.get("acquire_warnings"),
            )
            meta.pop("last_failed_stage", None)
            meta["quality_tier"] = str(ir_source.get("quality_tier") or meta.get("quality_tier") or "")
            if not meta.get("source_format"):
                meta["source_format"] = str(ir_source.get("kind") or "")
            meta.update(
                {
                    "metadata": {
                        key: ir_meta.get(key)
                        for key in (
                            "title",
                            "authors",
                            "abstract",
                            "year",
                            "year_source",
                            "pdf_date_year",
                            "venue",
                            "doi",
                            "arxiv_id",
                            "categories",
                            "pdf_sha256",
                            "source_kind",
                            "source_ref",
                        )
                        if ir_meta.get(key) not in (None, "", [])
                    },
                    "stats": _as_dict(summary.get("counts")),
                    "warnings": warnings,
                    "graph": {
                        "nodes": ingest_result.get("nodes_created")
                        if isinstance(ingest_result, dict)
                        else None,
                        "edges": ingest_result.get("edges_created")
                        if isinstance(ingest_result, dict)
                        else None,
                        "chunks": ingest_result.get("chunks")
                        if isinstance(ingest_result, dict)
                        else None,
                        "concepts": ingest_result.get("concepts")
                        if isinstance(ingest_result, dict)
                        else [],
                    },
                }
            )
            title = str(ir_meta.get("title") or row.get("title") or "").strip()
            authors = [
                str(a).strip()
                for a in _as_list(ir_meta.get("authors"))
                if str(a).strip()
            ] or row.get("authors") or []
            self.update_paper(
                paper_id,
                title=title,
                authors=authors,
                ir_relpath=self.paths.relative(ir_path),
                status="needs_calibration",
                stage="needs_calibration",
                progress=1.0,
                message="Ready for calibration",
                error=None,
                meta=meta,
            )
            return self.paper_summary(self.get_paper(paper_id, owner))
        except Exception as exc:
            logger.exception("papers: ingest failed for %s", paper_id)
            try:
                meta["last_failed_stage"] = current_stage
                self.update_paper(
                    paper_id,
                    status="failed",
                    stage="failed",
                    message="",
                    error=str(exc) or type(exc).__name__,
                    meta=meta,
                )
            except Exception:
                logger.exception("papers: could not record ingest failure")
            raise

    # ── calibration ──────────────────────────────────────────────────

    def _collect_context(
        self,
        user_id: str,
        include_journal: bool = False,
        exclude_paper_id: str | None = None,
    ) -> dict[str, Any]:
        from app.modules.papers import personal_context

        return personal_context.collect_personal_context(
            self.app_db,
            self.graph,
            user_id,
            include_journal=bool(include_journal),
            settings=self.settings,
            exclude_paper_id=exclude_paper_id,
        )

    async def collect_context(
        self, user_id: str, include_journal: bool = False
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._collect_context, user_id, include_journal
        )

    def start_calibration(
        self,
        user_id: str,
        paper_id: str,
        include_journal: bool = False,
    ) -> dict[str, Any]:
        self.get_paper(paper_id, user_id)
        ir = self.load_ir(paper_id)
        context = self._collect_context(
            user_id, bool(include_journal), exclude_paper_id=paper_id
        )
        from app.modules.papers import calibration

        return calibration.start_calibration(
            self.graph,
            ir,
            context,
            user_id=user_id,
            paper_id=paper_id,
            include_journal=bool(include_journal),
        )

    def answer_calibration(
        self,
        user_id: str,
        paper_id: str,
        calibration_id: str,
        step_id: str,
        answer: Any,
    ) -> dict[str, Any]:
        self.get_paper(paper_id, user_id)
        if not str(calibration_id or "").strip():
            raise ValueError("calibration_id is required")
        if not str(step_id or "").strip():
            raise ValueError("step_id is required")
        record = self.graph.get_calibration(calibration_id)
        if (
            record is None
            or str(record.get("user_id")) != str(user_id)
            or str(record.get("paper_id")) != str(paper_id)
        ):
            raise PaperNotFoundError("calibration not found")
        from app.modules.papers import calibration

        return calibration.answer_calibration(
            self.graph,
            calibration_id,
            user_id=user_id,
            step_id=step_id,
            answer=answer,
        )

    def quick_override(
        self,
        user_id: str,
        paper_id: str,
        depth_tier: str,
        goal: str | None = None,
        anchor_domains: list[str] | None = None,
    ) -> dict[str, Any]:
        self.get_paper(paper_id, user_id)
        if depth_tier not in DEPTH_TIERS:
            raise ValueError(
                f"invalid depth_tier: {depth_tier!r}; expected one of "
                f"{', '.join(DEPTH_TIERS)}"
            )
        ir = self.load_ir(paper_id)
        personal_ctx = None
        if not anchor_domains:
            try:
                personal_ctx = self._collect_context(
                    user_id, False, exclude_paper_id=paper_id
                )
            except Exception:  # noqa: BLE001 - override must not fail on context lookup
                personal_ctx = None
        from app.modules.papers import calibration

        result = calibration.quick_override(
            self.graph,
            ir,
            user_id=user_id,
            paper_id=paper_id,
            depth_tier=depth_tier,
            goal=goal,
            anchor_domains=anchor_domains,
            personal_context=personal_ctx,
        )
        if isinstance(result, dict):
            result.setdefault("done", True)
        return result

    def _calibration_brief(
        self, user_id: str, paper_id: str
    ) -> dict[str, Any]:
        completed_record: dict[str, Any] | None = None
        completed_vector: dict[str, Any] | None = None
        latest_record: dict[str, Any] | None = None
        try:
            items = self.graph.list_calibrations(user_id, paper_id) or []
            if items:
                latest_record = items[0]
                for item in items:
                    vec = item.get("vector")
                    if isinstance(vec, dict) and vec:
                        completed_record = item
                        completed_vector = vec
                        break
        except Exception:
            logger.debug("papers: calibration read failed", exc_info=True)
        available = completed_vector is not None
        brief: dict[str, Any] = {
            "available": available,
            "vector": completed_vector if available else None,
            "stuck": False,
        }
        # Never mix an older completed vector with a newer in_progress row's fields.
        primary = completed_record if completed_record is not None else latest_record
        if isinstance(primary, dict):
            p_state = _as_dict(primary.get("state"))
            p_status = primary.get("status")
            p_history = _as_list(p_state.get("history"))
            brief["calibration_id"] = primary.get("calibration_id")
            brief["status"] = p_status
            brief["updated_at"] = primary.get("updated_at")
            brief["include_journal"] = bool(p_state.get("include_journal", False))
            brief["progress"] = {
                "steps_completed": len(p_history),
                "estimated_total": p_state.get("estimated_total"),
                "max_steps": p_state.get("max_steps"),
            }
            if not available:
                if isinstance(p_state.get("current_step"), dict):
                    brief["current_step"] = p_state["current_step"]
                if p_status == "in_progress":
                    brief["stuck"] = not isinstance(p_state.get("current_step"), dict)
        if (
            completed_record is not None
            and isinstance(latest_record, dict)
            and latest_record.get("calibration_id") != completed_record.get("calibration_id")
            and latest_record.get("status") == "in_progress"
        ):
            l_state = _as_dict(latest_record.get("state"))
            l_history = _as_list(l_state.get("history"))
            brief["in_progress"] = {
                "calibration_id": latest_record.get("calibration_id"),
                "status": "in_progress",
                "updated_at": latest_record.get("updated_at"),
                "include_journal": bool(l_state.get("include_journal", False)),
                "current_step": l_state.get("current_step")
                if isinstance(l_state.get("current_step"), dict)
                else None,
                "progress": {
                    "steps_completed": len(l_history),
                    "estimated_total": l_state.get("estimated_total"),
                    "max_steps": l_state.get("max_steps"),
                },
            }
        return brief

    def get_calibration_state(
        self, paper_id: str, user_id: str
    ) -> dict[str, Any]:
        self.get_paper(paper_id, user_id)
        brief = self._calibration_brief(user_id, paper_id)
        return {
            "paper_id": paper_id,
            "available": brief["available"],
            "vector": brief["vector"],
            "calibration": brief,
            "stuck": brief.get("stuck", False),
        }

    def _resolve_compile_calibration(
        self, user_id: str, paper_id: str, calibration_id: str | None = None
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        from app.modules.papers import calibration

        if calibration_id:
            record = self.graph.get_calibration(calibration_id)
            if (
                record is None
                or str(record.get("user_id")) != str(user_id)
                or str(record.get("paper_id")) != str(paper_id)
            ):
                raise PaperNotFoundError("calibration not found")
            vector = record.get("vector")
            if not isinstance(vector, dict) or not vector:
                state = _as_dict(record.get("state"))
                maybe = state.get("vector")
                vector = maybe if isinstance(maybe, dict) and maybe else None
            if not isinstance(vector, dict) or not vector:
                raise ValueError("calibration_required")
            return record, vector
        items = self.graph.list_calibrations(user_id, paper_id)
        for record in items:
            vector = record.get("vector")
            if not isinstance(vector, dict) or not vector:
                state = _as_dict(record.get("state"))
                maybe = state.get("vector")
                vector = maybe if isinstance(maybe, dict) and maybe else None
            if isinstance(vector, dict) and vector:
                return record, vector
        raise ValueError("calibration_required")

    # ── compile pipeline ─────────────────────────────────────────────

    async def start_compile(
        self,
        paper_id: str,
        user_id: str,
        calibration_id: str | None = None,
        *,
        include_journal: bool = False,
    ) -> dict[str, Any]:
        self.get_paper(paper_id, user_id)
        if not self.paths.ir_path(paper_id).is_file():
            raise PaperNotFoundError("paper IR is not ready")
        record, _vector = self._resolve_compile_calibration(
            user_id, paper_id, calibration_id
        )
        resolved_cal_id = (
            calibration_id
            or (
                str(record.get("calibration_id"))
                if isinstance(record, dict) and record.get("calibration_id")
                else ""
            )
        )
        explainer_id = new_ir_id("exp")
        self.update_paper(
            paper_id,
            status="compiling",
            stage="compiling",
            progress=0.05,
            message="Queued for explainer compilation",
            error=None,
        )
        engine = self._task_engine
        enqueue = getattr(engine, "enqueue_task", None)
        if callable(enqueue):
            dag = {
                "nodes": [
                    {
                        "id": "paper_compile",
                        "type": "action",
                        "label": "Compile explainer",
                        "config": {
                            "tool_name": "paper_compile",
                            "arguments": {
                                "paper_id": paper_id,
                                "user_id": user_id,
                                "calibration_id": resolved_cal_id,
                                "include_journal": bool(include_journal),
                                "explainer_id": explainer_id,
                            },
                        },
                    }
                ],
                "edges": [],
            }
            try:
                task = await enqueue(
                    f"Compile explainer {paper_id}",
                    dag=dag,
                    user_id=user_id,
                    metadata={
                        "paper_id": paper_id,
                        "explainer_id": explainer_id,
                        "kind": "paper_compile",
                    },
                )
                task_id = task.get("id") if isinstance(task, dict) else None
                return {
                    "status": "compiling",
                    "paper_id": paper_id,
                    "task_id": task_id,
                    "explainer_id": explainer_id,
                }
            except Exception:
                logger.exception(
                    "papers: task engine enqueue failed for compile %s; "
                    "falling back to background task",
                    paper_id,
                )
        self._spawn_background(
            self._run_compile_background(
                paper_id,
                user_id,
                resolved_cal_id or None,
                include_journal=bool(include_journal),
                explainer_id=explainer_id,
            ),
            name=f"paper-compile-{paper_id}",
        )
        return {
            "status": "compiling",
            "paper_id": paper_id,
            "task_id": None,
            "explainer_id": explainer_id,
        }

    def _explainer_summary(self, record: dict[str, Any]) -> dict[str, Any]:
        explainer_id = str(
            record.get("explainer_id") or record.get("id") or ""
        )
        qa_report = record.get("qa_report")
        if not isinstance(qa_report, dict):
            raw_qa = record.get("qa_report_json")
            if isinstance(raw_qa, str):
                try:
                    parsed = json.loads(raw_qa)
                    qa_report = parsed if isinstance(parsed, dict) else {}
                except ValueError:
                    qa_report = {}
            else:
                qa_report = {}
        size_bytes = 0
        for rel in (
            record.get("html_relpath"),
            record.get("public_html_relpath"),
        ):
            if not rel:
                continue
            try:
                path = self.paths.managed_path(rel)
                if path.is_file():
                    size_bytes = path.stat().st_size
                    break
            except (ValueError, OSError):
                continue
        if not size_bytes:
            try:
                size_bytes = int(qa_report.get("size_bytes") or 0)
            except (TypeError, ValueError):
                size_bytes = 0
        public_available = False
        public_rel = str(record.get("public_html_relpath") or "")
        if public_rel:
            try:
                public_available = self.paths.managed_path(public_rel).is_file()
            except (ValueError, OSError):
                public_available = False
        qa_ok = bool(qa_report.get("ok")) if "ok" in qa_report else bool(
            record.get("qa_ok")
        )
        blueprint_source = str(
            qa_report.get("blueprint_source")
            or record.get("blueprint_source")
            or ""
        )
        warnings = _dedupe_strings(
            qa_report.get("warnings"),
            qa_report.get("errors"),
            record.get("warnings"),
        )
        qa_errors = _dedupe_strings(qa_report.get("errors"))
        return {
            "explainer_id": explainer_id,
            "created_at": str(
                record.get("created_at") or record.get("updated_at") or ""
            ),
            "qa_ok": qa_ok,
            "size_bytes": size_bytes,
            "public_available": public_available,
            "blueprint_source": blueprint_source,
            "warnings": warnings,
            "qa_errors": qa_errors,
        }

    def explainer_summary(self, record: dict[str, Any]) -> dict[str, Any]:
        """Public API-safe summary of one explainer record."""
        return self._explainer_summary(record)

    def get_explainer(
        self, paper_id: str, user_id: str, explainer_id: str
    ) -> dict[str, Any]:
        self.get_paper(paper_id, user_id)
        record = self.graph.get_explainer(explainer_id)
        if (
            record is None
            or str(record.get("paper_id")) != str(paper_id)
            or str(record.get("user_id")) != str(user_id)
        ):
            raise PaperNotFoundError("explainer not found")
        return record

    def list_explainers(
        self, paper_id: str, user_id: str
    ) -> list[dict[str, Any]]:
        self.get_paper(paper_id, user_id)
        records = self.graph.list_explainers(user_id, paper_id)
        return [self._explainer_summary(rec) for rec in records]

    async def run_compile(
        self,
        paper_id: str,
        user_id: str,
        calibration_id: str | None = None,
        *,
        include_journal: bool = False,
        explainer_id: str | None = None,
    ) -> dict[str, Any]:
        row = self.get_paper(paper_id, user_id)
        owner = str(user_id or row.get("user_id") or "")
        meta = dict(_as_dict(row.get("meta")))
        try:
            self.update_paper(
                paper_id,
                status="compiling",
                stage="compiling",
                progress=0.1,
                message="Preparing explainer blueprint",
                error=None,
            )
            ir = self.load_ir(paper_id)
            record, vector = self._resolve_compile_calibration(
                owner, paper_id, calibration_id or None
            )
            if include_journal:
                vector = {**vector, "include_journal": True}
            include_journal_flag = bool(vector.get("include_journal", False))
            if not include_journal_flag and isinstance(record, dict):
                state = _as_dict(record.get("state"))
                include_journal_flag = bool(state.get("include_journal", False))
            context = await asyncio.to_thread(
                self._collect_context,
                owner,
                include_journal_flag,
                paper_id,
            )
            llm = await self.ensure_llm()
            from app.modules.papers import analogies as analogies_mod
            from app.modules.papers import compiler as compiler_mod

            self.update_paper(
                paper_id,
                stage="compiling",
                progress=0.3,
                message="Generating cross-domain analogies",
            )
            analogies_list = await analogies_mod.generate_analogies(
                ir,
                vector,
                context,
                llm,
                self.graph,
                user_id=owner,
                paper_id=paper_id,
                cache=self.paths,
            )
            resolved_explainer_id = (
                clean_id(explainer_id, "explainer")
                if explainer_id
                else new_ir_id("exp")
            )
            self.update_paper(
                paper_id,
                stage="compiling",
                progress=0.55,
                message="Compiling interactive explainer",
            )
            result = await compiler_mod.compile_with_qa(
                ir,
                vector,
                context,
                analogies_list,
                llm,
                self.paths,
                paper_id=paper_id,
                explainer_id=resolved_explainer_id,
                cache=self.paths,
            )
            if not isinstance(result, dict):
                raise RuntimeError("compiler returned an invalid result")  # noqa: TRY004
            html = str(result.get("html") or "")
            public_html = str(result.get("public_html") or html)
            if not html.strip():
                raise RuntimeError("compiler returned empty explainer HTML")
            html_path = self.paths.explainer_path(paper_id, resolved_explainer_id)
            public_path = self.paths.explainer_path(
                paper_id, resolved_explainer_id, public=True
            )
            self.paths.atomic_write_text(html_path, html)
            self.paths.atomic_write_text(public_path, public_html)
            raw_qa = result.get("qa_report")
            qa_report = dict(raw_qa) if isinstance(raw_qa, dict) else {}
            blueprint_source = str(
                result.get("blueprint_source")
                or qa_report.get("blueprint_source")
                or ""
            )
            qa_errors = _dedupe_strings(qa_report.get("errors"))
            merged_warnings = _dedupe_strings(
                result.get("warnings"),
                qa_report.get("warnings"),
                qa_errors,
            )
            qa_ok = bool(qa_report.get("ok")) if "ok" in qa_report else True
            if not qa_ok and not merged_warnings:
                merged_warnings.append("Explainer QA reported issues")
            if blueprint_source:
                qa_report["blueprint_source"] = blueprint_source
            qa_report["warnings"] = merged_warnings
            qa_report["ok"] = qa_ok
            save_kwargs: dict[str, Any] = {
                "paper_id": paper_id,
                "user_id": owner,
                "calibration_id": (
                    str(record.get("calibration_id"))
                    if isinstance(record, dict)
                    and record.get("calibration_id")
                    else (calibration_id or None)
                ),
                "calibration": vector,
                "html_relpath": self.paths.relative(html_path),
                "public_html_relpath": self.paths.relative(public_path),
                "qa_report": qa_report,
            }
            saved = self.graph.save_explainer(resolved_explainer_id, **save_kwargs)
            meta.pop("last_failed_stage", None)
            if merged_warnings:
                meta["warnings"] = _dedupe_strings(meta.get("warnings"), merged_warnings)
            self.update_paper(
                paper_id,
                status="ready",
                stage="ready",
                progress=1.0,
                message="" if qa_ok else "Compiled with QA warnings",
                error=None,
                explainer_id=resolved_explainer_id,
                meta=meta,
            )
            summary = self._explainer_summary(
                saved
                if isinstance(saved, dict) and saved
                else {
                    **save_kwargs,
                    "explainer_id": resolved_explainer_id,
                    "created_at": "",
                    "qa_report": qa_report,
                }
            )
            return {
                "ok": True,
                "status": "ready",
                "paper_id": paper_id,
                **summary,
            }
        except Exception as exc:
            logger.exception("papers: compile failed for %s", paper_id)
            try:
                meta["last_failed_stage"] = "compiling"
                self.update_paper(
                    paper_id,
                    status="failed",
                    stage="failed",
                    message="",
                    error=str(exc) or type(exc).__name__,
                    meta=meta,
                )
            except Exception:
                logger.exception("papers: could not record compile failure")
            raise

    # ── detail / read models ─────────────────────────────────────────

    def detail(self, paper_id: str, user_id: str) -> dict[str, Any]:
        row = self.get_paper(paper_id, user_id)
        owner = str(row.get("user_id") or user_id)
        meta = _as_dict(row.get("meta"))
        ir = self._try_load_ir(paper_id)
        figures: list[dict[str, Any]] = []
        tables: list[dict[str, Any]] = []
        equations: list[dict[str, Any]] = []
        prerequisites: list[dict[str, Any]] = []
        structural: dict[str, Any] = {}
        source_summary: dict[str, Any] = {}
        ir_meta = _as_dict(meta.get("metadata"))
        if ir is not None:
            summarize_ir(ir)
            ir_meta = _as_dict(ir.get("metadata"))
            structural = dict(_as_dict(ir.get("structural")))
            prerequisites = [
                {
                    "concept_id": p.get("concept_id"),
                    "name": p.get("name"),
                    "description": p.get("description", ""),
                    "difficulty": p.get("difficulty", 3),
                    "importance": p.get("importance", 3),
                    "depends_on": list(_as_list(p.get("depends_on"))),
                }
                for p in _as_list(structural.get("prerequisites"))
                if isinstance(p, dict)
            ]
            try:
                mastery_records = self.graph.list_mastery(owner)
            except Exception:  # noqa: BLE001
                mastery_records = []
            mastery_by_concept = {
                str(rec.get("concept_id")): rec
                for rec in mastery_records
                if isinstance(rec, dict) and rec.get("concept_id")
            }
            for prereq in prerequisites:
                rec = mastery_by_concept.get(str(prereq.get("concept_id")))
                if rec:
                    prereq["mastery"] = {
                        "stage": rec.get("stage"),
                        "elo_rating": rec.get("elo_rating"),
                        "fsrs_stability": rec.get("fsrs_stability"),
                        "last_evidence_at": rec.get("last_evidence_at"),
                    }
            for fig in _as_list(ir.get("figures")):
                if not isinstance(fig, dict):
                    continue
                figures.append(
                    {
                        "id": str(fig.get("id") or ""),
                        "label": str(fig.get("label") or ""),
                        "caption": str(fig.get("caption") or ""),
                        "page": fig.get("page", 1),
                        "analysis": _as_dict(fig.get("analysis")),
                        "hotspots": _as_list(fig.get("hotspots")),
                        "low_confidence": fig.get("low_confidence")
                        or _as_dict(fig.get("analysis")).get("low_confidence"),
                        "crop_relpath": str(fig.get("crop_relpath") or ""),
                    }
                )
            for table in _as_list(ir.get("tables")):
                if not isinstance(table, dict):
                    continue
                tables.append(
                    {
                        "id": str(table.get("id") or ""),
                        "label": str(table.get("label") or ""),
                        "caption": str(table.get("caption") or ""),
                        "html": str(table.get("html") or ""),
                        "units": str(table.get("units") or ""),
                        "footnotes": _as_list(table.get("footnotes")),
                        "page": table.get("page", 1),
                    }
                )
            for eq in _as_list(ir.get("equations")):
                if not isinstance(eq, dict):
                    continue
                equations.append(
                    {
                        "id": str(eq.get("id") or ""),
                        "label": str(eq.get("label") or ""),
                        "raw_latex": str(eq.get("raw_latex") or ""),
                        "context": str(eq.get("context") or ""),
                        "terms": _as_list(eq.get("terms")),
                        "verification": _as_dict(eq.get("verification")),
                        "page": eq.get("page", 1),
                    }
                )
            source_summary = _as_dict(ir.get("source"))
        metadata = {
            "title": str(
                row.get("title") or ir_meta.get("title") or ""
            ),
            "authors": _as_list(ir_meta.get("authors"))
            or _as_list(row.get("authors")),
            "abstract": str(ir_meta.get("abstract") or ""),
            "year": str(ir_meta.get("year") or ""),
            "venue": str(ir_meta.get("venue") or ""),
            "doi": str(ir_meta.get("doi") or ""),
            "arxiv_id": str(ir_meta.get("arxiv_id") or ""),
            "pdf_sha256": str(
                row.get("pdf_sha256") or ir_meta.get("pdf_sha256") or ""
            ),
            "source_kind": str(
                row.get("source_kind") or ir_meta.get("source_kind") or ""
            ),
            "source_ref": str(
                row.get("source_ref") or ir_meta.get("source_ref") or ""
            ),
            "source_url": str(row.get("source_url") or ""),
            "source": source_summary,
        }
        calibration = self._calibration_brief(owner, paper_id)
        explainers = self.list_explainers(paper_id, owner)
        warnings = _dedupe_strings(
            meta.get("warnings"),
            source_summary.get("warnings"),
            _as_dict(ir.get("provenance")).get("warnings") if ir is not None else [],
        )
        quality_tier = str(
            source_summary.get("quality_tier") or meta.get("quality_tier") or ""
        )
        source_format = str(
            meta.get("source_format") or source_summary.get("kind") or ""
        )
        last_failed_stage = meta.get("last_failed_stage") or None
        return {
            "paper": self.paper_summary(row),
            "metadata": metadata,
            "warnings": warnings,
            "quality_tier": quality_tier,
            "source_format": source_format,
            "last_failed_stage": last_failed_stage,
            "structural": structural,
            "prerequisites": prerequisites,
            "figures": figures,
            "tables": tables,
            "equations": equations,
            "calibration": calibration,
            "explainers": explainers,
            "latest_explainer": explainers[0] if explainers else None,
        }

    def delete_paper(self, paper_id: str, user_id: str) -> dict[str, Any]:
        """Safely remove a paper's sidecar graph data, managed assets, and registry row."""
        row = self.get_paper(paper_id, user_id)
        owner = str(row.get("user_id") or user_id)
        safe_id = clean_id(paper_id, "paper")
        graph_stats: dict[str, int] = {}
        delete_data = getattr(self.graph, "delete_paper_data", None)
        if callable(delete_data):
            graph_stats = delete_data(safe_id, owner)
        else:
            delete_nodes = getattr(self.graph, "delete_nodes_for_paper", None)
            if callable(delete_nodes):
                graph_stats = {
                    "nodes": int(
                        delete_nodes(
                            safe_id, owner, layers=("raw", "rhetorical", "abstracted", "personal")
                        )
                    )
                }
        # Only remove the paper directory if it resolves strictly inside papers root.
        try:
            target_dir = self.paths.managed_path(safe_id).resolve()
            root_dir = self.paths.root.resolve()
            if target_dir != root_dir and target_dir.is_dir():
                target_dir.relative_to(root_dir)
                shutil.rmtree(target_dir)
        except Exception:
            logger.warning("papers: could not remove asset directory for %s", safe_id, exc_info=True)
        from app.db.repositories.base import transaction

        with transaction(self.app_db):
            self.app_db.execute(
                "DELETE FROM papers WHERE id = ? AND user_id = ?",
                (safe_id, owner),
            )
        return {
            "ok": True,
            "deleted": True,
            "paper_id": safe_id,
            "graph": graph_stats,
        }

    def list_insights(
        self, user_id: str, paper_id: str, *, limit: int = 100
    ) -> dict[str, Any]:
        """List Layer-3 personal insights recorded for a paper and user."""
        self.get_paper(paper_id, user_id)
        try:
            lim = max(1, min(int(limit), 500))
        except (TypeError, ValueError):
            lim = 100
        try:
            nodes = self.graph.list_nodes(
                user_id=user_id,
                paper_id=paper_id,
                node_type="insight",
                layer="personal",
                order_by="DESC",
                limit=lim,
            )
        except TypeError:
            nodes = self.graph.list_nodes(
                user_id=user_id,
                paper_id=paper_id,
                node_type="insight",
                layer="personal",
                limit=lim,
            )
        insights: list[dict[str, Any]] = []
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            payload = _as_dict(node.get("json_payload"))
            node_id = str(node.get("node_id") or "")
            text = str(node.get("content") or payload.get("text") or "").strip()
            schema_tag = str(
                payload.get("schema_tag")
                or payload.get("schema_label")
                or ""
            ).strip()
            insights.append(
                {
                    "id": node_id,
                    "node_id": node_id,
                    "paper_id": paper_id,
                    "title": str(node.get("title") or payload.get("title") or ""),
                    "text": text,
                    "schema_tag": schema_tag,
                    "section_id": str(
                        payload.get("section_id")
                        or payload.get("sectionId")
                        or ""
                    ).strip(),
                    "explainer_id": payload.get("explainer_id"),
                    "analogy_id": payload.get("analogy_id"),
                    "created_at": str(node.get("created_at") or ""),
                }
            )
        return {"insights": insights}

    async def explain_selection(
        self,
        user_id: str,
        paper_id: str,
        text: str,
        *,
        term: str | None = None,
        section_id: str | None = None,
        explainer_id: str | None = None,
        depth_tier: str | None = None,
    ) -> dict[str, Any]:
        """Explain a highlighted selection grounded in glossary/IR first, then LLM."""
        row = self.get_paper(paper_id, user_id)
        if explainer_id:
            self.get_explainer(paper_id, user_id, explainer_id)
        raw_text = str(text or "").strip()
        if not raw_text:
            raise ValueError("text is required")
        query_term = str(term or "").strip()
        needle = (query_term or raw_text).strip()
        needle_lower = needle.lower()
        ir = self._try_load_ir(paper_id) or {}
        meta = _as_dict(ir.get("metadata"))
        structural = _as_dict(ir.get("structural"))
        paper_title = str(meta.get("title") or row.get("title") or "this paper").strip()

        def _is_raw_echo(label: str, body: str) -> bool:
            b = body.strip().lower()
            n = label.strip().lower()
            if not b:
                return True
            if b == n or b == f"{n} — variable" or b == f"{n} - variable":
                return True
            return False

        # 1. Paper symbol glossary.
        for sym in _as_list(ir.get("symbols")):
            if not isinstance(sym, dict):
                continue
            candidates = [
                str(sym.get(k) or "").strip()
                for k in ("symbol", "name", "label", "latex")
                if str(sym.get(k) or "").strip()
            ]
            if not candidates:
                continue
            matched = any(
                c.lower() == needle_lower
                or (len(c) >= 2 and c.lower() in needle_lower)
                for c in candidates
            )
            if not matched:
                continue
            meaning = str(
                sym.get("meaning")
                or sym.get("definition")
                or sym.get("description")
                or sym.get("role")
                or ""
            ).strip()
            title_label = candidates[0]
            if meaning and not _is_raw_echo(title_label, meaning):
                return {
                    "title": title_label,
                    "explanation": meaning,
                    "source": "glossary",
                }

        # 2. Paper IR: equations, prerequisites, rhetorical units, figures/tables, blocks.
        for eq in _as_list(ir.get("equations")):
            if not isinstance(eq, dict):
                continue
            eq_label = str(eq.get("label") or eq.get("id") or "Equation").strip()
            raw_latex = str(eq.get("raw_latex") or "").strip()
            eq_terms = [str(t).strip() for t in _as_list(eq.get("terms")) if str(t).strip()]
            eq_context = str(eq.get("context") or "").strip()
            matched_eq = (
                (eq_label and needle_lower == eq_label.lower())
                or (raw_latex and needle_lower in raw_latex.lower())
                or any(needle_lower == t.lower() for t in eq_terms)
            )
            if matched_eq and eq_context and not _is_raw_echo(needle, eq_context):
                return {
                    "title": eq_label if raw_latex else needle[:80],
                    "explanation": eq_context,
                    "source": "ir",
                }

        for prereq in _as_list(structural.get("prerequisites")):
            if not isinstance(prereq, dict):
                continue
            name = str(prereq.get("name") or "").strip()
            desc = str(prereq.get("description") or "").strip()
            if (
                name
                and desc
                and (needle_lower == name.lower() or name.lower() in needle_lower or needle_lower in name.lower())
                and not _is_raw_echo(name, desc)
            ):
                return {
                    "title": name,
                    "explanation": desc,
                    "source": "ir",
                }

        for unit in _as_list(ir.get("rhetorical_units")):
            if not isinstance(unit, dict):
                continue
            u_text = str(unit.get("text") or "").strip()
            u_quote = str(unit.get("quote") or "").strip()
            if (
                u_text
                and len(needle_lower) >= 6
                and (needle_lower in u_text.lower() or needle_lower in u_quote.lower())
            ):
                scopes = [str(s).strip() for s in _as_list(unit.get("scope_conditions")) if str(s).strip()]
                detail_text = u_text
                if scopes:
                    detail_text += f" (Scope: {', '.join(scopes)}.)"
                if not _is_raw_echo(needle, detail_text):
                    return {
                        "title": str(unit.get("type") or "Claim").replace("_", " ").title(),
                        "explanation": _cap_text(detail_text, 600),
                        "source": "ir",
                    }

        for fig in _as_list(ir.get("figures")):
            if not isinstance(fig, dict):
                continue
            label = str(fig.get("label") or fig.get("id") or "").strip()
            caption = str(fig.get("caption") or "").strip()
            trend = str(_as_dict(fig.get("analysis")).get("trend_summary") or "").strip()
            if label and needle_lower in label.lower() and (trend or caption):
                body = trend or caption
                if not _is_raw_echo(label, body):
                    return {"title": label, "explanation": _cap_text(body, 600), "source": "ir"}

        blocks = [b for b in _as_list(ir.get("blocks")) if isinstance(b, dict)]
        section_excerpt = ""
        if section_id:
            section_blocks = [
                str(b.get("text") or "").strip()
                for b in blocks
                if str(b.get("section_id") or "") == str(section_id)
            ]
            section_excerpt = " ".join(section_blocks)[:1200]
        if not section_excerpt and len(needle_lower) >= 4:
            for block in blocks:
                btext = str(block.get("text") or "").strip()
                if btext and needle_lower in btext.lower() and len(btext) > len(needle) + 20:
                    section_excerpt = btext[:1200]
                    break

        # 3. Optional concise contextual LLM explanation.
        mech = str(structural.get("mechanism_summary") or "").strip()
        tier_label = str(depth_tier or "first_principles").strip()
        try:
            llm = await self.ensure_llm()
            complete_text = getattr(llm, "complete_text", None)
            if callable(complete_text):
                prompt = (
                    f"Paper: {paper_title}\n"
                    f"Mechanism summary: {mech[:500]}\n"
                    + (f"Nearby excerpt: {section_excerpt[:800]}\n" if section_excerpt else "")
                    + f"Reader depth tier: {tier_label}\n"
                    + f"Selected text: {raw_text[:600]}\n"
                    + (f"Focused term: {query_term[:200]}\n" if query_term else "")
                    + "Explain what this means in the context of the paper in 2-3 crisp sentences. "
                    "Do not merely repeat the selected text."
                )
                reply = await complete_text(prompt, temperature=0.2, max_tokens=260)
                cleaned = str(reply or "").strip()
                if cleaned and not _is_raw_echo(needle, cleaned):
                    return {
                        "title": (query_term or raw_text)[:80],
                        "explanation": _cap_text(cleaned, 1200),
                        "source": "llm",
                    }
        except Exception as exc:
            logger.debug("papers: explain-selection LLM fallback for %s: %s", paper_id, exc)

        # 4. Graceful contextual fallback (never echo raw input with "— variable").
        context_bits: list[str] = [f"This passage comes from \"{paper_title}\""]
        if section_id:
            sec_title = next(
                (
                    str(s.get("title") or "")
                    for s in _as_list(ir.get("sections"))
                    if isinstance(s, dict) and str(s.get("id") or "") == str(section_id)
                ),
                "",
            )
            if sec_title:
                context_bits[-1] += f" ({sec_title})"
        if mech:
            context_bits.append(f"which focuses on: {_cap_text(mech, 240)}")
        elif meta.get("abstract"):
            context_bits.append(f"which studies: {_cap_text(meta.get('abstract'), 240)}")
        explanation = ", ".join(context_bits).rstrip(".") + ". "
        explanation += (
            "No dedicated glossary entry matched this selection directly; "
            "review the surrounding equation or section context in the paper."
        )
        return {
            "title": (query_term or raw_text)[:80],
            "explanation": explanation,
            "source": "fallback",
        }

    # ── telemetry / insights / consolidation ────────────────────────

    def record_event(
        self,
        user_id: str,
        paper_id: str,
        explainer_id: str | None,
        event_type: str,
        payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        self.get_paper(paper_id, user_id)
        kind = str(event_type or "").strip()
        if kind not in EVENT_TYPES:
            raise ValueError(f"unsupported event_type: {event_type!r}")
        body = payload if isinstance(payload, dict) else {}
        encoded = json.dumps(body, ensure_ascii=False, default=str)
        if len(encoded.encode("utf-8")) > BRIDGE_MAX_BYTES:
            raise ValueError(
                f"payload_too_large: event payload exceeds {BRIDGE_MAX_BYTES} bytes"
            )
        if explainer_id:
            self.get_explainer(paper_id, user_id, explainer_id)
        else:
            explainer_id = None
        event_id = self.graph.record_event(
            paper_id=paper_id,
            user_id=user_id,
            event_type=kind,
            payload=body,
            explainer_id=explainer_id,
        )
        self._schedule_consolidation(user_id)
        return {"ok": True, "event_id": event_id}

    def _schedule_consolidation(self, user_id: str) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        existing = self._consolidation_tasks.get(user_id)
        if existing is not None and not existing.done():
            return

        async def _later() -> None:
            try:
                await asyncio.sleep(CONSOLIDATION_DEBOUNCE_SEC)
                await self.consolidate(user_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "papers: background consolidation failed for %s", user_id
                )

        task = loop.create_task(_later(), name=f"paper-consolidate-{user_id}")
        self._consolidation_tasks[user_id] = task

        def _done(_: asyncio.Task, key: str = user_id) -> None:
            if self._consolidation_tasks.get(key) is task:
                self._consolidation_tasks.pop(key, None)

        task.add_done_callback(_done)

    async def consolidate(self, user_id: str | None = None) -> dict[str, Any]:
        from app.modules.papers import consolidate as consolidate_mod

        fn = consolidate_mod.process_pending_telemetry
        if inspect.iscoroutinefunction(fn):
            result = await fn(
                self.graph, app_db=self.app_db, user_id=user_id
            )
        else:
            result = await asyncio.to_thread(
                fn, self.graph, app_db=self.app_db, user_id=user_id
            )
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, dict):
            result = {"result": result}
        result.setdefault("ok", True)
        return result

    def save_insight(
        self,
        user_id: str,
        paper_id: str,
        text: str,
        *,
        explainer_id: str | None = None,
        analogy_id: str | None = None,
        schema_tag: str | None = None,
        section_id: str | None = None,
        save_to_memory: bool = False,
        title: str = "",
    ) -> dict[str, Any]:
        self.get_paper(paper_id, user_id)
        insight_text = str(text or "").strip()
        if not insight_text:
            raise ValueError("insight text is required")
        if len(insight_text) > 8000:
            raise ValueError("insight text exceeds 8000 characters")
        clean_schema_tag = str(schema_tag or "").strip()
        if len(clean_schema_tag) > 120:
            raise ValueError("schema_tag exceeds 120 characters")
        clean_section_id = str(section_id or "").strip()
        if len(clean_section_id) > 200:
            raise ValueError("section_id exceeds 200 characters")
        if explainer_id:
            self.get_explainer(paper_id, user_id, explainer_id)
        else:
            explainer_id = None
        from app.modules.papers import consolidate as consolidate_mod

        result = consolidate_mod.save_insight(
            app_db=self.app_db,
            graph=self.graph,
            user_id=user_id,
            paper_id=paper_id,
            explainer_id=explainer_id,
            analogy_id=analogy_id,
            schema_tag=clean_schema_tag or None,
            section_id=clean_section_id or None,
            text=insight_text,
            save_to_memory=bool(save_to_memory),
            title=str(title or ""),
        )
        out = dict(result) if isinstance(result, dict) else {}
        out.setdefault("ok", True)
        if "saved_to_memory" not in out:
            out["saved_to_memory"] = bool(
                save_to_memory and out.get("memory_id")
            )
        self._schedule_consolidation(user_id)
        return out

    # ── read-only graph helpers (tools + API) ───────────────────────

    def _paper_cards(
        self, user_id: str, paper_ids: list[str]
    ) -> list[dict[str, str]]:
        cards: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for pid in paper_ids:
            if len(cards) >= 3:
                break
            if not pid:
                continue
            try:
                row = self.get_paper(pid, user_id)
            except PaperNotFoundError:
                continue
            summary = self.paper_summary(row)
            if not summary["explainer_ready"]:
                continue
            explainer_id = str(summary.get("explainer_id") or "")
            key = (pid, explainer_id)
            if key in seen:
                continue
            seen.add(key)
            authors = summary.get("authors") or []
            subtitle = ", ".join(str(a) for a in authors[:2]) or str(
                summary.get("source_ref") or "Research paper"
            )
            href = (
                f"/papers/view?id={quote(pid, safe='_-')}"
                f"&explainer={quote(explainer_id, safe='_-')}"
            )
            cards.append(
                {
                    "type": "paper_explainer",
                    "paperId": pid,
                    "explainerId": explainer_id,
                    "title": summary.get("title") or "Untitled paper",
                    "subtitle": subtitle,
                    "href": href,
                }
            )
        return cards

    def search(
        self,
        user_id: str,
        query: str,
        limit: int = 5,
        paper_id: str | None = None,
    ) -> dict[str, Any]:
        text = str(query or "").strip()
        try:
            lim = max(1, min(int(limit), 20))
        except (TypeError, ValueError):
            lim = 5
        if paper_id:
            self.get_paper(paper_id, user_id)
        if not text:
            return {"ok": True, "query": "", "results": [], "cards": []}
        nodes = self.graph.search(
            text, user_id=user_id, paper_id=paper_id, limit=lim
        )
        results: list[dict[str, Any]] = []
        paper_ids: list[str] = []
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            payload = _as_dict(node.get("json_payload"))
            node_paper_id = node.get("paper_id")
            if node_paper_id and str(node_paper_id) not in paper_ids:
                paper_ids.append(str(node_paper_id))
            item: dict[str, Any] = {
                "node_id": str(node.get("node_id") or ""),
                "paper_id": str(node_paper_id) if node_paper_id else None,
                "node_type": str(node.get("node_type") or ""),
                "layer": str(node.get("layer") or ""),
                "title": str(node.get("title") or ""),
                "content": _cap_text(node.get("content"), 1600),
                "score": round(float(node.get("score") or 0.0), 6),
            }
            for key in (
                "unit_id",
                "type",
                "quote",
                "scope_conditions",
                "verification_status",
                "quote_grounded",
                "page",
                "figure_id",
                "equation_id",
                "table_id",
            ):
                if key in payload and payload.get(key) not in (None, "", []):
                    item[key] = payload[key]
            results.append(item)
        return {
            "ok": True,
            "query": text,
            "results": results,
            "cards": self._paper_cards(user_id, paper_ids),
        }

    def find_analogies(
        self,
        user_id: str,
        paper_id: str,
        anchor_domain: str = "",
        limit: int = 3,
    ) -> dict[str, Any]:
        self.get_paper(paper_id, user_id)
        try:
            lim = max(1, min(int(limit), 10))
        except (TypeError, ValueError):
            lim = 3
        anchors: list[str] | None = None
        if str(anchor_domain or "").strip():
            anchors = [str(anchor_domain).strip()]
        else:
            try:
                from app.modules.papers import calibration

                vector = calibration.latest_vector(self.graph, user_id, paper_id)
                if isinstance(vector, dict):
                    domains = [
                        str(d)
                        for d in _as_list(vector.get("anchor_domains"))
                        if str(d).strip()
                    ]
                    if domains:
                        anchors = domains
            except Exception:  # noqa: BLE001 - anchors are optional
                anchors = None
        # Prefer persisted node_type='analogy' cards first before falling back to candidates.
        persisted = self.get_analogies(user_id, paper_id)
        if persisted:
            from app.modules.papers.personal_context import canonicalize_domain

            requested_norm = {
                canonicalize_domain(a) for a in (anchors or []) if canonicalize_domain(a)
            }
            if str(anchor_domain or "").strip() and requested_norm:
                matched = [
                    card
                    for card in persisted
                    if canonicalize_domain(str(card.get("source_domain") or "")) in requested_norm
                ]
                selected = matched[:lim]
            else:
                selected = persisted[:lim]
            if selected:
                return {
                    "ok": True,
                    "paper_id": paper_id,
                    "anchor_domains": anchors or [],
                    "source": "persisted",
                    "analogies": selected,
                }
        candidates = self.graph.analogy_candidates(
            user_id=user_id,
            paper_id=paper_id,
            anchor_domains=anchors,
            limit=lim,
        )
        analogies: list[dict[str, Any]] = []
        for cand in candidates or []:
            if not isinstance(cand, dict):
                continue
            analogies.append(
                {
                    "node_id": str(cand.get("node_id") or ""),
                    "paper_id": cand.get("paper_id"),
                    "title": str(cand.get("title") or ""),
                    "summary": _cap_text(cand.get("summary"), 800),
                    "domain_tags": _as_list(cand.get("domain_tags")),
                    "node_type": cand.get("node_type"),
                    "score": round(float(cand.get("score") or 0.0), 6),
                    "structural_sim": round(
                        float(cand.get("structural_sim") or 0.0), 6
                    ),
                    "surface_sim": round(
                        float(cand.get("surface_sim") or 0.0), 6
                    ),
                }
            )
        return {
            "ok": True,
            "paper_id": paper_id,
            "anchor_domains": anchors or [],
            "source": "candidates",
            "analogies": analogies,
        }

    def get_mastery(
        self, user_id: str, concept_id: str = ""
    ) -> dict[str, Any]:
        target = str(concept_id or "").strip()
        if target:
            record = self.graph.get_mastery(user_id, target)
            concepts = [record] if isinstance(record, dict) else []
            return {
                "ok": True,
                "concept_id": target,
                "concept": record if isinstance(record, dict) else None,
                "concepts": concepts,
                "summary": self.graph.mastery_summary(user_id),
            }
        return {
            "ok": True,
            "concepts": self.graph.list_mastery(user_id),
            "summary": self.graph.mastery_summary(user_id),
        }

    def get_claim(
        self,
        user_id: str,
        paper_id: str,
        query: str = "",
        unit_id: str | None = None,
    ) -> dict[str, Any]:
        self.get_paper(paper_id, user_id)
        ir = self._try_load_ir(paper_id)
        if ir is None:
            return {
                "ok": False,
                "error": "not_ready",
                "message": "paper IR is not ready",
            }
        paper_title = str(_as_dict(ir.get("metadata")).get("title") or "")
        units = [
            u
            for u in _as_list(ir.get("rhetorical_units"))
            if isinstance(u, dict)
        ]

        def view(unit: dict[str, Any]) -> dict[str, Any]:
            quote_grounded = bool(unit.get("quote_grounded"))
            return {
                "unit_id": str(unit.get("id") or ""),
                "paper_id": paper_id,
                "paper_title": paper_title,
                "type": str(unit.get("type") or "claim"),
                "text": str(unit.get("text") or unit.get("statement") or ""),
                "quote": str(unit.get("quote") or ""),
                "scope_conditions": [
                    str(s) for s in _as_list(unit.get("scope_conditions"))
                ],
                "verification_status": str(
                    unit.get("verification_status")
                    or ("grounded" if quote_grounded else "ungrounded")
                ),
                "quote_grounded": quote_grounded,
            }

        wanted = str(unit_id or "").strip()
        if wanted:
            match = next(
                (u for u in units if str(u.get("id") or "") == wanted), None
            )
            if match is None:
                node = self.graph.get_node(wanted)
                if (
                    isinstance(node, dict)
                    and str(node.get("user_id")) == str(user_id)
                    and str(node.get("paper_id")) == str(paper_id)
                ):
                    payload = _as_dict(node.get("json_payload"))
                    claim = {
                        "unit_id": str(payload.get("unit_id") or node.get("node_id") or wanted),
                        "paper_id": paper_id,
                        "paper_title": paper_title,
                        "type": str(payload.get("type") or node.get("node_type") or "claim"),
                        "text": str(node.get("content") or ""),
                        "quote": str(payload.get("quote") or ""),
                        "scope_conditions": [
                            str(s) for s in _as_list(payload.get("scope_conditions"))
                        ],
                        "verification_status": str(
                            payload.get("verification_status")
                            or (
                                "grounded"
                                if payload.get("quote_grounded")
                                else "ungrounded"
                            )
                        ),
                        "quote_grounded": bool(payload.get("quote_grounded")),
                    }
                    return {
                        "ok": True,
                        "paper_id": paper_id,
                        "claim": claim,
                        "claims": [claim],
                    }
                return {
                    "ok": False,
                    "error": "not_found",
                    "message": "claim not found",
                }
            claim = view(match)
            return {
                "ok": True,
                "paper_id": paper_id,
                "claim": claim,
                "claims": [claim],
            }

        text_query = str(query or "").strip().lower()
        matched: list[dict[str, Any]] = []
        if text_query:
            tokens = [t for t in text_query.split() if t]
            scored: list[tuple[int, int, dict[str, Any]]] = []
            for index, unit in enumerate(units):
                haystack = " ".join(
                    [
                        str(unit.get("text") or ""),
                        str(unit.get("quote") or ""),
                        str(unit.get("type") or ""),
                    ]
                ).lower()
                score = sum(1 for token in tokens if token in haystack)
                if score:
                    scored.append((score, -index, unit))
            scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
            matched = [item[2] for item in scored[:3]]
        else:
            matched = [u for u in units if str(u.get("type") or "") == "claim"][:3]
            if not matched:
                matched = units[:3]
        claims = [view(unit) for unit in matched]
        return {
            "ok": True,
            "paper_id": paper_id,
            "claim": claims[0] if claims else None,
            "claims": claims,
        }

    def get_figure(
        self, user_id: str, paper_id: str, figure_id: str
    ) -> dict[str, Any]:
        self.get_paper(paper_id, user_id)
        wanted = str(figure_id or "").strip()
        if not wanted:
            return {
                "ok": False,
                "error": "invalid_argument",
                "message": "figure_id is required",
            }
        ir = self._try_load_ir(paper_id)
        if ir is None:
            return {
                "ok": False,
                "error": "not_ready",
                "message": "paper IR is not ready",
            }
        figure = None
        for fig in _as_list(ir.get("figures")):
            if not isinstance(fig, dict):
                continue
            candidates = {
                str(fig.get("id") or ""),
                str(fig.get("label") or ""),
            }
            if wanted in candidates or wanted.lower() in {
                c.lower() for c in candidates if c
            }:
                figure = fig
                break
        if figure is None:
            return {
                "ok": False,
                "error": "not_found",
                "message": "figure not found",
            }
        analysis = _strip_path_fields(_as_dict(figure.get("analysis")))
        summary = str(
            analysis.get("trend_summary")
            or analysis.get("summary")
            or figure.get("caption")
            or ""
        )
        return {
            "ok": True,
            "paper_id": paper_id,
            "figure": {
                "id": str(figure.get("id") or ""),
                "label": str(figure.get("label") or ""),
                "caption": str(figure.get("caption") or ""),
                "page": figure.get("page", 1),
                "analysis": analysis,
                "summary": summary,
                "hotspots": _strip_path_fields(_as_list(figure.get("hotspots"))),
                "low_confidence": figure.get("low_confidence")
                or analysis.get("low_confidence"),
            },
        }

    def get_analogies(
        self, user_id: str, paper_id: str
    ) -> list[dict[str, Any]]:
        """Return persisted analogy cards/nodes for a paper if available."""
        try:
            nodes = self.graph.list_nodes(
                user_id=user_id,
                paper_id=paper_id,
                node_type="analogy",
                limit=20,
            )
        except Exception:  # noqa: BLE001
            return []
        analogies: list[dict[str, Any]] = []
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            payload = _as_dict(node.get("json_payload"))
            analogies.append(_strip_path_fields(payload) if payload else {})
        return analogies

    def insight_title(self, paper_id: str, user_id: str) -> str:
        return _safe_slug(self.get_paper(paper_id, user_id).get("title"))

    # ── cleanup ──────────────────────────────────────────────────────

    def close(self) -> None:
        for task in list(self._consolidation_tasks.values()):
            if not task.done():
                task.cancel()
        self._consolidation_tasks.clear()
        graph = self._graph
        self._graph = None
        if graph is None:
            return
        closer = getattr(graph, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:
                logger.exception("papers: graph close failed")
            return
        conn = getattr(graph, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                logger.exception("papers: graph connection close failed")


# ── scheduled consolidation job seeding ──────────────────────────────


def _next_run_utc(schedule: str, timezone: str) -> str:
    from datetime import UTC, datetime

    from app.scheduler.runner import preview_next_runs

    upcoming = preview_next_runs(schedule, timezone, count=1)[0]
    parsed = datetime.fromisoformat(upcoming)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _find_seeded_job(jobs: JobRepo, key: str) -> Any | None:
    try:
        for job in jobs.list():
            if job.idempotency_key == key:
                return job
    except sqlite3.Error:
        logger.exception("papers: cannot list jobs")
    return None


def ensure_paper_consolidation_job(
    db: sqlite3.Connection, timezone: str = "UTC"
) -> list[str]:
    """Create the periodic paper telemetry consolidator if missing.

    Idempotent by ``papers.consolidate.v1``; never raises (seeding failure
    must not keep the app from booting).
    """
    jobs = JobRepo(db)
    if _find_seeded_job(jobs, CONSOLIDATION_JOB_KEY) is not None:
        return []
    try:
        next_run = _next_run_utc(CONSOLIDATION_JOB_SCHEDULE, timezone or "UTC")
        workflow = {
            "steps": [
                {
                    "type": "tool",
                    "tool": "paper_consolidate",
                    "arguments": {},
                }
            ]
        }
        seeded = jobs.create(
            CONSOLIDATION_JOB_NAME,
            schedule=CONSOLIDATION_JOB_SCHEDULE,
            timezone=timezone or "UTC",
            workflow=workflow,
            enabled=True,
            next_run=next_run,
            misfire_policy="run_once",
            idempotency_key=CONSOLIDATION_JOB_KEY,
        )
    except sqlite3.IntegrityError:
        logger.info("papers: consolidation job was seeded concurrently")
        return []
    except Exception:
        logger.exception("papers: could not seed consolidation job")
        return []
    return [seeded.id]


__all__ = [
    "CONSOLIDATION_DEBOUNCE_SEC",
    "CONSOLIDATION_JOB_KEY",
    "CONSOLIDATION_JOB_NAME",
    "CONSOLIDATION_JOB_SCHEDULE",
    "PaperNotFoundError",
    "PaperService",
    "ensure_paper_consolidation_job",
]
