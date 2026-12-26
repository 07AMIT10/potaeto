# Notes v1 Implementation Plan

**Goal:** Ship verbatim, voice-first note capture with a persistent draft inbox,
conversational confirmation tools, and a `/notes` page, without modifying shared
navigation or the core client.

**Architecture:** Additive `0015_notes.sql`, `NoteRepo` on the existing SQLite
`BaseRepo`, `/v1/notes` FastAPI router, `NoteTools` in the shared tool registry,
one conditional prompt block, and a new `src/lib/notes` + `src/components/notes`
frontend. Existing files receive only the documented registration hooks.

**Tech Stack:** Python 3.11+, FastAPI, Pydantic v2, SQLite, pytest; Next.js 16 +
React 19 + Vitest/jsdom, Tailwind.

**Spec:** `modules/notes/docs/notes-design.md`

## Global Constraints

- Worktree `.worktrees/notes`, branch `feat/notes`.
- Only `app/main.py`, `app/agent/factory.py`, and `app/agent/prompts.py` change
  outside the new notes modules.
- Every repository method is user-scoped; no lookups by id alone.
- Never log or echo note text outside tool/API payloads.
- Migration is additive and idempotent; timestamps are UTC ISO-8601 text.
- No PII or absolute paths in code, tests, docs, or commits.

---

### Task 1: Migration and repository

**Files:**
- Create: `apps/orchestrator/app/db/migrations/0015_notes.sql`
- Create: `apps/orchestrator/app/db/repositories/notes.py`
- Test: `apps/orchestrator/tests/test_notes_repo.py`

- [x] Write repository tests first: create/get, quote requirement, field caps,
      filters, LIKE escaping, counts, update/confirm/archive/delete,
      idempotency, foreign ids, anchor listing.
- [x] Add the additive schema and indexes.
- [x] Implement the `Note` dataclass and `NoteRepo` with `write_transaction`,
      `new_id("note")`, and explicit `user_id` predicates.
- [x] Run `pytest -q tests/test_notes_repo.py` → 20 passed.

### Task 2: HTTP API

**Files:**
- Create: `apps/orchestrator/app/api/notes.py`
- Modify: `apps/orchestrator/app/main.py` (import + include router)
- Test: `apps/orchestrator/tests/test_notes_api.py`

- [x] Write API tests first: auth, create, list/search/filters, counts, get,
      patch, confirm (including corrections and idempotency), archive, delete,
      validation (422/400), 404, and two-user isolation.
- [x] Add Pydantic create/patch/response models and the eight routes.
- [x] Mount the router next to the memory router.
- [x] Run the API tests through the exercised router.

### Task 3: Agent tools and prompt

**Files:**
- Create: `apps/orchestrator/app/tools/notes.py`
- Modify: `apps/orchestrator/app/agent/factory.py` (import + tool map)
- Modify: `apps/orchestrator/app/agent/prompts.py` (`NOTES_INSTRUCTION`)
- Test: `apps/orchestrator/tests/test_notes_tools.py`
- Test: `apps/orchestrator/tests/test_notes_prompt.py`

- [x] Write tool tests first: draft capture with exact quote, return caps
      (2 000/400/200/4 000), confirm/archive, search/list/get, foreign ids, and
      the tool map.
- [x] Implement `NoteTools` with `ok:false` error envelopes.
- [x] Register the tools in `build_tool_registry`.
- [x] Add the notes prompt block, emitted only when `note_capture` is offered.
- [x] Run both test files.

### Task 4: Frontend types, client, components, page

**Files:**
- Create: `src/lib/notes/types.ts`
- Create: `src/lib/notes/api.ts`
- Create: `src/components/notes/NoteCard.tsx`
- Create: `src/components/notes/NoteComposer.tsx`
- Create: `src/components/notes/NotesShell.tsx`
- Create: `src/app/notes/page.tsx`
- Test: `src/components/notes/notes.test.tsx`

- [x] Define camelCase note/count/list/input types.
- [x] Implement `NotesApi` on `CoreClient.fetch` with wire normalization and
      `CoreError` for failures.
- [x] Build the card (status-aware actions, inline editor, accessible labels),
      composer, and inbox shell (debounced search, tabs, source filter, counts,
      loading/error/empty states).
- [x] Add the static `/notes` page with the shared pair prompt and a `/chat`
      link.
- [x] Mock `NotesApi` and `useCore` in Vitest; cover draft rendering,
      confirm/discard, debounced search, source/tab filters, and empty state.
- [x] Run `npx vitest run src/components/notes src/lib/notes` → 6 passed.
- [x] Run `npx tsc --noEmit` → clean.

### Task 5: Verification, docs, and commits

- [x] Run the four backend notes test files together → 47 passed.
- [x] Run `npx vitest run` (full suite).
- [x] Run `npm run build` (static export).
- [x] Run `sh scripts/check-pii.sh`.
- [x] Add the design copy and this plan.
- [x] Commit in logical commits on `feat/notes`.

## Deviations

- `confirm` also accepts `quote` so the prompt's "correct the wording" flow can
  update the original text through `note_confirm`; the spec's signature did not
  list it but its prompt text requires it.
- `note_get` returns `{"ok": true, "note": {...}}`; `note_capture`,
  `note_confirm`, and `note_archive` stay flat as specified.
- Repository timestamps use `datetime.now(UTC).isoformat(timespec="seconds")`
  for a consistent, lexicographically sortable notes column, rather than the
  mixed `datetime('now')`/epoch styles in older tables.
- `delete` treats a missing or foreign id as a successful no-op, matching the
  idempotent 204 contract while avoiding an existence oracle.
