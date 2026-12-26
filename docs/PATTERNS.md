# Potaeto Patterns

This is the shared vocabulary of designs used across modules. Each module's
`PATTERNS.md` lists what is specific to it; the patterns here are how the
repository stays modular, safe, and predictable.

## 1. Declarative module descriptor

**Use when:** adding any backend capability.

A module exposes `MODULE: PotaetoModule` in `module.py` with its id, title,
order, `depends_on`, routers, tool contributor, middleware, and lifecycle
hooks. `discover_modules()` imports descriptors and wires everything; there is
no registry list in `main.py`. Conditional routes (e.g. library/reading behind
feature flags) are returned by a callable `routers` hook.

**Rule:** never edit `app/main.py` or `agent/factory.py` to register a feature.
Adding a module adds `app/modules/<id>/`, `modules/<id>/` (manifest + four
docs), and optionally `src/modules/<id>/` + its thin routes; UI metadata goes
in `module.toml` and generated files. Shared prompt instructions in
`app/agent/prompts.py` are the documented exception (coordinate there).

## 2. Public API roots and declared dependencies

**Use when:** module A needs data or behavior from module B.

1. Add `B` to `depends_on` in A's descriptor and `module.toml`.
2. Export only the stable symbols from `B/__init__.py` and list them in
   `__all__`.
3. Import in A with `from app.modules.b import Symbol`; never reach into
   `B`'s internal modules or repositories.

The same rule applies to the kernel (which may consume module public roots but
never deep internals). `scripts/check_boundaries.py` rejects violations. If a
dependency would be cyclic, move the shared contract into the kernel or invert
the call via an event/hook instead.

## 3. Contributed tools with opt-in flags

**Use when:** a module exposes capabilities to the agent.

Implement `MODULE.tools(ctx: ModuleToolContext) -> Mapping[str, callable]`. The
kernel merges contributions, rejects duplicate names, and applies the profile
allowlist. Modules inspect context flags instead of the kernel knowing about
them:

* interactive-only reads (`include_movement`, `include_wearables`);
* job-only internals (`include_wearables_jobs`, `include_journal_jobs`,
  `include_paper_jobs`);
* opt-in awareness tools when telemetry paths are supplied (`patterns`).

**Silent-archive doctrine:** private archive reads (movement/wearables) are
advertised only to interactive chat/Telegram turns. Background jobs get only
the narrow internal tools they need, if any.

Risky tools register through `ToolRegistry` with approval hashing:
`sha256(f"{tool_name}:{canonical_json_args}")` → one-time, expiring approval
resolved via Web UI or Telegram. Sandboxed shell execution reports its actual containment
level (`bwrap` / `setpriv` / `none`).

## 4. Module-owned, namespaced migrations

**Use when:** adding tables, columns, or indexes.

* Baseline schema `0001`–`0034` is frozen in `app/db/migrations/`.
* New SQL goes in `app/modules/<id>/migrations/NNNN_description.sql`.
* `run_migrations()` applies baseline first, then module migrations in
  `(module, version)` order, recording each in `module_migrations` inside the
  same transaction. Re-running is a no-op; duplicate versions in one module
  fail validation and discovery.

**Why:** two modules can add `0001_*`/`0002_*` concurrently without colliding,
and module internals remain free to evolve without renumbering a global chain.
Module migrations are applied in alphabetical module order, so they must be
self-contained: do not reference another module's tables/columns or add
cross-module foreign keys (store IDs as plain values and use public service
calls). Never edit an applied migration; add a new version.

## 5. Single-writer SQLite + read-only sidecars

**Use when:** touching persistence or reporting.

* Core DB connections are `LockedConnection` (WAL, `synchronous=FULL`,
  `foreign_keys=ON`, reentrant process-wide lock) because one shared
  `sqlite3.Connection` is used across FastAPI threads and async workers.
* Long analytical reads open a separate read-only connection
  (`connect_readonly_db` / telemetry `connect_*_readonly`) so they neither
  block the writer nor mutate state.
* Telemetry uses a single batched writer thread (`TelemetryWriter`) and
  separate `telemetry.db` / `host.db` stores with rollups + retention pruning.
  Maintenance is independent of the cron switch; in-memory cores skip
  background maintenance and use scratch paths.

## 6. Fail-closed flags and kill switches

**Use when:** adding an optional or risky surface.

* Feature settings derive from environment via typed helpers (e.g.
  `library_settings()`, `reading_settings()`); routers/tools/workers mount only
  when enabled.
* Kill switches disable behavior without data loss: awareness off removes
  pattern tools and disables seeded jobs; wearables daily off disables its
  seeded job; `scheduler_enabled` off skips the kernel job runner, task poller,
  Telegram bot, and cron-seeded job wiring. Module maintenance loops that are
  part of storage lifecycle still run when their stores are durable (telemetry
  writer/maintenance, pattern episode pruning, wearables audio drain, one-shot
  memory indexer); in-memory test cores skip background work.
* Endpoints are authenticated by default (`require_device` / auth
  dependencies). Explicitly public routes are `/v1/live` and `/v1/health`
  (liveness/health by design); pairing/calendar bootstrap routes use one-time
  or capability tokens. **Known exception:** several local-network hardware
  LED/robot/status/live-alert routes and the voice worker's CORS policy are
  pre-existing residual hardening items; keep the core on a trusted network or
  behind an authenticated proxy (see `docs/design/residual-hardening.md` and
  `modules/hardware/DESIGN.md`). Media/HLS/paper routes use scoped HMAC tickets
  rather than device bearer headers.

## 7. Device-scoped identity and honest not-found

**Use when:** handling per-user or per-device resources.

Device pairing exchanges a one-time code for a bearer token; requests resolve
to an `AuthContext` with `user_id`/`device_id`. Every read/write is scoped to
that user, and a resource owned by another user returns **404** (never 403, so
existence is not disclosed). Email/calendar links use revocable, hashed
capability tokens.

Media endpoints that browser elements cannot call with an Authorization header
(`<audio>`, `<img>`, `<video>`, HLS segments) use short-lived HMAC-signed
tickets bound to user, device, asset/kind, and expiry (`MediaTicketSigner` /
`ticket_signer` in the library module).

## 8. Bounded inputs and SSRF-safe networking

* Every upload/body path has an explicit byte cap; JSON bodies use small caps
  (wearables middleware rejects >1 MiB JSON with 413 before handlers).
  Streaming uploads hash content and verify before committing.
* User/remote-media controlled URLs go through SSRF validation (block
  loopback/private/link-local/metadata, revalidate redirects, bounded
  size/time). Curated upstream API clients (e.g. LibriVox, OpenAlex/Crossref)
  call fixed configured hosts directly with bounded responses/timeouts; never
  treat those direct clients as a substitute for validating user-supplied URLs.
* External sidecars (Lens MCP, TTS/STT workers, ffmpeg/whisper) are invoked
  with bounded arguments and no shell interpolation.

## 9. Frontend platform / shell / module layering

**Use when:** adding UI.

* Platform (`src/lib/core`, `auth`, `storage`, `native`, `workflow`, ...) is
  generic; modules import it freely.
* Shell (`src/app` non-module routes, chat/task workspace UI) composes modules.
* A module's UI lives under `src/modules/<id>/` (components, lib, native
  bridges). Its route pages stay under `src/app/<route>/` and are claimed by
  its manifest.
* Cross-module UI dependencies are declared (`frontend_depends_on`) and go
  through the dependency's `index.ts` listed in `frontend_public`.
* Shared wire/DTO contracts that multiple modules need live in
  `src/lib/core/types.ts` (e.g. chat `MovementCard`/`PaperExplainerCard`), with
  module `types.ts` re-exporting them.
* Home tiles/nav and layout overlays are generated from `module.toml`; do not
  edit generated files or hand-wire layout components.

## 10. Offline-first PWA client

* The Next.js app exports statically (`output: 'export'`); production builds
  keep `NEXT_PUBLIC_CORE_URL` empty so the client talks same-origin `/v1/*`
  through Caddy. Local dev may point at `http://localhost:8010`.
* IndexedDB cache + sync outbox (`src/lib/core/{db,sync,client}`) with
  idempotency keys and conflict surfacing; `CoreProvider` owns server URL,
  token, boot, and sync state.
* Native features are wrapped in `src/lib/native/*` and module `native/`
  bridges so web builds degrade cleanly when Tauri commands are unavailable.
* Next.js 16 has breaking changes: check `node_modules/next/dist/docs/` before
  changing framework-level code (see root `AGENTS.md`).

## 11. Docs-as-contract and generated truth

**Use when:** finish any change.

* `modules/<id>/module.toml` is the single source for ownership, deps, UI
  metadata, test globs, and public frontend entries.
* `README.md` (how to use/extend), `DESIGN.md` (behavior/schema/invariants),
  `PATTERNS.md` (module-specific patterns), `AGENTS.md` (working rules) are
  required and validated.
* `scripts/modules.py generate` writes the TS catalog, overlays, and
  `docs/MODULES.md`; CI fails on drift (`modules.py check`).
* Dated design specs and plans live in the owning module's `docs/`; historical
  multi-module release plans are in `docs/archive/`.

## 12. Test and review patterns

* Backend: pytest fixtures build in-memory DBs (`conftest.py`); API contract
  tests use `TestClient`; module system + migration namespacing are tested in
  `tests/test_module_system.py`; architecture boundaries in
  `scripts/check_boundaries.py` + CI.
* Frontend: Vitest + Testing Library co-located with components/lib; avoid
  timing races (observed in async plan-route tests) by waiting on UI state,
  not fixed delays.
* Run module-scoped first (`modules.py test <id>`), then full backend/frontend
  suites, then catalog/boundary/PII checks.
* Public-repo hygiene: `check_pii.py` rejects emails, home paths, private
  IPs, secret patterns, and denylist terms; the private denylist is loaded
  from `~/.config/potaeto-pii-denylist.txt` or `.pii-denylist` (never commit
  either). See `docs/PII_POLICY.md`.
