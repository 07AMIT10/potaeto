# Papers — Design

## Architecture

`apps/orchestrator/app/modules/papers/` is wired by `module.py`:
`runtime.configure` resolves the papers root and builds a shared
`PaperService`; `runtime.startup` attaches the live DB/TaskEngine and seeds
`papers.consolidate.v1` (`*/30 * * * *`) when `scheduler_enabled`;
`runtime.shutdown` closes the service and removes scratch trees. `api.py` owns
`/v1/papers`, `service.py` orchestration, `repo.py` the thin registry,
`storage.py` paths/cache, `tokens.py` HMAC media tokens.

Supporting modules: `acquire.py` (identifier triage, allowlisted fetch, upload
validation), `parser_pdf.py`/`pdf_worker.py` (bounded PyMuPDF subprocess),
`parser_source.py` (arXiv HTML/JATS parse and merge), `ir.py` (normalization/
grounding), `llm.py` (pinned client + disk cache), `multimodal.py` (VLM/LLM
enrichment), `equations.py`, `graph.py` (sidecar), `mastery.py`,
`calibration.py`, `analogies.py`, `personal_context.py`, `compiler.py`
(blueprint + HTML), `qa.py`, and `consolidate.py`.

The frontend (`src/modules/papers/`) has `lib/api.ts` (`PapersApi`),
`lib/types.ts`, `lib/bridge.ts` (`papers.v1` validation/rate limiting), and
components `PaperList`, `PaperStatus`, `PapersNav`, `CalibrationWizard`/
`QuickOverridePanel`, `ExplainerViewer`; routes live under `src/app/papers/` and
there are no frontend module dependencies.

## Data model, storage, and schema

Core DB (`potaeto.db`) holds only the thin `papers` pointer table from frozen
baseline migration `apps/orchestrator/app/db/migrations/0033_papers.sql`:
`id`, `user_id`, `title`, `authors_json`, `source_kind`
(`arxiv|pdf|doi|pmc|url`), `source_ref`, `source_url`, `pdf_sha256`, `status`
(`queued|acquiring|parsing|analyzing|needs_calibration|compiling|ready|failed`),
`stage`, `progress`, `message`, `error`, `ir_relpath`, `explainer_id`,
`meta_json`, timestamps. There is no module `migrations/` directory; new core
schema changes go in `apps/orchestrator/app/modules/papers/migrations/NNNN_*.sql`.

Heavy data lives in the module-owned sidecar `papers.db` under the papers root
(default `<db_dir>/papers`, or `settings.papers_dir`), opened by
`graph.connect_papers_db` (WAL, `synchronous=FULL`, `foreign_keys=ON`,
`busy_timeout=5000`). `graph.ensure_schema` creates/migrates tables idempotently
and optionally loads sqlite-vec (`load_vec_extension`) for 384-d `vec_surface`/
`vec_structural` virtual tables:

- `nodes` (`node_id`, `user_id`, `paper_id`, `node_type`, `layer`, title/content,
  `json_payload`, `visibility`, `confidence`, `created_at`), bi-temporal `edges`
  (`valid_at`/`valid_to`/`expired_at`, `rel_type`, weight, confidence, provenance),
  and `nodes_fts` (FTS5); `paper_vectors` (per-node/space BLOBs) and
  `concept_mastery` (`stage`, Elo, FSRS difficulty/stability, `last_evidence_at`).
- `paper_calibrations`, `paper_explainers` (HTML relpaths, QA report JSON),
  `telemetry_events` (pending/processed, attempts/last_error), `analogy_feedback`.

Layout under the papers root: `papers.db`, `<paper_id>/source/source.{pdf,html,xml}`,
`<paper_id>/pages/page-NNN.png`, `<paper_id>/crops/<name>.png`,
`<paper_id>/cache/<sha256>.json`, `<paper_id>/ir.json`,
`<paper_id>/explainers/<id>.html`, and `<id>.public.html` strip-personal variant.

## Flows

**Create/acquire.** `POST ""` validates identifiers and calls
`service.preflight()` before persisting anything; `POST /upload` enforces the
byte cap, rejects empty/non-PDF input, stores the PDF, enriches metadata
best-effort, and creates a `pdf` paper. `create_from_input` accepts
arXiv/DOI/PMC; ingestion is enqueued as a TaskEngine DAG action (`paper_ingest`)
when available, else an in-process background task. `POST /{id}/ingest/retry`
rejects active statuses, resets to `queued`, and restarts ingestion.

**Ingest (`run_ingest`).** Stages: `acquiring` (allowlisted HTTPS fetch of
metadata + PDF and optional arXiv HTML or PMC XML; existing upload sources are
reused) → `parsing` (optional PDF worker + source parser; merge by labels/token
similarity; normalize IR; fallback metadata) → `analyzing` (pinned VLM/LLM
enrichment with cache and deterministic fallbacks) → `graph` (write `ir.json`,
index `papers.db`, update registry metadata/stats/warnings) →
`needs_calibration`. Failure sets `status/stage=failed`, keeps `error` and
acquired metadata, and records `last_failed_stage`.

**Calibration.** `POST /calibration/start` collects read-only personal context
(memories, notes, prior papers/mastery; Self Journal only when
`include_journal=true`) and creates a deterministic adaptive wizard (3–6 steps,
skipping mastered concepts). `answer` advances steps, persists mastery/
misconceptions and a calibration vector; `override` bypasses the wizard with a
depth tier (optionally goal/anchors). `GET /calibration` returns the latest
brief/vector, distinguishing an in-progress row from a completed vector.

**Compile (`start_compile`/`run_compile`).** Requires saved IR and a completed
calibration vector (explicit id or latest; otherwise 409
`calibration_required`). Enqueued as `paper_compile` or background: collect
personal context (journal opt-in re-evaluated), generate verified analogies,
build blueprint (LLM with deterministic baseline/merge/repair), sanitize
personal references, compile personal + `public_html` artifacts, run fast QA,
save explainer + QA report, mark `ready`. Model/provider failures raise
`PaperModelError` (HTTP 502).

**Read, selection, insights, delete.** `GET /{id}` returns summary/metadata/
warnings, structural data, figures/tables/equations, calibration brief, and
explainers with URLs. `POST /{id}/explain-selection` answers with the pinned
model without writing memory. `POST /{id}/events` records telemetry.
`POST /{id}/insights` saves a Layer-3 insight and only writes global memory when
`save_to_memory=true` via `MemoryService.add(..., source="paper_explainer", user_confirmed=True)`.
`DELETE /{id}` removes sidecar graph data, the managed asset directory strictly
inside the papers root, and the registry row.

**Consolidation.** `paper_consolidate` (and a debounced background task after
events/insights) processes pending `telemetry_events`: mastery updates, analogy
feedback (clicked may promote a schema node; flopped never promotes),
misconceptions/edges, and bi-temporal contradiction/scope edges (`SUPERSEDES`,
`CONTRADICTS`, `NARROWS_SCOPE_OF`). It never mutates `potaeto.db` memories.

## API contract and security invariants

- All routes require `require_device` except `GET /media/{token}`; foreign
  papers/explainers/calibrations return 404. Errors map to 400 validation, 403
  invalid/expired token or bad crop path, 404 missing/foreign, 409
  `calibration_required`/active retry, 413 payload too large, 502 model
  configuration/upstream failure.
- Media tokens are `v1.<b64 payload>.<b64 hmac-sha256>` scoped to kind
  (`artifact`, `public_artifact`, `download`, `public_download`, `crop`), user,
  paper, explainer id or crop relpath, expiring after 3600 s by default; the
  route verifies token + paper ownership. HTML responses carry strict CSP
  (`PaperSettings.ARTIFACT_CSP`), `nosniff`, `no-store`, `no-referrer`;
  downloads set `Content-Disposition`.
- Viewer iframes use sandbox `allow-scripts allow-forms` only (never
  `allow-same-origin`) and `referrerpolicy="no-referrer"`. The host bridge
  validates source === iframe window, protocol `papers.v1`, allowlisted types,
  ≤64 KiB payload, and 30 msg/s rate limit. Artifacts contain no external URLs,
  network APIs, or CDNs; vendored libraries are inlined and figures embedded as
  compressed data URIs (warning >12 MB, hard cap 15 MB).
- Acquisition is restricted to `ALLOWED_HOSTS` (`arxiv.org`,
  `export.arxiv.org`, `api.crossref.org`, `api.openalex.org`) with redirect/
  timeout/byte caps. PDF work runs in a bounded `nice` subprocess with caps and
  path validation.
- Layer 3 personal overlay is `private_user` and never overwritten by re-ingest.
  Personal context snippets are read-only/`private_user`; Self Journal reads are
  opt-in and excluded from public artifacts. Paper claims/quotes never enter
  global memories without explicit confirmation.
- Always-on QA (`qa.run_fast_qa`): doctype + CSP, no external/network URLs or
  APIs, inline JS syntax (`node --check` if available), bundled KaTeX + balanced
  math, image validation, numeric grounding against IR, size limits, bridge
  presence, no `allow-same-origin`. `qa.run_playwright_qa` is opt-in and skips
  under low RAM or missing Playwright.

## Configuration, flags, and dependencies

- **Flags/kill switches:** no dedicated enable flag. Create/upload preflight the
  pinned model and fail closed (502) if invalid; `GET /config` reports
  `configured`/caps/error without raising. `scheduler_enabled` gates the
  consolidation job. `include_paper_jobs` gates job tools; `PAPERS_INSTRUCTION`
  is injected only when `papers_search` exists. `include_journal` is explicit
  per calibration/compile. Playwright QA is opt-in; sqlite-vec falls back to
  Python/BLOB search when unavailable.
- **Environment (`app/config.py`):** `POTAETO_PAPER_PROVIDER` (`opencode_go`),
  `POTAETO_PAPER_MODEL`/`POTAETO_PAPER_VISION_MODEL` (`deepseek-v4.1-flash`),
  `POTAETO_PAPER_MAX_OUTPUT_TOKENS` (8192), `POTAETO_PAPER_REASONING_EFFORT`
  (`none`), `POTAETO_PAPER_LLM_CONCURRENCY` (4),
  `POTAETO_PAPER_LLM_TIMEOUT_SEC` (60), `POTAETO_PAPERS_DIR` /
  `POTAETO_PAPERS_DIR_NAME` (`papers`), `POTAETO_PAPER_TICKET_SECRET`
  (fallback `POTAETO_MEDIA_TICKET_SECRET`), `POTAETO_PAPER_MAX_PDF_BYTES`
  (25 MiB), `POTAETO_PAPER_MAX_PAGES` (500), `POTAETO_PAPER_MAX_CHUNKS` (2000),
  `POTAETO_PAPER_MAX_FIGURES` (16). Prompt versions are part of cache keys
  (`PROMPT_VERSIONS` in `settings.py`).
- **Dependencies/sidecars:** declared backend dep `memory` (`MemoryService` for
  confirmed insights); `personal_context.py` reads `journal_entries.summary_json`
  read-only via SQL when opted in (not a Python module edge). PyMuPDF required
  for PDF parsing; SymPy/Pint optional; Node enables JS QA; sqlite-vec optional;
  pinned `opencode_go` provider; vendored assets under
  `apps/orchestrator/app/modules/papers/vendor/`.
