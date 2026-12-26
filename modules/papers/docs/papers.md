# Research Papers & Interactive Explainer Pipeline

Turn an arXiv paper, DOI/PMC link, or uploaded born-digital PDF into a persistent
Paper Knowledge Context Layer plus a single-file offline interactive HTML
explainer tailored by a short diagnostic calibration wizard.

## User flow

1. **Add a paper** at `/papers`:
   - Paste an arXiv ID/URL (`1706.03762`, `https://arxiv.org/abs/1706.03762`), a
     DOI, or a PMC ID.
   - Or upload a PDF (≤ 25 MiB, 500 pages).
   - The page polls ingestion progress through `queued → acquiring → parsing →
     analyzing → needs_calibration`.
2. **Calibrate** at `/papers/view?id=<paper_id>`:
   - Goal & depth contract (intuitive overview, first-principles derivation,
     re-implement, peer-review critique, cross-pollinate to my field).
   - Anchor-domain chips seeded from prior memories, notes, papers, and mastery
     (or a few neutral starting domains for a fresh profile).
   - Adaptive 3–6 diagnostic cards (scenario/prediction probes with 3-tier
     certainty marking — Guess / Somewhat sure / Certain — and a counterfactual
     check). Concepts already mastered (`stage >= working` and FSRS
     retrievability ≥ 0.85) are auto-skipped.
   - Optional Self Journal toggle (off by default) for private analogies only.
   - Prominent **Quick override: pick depth tier directly** bypass.
3. **Read the explainer** inside a sandboxed iframe:
   - 4-tier depth ladder (ELI12 → First Principles → Practitioner → Frontier
     Critic), section stepper, linked `data-term` equations with glossary
     popovers, original cropped figures with zoom/pan + SVG hotspots, side-by-side
     illustrative simulations/charts, sortable/filterable tables, Predict–
     Observe–Explain gates, micro-experiments, mandatory 3-column analogy cards
     (Mapping | Where This Analogy Breaks | Formal Escape Hatch), Isomorphism
     Radar, and certainty-weighted quiz cards.
   - **Download HTML** with an optional **Strip personal references** variant.
   - Validated `papers.v1` `postMessage` bridge surfaces selected explanations
     and saved insights in the host side panel; only an explicit user action can
     save an insight to global memories.

## Pinned models

The paper pipeline never inherits the chat UI model selection. It uses dedicated
`opencode_go` roles configured by environment:

| Variable | Default | Purpose |
|---|---|---|
| `POTAETO_PAPER_PROVIDER` | `opencode_go` | Provider name in the provider registry |
| `POTAETO_PAPER_MODEL` | `deepseek-v4.1-flash` | IR, calibration, analogies, HTML blueprint |
| `POTAETO_PAPER_VISION_MODEL` | `deepseek-v4.1-flash` | Figures, charts, tables, equation crops, scanned pages |
| `POTAETO_PAPER_MAX_OUTPUT_TOKENS` | `8192` | Separate output cap for structured paper JSON |
| `POTAETO_PAPER_REASONING_EFFORT` | `none` | Reasoning tokens count against output; `none` keeps long structured extraction fast and complete (`low`/`high`/`max` opt-in) |
| `POTAETO_PAPER_LLM_CONCURRENCY` | `4` | Max concurrent enrichment calls |
| `POTAETO_PAPER_LLM_TIMEOUT_SEC` | `60` | Per-call timeout (blueprint repair/compile allow longer) |
| `POTAETO_PAPERS_DIR` | `<db parent>/papers` | Sidecar DB + asset tree |
| `POTAETO_PAPER_TICKET_SECRET` | falls back to `POTAETO_MEDIA_TICKET_SECRET` | HMAC signing key for artifact/crop media URLs |
| `POTAETO_PAPER_MAX_PDF_BYTES` | `26214400` (25 MiB) | Upload/download PDF cap |
| `POTAETO_PAPER_MAX_PAGES` | `500` | Page cap |
| `POTAETO_PAPER_MAX_CHUNKS` | `2000` | Graph chunk cap |
| `POTAETO_PAPER_MAX_FIGURES` | `16` | Figure/analysis cap |

An expired key or an invalid model slug fails loudly with an actionable hint
(check key expiration/catalog first, then the slug) instead of silently falling
back to the chat model.

## Storage layout

`potaeto.db` gets only a thin pointer table (`0033_papers.sql`); heavy data lives
in a WAL SQLite sidecar under the papers directory:

```
data/papers/
  papers.db                         nodes, bi-temporal edges, FTS5,
                                    vec_surface + vec_structural (384-d),
                                    concept_mastery, calibrations, explainers,
                                    telemetry events, analogy feedback
  <paper_id>/source/source.pdf      original PDF
  <paper_id>/source/source.html     arXiv HTML5 / LaTeXML source
  <paper_id>/pages/page-NNN.png     rendered pages for scans/VLM OCR
  <paper_id>/crops/*.png            composited 250–300 DPI figure/table/eq crops
  <paper_id>/cache/<sha256>.json    content-addressed LLM/VLM cache
  <paper_id>/ir.json                canonical 4-layer Paper IR
  <paper_id>/explainers/<id>.html   compiled personal artifact
  <paper_id>/explainers/<id>.public.html  strip-personal download variant
```

### 4-layer Paper IR

- **Layer 0 — Raw facts:** blocks, figures/tables/equations with deterministic
  `{page, bbox}` provenance and composited crops.
- **Layer 1 — Rhetorical units:** claims/evidence/hypotheses/methods/limitations
  with verbatim quotes, scope conditions, and grounding verification.
- **Layer 2 — Structural abstraction:** SOLVENT, 4-tier ladder, taboo-free
  mechanism summary/tags, causal triples, failure modes, domain tags, and a
  prerequisite concept DAG with diagnostic probes.
- **Layer 3 — Personal overlay (papers.db only):** calibrations, mastery,
  analogies, insights, telemetry. Never mutates global memories unless the user
  explicitly confirms saving an insight.

## Parsing defenses

- **Source-first:** arXiv HTML5/LaTeXML (or JATS XML) provides text/equations
  while PDF renders always supply crops; HTML/PDF merge matches figures/tables
  by label and equations by token similarity (never blind positional fallback).
- **Scan detection per page:** invisible text (`3 Tr`), full-page image coverage
  and low text length route pages to VLM OCR.
- **Vector overlay preservation:** figures are rendered via
  `page.get_pixmap(clip=bbox, dpi=250–300)` rather than raw image extraction, so
  panel letters, arrows, and axis ticks stay visible.
- **Header/footer suppression:** repeating top/bottom bands are stripped/tagged
  deterministically before VLM calls.
- **Charts/tables:** two-step plot-to-table audit (axes/scales/units/legend then
  series/trends) and HTML table extraction preserving bold/underline/
  significance stars/footnotes.
- **Equations:** crop-refined LaTeX, whole-paper symbol glossary (with
  overloaded symbols), dependency edges, and optional SymPy/Pint sanity checks.
- **Bounded CPU work:** PyMuPDF parsing runs in a `nice`-lowered subprocess
  (`pdf_worker.py`) with page streaming, size caps, crop caps, and timeouts.

## API surface (`/v1/papers`)

All routes require a paired device except the HMAC-token media route:

- `GET /config`, `GET ""`, `POST ""`, `POST /upload`
- `GET /{id}`, `GET /{id}/ir`, `POST /{id}/ingest/retry`
- `POST /{id}/calibration/start`, `POST /{id}/calibration/answer`,
  `POST /{id}/calibration/override`, `GET /{id}/calibration`
- `GET|POST /{id}/explainers`,
  `GET /{id}/explainers/{eid}/view-token`,
  `GET /{id}/explainers/{eid}/download?strip_personal=1`
- `POST /{id}/events`, `POST /{id}/insights`
- `GET /media/{token}` (short-lived HMAC token for iframe HTML/crop images;
  `X-Content-Type-Options: nosniff`, strict CSP)
- `GET /search`, `GET /analogies`, `GET /mastery`

Read-only chat tools (`papers_search`, `papers_get_claim`,
`papers_get_figure`, `papers_find_analogies`, `papers_get_mastery`) are
tool-gated by `PAPERS_INSTRUCTION`; chat replies may carry an allowlisted
`paper_explainer` card instead of mounting an iframe in scrollback.

## Security & privacy invariants

- Explainer iframe: `sandbox="allow-scripts allow-forms"` only — never
  `allow-same-origin`; `referrerpolicy="no-referrer"`.
- Artifact CSP: `default-src 'none'; script-src 'unsafe-inline'; style-src
  'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none';
  frame-src 'none'; form-action 'none'`.
- Zero external CDNs/runtime network: KaTeX, Chart.js, Dagre, Panzoom, Rough.js
  are vendored under `apps/orchestrator/app/papers/vendor/` with upstream
  licenses and inlined at compile time; figures are embedded as compressed
  data-URI JPEG/WebP (≤ 1400 px, q82) with a size warning above 12 MB.
- Host `postMessage` handler checks `event.source === iframe.contentWindow`,
  protocol `papers.v1`, allowlisted types, 64 KiB payload cap, and a 30 msg/s
  rate limit.
- Self Journal context is read-only, opt-in per calibration, tagged
  `private_user`, and excluded from Layers 0–2 and the strip-personal download.
- Paper claims never enter `potaeto.db` `memories` unless the user explicitly
  saves an insight to memory (`save_to_memory: true` → `MemoryService.add(...,
  source="paper_explainer", user_confirmed=True)`).

## QA gate

Always-on fast gate (`app/papers/qa.py:run_fast_qa`) checks:

1. HTML doctype + strict CSP meta
2. no external URLs or network APIs in attributes/CSS/JS
3. inline JavaScript syntax via `node --check` when Node is available
4. KaTeX bundled + balanced math delimiters
5. embedded image integrity (base64 decode + magic bytes)
6. visible-text numeric grounding against the Paper IR
7. size cap/warning + `papers.v1` bridge presence + no `allow-same-origin`

Compilation includes a grounding repair pass and a deterministic blueprint
fallback, ensuring a valid artifact even if a model response degrades. An
optional low-memory-gated Playwright check (`run_playwright_qa`) is available
but opt-in only.

## Background jobs & consolidation

- Ingestion and compilation run as real TaskEngine DAG actions
  (`paper_ingest`, `paper_compile`) with idempotent status/progress updates.
- `paper.consolidate.v1` (every 30 min when the scheduler is enabled) processes
  queued explainer telemetry into `papers.db` only: mastery updates, analogy
  clicked/flopped edges + schema-node promotion on clicked, misconceptions, and
  bi-temporal contradiction/scope edges. It never mutates global memories.

## Tests

```bash
# Paper backend suite (foundation, parsing, graph, calibration, analogies,
# compiler, QA, API)
apps/orchestrator/.venv/bin/python -m pytest \
  apps/orchestrator/tests/test_papers_*.py -q

# Frontend
npx vitest run src/lib/papers src/app/papers src/components/papers

# Production static export
NEXT_PUBLIC_CORE_URL= npm run build
```

## Known limits / future tiers

- Heavy local GPU OCR/VLM models are intentionally excluded from the CPU-only
  runtime; scanned pages fall back to the pinned multimodal model.
- PMC direct JATS fetch is not in the network allowlist; PMC inputs use OpenAlex
  metadata plus an allowlisted PDF mirror or the upload path.
- Chemical structure recognition is flagged `low_confidence: chem_structure`
  with the original crop preserved as the primary visual.
- Playwright QA is not installed by default; run it on demand when free RAM
  exceeds the configured threshold.
