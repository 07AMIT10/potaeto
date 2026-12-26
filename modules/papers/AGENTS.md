# Papers — Agent Guide

Repository docs: [Architecture](../../docs/ARCHITECTURE.md) · [Patterns](../../docs/PATTERNS.md) · [Module guide](../../docs/MODULE_GUIDE.md) · [Module catalog](../../docs/MODULES.md).

## Read order

1. This file, then `modules/papers/README.md`, `DESIGN.md`, `PATTERNS.md`.
2. `modules/papers/module.toml` for owned paths and dependencies.
3. Backend `apps/orchestrator/app/modules/papers/` and
   `apps/orchestrator/tests/test_papers_*.py`; frontend `src/modules/papers/` +
   `src/app/papers/`.
4. `modules/papers/docs/papers.md` for the feature design (some paths, commands,
   and endpoint lists predate the move to `app/modules/papers`; verify in code).

## Ownership and dependencies

- Owned paths: backend `apps/orchestrator/app/modules/papers/`, tests
  `apps/orchestrator/tests/test_papers_*.py`, frontend `src/modules/papers/` +
  `src/app/papers/`, docs `modules/papers/`.
- Declared backend deps (`module.toml`): `memory`. Import it only through
  `from app.modules.memory import <public>` (e.g. `MemoryService`). Do not
  deep-import other modules or edit their internals.
- Declared frontend deps: none (`frontend_depends_on = []`); use platform code
  (`@/lib/*`) only.
- Public backend surface is `app/modules/papers/__init__.py` (`PaperService`,
  `PaperSettings`, `PaperTools`, `PaperJobTools`). Kernel integration must use
  that public root (tools, `paper_service` context, `PAPERS_INSTRUCTION` gating
  in `app/agent/prompts.py`).

## Common tasks

- **Endpoint/API:** edit `api.py` (auth via `require_device`, scope by
  `ctx.user_id`, errors in `_paper_errors`), orchestration in `service.py`,
  update `src/modules/papers/lib/api.ts` + `types.ts`, add tests in
  `test_papers_api.py` (and frontend tests).
- **Acquisition/parsing:** `acquire.py` (identifiers, allowlisted fetches,
  upload validation), `parser_pdf.py`/`pdf_worker.py` (bounded subprocess),
  `parser_source.py` (HTML/JATS/merge), `ir.py` (normalize/grounding). Keep caps
  in `PaperLimits`/`settings.py` and test fixtures offline.
- **Enrichment/compiler/QA:** `multimodal.py`, `compiler.py`, `qa.py`; preserve
  prompt versions/cache keys, deterministic fallbacks, sanitization, offline
  CSP artifacts, sandbox/bridge invariants, and personal/public variant parity.
- **Calibration/mastery/analogies/graph:** `calibration.py`, `mastery.py`,
  `analogies.py`, `personal_context.py`, `graph.py`, `consolidate.py`; scope
  reads/writes by `user_id`, keep Layer 3 `private_user`, never write memories
  from consolidation.
- **Sidecar schema:** update `graph.ensure_schema` idempotently or add
  compatibility for older DBs; core `papers` changes require
  `apps/orchestrator/app/modules/papers/migrations/NNNN_*.sql`.
- **Frontend:** `components/` and `lib/{api,types,bridge}.ts`; keep normalizers
  tolerant and view-page polling/retry/compile states tested.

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

Run module-scoped tests and checks above; do not run the full suite or
formatters unless the task asks.

## Do not touch

Frozen baseline migration `0033_papers.sql`, other modules' code,
`apps/orchestrator/app/main.py`, generated catalog/overlay files, or vendored
assets/licenses without reason. Don't change model pinning/fallback behavior,
sandbox/CSP/security checks, cache keys, or the memory boundary without updating
design/tests. Never commit secrets, real paper/user data, hostnames, or private
paths; use neutral placeholders and follow `docs/PII_POLICY.md`.

## Definition of done

- Backend and frontend contracts stay consistent (routes, normalizers, types,
  tool outputs); focused tests and `python3 scripts/modules.py test papers` pass.
- `python3 scripts/modules.py check`, `python3 scripts/check_boundaries.py`, and
  `bash scripts/check-pii.sh` pass; docs here reflect schema/API/flag changes.
- Invariants hold: pinned model resolution, source-first grounded IR, offline
  sandboxed artifacts, `private_user` personal context, explicit-only memory
  writes.
