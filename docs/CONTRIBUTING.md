# Contributing to Potaeto

Thanks for helping build Potaeto. This repository is the public, modular source
tree; a separate private repository is used for personal deployment data and
must never be copied here.

## 1. Orientation

1. Read [README.md](../README.md), [ARCHITECTURE.md](ARCHITECTURE.md), and
   [PATTERNS.md](PATTERNS.md).
2. Find the owning module in [MODULES.md](MODULES.md) and read its
   `modules/<id>/README.md`, `DESIGN.md`, and `AGENTS.md`.
3. Work in a feature branch or worktree; keep changes scoped to that module's
   declared paths.

## 2. Local setup

```bash
# Backend
cd apps/orchestrator
uv sync --extra dev

# Frontend
cd ../..
npm ci
```

Copy `.env.example` to `.env` only if you need local overrides (never commit
`.env` or any real credential).

## 3. The module-scoped dev loop

```bash
python3 scripts/modules.py list
python3 scripts/modules.py test journal               # backend + frontend tests
python3 scripts/modules.py test wearables --backend
python3 scripts/modules.py validate
python3 scripts/check_boundaries.py
python3 scripts/modules.py generate                   # after manifest [ui]/docs changes
python3 scripts/modules.py check                      # validate + generated drift
```

Before opening a PR, run the full gates:

```bash
bash scripts/check-pii.sh
(cd apps/orchestrator && uv run --extra dev pytest -q)
npx tsc --noEmit
npm test
npm run build
node scripts/check-static-export.mjs
```

Hardware/native checks when relevant: `cargo check` in `src-tauri/`,
`./gradlew :app:testDebugUnitTest` in `apps/wear/`, firmware tests under
`firmware/` (see module docs).

## 4. Change rules

* **One capability, one module.** Add feature code, migrations, tests, and docs
  inside the owning module. Use [MODULE_GUIDE.md](MODULE_GUIDE.md) for a new
  module. Do not add entries to `app/main.py`, `agent/factory.py`, home-nav
  arrays, or migration counters.
* **Declare dependencies.** Backend: `depends_on` + public `__all__` import.
  Frontend: `frontend_depends_on` + `frontend_public` barrel. Cycles are
  rejected by tooling.
* **Preserve data.** Never edit an applied migration; add a module migration.
  Avoid cross-module SQL; call the owning module's public service.
* **Keep tools safe.** New tools go through `ToolRegistry`; approval-gated or
  archive-sensitive tools respect the opt-in flags described in
  [PATTERNS.md](PATTERNS.md).
* **Update docs with code.** Manifest paths/deps, module `README.md` /
  `DESIGN.md` / `PATTERNS.md`, and any relevant `docs/` note. Add an ADR under
  `docs/design/` for architecture-level decisions.
* **Tests are part of the change.** Add regression tests near the module
  (backend `tests/test_<module>_*.py`, frontend co-located `*.test.ts(x)`).
  Fix flaky tests instead of adding sleeps.

## 5. Public repository and PII rules

Every commit, branch, issue, and pull request is public. Before committing:

* Run `bash scripts/check-pii.sh` (enable the pre-commit hook once with
  `git config core.hooksPath .githooks`).
* Use neutral placeholders per [PII_POLICY.md](PII_POLICY.md): real names,
  emails, private IPs, personal hostnames/domains, home paths, exact personal
  hardware identifiers/serials/MACs, account/tunnel IDs, tokens, keys, and
  copied private-context content are forbidden.
* Set commit identity to a GitHub noreply address:
  `git config user.email "<id>+<username>@users.noreply.github.com"`.
* If you spot PII in existing history, do not rewrite shared history yourself;
  report it to maintainers.

## 6. Pull request checklist

- [ ] Scoped to the owning module(s); dependencies declared in manifests.
- [ ] Catalog regenerated (`python3 scripts/modules.py generate`).
- [ ] `python3 scripts/modules.py check` and `scripts/check_boundaries.py` pass.
- [ ] Module tests + full backend/frontend checks pass.
- [ ] Docs updated; migration (if any) is additive and module-owned.
- [ ] PII scan clean; commit author/committer use noreply identity.
- [ ] PR description lists modules, surfaces, migrations, and verification
      commands/results.

## 7. Code style

* Python: type hints, `from __future__ import annotations`, docstrings on
  non-obvious helpers, `ruff`/`mypy` friendly; keep kernel/module public APIs
  documented in `__init__.py` and module README.
* TypeScript/React: strict TypeScript; Next.js 16 App Router conventions
  (consult `node_modules/next/dist/docs/` when changing framework-level code);
  co-locate tests; no `any` leaks into public types.
* Comments explain invariants and why (especially safety/privacy constraints),
  not restatements of code.

## Known pre-existing debt

- `npm run lint` currently reports pre-existing errors in vendored browser
  bundles (`apps/orchestrator/app/modules/papers/vendor/`) and several React
  Compiler/hook warnings in older chat/movement code. CI gates on
  `tsc --noEmit`, `npm test`, and the static export build; treat lint findings
  in files you touch as yours to avoid adding new ones.
- Remote-source audiobook playback needs the `httpx.AsyncClient` wiring noted
  under `modules/library/DESIGN.md` → Known limitations.
