# Notes v1 — Design

**Status:** implemented
**Branch:** `feat/notes`, cut from `integration/audiobooks`
**Date:** 2026-11-23

## Intent

Voice-first note capture. The user says "note that …" or "quote me …". Potaeto
captures the user's **exact words** as a draft, quotes them back, says what it
thinks the note means and where it will file it, and waits for confirmation.
Nothing is lost if the user walks away: the draft persists in a Notes inbox.

This is a user-facing notes system, separate from agent memory. A confirmed
note may later create a memory, but the notes table is the user's artifact.

## Non-goals (v1)

- Inline chat confirmation card (conversational confirmation only; the Notes
  inbox is the fallback).
- Kindle highlight import, audiobook bookmark import, EPUB parsing.
- Full-text FTS5 index (SQLite `LIKE` search is enough for a personal corpus).
- Tag management UI beyond a comma-separated tag input.
- Offline-first sync/outbox. Notes are server-authoritative for v1.
- Editing shared navigation (`ChatUI.tsx`, `src/app/page.tsx`). The controller
  wires navigation at integration time.

## Global constraints

- Python 3.11+ style: `from __future__ import annotations`, dataclasses,
  FastAPI + Pydantic v2, SQLite repos via `BaseRepo`, Google-style docstrings.
- Every repository method takes `user_id` as a required argument and scopes
  every query with `WHERE user_id = ?`. No "get by id only" method.
- Every HTTP route uses `require_device` / `AuthContext` / `get_db` exactly like
  `app/api/memory.py`.
- IDs: `new_id("note")` from `app.db.repositories.base`.
- Timestamps: UTC ISO-8601 text via `datetime.now(UTC).isoformat()`; consistent
  across every notes column.
- Do not log note text, user text, or titles. Audit rows may reference `note_id`
  only.
- PII/OSS rule: no personal names, emails, hostnames, or absolute home paths in
  code, tests, docs, fixtures, or commit messages. Use neutral placeholders.

## Data model — `apps/orchestrator/app/db/migrations/0015_notes.sql`

`CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`; additive only.

```sql
CREATE TABLE IF NOT EXISTS notes (
    id             TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL REFERENCES users(id),
    title          TEXT NOT NULL DEFAULT '',
    quote          TEXT NOT NULL DEFAULT '',
    body           TEXT NOT NULL DEFAULT '',
    source         TEXT NOT NULL DEFAULT 'manual'
                   CHECK (source IN ('voice','chat','manual','kindle','audio','import')),
    status         TEXT NOT NULL DEFAULT 'draft'
                   CHECK (status IN ('draft','confirmed','archived')),
    anchor_type    TEXT NOT NULL DEFAULT 'none'
                   CHECK (anchor_type IN ('none','goal','book','audio','day')),
    anchor_id      TEXT,
    anchor_label   TEXT,
    tags_json      TEXT NOT NULL DEFAULT '[]',
    captured_at    TEXT NOT NULL,
    confirmed_at   TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    deleted_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_notes_user_status
    ON notes(user_id, deleted_at, status, captured_at DESC);
CREATE INDEX IF NOT EXISTS idx_notes_user_anchor
    ON notes(user_id, anchor_type, anchor_id, captured_at DESC);
CREATE INDEX IF NOT EXISTS idx_notes_user_captured
    ON notes(user_id, deleted_at, captured_at DESC);
```

`tags_json` is a JSON array of strings. `anchor_type='none'` with `anchor_id`
NULL is the default. `anchor_label` is a human-readable hint ("Example Project /
Health", "Example Book, chapter 4"). `captured_at` is when the user said it;
`created_at` is the row insert time (normally the same).

## Repository — `apps/orchestrator/app/db/repositories/notes.py`

Dataclass `Note` with all columns, `tags: list[str]` decoded from `tags_json`,
and `from_row`. Class `NoteRepo(BaseRepo)` with `table = "notes"`.

Methods (all user-scoped):

- `create_draft(user_id, *, quote, title="", body="", source="manual",
  anchor_type="none", anchor_id=None, anchor_label=None, tags=None,
  captured_at=None) -> Note`
  - Rejects empty/whitespace `quote` with `ValueError`.
  - Caps `quote` at 20_000 chars, `title` at 300, `body` at 20_000,
    `anchor_label` at 300; caps tags to 20 items, each 60 chars.
  - `status='draft'`, `confirmed_at=NULL`.
- `get(user_id, note_id) -> Note` — raises `LookupError` if absent/deleted/foreign.
- `list(user_id, *, status=None, source=None, anchor_type=None, anchor_id=None,
  query=None, limit=50, offset=0) -> list[Note]`
  - `status='all'` or None means every non-deleted status.
  - `query` does a case-insensitive `LIKE` over title, quote, body (escape `%`
    and `_`; `ESCAPE '\'`).
  - `limit` clamped 1..100; `offset >= 0`.
  - Order `captured_at DESC, id DESC`.
- `counts(user_id) -> dict[str, int]` — `{"draft": n, "confirmed": n, "archived": n}`.
- `update(user_id, note_id, *, title=None, quote=None, body=None, tags=None,
  anchor_type=None, anchor_id=None, anchor_label=None) -> Note`
  - Only non-None fields; same caps; bump `updated_at`. Does not change status.
- `confirm(user_id, note_id, *, title=None, body=None, tags=None,
  anchor_type=None, anchor_id=None, anchor_label=None, quote=None) -> Note`
  - Applies optional edits, sets `status='confirmed'`, `confirmed_at=now`,
    bumps `updated_at`. Idempotent: a second confirmation keeps the first
    `confirmed_at`.
- `archive(user_id, note_id) -> Note` — sets `status='archived'`, bumps
  `updated_at`. Idempotent.
- `delete(user_id, note_id) -> None` — soft delete (`deleted_at=now`).
  Idempotent; a missing or foreign id is a no-op.
- `list_for_anchor(user_id, anchor_type, anchor_id, *, limit=50) -> list[Note]`
  — confirmed + draft notes, newest first. Used by Polestar integration later.

Writes use `write_transaction`; ids use `new_id("note")`.

## API — `apps/orchestrator/app/api/notes.py`

`router = APIRouter(prefix="/v1/notes", tags=["notes"])`, registered in
`app/main.py` next to the memory router.

Pydantic v2 models. Snake_case on the wire; the frontend normalizes.

- `NoteCreate`: `quote` (min 1, max 20000), `title=""`, `body=""`,
  `source: Literal[...] = "manual"`, `anchor_type: Literal[...] = "none"`,
  `anchor_id`, `anchor_label`, `tags: list[str] = []`, `captured_at`.
- `NotePatch`: all optional (`title`, `quote`, `body`, `tags`, `anchor_type`,
  `anchor_id`, `anchor_label`).
- `NoteResponse`: id, user_id, title, quote, body, source, status, anchor_type,
  anchor_id, anchor_label, tags, captured_at, confirmed_at, created_at,
  updated_at, with `from_note()`.
- `NoteListResponse`: `notes`, `counts`.
- `NoteCountsResponse`: `draft`, `confirmed`, `archived`.

Routes:

- `POST ""` → 201 `NoteResponse` (always a draft).
- `GET ""` with `status`, `source`, `anchor_type`, `anchor_id`, `q`, `limit=50`,
  `offset=0` → `NoteListResponse`. `status=all` allowed.
- `GET "/counts"` → `NoteCountsResponse`. Declared before `/{note_id}`.
- `GET "/{note_id}"` → `NoteResponse` or 404.
- `PATCH "/{note_id}"` → `NoteResponse` or 404.
- `POST "/{note_id}/confirm"` → `NoteResponse` (optional `NotePatch` body).
- `POST "/{note_id}/archive"` → `NoteResponse`.
- `DELETE "/{note_id}"` → 204.
- Invalid enum/status/limit → 422 (Pydantic); repo `ValueError` → 400.
- Every route uses `ctx.user_id`, never a body-supplied user id.

## Agent tools — `apps/orchestrator/app/tools/notes.py`

Class `NoteTools(conn)` with `as_tool_map()`, registered in
`build_tool_registry` next to `MemoryTools`. The loop injects `user_id`.

- `note_capture(user_id, quote, title="", body="", source="voice",
  anchor_type="none", anchor_id=None, anchor_label=None, tags=None) -> dict`
  - Creates a draft. Returns `{"ok": True, "note_id", "status": "draft",
    "quote", "title", "message": "Captured as a draft. Confirm it in Notes."}`.
  - Quote is capped at 2 000 chars in the tool result to protect context.
- `note_confirm(user_id, note_id, title=None, body=None, tags=None,
  anchor_type=None, anchor_id=None, anchor_label=None, quote=None) -> dict`
  - Confirms and returns `{"ok": True, "note_id", "status": "confirmed"}`.
- `note_archive(user_id, note_id) -> dict` → `{"ok": True, ...}`.
- `note_search(user_id, query, limit=10) -> dict`
  - Returns `{"ok": True, "notes": [{id, title, quote, status,
    captured_at, anchor_label}], "count": n}`. Quote capped at 400 chars.
- `note_list(user_id, status="draft", limit=10) -> dict` — compact rows,
  quote capped at 200 chars.
- `note_get(user_id, note_id) -> dict` — full note, quote capped at 4 000 chars.

Errors return `{"ok": False, "error": "not_found"|"invalid_argument",
"message": "..."}` rather than raising. A foreign id is indistinguishable from a
missing one.

## Prompt — `apps/orchestrator/app/agent/prompts.py`

`NOTES_INSTRUCTION` is included in `build_system_prompt` only when
`note_capture` is in `tool_names` (and tools are enabled). It tells the model:

- Capture the user's exact words with `note_capture`; never paraphrase.
- A captured note is a draft, not saved. Quote it back and ask to confirm;
  confirm, archive, or re-capture with corrections as the user asks.
- Search with `note_search` before answering "what did I note about…" and cite
  note ids.
- Never claim a note is confirmed before the tool says `confirmed`.
- In voice mode, keep confirmation to one short spoken sentence.

## Frontend

New files only:

- `src/lib/notes/types.ts` — camelCase `Note`, `NoteCounts`, `NoteList`,
  `NoteSource`, `NoteStatus`, `AnchorType`, create/patch/list inputs.
- `src/lib/notes/api.ts` — `NotesApi` built on `CoreClient.fetch`, using the
  same base URL and `credentials: 'include'` as every other client module.
- `src/components/notes/NoteCard.tsx` — blockquote preserving line breaks,
  title, optional body, tags, source/status badges, date, anchor label, and
  status-aware actions (draft: Confirm / Edit / Discard; confirmed: Edit /
  Archive; archived: display only), with `aria-label`s.
- `src/components/notes/NoteComposer.tsx` — manual form; quote required,
  optional title/body/tags/anchor label; submits a draft.
- `src/components/notes/NotesShell.tsx` — 250 ms debounced search, tabs
  (Drafts / Confirmed / All), source filter, list, empty state, counts.
- `src/app/notes/page.tsx` — `'use client'`, wrapped in `CoreProvider`, the
  same pair prompt as `/memory`, and a header linking back to `/chat`.
- `src/components/notes/notes.test.tsx` — Vitest + jsdom coverage of draft
  rendering, confirm/discard actions, debounced search, filters, and empty
  state. The API module is mocked; no network calls.

Shared navigation (`ChatUI.tsx`, `src/app/page.tsx`) and the core client types
are intentionally untouched; the controller wires navigation at integration.

## Tests

Backend in `apps/orchestrator/tests/`:

- `test_notes_repo.py` — lifecycle, filters, search, caps, counts, isolation,
  idempotency.
- `test_notes_api.py` — auth, create/list/counts/get/patch/confirm/archive/
  delete, validation, 404, user isolation.
- `test_notes_tools.py` — capture/confirm/archive/search/list/get, compact
  output caps, foreign ids.
- `test_notes_prompt.py` — instruction appears only with `note_capture`.

## Acceptance criteria

1. `POST /v1/notes` with `{"quote":"the exact words"}` returns 201, status
   `draft`, and persists.
2. `POST /v1/notes/{id}/confirm` sets status `confirmed` and `confirmed_at`;
   repeating it is idempotent.
3. `GET /v1/notes?q=...` finds notes by quote/body/title; user A cannot see
   user B's notes.
4. `note_capture` creates a draft and returns the exact quote; `note_confirm`
   confirms it; `note_search` finds it.
5. The prompt tells the model to quote the user verbatim and never claim a note
   is saved before confirmation.
6. `/notes` renders drafts and confirmed notes, supports search and filters,
   and can confirm/discard from the UI.
7. All new backend tests pass, `npx tsc --noEmit` is clean, targeted Vitest
   passes, full `npm run build` succeeds, and `scripts/check-pii.sh` is clean.

## Integration notes (outside this branch)

- Add a Notes entry to shared navigation (`ChatUI.tsx` / `src/app/page.tsx`)
  through the controller.
- The chat confirmation card is deferred; conversational confirmation plus the
  inbox fallback ships in v1.
- Polestar can call `NoteRepo.list_for_anchor` to surface notes beside a goal or
  book. No Polestar code is modified here.
