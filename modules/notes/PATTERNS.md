# Notes — Patterns

## Repository and privacy rules

- Every `NoteRepo` method takes `user_id` as a required argument and filters by
  `WHERE user_id = ?`. Never add an id-only lookup.
- Foreign, deleted, and missing notes all raise `LookupError`; routes map that
  to 404 and tools to `not_found`. Do not introduce 403 responses, which would
  confirm existence.
- Do not log note text, titles, quotes, or tags. Audit/log lines may reference
  a `note_id` only.
- The soft-delete contract is idempotent: `DELETE` on a missing or foreign note
  returns 204. Keep it that way to avoid an existence oracle.
- Writes use `BaseRepo.write_transaction()`; keep validation in the repository
  (`ValueError`) so HTTP and tools share the same caps and enum checks.

## Text and lifecycle semantics

- A note is always created as `draft`; only `confirm` sets `confirmed`, and a
  repeated `confirm` preserves the first `confirmed_at`. Never flip status
  through `PATCH`.
- `quote` is the verbatim artifact: keep it required, non-blank, and capped at
  20,000 chars. Tools must not paraphrase; `_preserve_user_span` recovers the
  user's exact case when the model normalized it.
- `update`/`confirm` apply only non-None patch fields (`NotePatch` with
  `exclude_none=True`). A JSON `null` does not clear an optional field today;
  do not assume clients can null out anchors or labels.
- Search escapes `%`, `_`, and `\` with `LIKE ... ESCAPE '\'`. Any new search
  column must do the same.
- `list` returns `{notes, counts}` where counts are global per-user totals, not
  filtered totals. The UI relies on this for tab badges.

## Agent tool conventions

- `NoteTools` returns dicts, never raises for expected failures. Use
  `{"ok": false, "error": ..., "message": ...}` with `not_found` or
  `invalid_argument`.
- Keep tool payloads compact: search/list are pointers with capped quotes; only
  `note_get` returns the full body and metadata. Caps are 2,000 (capture),
  400 (search), 200 (list), and 4,000 (get) chars.
- Tool source defaults to `voice`, while HTTP create defaults to `manual`.
- `note_get` nests the note (`{"ok": true, "note": {...}}`); capture, confirm,
  and archive are flat. Keep these shapes stable for prompts and tests.
- Prompt guidance lives in kernel `app/agent/prompts.py` (`NOTES_INSTRUCTION`),
  gated on `note_capture` being registered. Adding a tool that changes the
  workflow may require updating that prompt; coordinate with the kernel owner.

## Cross-module usage

- Backend consumers import only `from app.modules.notes import ...` (currently
  `NoteRepo`, used by wearables audio notes). Do not deep-import `repo.py`.
- Frontend consumers import `NotesApi` and types from
  `@/modules/notes` (`src/modules/notes/index.ts`), e.g. Polestar's read-only
  `RelatedNotes` and goal-detail page. Do not deep-import `lib/api.ts` from
  another module.

## Frontend details

- `NotesApi` uses `CoreClient.fetch` so cookies/headers match the rest of the
  app; wire rows are snake_case and normalized in `lib/api.ts`. `remove()`
  treats 404 as success.
- `NotesShell` debounces search by 250 ms, always requests `limit=100`, and
  switches back to the Drafts tab after creating a note from another tab.
- `NoteCard` contains the note lifecycle actions and inline editor. Watch voice
  note audio is optional: parse validated `clipId`s from the note body, fetch
  lazily with `fetchNoteAudioBlob`, create/revoke object URLs, and strip only
  machine-generated metadata lines. Never render arbitrary URL paths as audio
  sources.

## Testing patterns

- Backend: `test_notes_repo.py` (lifecycle, caps, escaping, isolation),
  `test_notes_api.py` (`TestClient` auth/routes/errors), `test_notes_tools.py`
  (envelopes, caps, verbatim quote, foreign ids), `test_notes_prompt.py`.
- Frontend: `notes.test.tsx` mocks `NotesApi` and `useCore`, covers draft
  rendering, confirm/discard, debounced search, filters, empty state, and lazy
  watch-audio playback; `lib/audio.test.ts` covers parsing and blob fetching.
- Use user-aware fixtures with at least two users when touching repo or API
  queries; foreign-id behavior is a core invariant.
