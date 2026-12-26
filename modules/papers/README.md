# Papers

Repository docs: [Architecture](../../docs/ARCHITECTURE.md) · [Patterns](../../docs/PATTERNS.md) · [Module guide](../../docs/MODULE_GUIDE.md) · [Module catalog](../../docs/MODULES.md).

Research paper ingestion, parsing, knowledge context graph, adaptive
calibration, interactive single-file explainers, mastery tracking, analogies,
and read-only/job agent tools.

## Owned surfaces

| Surface | Paths |
|---|---|
| Backend | `apps/orchestrator/app/modules/papers/` (router `/v1/papers`) |
| Backend tests | `apps/orchestrator/tests/test_papers_*.py` |
| Frontend | `src/modules/papers/`, `src/app/papers/` (routes `/papers`, `/papers/view?id=<id>&explainer=<id>`) |
| Docs | `modules/papers/` |

There is no native or deploy surface. Vendored browser libraries (KaTeX,
Chart.js, Dagre, Panzoom, Rough.js) live under
`apps/orchestrator/app/modules/papers/vendor/` with upstream licenses.

## Public APIs and types

### Backend (`app.modules.papers`)

`__init__.py` exports `PaperService`, `PaperSettings`, `PaperTools`, and
`PaperJobTools`. `module.py` configures paths/service at app creation, seeds
the scheduled `papers.consolidate.v1` job when `scheduler_enabled`, and mounts
the router. Tools are contributed only when `ModuleToolContext.paper_service`
exists:

- **Read-only chat tools:** `papers_search`, `papers_get_claim`,
  `papers_get_figure`, `papers_find_analogies`, `papers_get_insights`,
  `papers_get_mastery`. `PAPERS_INSTRUCTION` is injected into chat prompts only
  when `papers_search` is registered; chat replies may carry an allowlisted
  `paper_explainer` card.
- **Job-only tools** (only when `include_paper_jobs` is true; scheduler/TaskEngine
  never interactive): `paper_ingest`, `paper_compile`, `paper_consolidate`.

`PaperService` is the orchestration entrypoint (`service.py`); supporting
modules split storage (`storage.py`), settings/constants (`settings.py`),
registry repository (`repo.py`), signed media tokens (`tokens.py`), acquisition
(`acquire.py`), parsing (`parser_pdf.py`, `pdf_worker.py`, `parser_source.py`),
IR (`ir.py`), LLM client (`llm.py`), multimodal enrichment (`multimodal.py`),
equations/mastery/calibration/analogies/personal context, compiler/QA
(`compiler.py`, `qa.py`), and consolidation (`consolidate.py`).

### HTTP endpoints (`/v1/papers`)

Every route requires a paired device except `GET /media/{token}` (short-lived
HMAC token; foreign/missing papers are 404):

- Library/config/search: `GET /config`, `GET ""`, `POST ""`, `POST /upload`,
  `GET /search`, `GET /analogies`, `GET /mastery`
- Per paper: `GET /{paper_id}`, `DELETE /{paper_id}`, `GET /{paper_id}/ir`,
  `POST /{paper_id}/ingest/retry`
- Calibration: `GET /{paper_id}/calibration`,
  `POST /{paper_id}/calibration/{start,answer,override}`
- Explainers: `POST /{paper_id}/explainers` (202),
  `GET /{paper_id}/explainers`,
  `GET /{paper_id}/explainers/{explainer_id}/view-token`,
  `GET /{paper_id}/explainers/{explainer_id}/download-token`,
  `GET /{paper_id}/explainers/{explainer_id}/download` (optional
  `strip_personal=1`)
- Telemetry/insights/selection: `POST /{paper_id}/events`,
  `GET|POST /{paper_id}/insights`, `POST /{paper_id}/explain-selection`
- Media: `GET /media/{token}` (explainer HTML, public/stripped/direct download,
  or crop validated inside `<paper_id>/crops/`)

### Frontend (`src/modules/papers/`)

`lib/api.ts` exposes `PapersApi`/`PapersApiError` with normalizers for wire
shapes in `lib/types.ts`; `lib/bridge.ts` validates `papers.v1` `postMessage`
traffic. Components: `PaperList`, `PaperStatus`, `PapersNav`,
`CalibrationWizard` (`QuickOverridePanel`), `ExplainerViewer`; pages are thin
static-export entries under `src/app/papers/`.

## Key concepts

- **Ingestion:** paste an arXiv ID/URL, DOI, or PMC ID, or upload a born-digital
  PDF (default ≤25 MiB, ≤500 pages). Ingestion progresses
  `queued → acquiring → parsing → analyzing → needs_calibration` (or `failed`),
  then calibration/compile moves to `compiling → ready`.
- **Source-first parsing:** arXiv HTML5/LaTeXML or JATS XML supplies native
  text/equations while PDF supplies composited figure/table/equation crops;
  scans are detected and routed to multimodal OCR. Parsing runs in a bounded
  `nice`-lowered `pdf_worker.py` subprocess with caps/timeouts.
- **4-layer IR:** Layer 0 raw blocks/figures/tables/equations with provenance;
  Layer 1 grounded rhetorical claims/evidence/hypotheses/methods/limitations;
  Layer 2 structural abstraction (`SOLVENT`, depth ladder, mechanism summary,
  causal triples, failure modes, prerequisite concept DAG); Layer 3 personal
  overlay lives only in `papers.db`.
- **Calibration and mastery:** adaptive 3–6 card wizard (goal/depth contract,
  anchor domains, certainty-marked concept probes, counterfactual, prerequisite
  branching after high-confidence errors, optional Feynman check), quick
  depth-tier override, 6-stage mastery FSM with FSRS stability/difficulty.
- **Explainers:** compiler emits a single offline HTML artifact with strict CSP,
  inlined vendored assets, data-URI figures, deterministic fallback/repair, and
  an always-on fast QA gate; a public `strip_personal` variant is produced too.
- **Privacy boundary:** paper claims/insights never enter global memories unless
  the user explicitly confirms `save_to_memory: true`
  (`MemoryService.add(..., source="paper_explainer", user_confirmed=True)`).
  Self-Journal context is per-calibration opt-in, read-only, `private_user`, and
  excluded from Layers 0–2 and public downloads.

## Commands

```bash
python3 scripts/modules.py test papers
cd apps/orchestrator && .venv/bin/pytest tests/test_papers_*.py -q
cd apps/orchestrator && .venv/bin/pytest tests/test_papers_api.py -q
npx vitest run src/modules/papers src/app/papers
python3 scripts/modules.py check
python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
```

## Docs index

- [DESIGN.md](DESIGN.md) — architecture, data model, flows, invariants, config
- [PATTERNS.md](PATTERNS.md) — module implementation/security/testing patterns
- [AGENTS.md](AGENTS.md) — working guide for agents
- [docs/papers.md](docs/papers.md) — feature design spec (older paths/endpoint details; verify in code)

> Files under `docs/` are dated historical designs/specs/plans for this module; many retain pre-module paths (for example `app/...` or `src/lib/...`). Treat the current code, this README, and `DESIGN.md` as authoritative; use dated files for rationale, invariants, and rollout history.
