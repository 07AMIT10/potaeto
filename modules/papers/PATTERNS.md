# Papers — Patterns

## Module implementation patterns

- **Pinned model resolution.** Always resolve paper roles through
  `llm.resolve_paper_provider` / `PaperLLM` using `paper_provider`,
  `paper_model`, `paper_vision_model`; never fall back to the chat UI selection.
  Missing provider/key/model slug raises `PaperModelError` with an actionable
  message (mapped to 502/`GET /config` `configured: false`), never a silent
  downgrade.
- **Content-addressed caching.** All LLM/VLM calls go through `PaperLLM`
  (`cached_json`/image calls) with cache files under `<paper>/cache/<sha256>.json`
  keyed by model, prompt version (`PROMPT_VERSIONS`), prompt bytes, and image
  digest. Bump prompt versions when prompts change; retries/repairs never pay
  twice for identical work.
- **Sidecar ownership and visibility.** Heavy paper data belongs in
  `papers.db`; `potaeto.db` holds only the `papers` pointer table. Scope queries
  by `user_id`, and keep paper content (`public_paper`) separate from personal
  overlay (`private_user`). Re-ingest must not overwrite Layer 3 rows.
  `ensure_schema` is the idempotent sidecar DDL (plus additive `ALTER` fallbacks);
  it is not tracked in `module_migrations`.
- **Path safety and atomic writes.** Validate IDs/crop names with `clean_id`/
  `clean_crop_name`, resolve via `PaperPaths.managed_path`, and write with
  atomic temp+replace helpers. Never return absolute filesystem paths in
  tool-facing JSON (`_strip_path_fields`).
- **Source-first, provenance-preserving parsing.** Parse structured HTML/XML
  sources alongside PDF, merge figures/tables by label and equations by token
  similarity (no blind positional matches), keep `{page, bbox}` provenance, and
  run PDF extraction only in the bounded `pdf_worker.py` subprocess with page
  streaming/caps/timeouts. Scanned/invisible-text pages are flagged for VLM OCR
  rather than trusting hidden text.
- **Grounding and deterministic fallbacks.** Quotes must be grounded in source
  text and numbers against the IR (citations/models/units/structural refs
  exempted). Multimodal item failures degrade to warnings/fallbacks while
  `PaperModelError` auth/config failures propagate. Compilation always has a
  deterministic blueprint baseline; repair/sanitize passes remove ungrounded
  numbers and personal references before emitting the personal and public HTML.
- **Offline single-file artifacts.** Keep vendored assets under
  `app/modules/papers/vendor/` (never external CDNs), inline them at compile
  time, embed cropped figures as compressed data URIs, include the strict CSP
  meta tag, and never emit network APIs. The iframe is sandboxed with
  `allow-scripts allow-forms` only; host `bridge.ts` validates source/protocol/
  types/size/rate before acting.
- **Memory boundary.** Telemetry consolidation and insights write only to
  `papers.db`, except `save_insight(save_to_memory=True)` which calls
  `MemoryService.add(..., source="paper_explainer", user_confirmed=True)`.
  Journal context is read-only, opt-in per request, tagged `private_user`, and
  removed from the public artifact; never copy journal/paper text into public
  layers.
- **Async job wiring.** Ingestion/compilation enqueue TaskEngine DAG actions
  (`paper_ingest`, `paper_compile`) using job-only tools when an engine exists,
  otherwise fall back to tracked in-process background tasks. Consolidation is
  seeded idempotently by `papers.consolidate.v1` and also debounced in-process;
  processing events is idempotent and retries with `attempts`/`last_error`.

## Security and privacy rules

- Never relax iframe sandbox (no `allow-same-origin`), CSP directives, bridge
  message validation/rate limiting, or artifact no-network checks.
- Keep media tokens short-lived, kind-scoped, user/paper/explainer/crop-bound;
  validate crop tokens strictly inside `<paper_id>/crops/`. Foreign resources
  return 404 and invalid tokens/crop paths return 403.
- Keep outbound acquisition on the allowlisted HTTPS hosts with redirect,
  timeout, and byte caps; validate uploads (`%PDF-`, size cap, page cap).
- Public artifacts must contain no personal context, journal references, local
  paths, or secrets. Docs/fixtures use neutral placeholders; never copy real
  paper/journal data or account details into repo files.

## Testing patterns and pitfalls

- Backend tests cover foundation/storage/IR/LLM, parsing/acquire with
  `httpx.MockTransport` and fixture PDFs, graph/sidecar schema and vectors,
  calibration/mastery/analogies/personal context, compiler/QA, and API/service
  orchestration with fakes for heavy parsing/multimodal/compiler. Use temp
  `PaperPaths`, migrated scratch DBs, and synthetic data; assert both personal
  and `strip_personal` artifacts and media token scoping.
- Frontend tests use Testing Library with stubbed `PapersApi`/iframe
  `postMessage`; wait on UI state rather than fixed delays. Cover calibration
  flow, iframe sandbox attributes, bridge validation, downloads, retries, and
  insight saving.
- **Pitfalls:** don't reuse chat model selection; don't bypass `preflight()`;
  don't write `papers.db` data into `potaeto.db`; don't mutate global memories
  from consolidation; don't edit baseline 0033—add module migrations for core
  schema changes; keep `PROMPT_VERSIONS` and frontend `types.ts`/`api.ts`
  normalizers in sync with wire changes; remember `personal_context.py` reads
  `journal_entries` directly (coordinate with journal schema changes).
