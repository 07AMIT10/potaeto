# Notes — Design

## Purpose

Notes is the user's verbatim capture inbox. Voice or chat can capture words as
a **draft**; the user confirms what to keep. Notes are separate from agent
memory: a note can later be referenced by other modules (Polestar, wearables
audio notes), but the `notes` table is the user's artifact.

## Architecture

```
FastAPI /v1/notes (api.py) ──┐
Agent tools (tools.py) ──────┼──> NoteRepo (repo.py) ──> SQLite `notes`
Frontend NotesApi (lib/api.ts)┘
```

- `module.py` registers the router and `NoteTools` with `PotaetoModule`
  (`order = 20`, no module dependencies).
- `api.py` is a thin Pydantic v2 layer that maps `LookupError` to 404 and
  repository `ValueError` to 400; validation by Pydantic returns 422.
- `tools.py` wraps the same repository for the agent loop, returning stable
  `{"ok": ...}` envelopes instead of raising.
- `src/modules/notes` is the provider-agnostic client and UI; `/notes` is a
  static Next.js route.

## Data model

Table owned: `notes`. It is defined in the frozen baseline migration
`apps/orchestrator/app/db/migrations/0015_notes.sql` (the module currently has
no `migrations/` directory; new schema changes belong in
`apps/orchestrator/app/modules/notes/migrations/NNNN_*.sql`).

Columns: `id` (`note` prefix), `user_id`, `title`, `quote`, `body`, `source`,
`status`, `anchor_type`, `anchor_id`, `anchor_label`, `tags_json`,
`captured_at`, `confirmed_at`, `created_at`, `updated_at`, `deleted_at`.
Indexes cover `(user_id, deleted_at, status, captured_at DESC)`,
`(user_id, anchor_type, anchor_id, captured_at DESC)`, and
`(user_id, deleted_at, captured_at DESC)`.

Enumerations:
- `source`: `voice | chat | manual | kindle | audio | import`
- `status`: `draft | confirmed | archived`
- `anchor_type`: `none | goal | book | audio | day`

Limits enforced in the repository: `quote` 20,000 chars (required, non-blank),
`title` 300, `body` 20,000, `anchor_label` 300, at most 20 tags of 60 chars
each. Timestamps are UTC ISO-8601 text at second precision.

## Flows and invariants

1. **Capture creates a draft.** `POST /v1/notes` and `note_capture` always
   insert `status='draft'`, `confirmed_at=NULL`. `captured_at` defaults to now.
2. **Verbatim promise.** `note_capture` and `note_confirm` restore the exact
   characters from the current user message when the supplied quote matches it
   case-insensitively (`_preserve_user_span`). A corrected quote that is not a
   substring is kept as supplied.
3. **Draft → confirmed.** `confirm` applies optional edits, sets
   `status='confirmed'`, and sets `confirmed_at` only on the first confirmation;
   repeating confirm keeps the original `confirmed_at`.
4. **Archive.** `archive` sets `status='archived'`; archiving an archived note
   is a no-op success.
5. **Soft delete.** `delete` sets `deleted_at`; missing/foreign ids are a
   no-op in the repository and the route returns 204. Deleted rows disappear
   from `get`, `list`, `counts`, and `list_for_anchor`.
6. **Search.** `q` matches `title`, `quote`, or `body` with case-insensitive
   `LIKE`; `%`, `_`, and `\` are escaped with `ESCAPE '\'`. Results order by
   `captured_at DESC, id DESC`, `limit` clamped 1–100.
7. **Counts.** `counts(user_id)` returns non-deleted `{draft, confirmed,
   archived}` only.
8. **Anchors.** `list_for_anchor(user_id, anchor_type, anchor_id)` returns
   draft and confirmed notes attached to an anchor (limit ≤ 100), used by
   modules such as wearables and Polestar's read-only related-notes view.
9. **User isolation.** Every repository method requires `user_id` and scopes
   SQL by it; there is no "get by id only" path. Foreign ids look missing.

## API contract summary

`/v1/notes`, all routes device-authenticated (`require_device` →
`AuthContext.user_id`, `get_db` shared connection):

- `POST /v1/notes` → 201 `NoteResponse` (draft).
- `GET /v1/notes` → `{notes: NoteResponse[], counts: {draft, confirmed,
  archived}}`; query params as listed in the README.
- `GET /v1/notes/counts` → `{draft, confirmed, archived}` (declared before
  `/{note_id}`).
- `GET/PATCH /v1/notes/{note_id}` → `NoteResponse`.
- `POST /v1/notes/{note_id}/confirm` → `NoteResponse`; optional `NotePatch` body.
- `POST /v1/notes/{note_id}/archive` → `NoteResponse`.
- `DELETE /v1/notes/{note_id}` → 204.

Wire rows are snake_case; `NotesApi` normalizes to camelCase.

## Agent tools contract

`note_capture`, `note_confirm`, `note_archive`, `note_search`, `note_list`,
`note_get`. All accept an injected `user_id`; optional `user_message` lets
capture/confirm preserve verbatim text. Compact caps: capture quote 2,000,
search quote 400, list quote 200, get quote 4,000 chars. Errors are
`not_found` or `invalid_argument`. `NOTES_INSTRUCTION` in kernel
`app/agent/prompts.py` is included only when `note_capture` is registered.

## Flags, dependencies, sidecars

- No feature flag or kill switch; the router and tools are always registered.
- Backend dependencies: none (`depends_on = []`); it uses the kernel auth, DB,
  and module system. Consumed by `wearables` (backend public `NoteRepo`) and
  `polestar` (frontend public `NotesApi`/`Note`).
- Frontend dependencies: none (`frontend_depends_on = []`).
- No external sidecars or background jobs. Watch audio clips are served by the
  wearables routes; the notes UI only reads their URLs from note bodies.

## Historical design notes

The dated specs in `docs/` predate the module move: they reference
`app/api/notes.py`, `app/db/repositories/notes.py`, and `app/tools/notes.py`.
Those files now live under `apps/orchestrator/app/modules/notes/` (`api.py`,
`repo.py`, `tools.py`); the table migration and prompt location remain as
described. The design's "no cross-linking" non-goal for anchor listing has
since been used by Polestar and wearables via `list_for_anchor` and the
`goal`/`audio` anchor types.
