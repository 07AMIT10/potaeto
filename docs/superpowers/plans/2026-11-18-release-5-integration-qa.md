# Release 5 Recovery — Integration, QA, and Rollout Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Integrate the shell, crons, models, memory, voice, and hardware work into one verified Release 5 recovery, then deploy it safely and prove it on the phone.

**Architecture:** Land the shared shell first, then merge independent backend/frontend workstreams behind stable interfaces. Each phase has a gate; no phase starts on a red baseline. The release is deployed to the private host with a backup and a measured rollback path.

**Tech Stack:** Git worktrees, pytest, Vitest, Next.js static export, Tauri Android, systemd, Caddy, SQLite.

**Spec:** `docs/superpowers/specs/2026-11-18-release-5-mobile-recovery-design.md`

## Global Constraints

- `main` stays deployable; work happens on short-lived branches/worktrees.
- No phase merges with failing pytest, Vitest, build, static-export, or smoke.
- Every merge is reviewed against its plan’s Review Focus.
- No PII or secrets in code, tests, docs, commit messages, or logs.
- Deploy only after a verified SQLite backup; keep the previous build for rollback.
- Phone verification is a release gate, not a post-release check.
- PII/public-mirror publication remains a separate, paused workstream.

## Review Focus

- A partially merged phase: feature flag or revert path exists; `main` still builds.
- Phone + remote core: auth, Cloudflare Access, and cleartext rules still work.
- Long-running jobs and TTS: no leaked leases, no unbounded queues.
- SQLite: backup/restore verified after migrations.
- Rollback: previous binary/static export and DB backup restore in one step.
- Public mirror: never published from an unverified branch.

---

### Task 1: Freeze the baseline and create the recovery branch

**Files:**
- No product files.
- Create: `docs/superpowers/plans/2026-11-18-release-5-recovery-checklist.md` (execution log)

- [ ] **Step 1: Record the baseline**

```bash
git status --short
git log -1 --oneline
cd apps/orchestrator && uv run --extra dev pytest -q
cd ../.. && npx vitest run
npm run build && node scripts/check-static-export.mjs && bash scripts/smoke.sh
```

Record the commit, test counts, and any pre-existing failures in the checklist. Do not start fixes on a dirty tree.

- [ ] **Step 2: Create the worktree**

Use `superpowers:using-git-worktrees` at execution time. Branch from the current `main` (Release 5), named `feat/release-5-recovery`.

- [ ] **Step 3: Commit the checklist**

```bash
git add docs/superpowers/plans/2026-11-18-release-5-recovery-checklist.md
git commit -m "docs: add release 5 recovery checklist"
```

---

### Task 2: Land the shared shell (Phase 1)

**Files:**
- Per `2026-11-18-release-5-mobile-shell.md`.

- [ ] **Step 1: Execute Phase 1 tasks 1–3 in one agent.**
- [ ] **Step 2: Run the Phase 1 gate:**

```bash
npx vitest run src/components/tasks
cd apps/orchestrator && uv run --extra dev pytest tests/test_workflows_api.py -q
cd ../.. && npm run build && node scripts/check-static-export.mjs
```

- [ ] **Step 3: Phone smoke test:** open/close, tabs, scroll, no swipe-close, DAG pan/pinch/fit.
- [ ] **Step 4: Merge to the recovery branch.**

---

### Task 3: Land the truthful panels (Phase 1 tasks 4–7)

**Files:**
- Per `2026-11-18-release-5-mobile-shell.md`.

- [ ] **Step 1: Run the backend and frontend gates after each task.**
- [ ] **Step 2: Verify no synthetic data remains:**

```bash
rg "task_memory_consolidation|task_telemetry_watchdog|Active & Healthy|DEFAULT_DAG_NODES|DEFAULT_WORKFLOWS" src apps/orchestrator/app
```

Expected: no production matches.

- [ ] **Step 3: Phone smoke test:** real tasks, workflow result payload, DAG run/events, swarm status, error states.
- [ ] **Step 4: Merge.**

---

### Task 4: Land Crons, Models, and Memory in parallel

**Files:**
- Per `2026-11-18-release-5-crons.md`
- Per `2026-11-18-release-5-models.md`
- Per `2026-11-18-release-5-memory.md`

- [ ] **Step 1: Confirm file ownership; no two agents edit the same file.**
- [ ] **Step 2: Merge Crons backend (tasks 1–4) first; then the UI (tasks 5–6).**
- [ ] **Step 3: Merge Models (all tasks).**
- [ ] **Step 4: Merge Memory (all tasks).**
- [ ] **Step 5: Run the combined gate:**

```bash
cd apps/orchestrator && uv run --extra dev pytest -q
cd ../.. && npx vitest run
npm run build && node scripts/check-static-export.mjs
```

- [ ] **Step 6: Phone smoke test:** create/disable/run/delete a cron; search/refresh models; retract/restore a memory.

---

### Task 5: Land Kokoro and Hardware in parallel

**Files:**
- Per `2026-11-18-release-5-kokoro.md`
- Per `2026-11-18-release-5-hardware.md`

- [ ] **Step 1: Run the Kokoro benchmark on the host before and after; save JSON under `docs/benchmarks/` without PII.**
- [ ] **Step 2: Verify the engine identity and sample rate; fix the Piper 24 kHz header mismatch if present.**
- [ ] **Step 3: Verify LED control from the phone, including a timeout and a disconnected state.**
- [ ] **Step 4: Verify telemetry history windows and at least one spike.**
- [ ] **Step 5: Run the combined gate.**
- [ ] **Step 6: Merge.**

---

### Task 6: Full regression and release candidate

- [ ] `cd apps/orchestrator && uv run --extra dev pytest -q`
- [ ] `npx vitest run`
- [ ] `npm run build`
- [ ] `node scripts/check-static-export.mjs`
- [ ] `bash scripts/smoke.sh`
- [ ] `python3 scripts/export_supabase.py --dry-run --fixture scripts/fixtures/supabase_export_fixture.json`
- [ ] `bash scripts/backup.sh` on the host; verify `PRAGMA integrity_check`.
- [ ] `scripts/check-pii.sh` and the private denylist scan.

Expected: all green. Record the exact counts and commit.

---

### Task 7: Phone/device matrix

Test on the actual phone (Tauri APK) and, if available, the PWA:

| Area | Check | Pass |
|---|---|---|
| Shell | Open/close, tabs, vertical scroll, no swipe-close | |
| Keyboard | Search/model/cron dialogs remain visible | |
| Vitals | Real tasks, tap-to-expand, offline error | |
| Workflows | Real list, Execute, result data, cancel | |
| DAG | Pan, pinch, fit, all nodes reachable, real run, events | |
| Swarms | Real slots/roster, refresh, error | |
| Crons | Create, disable, enable, run-now, history, delete | |
| Models | Search, latest, provider-aware, refresh, stale/error | |
| Memory | Retract, visible status, restore, expired/superseded safety | |
| Voice | First audio on 5/20/60 s replies, barge-in, fallback | |
| Hardware | LED ACK, timeout, status, history graph, spike | |

- [ ] Record screenshots/short recordings (no PII) under `docs/qa/`.
- [ ] Fix only release-blocking issues; defer polish.

---

### Task 8: Deploy and roll back drill

- [ ] **Step 1: Backup**

```bash
ssh <host> 'cd ~/potaeto && bash scripts/backup.sh'
```

- [ ] **Step 2: Deploy the static export and core**

Use the existing rsync/deploy procedure; restart `potaeto-core`, `potaeto-caddy`, and `potaeto-voice` if present.

- [ ] **Step 3: Verify**

```bash
curl -fsS http://127.0.0.1:8010/v1/health
systemctl --user status potaeto-core potaeto-caddy
journalctl --user -u potaeto-core -n 100 --no-pager
```

- [ ] **Step 4: Roll back drill**

Stop the new build, restore the previous static export and the SQLite backup, restart, and verify health. Record the time-to-recover.

- [ ] **Step 5: Keep the previous build and backup for the release window.**

---

### Task 9: Release notes and handoff

- [ ] Write `docs/qa/2026-11-18-release-5-recovery-report.md`: what changed, test counts, benchmark results, phone matrix, known limitations (DAG starter, firmware sensor verification, Kokoro engine caveat).
- [ ] Update `README.md` only if the release changes the public setup; otherwise leave it for the separate documentation pass.
- [ ] Commit the report.
- [ ] Record the release in agent-memory with measured confidence.

---

### Task 10: Public mirror gate (paused until owner approval)

- [ ] Do **not** publish to the public mirror as part of this plan.
- [ ] Before any public publish: sanitize private project names/paths and the live hostname, run `scripts/check-pii.sh` with the private denylist, and force-push a sanitized snapshot.
- [ ] Keep `Anveshak` as the private source of truth; `potaeto` is a sanitized public snapshot.

## Self-Review

- **Spec coverage:** Tasks 1–5 execute the phase plans; Task 6 is the full gate; Task 7 is the phone matrix; Task 8 is deploy/rollback; Task 9 is handoff; Task 10 protects the public mirror.
- **Type consistency:** No new types here; the plan consumes the phase interfaces.
- **Review Focus:** Each risk has a gate or a checklist step.
