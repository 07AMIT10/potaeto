# Potaeto

Potaeto is a self-hosted, privacy-first personal AI agent: durable governed
memory, sandboxed tools with cryptographic approval, a persistent chat loop
with voice, a local research-paper pipeline, private journal / walk / wearable
archives, and hardware actuation — all running on hardware you own.

This repository is the public, modular source tree. It is organized so **one
person or agent can change one feature module without fighting another
module's code, tests, migrations, or navigation**.

---

## Architecture at a glance

Potaeto is a modular monolith: one FastAPI core, one static Next.js PWA, Tauri
native plugins, a Wear OS node app, and Arduino firmware — composed from
vertical feature **modules** through declarative catalogs.

```
+---------------------------+        +------------------------------------+
| Next.js static PWA        | HTTP   | FastAPI core (kernel + modules)    |
| shell + platform + modules|<------>| auto-wired module descriptors      |
+---------------------------+ SSE/WS | + Telegram bot (optional)          |
                                     +------------------+-----------------+
                    +-----------------+                 |                +-------------------+
                    |                                                        |
                    v                                                        v
     +--------------------------------------+              +----------------------------------+
     | SQLite WAL stores                    |              | Native / device surfaces         |
     | app DB (+ per-module migrations),    |<-------------| Tauri plugins, Wear OS app,      |
     | telemetry.db, host.db, papers.db     |  read-only   | Arduino firmware                 |
     +--------------------------------------+  MCP process +----------------------------------+
```

- **Backend** (`apps/orchestrator/app/`): a small kernel (agent runtime,
  providers, SQLite, auth, scheduler, tool registry) plus vertical feature
  modules in `apps/orchestrator/app/modules/<id>/`. `main.py` never names a
  feature module: descriptors are discovered and wired automatically.
- **Frontend** (`src/`): the Next.js app shell composes platform libraries
  (`src/lib/*`, providers) and feature slices (`src/modules/<id>/`). Home
  navigation, tiles, and global overlays are generated from module manifests.
- **Native**: Tauri plugins in `src-tauri/plugins/` (journal, movement,
  audiobook), the Wear OS app in `apps/wear/`, and robot firmware in
  `firmware/` belong to their owning modules.
- **Module catalog** (`modules/<id>/`): one folder per module with a
  `module.toml` manifest plus `README.md`, `DESIGN.md`, `PATTERNS.md`, and
  `AGENTS.md`. Start at **[docs/MODULES.md](docs/MODULES.md)** or
  **[modules/](modules/)**.

### Feature modules

| Module | What it owns | Docs |
|---|---|---|
| `telemetry` | Sensor/host telemetry stores, rollups, retention | [modules/telemetry](modules/telemetry/README.md) |
| `memory` | Governed durable memory, retrieval, graph, briefings | [modules/memory](modules/memory/README.md) |
| `voice` | TTS/STT engines, streaming/duplex voice, voice auth | [modules/voice](modules/voice/README.md) |
| `notes` | Quick/voice notes + tools | [modules/notes](modules/notes/README.md) |
| `library` | Audiobooks, streaming/playback, Kindle reading sync | [modules/library](modules/library/README.md) |
| `polestar` | Goals, milestones, progress check-ins | [modules/polestar](modules/polestar/README.md) |
| `journal` | Private device-first Self Journal, transcription, backup/offload | [modules/journal](modules/journal/README.md) |
| `papers` | Paper ingestion, knowledge context, explainer pipeline | [modules/papers](modules/papers/README.md) |
| `wearables` | Wear OS edge-node sessions, uploads, config/commands, dashboard | [modules/wearables](modules/wearables/README.md) |
| `hardware` | Robot USB/BLE bridges, LED/sensor protocol, vision capture | [modules/hardware](modules/hardware/README.md) |
| `movement` | Private walk archive, GPX/TCX import, metrics, maps | [modules/movement](modules/movement/README.md) |
| `patterns` | Telemetry pattern detection, awareness episodes, notifications | [modules/patterns](modules/patterns/README.md) |
| `mcp` | Read-only Context MCP server over stdio/HTTP | [modules/mcp](modules/mcp/README.md) |

Dependency rules, module anatomy, and lifecycle are documented in
**[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**; reusable implementation
patterns are in **[docs/PATTERNS.md](docs/PATTERNS.md)**; foundational kernel
designs are indexed in **[docs/design/README.md](docs/design/README.md)** and
operator runbooks in **[docs/runbooks/README.md](docs/runbooks/README.md)**
(including `renderer-memory-protocol.md` and `packaging.md`).

---

## Quickstart

**Prerequisites:** Python ≥ 3.11 with [uv](https://docs.astral.sh/uv/), Node.js
≥ 20, and optionally Bubblewrap (`bwrap`) plus a Linux host for hardware.

Copy `.env.example` to `.env` and adjust only what you need. For local HTTP
development also set `POTAETO_COOKIE_SECURE=0` in `.env` (production keeps the
default `1`).

```bash
# 1. Backend (FastAPI core, dev port 8000)
cd apps/orchestrator
uv sync --extra dev
uv run python -m uvicorn app.main:app --host 127.0.0.1 --port 8000

# 2. Frontend (Next.js PWA) — in another terminal from the repo root
printf 'NEXT_PUBLIC_CORE_URL=http://localhost:8000\n' > .env.local
npm ci
npm run dev        # http://localhost:3000
```

Production uses the same-origin layout: the core listens on loopback `:8010`
behind Caddy, the static export (`npm run build` → `out/`) is served by Caddy,
and `NEXT_PUBLIC_CORE_URL` must stay empty at build time (Next inlines it).
The read-only Context MCP server (`modules/mcp`) is a separate process that
reads the SQLite stores directly and is not mounted in the core.

### Verify your checkout

```bash
# Module catalog + generated files + boundary rules
python3 scripts/modules.py check
python3 scripts/check_boundaries.py

# Backend suite
(cd apps/orchestrator && uv run --extra dev pytest -q)

# Frontend typecheck + tests + production export
npm ci
npx tsc --noEmit
npm test
npm run build

# PII / secret policy (required before committing)
bash scripts/check-pii.sh
```

Run one module's tests without touching the rest:

```bash
python3 scripts/modules.py test journal
python3 scripts/modules.py test wearables --backend
python3 scripts/modules.py list
```

Scripts under `scripts/` that import the app (`host-sample.py`,
`backfill-telemetry.py`, `mcp_bench.py`) must run with the orchestrator
environment: use `apps/orchestrator/.venv/bin/python scripts/<name>.py` or
`(cd apps/orchestrator && uv run --extra dev python ../../scripts/<name>.py)`.

---

## Working in this repo

- **Humans:** start with [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md) and the
  module's `README.md` / `DESIGN.md` / `PATTERNS.md`.
- **AI agents:** read [AGENTS.md](AGENTS.md) first, then the owning module's
  `AGENTS.md`. Do not edit another module's paths without declaring the
  dependency in `modules/<id>/module.toml`.
- **Adding a module:** follow [docs/MODULE_GUIDE.md](docs/MODULE_GUIDE.md);
  the catalog, registries, nav, and boundary checks pick it up automatically.
- **Historical context:** dated module-specific design specs/plans live under
  `modules/<id>/docs/`; foundational cross-module designs are in `docs/design/`;
  earlier multi-module release/QA history is archived under `docs/archive/`.

---

## Privacy and open-source safety

Potaeto is built to be safe to publish. Never commit real names, personal
emails, private IPs/hostnames, home paths, personal hardware identifiers,
account/tunnel IDs, API keys, tokens, or content copied from a private context
store. Use the neutral placeholders in [docs/PII_POLICY.md](docs/PII_POLICY.md)
and run `bash scripts/check-pii.sh` before every commit. CI enforces the same
screen.

The private working repository and personal agent-memory store are not part of
this repository and must never be mirrored into it.

---

## License

MIT — see [LICENSE](LICENSE).
