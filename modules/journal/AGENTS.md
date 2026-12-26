# Self Journal — Agent Guide

Repository docs: [Architecture](../../docs/ARCHITECTURE.md) · [Patterns](../../docs/PATTERNS.md) · [Module guide](../../docs/MODULE_GUIDE.md) · [Module catalog](../../docs/MODULES.md).

## Read order

1. This file, then `modules/journal/README.md`, `DESIGN.md`, `PATTERNS.md`, and
   `modules/journal/module.toml` (owned paths, deps, UI metadata).
2. Backend `apps/orchestrator/app/modules/journal/` and
   `apps/orchestrator/tests/test_journal_*.py`; frontend
   `src/modules/journal/` + `src/app/journal/`; native plugin
   `src-tauri/plugins/tauri-plugin-journal/`.
3. `modules/journal/docs/self-journal-design.md` for product decisions and
   `docs/setup.md` for operator secrets/accounts. `docs/rollout.md` and
   `docs/self-journal-plan.md` are historical and contain older paths; verify
   against code before following commands.

## Ownership and dependencies

- Owned paths: backend `apps/orchestrator/app/modules/journal/`, tests
  `apps/orchestrator/tests/test_journal_*.py`, frontend
  `src/modules/journal/` + `src/app/journal/`, native
  `src-tauri/plugins/tauri-plugin-journal/`, deploy
  `deploy/potaeto-journal-{backup,offload}.{service,timer}`, docs `modules/journal/`.
- Declared backend deps (`module.toml`): `library`, `memory`. Import only via
  `from app.modules.<dep> import <public>` (`ticket_signer`,
  `local_media_response`, `MediaTicketError`, `MemoryTools`); no deep imports.
- Declared frontend deps: `movement`, `voice`; import only through their public
  entrypoints (`@/modules/voice`, `@/modules/movement`).
- Public backend surface is `app/modules/journal/__init__.py` (`__all__`).

## Common tasks

- **Endpoint/API:** edit `api.py` (`require_device` auth, scope by `ctx.user_id`),
  repo methods in `repo.py`, path safety in `storage.py`,
  `src/modules/journal/lib/api.ts` + `types.ts`, and tests.
- **Schema:** add `apps/orchestrator/app/modules/journal/migrations/NNNN_*.sql`
  (4-digit prefix, additive preferred); never edit baseline 0031/0032.
- **Recording/vault:** `lib/capture.ts`, `lib/vault.ts`, `lib/vault-native.ts`,
  `native/journal.ts`, and Kotlin plugin; preserve crash recovery, caps, hashes,
  and identical `JournalVault` behavior across both vaults.
- **Sync/retry:** `lib/uploader.ts` (HEAD/PUT/complete, backoff/breaker, re-pair,
  tombstones) and API ingest semantics.
- **Pipeline/summary/live helper:** `pipeline.py`, `summary.py`, `live.py`,
  `llm.py`, `media.py`; preserve failure recording, retry caps, delete race
  guards, crisis rules, dedicated model resolution, and gating parity.
- **Reminders:** update `reminders.py` and `lib/reminders.ts` together
  (copy/deep-link parity), seeding/sync in `runtime.py`/`api.py`, hashed ICS
  tokens, and tests.
- **Offload/backup/deletion:** `offload.py`, `backup.py`, repo tombstones,
  `deploy/` units; preserve verify-before-mark, explicit YouTube privacy,
  encrypted read-back backup, prune triggers, tombstone checks.
- **UI:** components in `src/modules/journal/components/`, thin routes in
  `src/app/journal/`; overlay wiring is manifest-driven/generated.

## Commands

```bash
python3 scripts/modules.py test journal
cd apps/orchestrator && .venv/bin/pytest tests/test_journal_api.py -q
cd apps/orchestrator && .venv/bin/pytest tests/test_journal_*.py -q
npx vitest run src/modules/journal src/app/journal
cd src-tauri && cargo check
python3 scripts/modules.py check
python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
```

Use module-scoped tests/checks above; avoid full-suite/formatter runs unless asked.

## Do not touch

Frozen baseline migrations in `apps/orchestrator/app/db/migrations/`, other
modules' code, `apps/orchestrator/app/main.py`, or generated files
(`src/lib/modules/catalog.generated.ts`,
`src/components/modules/ModuleOverlays.generated.tsx`, `docs/MODULES.md`).
Don't change vault caps, disk reserve, retry limits, or mirrored copy without
updating design/tests. Never commit secrets, hostnames, or personal data; follow
`docs/PII_POLICY.md` and use neutral placeholders.

## Definition of done

- Backend, frontend, and (when touched) native/deploy behavior stay consistent;
  focused tests and `python3 scripts/modules.py test journal` pass.
- `python3 scripts/modules.py check`, `python3 scripts/check_boundaries.py`, and
  `bash scripts/check-pii.sh` pass; these docs reflect contract/schema/API changes.
- Invariants hold: device-first capture, hash-verified ACK, backup-gated device
  clearing, crisis-safe memory handling, deletion propagation, no secret leaks.
