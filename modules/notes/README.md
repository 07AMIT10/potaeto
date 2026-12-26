# Notes

User-facing notes: verbatim capture with a draft/confirmed/archived lifecycle,
optional anchors (goals, books, audio, days), tags, search, and agent tools.
Notes are the user's artifact, separate from agent memory.

## Owned surfaces

| Surface | Paths |
|---|---|
| Backend | `apps/orchestrator/app/modules/notes/` (`api.py`, `repo.py`, `tools.py`, `module.py`) |
| Backend tests | `apps/orchestrator/tests/test_notes_*.py` |
| Frontend | `src/modules/notes/` (`lib/`, `components/`), `src/app/notes/` |
| Frontend public entry | `src/modules/notes/index.ts` |
| Docs | `modules/notes/` |

The module descriptor mounts `/v1/notes` and contributes `NoteTools`; it has no
feature flag and no background workers.

## Backend API

Public root (`app/modules/notes/__init__.py`) exports `Note`, `NoteRepo`,
`NoteTools`. `NoteRepo` is the only writer of the `notes` table; every method
takes `user_id` and scopes reads/writes to it.

HTTP endpoints (all require a paired device via `require_device`; foreign or
missing ids return 404):

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/notes` | Create a draft (201); `quote` required, non-blank |
| `GET` | `/v1/notes` | List/filter/search; returns `{notes, counts}` |
| `GET` | `/v1/notes/counts` | Non-deleted counts by status |
| `GET` | `/v1/notes/{note_id}` | Fetch one note |
| `PATCH` | `/v1/notes/{note_id}` | Edit without changing status |
| `POST` | `/v1/notes/{note_id}/confirm` | Confirm a draft, optionally applying a patch |
| `POST` | `/v1/notes/{note_id}/archive` | Archive a note |
| `DELETE` | `/v1/notes/{note_id}` | Soft delete (204, idempotent) |

List filters: `status` (`draft`, `confirmed`, `archived`, `all`), `source`
(`voice`, `chat`, `manual`, `kindle`, `audio`, `import`), `anchor_type`
(`none`, `goal`, `book`, `audio`, `day`), `anchor_id`, `q`, `limit` (1–100,
default 50), `offset`. Results are ordered by `captured_at DESC, id DESC`.

## Agent tools

`NoteTools(conn).as_tool_map()` returns six tools; the loop injects `user_id`:

- `note_capture` — create a draft from the user's exact words (default source
  `voice`); restores verbatim casing from the current user turn when possible.
- `note_confirm` — confirm a draft, optionally editing `quote`, `title`, `body`,
  `tags`, or anchor fields.
- `note_archive` — archive a note.
- `note_search` — search title/quote/body; compact rows (`quote` capped at 400
  chars).
- `note_list` — list notes (defaults to `draft`); `quote` capped at 200 chars.
- `note_get` — full note under `{"ok": true, "note": {...}}`; `quote` capped at
  4,000 chars.

Tool errors use `{"ok": false, "error": "not_found"|"invalid_argument",
"message": "..."}`; foreign ids are indistinguishable from missing ones. The
kernel appends `NOTES_INSTRUCTION` from `app/agent/prompts.py` only when
`note_capture` is in the active tool list.

## Frontend

`src/modules/notes/index.ts` exports `NotesApi` and the `Note` type. Other
module code imports only that barrel (Polestar consumes it through
`frontend_depends_on = ["notes"]`).

- `lib/api.ts` — `NotesApi` built on `CoreClient.fetch` (cookie/bearer auth via
  `credentials: 'include'`); normalizes snake_case wire rows to camelCase.
- `lib/types.ts` — `Note`, `NoteCounts`, `NoteList`, create/patch/list inputs.
- `lib/audio.ts` — parses watch voice-note WAV references and `ws_...` session
  ids in note bodies, strips machine metadata, and fetches clips from
  `/v1/wearables/audio/{clipId}.wav` with the paired device token.
- `components/NotesShell.tsx` — composer, 250 ms debounced search, Drafts /
  Confirmed / All tabs, source filter, counts, error/empty states.
- `components/NoteCard.tsx` — quote-first card with inline editing,
  status-aware actions, and lazy audio playback for watch voice notes.
- `components/NoteComposer.tsx` — manual draft form.
- `src/app/notes/page.tsx` — static `/notes` route wrapped in `CoreProvider`.

## Tests and commands

```bash
python3 scripts/modules.py test notes
python3 scripts/modules.py test notes --backend
python3 scripts/modules.py test notes --frontend

(cd apps/orchestrator && uv run --extra dev pytest -q tests/test_notes_*.py)
npx vitest run src/modules/notes
python3 scripts/modules.py check
python3 scripts/check_boundaries.py
bash scripts/check-pii.sh
```

## Docs index

- [DESIGN.md](DESIGN.md) — data model, flows, invariants, API contract.
- [PATTERNS.md](PATTERNS.md) — module-specific patterns and pitfalls.
- [AGENTS.md](AGENTS.md) — working rules and recipes for agents.
- [docs/notes-design.md](docs/notes-design.md) — v1 design rationale.
- [docs/notes-plan.md](docs/notes-plan.md) — implementation plan and deviations.
- [Repository architecture](../../docs/ARCHITECTURE.md) and
  [shared patterns](../../docs/PATTERNS.md).

> Files under `docs/` are dated historical designs/specs/plans for this module; many retain pre-module paths (for example `app/...` or `src/lib/...`). Treat the current code, this README, and `DESIGN.md` as authoritative; use dated files for rationale, invariants, and rollout history.
