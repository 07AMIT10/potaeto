# ADR 0001: Modular monorepo with a declarative module catalog

- **Status:** Accepted
- **Date:** 2026-12-26

## Context

Potaeto had grown as a single FastAPI app plus a Next.js PWA, Tauri plugins,
Wear OS app, and firmware. Feature code already lived in feature-named
folders, but independent contributors or agents still collided in shared
places:

* `app/main.py` mounted every router, created module resources, and ran
  module-specific startup/shutdown blocks (job seeding, workers, bridges,
  cleanup).
* `app/agent/factory.py` hard-coded every module's tool conditionals.
* `app/db/migrations/` was one global numeric chain (`0001`–`0034`); parallel
  feature work competed for the next number.
* `src/app/page.tsx` and `layout.tsx` hard-coded feature navigation, tiles, and
  overlays; frontend platform types imported feature types.
* Design docs were dated plans scattered under `docs/superpowers/`, hard to
  map to the owning module.
* Dependencies between feature slices were implicit direct imports into
  internals; nothing prevented cycles or boundary erosion.

The repository also serves as the **public face** of a private project, so
agents building on top need an accurate map of designs and patterns without
access to private history.

## Options considered

1. **Leave the monolith, add docs only.** Low risk, but does not remove shared
   hub files, migration-number contention, or implicit coupling.
2. **Split into microservices / package-per-module workspaces now.** Strong
   isolation, but large tooling/packaging overhead (uv workspace, npm
   workspaces, separate deploy units) and shared SQLite/session semantics make
   it premature for a single-host self-hosted agent.
3. **Micro-frontends.** Unnecessary for a single static PWA; adds runtime
   composition complexity.
4. **Modular monolith with explicit descriptors + manifest catalog + enforced
   boundaries (chosen).** Keep one deployable core/PWA, physically consolidate
   backend and frontend feature slices, auto-discover wiring, declare module
   metadata/dependencies in manifests, generate navigation/docs, namespace
   migrations per module, and enforce boundaries in CI.

## Decision

* Backend feature modules move to `apps/orchestrator/app/modules/<id>/` and
  expose a `PotaetoModule` descriptor; `discover_modules()` wires routers,
  middleware, tools, configure/startup/shutdown hooks, and DB migrations.
* Module migrations use per-module `(module, version)` ledgers under
  `app/modules/<id>/migrations/`; baseline `0001`–`0034` remains frozen history.
* Frontend feature slices move to `src/modules/<id>/`; routes stay thin under
  `src/app/` and are claimed by manifests. Platform/shell/module layers are
  explicit in `architecture.toml`; cross-module imports go through declared
  public barrels.
* The catalog lives in `modules/<id>/module.toml` plus required module docs
  (`README`, `DESIGN`, `PATTERNS`, `AGENTS`). `scripts/modules.py` validates
  parity with descriptors, runs module-scoped tests, and generates the
  frontend catalog, overlay registry, and `docs/MODULES.md`.
* `scripts/check_boundaries.py` enforces backend and frontend import rules in
  CI; kernel may consume only module public roots.
* Kernel (agent runtime, providers, scheduler, jobs/workflows/tasks, auth,
  sync, DB, core routers) stays in `apps/orchestrator/app/`. Chat/tasks UI is
  shell; shared UI libraries are platform.

## Consequences

**Positive**

* Adding or changing a module touches only its own slice, manifest, docs, and
  tests; no shared registry edits, no migration number races.
* Agents can orient from one manifest + four docs and run a single module's
  tests; patterns and designs are discoverable and generated index prevents
  drift.
* Module extraction later is a matter of replacing a public entrypoint with an
  adapter; dependents already use only that surface.

**Costs / trade-offs**

* One-time large file move and import rewrite (validated by full test suites).
* Kernel files that legitimately consume module public APIs (e.g. agent
  context reading memory/wearables/patterns) remain explicit root imports, so
  some kernel-to-module edges exist; they are restricted to public APIs and
  documented.
* Duplicate metadata (descriptor vs manifest) is intentional: runtime stays
  dependency-free; `modules.py validate` rejects drift.
* Frontend route files remain under `src/app/` due to Next.js conventions;
  manifests claim them so boundaries still apply.

## Follow-ups

* Add module-scoped CI sharding or change detection if full suites grow.
* Promote a module to its own package/service only when scaling, deployment
  cadence, or dependency weight justifies it (see ARCHITECTURE §9).
