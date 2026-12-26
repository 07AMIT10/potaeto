<!-- BEGIN:nextjs-agent-rules -->

## This is NOT the Next.js you know

This version has breaking changes — APIs, conventions, and file structure may all differ from your training data. Read the relevant guide in `node_modules/next/dist/docs/` (resolved from this file's directory; in monorepos the `next` package may not be visible from the repo root) before writing any code. Heed deprecation notices.

This block is written and re-added by `next dev` — verify at `node_modules/next/dist/server/lib/generate-agent-files.js`. Removing it from a diff only re-creates the uncommitted change; committing it with your work keeps the tree clean.

<!-- END:nextjs-agent-rules -->

# Potaeto — Agent Guide

You are working in a public, modular monorepo. Read this file before touching
code; then read the owning module's `AGENTS.md`.

## Read order

1. This file.
2. [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — layers, module contract, lifecycle.
3. [docs/PATTERNS.md](docs/PATTERNS.md) — reusable designs (tools, approvals, migrations, media tickets, ...).
4. [docs/design/README.md](docs/design/README.md) and [docs/runbooks/README.md](docs/runbooks/README.md) — foundational designs and operator runbooks.
5. [docs/MODULES.md](docs/MODULES.md) or `python3 scripts/modules.py list` — pick the owning module.
6. `modules/<id>/AGENTS.md`, then `README.md`, `DESIGN.md`, `PATTERNS.md`.

## Where things live

| Area | Path |
|---|---|
| Module catalog + docs | `modules/<id>/module.toml`, `README.md`, `DESIGN.md`, `PATTERNS.md`, `AGENTS.md`, `docs/` |
| Backend kernel + modules | `apps/orchestrator/app/` (kernel) and `apps/orchestrator/app/modules/<id>/` |
| Backend tests | `apps/orchestrator/tests/` (module manifest maps test globs) |
| Frontend shell + platform | `src/app/`, `src/lib/*`, `src/components/*` |
| Frontend module slices | `src/modules/<id>/` (+ its routes under `src/app/<route>/`) |
| Native plugins / devices | `src-tauri/plugins/`, `apps/wear/`, `firmware/` |
| Deployment units | `deploy/` |
| Tooling / CI | `scripts/`, `.github/workflows/`, `architecture.toml` |

## Non-negotiable rules

1. **Respect module boundaries.** Work inside one module's declared paths.
   `python3 scripts/check_boundaries.py` enforces imports:
   - backend modules may import the kernel, themselves, and declared
     `depends_on` modules **only through `app.modules.<dep>` public API**
     (`__init__.py` `__all__`);
   - the kernel may import modules only through the same public root;
   - frontend modules may import platform and declared `frontend_depends_on`
     modules through their `frontend_public` entry (normally `index.ts`);
   - shell code (`src/app`, chat/tasks UI) may compose modules for the app.
2. **No hub-file edits for feature wiring.** Do not add a feature to
   `app/main.py`, `agent/factory.py`, `src/app/page.tsx`, or
   `src/app/layout.tsx`. Register routers/tools/middleware/lifecycle in
   `app/modules/<id>/module.py`; add UI metadata/overlays in
   `modules/<id>/module.toml` and run `python3 scripts/modules.py generate`.
   Shared agent prompt instructions currently live in `app/agent/prompts.py`
   (keyed by tool name); changing prompt text for a module is a coordinated
   `prompts.py` edit, not part of the descriptor hook today.
3. **Migrations are module-owned.** Baseline `0001`–`0034` live in
   `apps/orchestrator/app/db/migrations/`; every new table/column goes in
   `apps/orchestrator/app/modules/<id>/migrations/NNNN_*.sql` (tracked per
   module in `module_migrations`). Never edit an already-applied migration;
   never reuse a version within a module.
4. **Tools are contributed, not hard-coded.** A module implements
   `MODULE.tools(ctx)` and respects opt-in flags. Movement/wearables/journal/
   papers safe-search tools stay interactive-only unless explicitly job-scoped
   (silent-archive doctrine).
5. **Docs are part of the change.** Update the module's `README.md` (API /
   surfaces), `DESIGN.md` (when behavior/architecture changes), and any
   `docs/` design note. Keep `modules/<id>/module.toml` accurate.
6. **Public-repo privacy is mandatory.** Run `bash scripts/check-pii.sh`
   (or `git config core.hooksPath .githooks` once) before committing. Never
   copy real names, emails, private IPs/hostnames, home paths, personal
   hardware identifiers, tokens, or `agent-memory` content into files, commits,
   PRs, or issues. Use placeholders from `docs/PII_POLICY.md`.
7. **Use a GitHub noreply identity** for commits. Do not rewrite shared
   history to hide a leak; report it first.

## Dev loop

```bash
python3 scripts/modules.py validate
python3 scripts/modules.py test <module-id>
python3 scripts/check_boundaries.py
python3 scripts/modules.py check        # catalog + generated registry/docs drift
# full suites before review:
(cd apps/orchestrator && uv run --extra dev pytest -q)
npx tsc --noEmit && npm test && npm run build
bash scripts/check-pii.sh
```

## PII / privacy rule (from AGENTS.md)

This repository must remain safe to publish. See
[`docs/PII_POLICY.md`](docs/PII_POLICY.md). The private `agent-memory` store is
the sole exception and must never be copied here.
