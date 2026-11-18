# Release 5 Mobile Recovery — Design

**Date:** 2026-11-18
**Status:** Proposed
**Scope:** Make the Release 5 surfaces genuinely usable on a phone; replace placeholder UI with real data or honest empty states.

## Why

The Release 5 mobile test exposed a consistent pattern:

- The Executive Center drawer is a horizontal scroll-snap carousel. On a phone the sheet is exactly one viewport wide, so a horizontal drag snaps it off-screen. React still thinks it is open, the ⚡ button cannot reopen it, and a tap on the exposed area closes it. The DAG cannot consume touch panning, so the drawer steals the gesture.
- Several surfaces are static placeholders, not broken wiring:
  - Visual DAG: hard-coded nodes, literal “0 cycles” badge, 1.2 s `setTimeout` “Run”.
  - Active Swarm / Coordinator: static cards, no buttons, no fetch.
  - Crons/Timers: read-only list; no create/edit/run/delete/history UI.
  - Vitals “Active Tasks”: synthetic backend rows.
- Workflow Launcher is wired to real endpoints but hides result data, has no inputs, and can wait 30 s without cancellation.
- The model picker is a native `<select>` with hundreds of options, no search, no refresh, and no last-updated state.
- Kokoro is synthesized as full WAV per sentence; the existing streaming PCM + gapless player path is unused. Long responses pay the full-request barrier.
- LED control is transport/deployment sensitive; telemetry has no history API, and the firmware still sends placeholder sensor values.
- Retract is a soft revocation, but the graph has no status field and no restore path, so it looks like a no-op.

## Goals

1. Make the Executive Center usable on a phone: full-screen sheet, explicit close, vertical scrolling, responsive tabs, no accidental swipe-to-close.
2. Make the DAG inspectable on touch: pan, pinch-zoom, fit-to-screen; no clipped nodes.
3. Replace fake UI with real data or an explicit unavailable/empty/error state.
4. Make workflows, DAG runs, swarms, and crons observable and controllable.
5. Make model selection searchable and freshness-aware.
6. Make retract understandable and reversible.
7. Reduce Kokoro time-to-first-audio for long responses.
8. Diagnose and fix LED control; add telemetry history and a lightweight time-series graph.

## Non-goals

- New Release 6 product features.
- Public-repo/PII publishing work (separate task).
- Rewriting the agent loop or provider architecture.
- A full visual workflow editor; this is about making the existing DAG usable and truthful.

## Design decisions

### Mobile shell

- Remove the `.Drawer-scroller` scroll-snap carousel entirely.
- Use one overlay:
  - phone: full-screen sheet (`inset: 0`, safe-area padding);
  - desktop: right-side sheet with a max width.
- Close only via explicit X, Escape, or backdrop tap. No horizontal swipe-to-close.
- One vertical scroll container for the body; tabs are a wrapping 2×2 grid on phones, a single row on larger screens.
- Preserve focus trapping and `aria-modal`.

### Drawer structure

Split the monolith into focused tab components:

- `VitalsTab` — host vitals, real active tasks, telemetry summary, error/empty states.
- `WorkflowsTab` — real workflow list, inputs where supported, result payload, cancel/timeout.
- `DagTab` — real DAG from the API, validation, execute, live task stream.
- `SwarmsTab` — real swarm status, roster, leases, refresh.
- `CronsTab` — job list, create/edit, enable/disable, run-now, delete, history.

`TaskWorkflowDrawer` becomes the shell: open/close, tab state, fetch orchestration, shared error banner.

### DAG interaction

- Use Pointer Events (mouse, touch, pen) with `setPointerCapture`.
- `touch-action: none` on the canvas only, so page scrolling still works outside it.
- One-finger drag pans; two-finger pinch zooms; fit-to-screen on open and on tab activation.
- Minimum zoom is fit-to-screen, not a fixed 50%.
- Remove mouse-only handlers; keep node selection on tap.
- Do not render the canvas inside a horizontal scroll container.

### Truthful data

- Remove the synthetic `active_tasks` from `monitor.py`; the Vitals tab reads real tasks from `GET /v1/tasks`.
- Workflow Launcher fetches `GET /v1/workflows`; do not hard-code the list.
- DAG reads `GET /v1/workflows/dag`, validates with the existing `validateDAG`, and executes via the real endpoint.
- Swarm tab reads `GET /v1/swarms/status`; no literal “Active & Healthy”.
- If an endpoint is unavailable, show “Unavailable” with the error; never show fake data.

### Crons

Minimum viable surface:

- `GET /v1/jobs`, `POST /v1/jobs`, `PATCH /v1/jobs/{id}`, `DELETE /v1/jobs/{id}`, `POST /v1/jobs/{id}/run`, `GET /v1/jobs/{id}/runs`.
- `JobRunRepo` and a `job_runs(job_id, finished_at)` index.
- Persist `job_runs.error`; expose run history.
- Production runner receives the real `ToolRegistry` and provider.
- Disable clears/recomputes `next_run`; run-now respects leases.
- UI: list with enabled toggle, next/last run, run-now, edit, delete, history; create dialog with cron preview and a workflow template.

### Models

- Replace the native `<select>` with a searchable bottom sheet/popover.
- Add `released_at` and `featured` to the model payload; populate from provider metadata.
- Add `fetched_at`/`stale` to the catalog response; add `?refresh=true`.
- Provider-aware active selection; loading/error/empty states; save-failure feedback.
- Mobile: full-width trigger, provider label, scrollable list with sticky search.

### Memory graph

- Add `status` to graph nodes and render retracted nodes distinctly.
- Add `POST /v1/memory/{id}/restore` and a `MemoryService.restore` method.
- Preserve the pre-retract `valid_to` and status; do not resurrect expired or superseded memories.
- Copy: “Stop using this memory” and “Put it back”; explain that the memory stays saved.
- Fix retracted leaks in `MemoryRepo.search` fallback and the workflow briefing.

### Kokoro

- First verify the actual engine on the host (`kokoro-onnx`, model paths, load time).
- Instrument TTFA and synthesis time before optimizing.
- Cap synthesis units at ~12–18 words.
- Prefer the existing streaming PCM path + gapless player for chat; at minimum return the first clause before the remainder.
- Pre-warm the model; limit client prefetch concurrency; add HTTP cache headers.
- Consider Opus and a slightly faster default speed after measurement.

### Hardware

- Verify the phone reaches the core that owns the Arduino; check Cloudflare Access, cleartext HTTP, and the core URL.
- Add a real status handshake and `last_telemetry_at`/`last_error`.
- Honor `POTAETO_ARDUINO_PORT`; fix `DeviceAllow` for non-ACM0 ports.
- Add `GET /v1/hardware/telemetry/history` with time-bucketed points and a point cap.
- Add a lightweight SVG sparkline/time-series chart; no heavy chart library.
- Fix the firmware placeholders so graphs show real sensor changes; add anomaly deltas/z-scores over history.

## Workstreams and file ownership

| Workstream | Owns | Depends on |
|---|---|---|
| A. Mobile shell + DAG | `TaskWorkflowDrawer`, `globals.css`, `ChatUI` drawer trigger, `WorkflowCanvas`, new tab shell | — |
| B. Backend truth APIs | `api/jobs.py`, `scheduler/runner.py`, `api/monitor.py`, `api/models.py`, `catalog/normalize.py`, new `JobRunRepo` | — |
| C. Models UI | `ModelPicker`, client model methods, model types | B for metadata |
| D. Crons UI | new `CronsTab`, client job methods, job types | A, B |
| E. Workflow/DAG/Swarm UI | `WorkflowsTab`, `DagTab`, `SwarmsTab`, client methods | A; backend endpoints already exist |
| F. Memory graph | `memory/service.py`, `api/memory.py`, `MemoryGraphView`, `MemoryGovernance`, client/types | — |
| G. Kokoro | voice backend/client, speech pipeline | — |
| H. Hardware | hardware API/bridge, `ArduinoPanel`, telemetry chart, firmware | — |

A is the shared blocker. B/G/H/F can run in parallel with A because they do not touch the drawer. C can start once B exposes model metadata but touches separate files. D/E wait for A's tab interfaces.

## Phases

1. **Shell first:** A — full-screen sheet, responsive tabs, DAG touch/fit, honest errors.
2. **Truthful panels:** B + E — wire workflows, DAG, swarms, real active tasks; remove fake data.
3. **Feature completion:** D (crons), C (models), F (memory).
4. **Performance and hardware:** G (Kokoro), H (LED/telemetry).
5. **Regression pass:** full pytest, Vitest, static build, smoke, and a real phone pass.

## Plan index

| Phase | Plan | Scope |
|---|---|---|
| 1 | [`2026-11-18-release-5-mobile-shell.md`](../plans/2026-11-18-release-5-mobile-shell.md) | Drawer shell, responsive tabs, DAG touch/fit, real Vitals/Workflows/DAG/Swarms |
| 2 | [`2026-11-18-release-5-crons.md`](../plans/2026-11-18-release-5-crons.md) | Job run repo, per-job API, runner wiring, Crons tab |
| 3 | [`2026-11-18-release-5-models.md`](../plans/2026-11-18-release-5-models.md) | Release/featured metadata, freshness/refresh, searchable picker |
| 4 | [`2026-11-18-release-5-memory.md`](../plans/2026-11-18-release-5-memory.md) | Pre-retract state, restore API, graph status, leak fixes |
| 5 | [`2026-11-18-release-5-kokoro.md`](../plans/2026-11-18-release-5-kokoro.md) | Engine verification, chunk cap, prewarm, streaming PCM, cancellation |
| 6 | [`2026-11-18-release-5-hardware.md`](../plans/2026-11-18-release-5-hardware.md) | Status/handshake, unified bridge, telemetry history/chart, firmware sensors |
| 7 | [`2026-11-18-release-5-integration-qa.md`](../plans/2026-11-18-release-5-integration-qa.md) | Merge gates, full regression, phone matrix, deploy/rollback, release notes |

Execution order: Phase 1 first (shared shell). Phases 2–6 can run in parallel where file ownership does not overlap; Phase 7 integrates and verifies.

## Acceptance criteria

- On a phone, the Executive Center opens, all tabs are reachable, content scrolls vertically, and no horizontal gesture closes it.
- The DAG can be panned, pinched, and fitted; all nodes are reachable.
- Every panel either shows real data or an explicit empty/error state; no hard-coded “Active & Healthy”, fake tasks, or fake runs.
- Workflow results show their payload; DAG Run executes the real backend task and shows live status.
- Crons can be created, edited, toggled, run, deleted, and inspected.
- Models can be searched, refreshed, and checked for freshness.
- Retract is explained, visible in the graph, and reversible without resurrecting expired/superseded facts.
- Kokoro TTFA improves measurably on a long response; the engine identity is logged.
- LED status distinguishes connected/handshaking/error; telemetry history renders a real time-series graph.

## Risks

- The drawer refactor touches many tests; do it first and keep the tab interfaces stable.
- Backend task/DAG/swarm routes may require auth; verify device tokens before wiring.
- Kokoro model availability differs between the checkout and the host; measure on the host.
- Firmware sensor work may require a separate flash/verification loop; do not block the UI graph on fake data.
- Parallel agents must not edit `client.ts`/`types.ts` simultaneously; sequence shared client changes or assign them to one owner.
