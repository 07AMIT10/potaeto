# Movement — Patterns

## Privacy and archive discipline

- **Silent archive:** tools are advertised only for interactive chat/Telegram
  turns (`include_movement`). Never add movement tools to background registries,
  never put movement data in the system prompt, and never let a tool estimate,
  interpolate, or invent numbers. The prompt instruction is gated on the
  sentinel `movement_route` tool being registered.
- **No coordinate leakage:** coordinates, place names, route labels, notes, and
  raw samples never enter logs or audit rows. Session delete audits
  `kind="movement.session.delete"` with actor/subject ids only. Tools return
  compact scalars and card references, never raw points or coordinates.
- **Real deletion, content-addressed raw files:** raw imports are written once
  (SHA-256 filename, mode `0600`, atomic temp+rename) and removed only when no
  session row references the hash; unlink failures after a committed delete are
  best-effort logged, never raised. Dedupe/delete transactions clean raw files
  only after commit.
- **Map privacy:** the regional bounding box lives only in untracked `.env.map`;
  never place it in docs, env examples, tests, or commit messages. The browser
  must only talk same-origin (or the configured core origin) — keep
  `movementCsp()` tight (`img-src`/`connect-src` self + core origin) and never
  hardcode tile hosts. Missing style renders a plain-grid fallback, not a blank
  map or a remote fetch.

## Ingest and pipeline patterns

- **Idempotent, immutable ledger:** `movement_samples` and `movement_events` are
  append-only and keyed by `(session_id, seq)`; upload replay is a no-op.
  Never mutate raw rows to patch derived values — `recompute` and `complete`
  only rewrite derived columns and replace laps.
- **Transactions around dedupe:** decide the surviving duplicate before deleting
  anything, then delete losers + promote/update winner inside one
  `write_transaction()`. Preserve `dismissed` status across recompletion; never
  let `derived.status=="discard"` persist as a stored status.
- **Pinned pipeline constants:** thresholds live in `settings.py` and define
  `PIPELINE_VERSION`. Changing a constant changes behavior across recomputes:
  bump the version and add/adjust deterministic fixture tests with stated
  tolerances. Keep `compute()` pure (no DB/network) and use synthetic
  `gps_gap` events for wall gaps/backward monotonic clocks.
- **Pending rows are invisible:** default list/analytics queries expose
  `recorded` only; `pending` is internal ingest state. Crash leftovers of
  pending imports are detected by age (>10 min) and cleaned; a fresh pending
  row with the same content hash means a live concurrent import → `409`.
- **Bounded request validation:** Pydantic caps points/events/payloads/durations;
  keep streaming/file caps (`MAX_IMPORT_BYTES=5 MiB`) and route rate limits.
  Validate imports before parsing (reject DTD/ENTITY), parse only timed points,
  and clean raw files on every error path.

## Analytics and tools patterns

- **Single source for date logic:** both API and tools call
  `app.modules.movement.analytics` for timezone resolution, local-day bounds,
  summaries, trends, and records. Use real `ZoneInfo` local dates, never fixed
  offsets, so DST transitions land on the owner's actual day. Invalid timezone →
  API `400` / tool `invalid_argument`.
- **Query-scoped reads:** repositories must scope every SQL statement by
  `user_id`; foreign ids raise `LookupError` and map to `404`/`not_found`
  indistinguishable from missing. Bulk routes must stop at the point budget
  and set `truncated` rather than truncating silently.
- **Tools and cards:** return `{"ok": false, "error": code, "message": ...}`
  for bad args/not found rather than raising; cap lists (20), notes (400), splits
  (20); reject bools as ints; scope place maps by `user_id`. Route cards are
  display-only references (`type="movement_route"`, `activityId`, `href`),
  capped to 3 per turn and deduped by the kernel; failed tools yield no card.

## Wearable fusion pattern

- `wearable_fusion.py` fills only missing values (`None`, or zero ascent/descent)
  from wearables data; never overwrite phone-captured values. Prefer raw
  overlapping chunks (solo HR, pressure, steps) with session-summary fallback;
  every DB/disk read is wrapped so missing tables/chunks or corrupt gzip never
  break `/v1/movement/*`. Steps use reboot-reset-aware cumulative deltas.

## Frontend and native patterns

- **Static-export safe map/chart:** MapLibre GL v6 is ESM-only and needs WebGL2;
  import it only in client-only dynamic chunks (`ssr: false`). All map assets
  (style, glyphs, sprites, PMTiles) resolve against the core origin
  (`mapStyle.ts`), including inside Tauri where the page origin differs. Tests
  mock map canvases; jsdom never loads MapLibre.
- **API normalization:** `MovementApi` converts snake_case wire rows to camelCase
  domain types with defensive `oneOf`/finite-number helpers; components never
  parse raw snake_case JSON. Keep `lib/types.ts` React/fetch-free and shared
  with tests.
- **Native bridge is lazy and web-safe:** `loadMovementBridge()` imports Tauri
  APIs only on demand; outside Android it rejects with
  `MovementUnavailableError` (`code='unavailable'`). `arm`/`start` require a
  configured core URL/token or throw `MovementConfigurationError`. `prevent_exit()`
  mirrors the armed flag via `sync_armed`.
- **Live track:** `useLiveTrack` drops teleport fixes (>12 m/s implied),
  computes rolling pace/heading, shows stale/no-signal states honestly, and
  backfills `/samples` on mount/visibility change. Browser fallback is explicit
  (`source: 'browser'`) and never invents positions.
- **Permission/setup honesty:** `CaptureSetup` reports actual runtime grants
  and opens system screens the app cannot grant itself; OEM battery guidance is
  generic and never promises the app can change those settings.

## Testing practices and pitfalls

- **Testing practices:** pytest fixtures cover repo scoping, pipeline metrics/
  gates/outcomes, import race/cleanup, timezone/DST analytics, bulk route
  budgets, route-plan proxy validation/failure, tool caps/visibility, and
  wearable fusion fallback. Vitest + Testing Library tests mock
  `MovementApi`/maps/native bridge, wait on UI state instead of fixed timers,
  and stay network-free.
- **Pitfalls:** never deep-import `app.modules.movement.<internal>` from other
  modules; add `frontend_depends_on` only with a declared `frontend_public`
  barrel; don't hand-edit generated catalogs; don't run map extraction or live
  capture from tests or commit raw tracks. Native changes need `cargo check`
  plus the manual on-device checklist (background location, OEM battery,
  process-death resume, offline retry) — do not claim device validation without
  it.
