# Crons & Timers — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Turn the read-only timer list into a working Crons/Timers feature: create, edit, enable/disable, run-now, delete, and inspect run history.

**Architecture:** Add a `JobRunRepo` and per-job API routes around the existing `Scheduler`/`JobRepo`. Fix the production `JobRunner` wiring so tool and LLM steps can execute. Add a focused `CronsTab` to the Executive Center and a `CoreClient` jobs API.

**Tech Stack:** FastAPI, SQLite, croniter, pytest; Next.js 16, React 19, TypeScript, Vitest.

**Spec:** `docs/superpowers/specs/2026-11-18-release-5-mobile-recovery-design.md`

## Global Constraints

- Every jobs route requires a paired device (`require_device`), including `/v1/jobs/{id}/runs`.
- Schedules are 5-field cron strings; timezones are IANA names; invalid values are 422.
- A disabled job must never be leased; re-enabling must recompute `next_run` from now.
- Run-now must respect the lease and must not double-run a due job.
- Deleting a job must delete its `job_runs` first (FK is ON, no cascade).
- Errors are persisted in `job_runs.error` and surfaced in the UI; no silent empty state.
- TDD; commit after each task.

## Review Focus

- Disabled job: never fires, shows “Disabled”, re-enable does not fire immediately.
- Run-now while a scheduled run is already leased: no double execution.
- Delete with run history: succeeds without FK errors.
- Invalid cron/timezone: client shows the server’s 422 message.
- Long/failed workflow: history shows status, output, and error.
- Phone: the Crons tab is reachable, scrolls, and dialogs fit the screen.

---

### Task 1: Job run repository and index

**Files:**
- Create: `apps/orchestrator/app/db/repositories/job_runs.py`
- Create: `apps/orchestrator/app/db/migrations/0010_job_runs_recovery.sql`
- Test: `apps/orchestrator/tests/test_job_runs.py`

**Interfaces:**
- Produces:

```python
@dataclass(frozen=True)
class JobRun:
    id: str
    job_id: str
    status: str
    started_at: str | None
    finished_at: str | None
    output: str | None
    error: str | None


class JobRunRepo(BaseRepo):
    table = "job_runs"
    def list_for_job(self, job_id: str, *, limit: int = 50, offset: int = 0) -> list[JobRun]
    def latest_for_job(self, job_id: str) -> JobRun | None
    def create(self, *, job_id: str, status: str, started_at: str | None, finished_at: str | None, output: Any, error: str | None) -> JobRun
    def delete_for_job(self, job_id: str) -> None
```

- [ ] **Step 1: Write the failing tests**

```python
def test_create_and_list_runs(db):
    repo = JobRunRepo(db)
    repo.create(job_id="j1", status="success", started_at="2026-01-01 00:00:00",
                finished_at="2026-01-01 00:00:01", output={"ok": True}, error=None)
    runs = repo.list_for_job("j1")
    assert len(runs) == 1
    assert runs[0].status == "success"

def test_delete_for_job_removes_all_runs(db):
    repo = JobRunRepo(db)
    repo.create(job_id="j1", status="error", started_at=None, finished_at=None,
                output=None, error="boom")
    repo.delete_for_job("j1")
    assert repo.list_for_job("j1") == []
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_job_runs.py -q`

Expected: FAIL — module missing.

- [ ] **Step 3: Implement the repo and migration**

`0010_job_runs_recovery.sql`:

```sql
CREATE INDEX IF NOT EXISTS idx_job_runs_job_finished
  ON job_runs(job_id, finished_at DESC);
```

`JobRunRepo` uses `from_row`, `dump_json`, `new_id("jr")`, and `BaseRepo` helpers. `output` is stored as JSON when not a string; `error` is a plain string.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_job_runs.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/db/repositories/job_runs.py apps/orchestrator/app/db/migrations/0010_job_runs_recovery.sql apps/orchestrator/tests/test_job_runs.py
git commit -m "feat(scheduler): add job run repository and index"
```

---

### Task 2: Scheduler update, delete, and lease-one

**Files:**
- Modify: `apps/orchestrator/app/scheduler/runner.py`
- Test: `apps/orchestrator/tests/test_scheduler.py`

**Interfaces:**
- Produces:

```python
class Scheduler:
    def update_job(self, job_id: str, *, name: str | None = None,
                   schedule: str | None = None, timezone: str | None = None,
                   workflow_json: dict[str, Any] | None = None,
                   enabled: bool | None = None) -> Job
    def delete_job(self, job_id: str) -> None
    def lease_job(self, job_id: str, now: datetime | str | None = None) -> Job | None
```

- `update_job` validates schedule/timezone, recomputes `next_run` from now when the schedule, timezone, or enabled state changes, and clears `lease_owner`/`lease_until`.
- `lease_job` is the single-job variant of `lease_due`, using the same conditional update.
- `delete_job` deletes `job_runs` then the job inside one transaction.

- [ ] **Step 1: Write the failing tests**

```python
def test_disable_clears_next_run_and_enable_recomputes(db):
    s = Scheduler(db)
    job = s.create_job("j", "0 8 * * *", "UTC", {"steps": []})
    s.update_job(job.id, enabled=False)
    assert JobRepo(db).get(job.id).enabled == 0
    assert JobRepo(db).get(job.id).next_run is None
    reenabled = s.update_job(job.id, enabled=True)
    assert reenabled.next_run is not None

def test_delete_removes_runs_first(db):
    s = Scheduler(db)
    job = s.create_job("j", "0 8 * * *", "UTC", {"steps": []})
    JobRunRepo(db).create(job_id=job.id, status="success", started_at=None,
                          finished_at=None, output=None, error=None)
    s.delete_job(job.id)
    assert JobRepo(db).get(job.id) is None
    assert JobRunRepo(db).list_for_job(job.id) == []
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_scheduler.py -q -k "disable_clears or delete_removes"`

Expected: FAIL — methods missing.

- [ ] **Step 3: Implement the scheduler methods**

Use `_load_zone`, `_next_after`, and `_to_db`. For disable, set `next_run=None`; for enable, compute from `datetime.now(UTC)`. Do not lease a disabled job.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_scheduler.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/scheduler/runner.py apps/orchestrator/tests/test_scheduler.py
git commit -m "feat(scheduler): support update, delete, and single-job leases"
```

---

### Task 3: Per-job API routes and run history

**Files:**
- Modify: `apps/orchestrator/app/api/jobs.py`
- Test: `apps/orchestrator/tests/test_scheduler.py` or new `tests/test_jobs_api.py`

**Interfaces:**
- Produces:

```python
class JobRunResponse(BaseModel):
    id: str
    job_id: str
    status: str
    started_at: str | None
    finished_at: str | None
    output: str | None
    error: str | None

class UpdateJobRequest(BaseModel):
    name: str | None = None
    schedule: str | None = None
    timezone: str | None = None
    workflow: dict[str, Any] | None = None
    enabled: bool | None = None
```

Routes:

- `GET /v1/jobs/{job_id}` → `JobResponse`; 404 if missing.
- `PATCH /v1/jobs/{job_id}` → `JobResponse`; 422 on invalid cron/timezone; 404 if missing.
- `DELETE /v1/jobs/{job_id}` → 204; 404 if missing.
- `POST /v1/jobs/{job_id}/run` → `JobResponse` with `last_run_status` set; uses `request.app.state.job_runner.run_job_now`.
- `GET /v1/jobs/{job_id}/runs?limit=50&offset=0` → `{runs: [JobRunResponse]}`.
- `POST /v1/jobs/preview` with `{schedule, timezone}` → `{next_runs: [str, str, str]}` (uses `croniter`).

Add `enabled: bool = True` to `CreateJobRequest`. Add `last_run_status`/`last_run_error` to `JobResponse.from_job` using `JobRunRepo.latest_for_job`.

- [ ] **Step 1: Write the failing API tests**

```python
def test_patch_job_toggles_and_recomputes(client, auth_headers):
    created = client.post("/v1/jobs", json={"name": "j", "schedule": "0 8 * * *",
                                            "timezone": "UTC", "workflow": {"steps": []}},
                          headers=auth_headers).json()
    patched = client.patch(f"/v1/jobs/{created['id']}", json={"enabled": False},
                           headers=auth_headers)
    assert patched.status_code == 200
    assert patched.json()["enabled"] is False

def test_job_runs_history(client, auth_headers):
    # create job, insert a run via JobRunRepo, then GET /runs
    ...
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_jobs_api.py -q`

Expected: FAIL — 404/405 for new routes.

- [ ] **Step 3: Implement the routes**

Use `JobRepo`, `JobRunRepo`, `Scheduler`, and the app-state runner. Map `ValueError` to 422, missing rows to 404. Validate workflow steps with the existing parser before save; return 422 for unknown step types.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_jobs_api.py tests/test_scheduler.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/api/jobs.py apps/orchestrator/tests/test_jobs_api.py
git commit -m "feat(api): add per-job edit, delete, run, and history routes"
```

---

### Task 4: Production job runner uses the real tools and provider

**Files:**
- Create: `apps/orchestrator/app/agent/factory.py` (add `build_tool_registry`)
- Modify: `apps/orchestrator/app/main.py:251-256`
- Modify: `apps/orchestrator/app/scheduler/runner.py` (persist `error` field)
- Test: `apps/orchestrator/tests/test_scheduler.py`

**Interfaces:**
- Produces: `build_tool_registry(db: sqlite3.Connection, *, memory_scope: str) -> ToolRegistry`.
- `JobRunner.run_job_now(job_id: str) -> Job`.
- `Scheduler.complete(job_id, status, output)` writes `job_runs.error` from `output["error"]` when status is `error`.

- [ ] **Step 1: Write the failing tests**

```python
def test_runner_has_tools_and_provider(db):
    registry = build_tool_registry(db, memory_scope="project:Anveshak")
    assert "memory_search" in registry.as_tool_map()
    runner = JobRunner(Scheduler(db), registry=registry, provider=object())
    assert runner.registry is registry
    assert runner.provider is not None
```

```python
def test_failed_run_persists_error(db):
    # run a job whose step raises; assert JobRunRepo.latest_for_job(...).error
    ...
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_scheduler.py -q -k "has_tools or persists_error"`

Expected: FAIL — registry helper / error persistence missing.

- [ ] **Step 3: Implement**

- Move the tool-map construction used by `AgentLoop` into `build_tool_registry`; reuse it from `AgentLoop` and `JobRunner`.
- In `_start_job_runner`, pass `registry=build_tool_registry(...)` and `provider=app.state.providers.get(...)` (the active provider). Pass `telegram_bot` as today.
- In `Scheduler.complete`, insert `error` into `job_runs.error` when `status == "error"`; keep the full output JSON.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_scheduler.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/agent/factory.py apps/orchestrator/app/main.py apps/orchestrator/app/scheduler/runner.py apps/orchestrator/tests/test_scheduler.py
git commit -m "fix(scheduler): wire the production runner to tools and providers"
```

---

### Task 5: Client and types for jobs

**Files:**
- Modify: `src/lib/core/types.ts`
- Modify: `src/lib/core/client.ts`
- Test: `src/lib/core/client.test.ts`

**Interfaces:**
- Produces:

```ts
export interface JobInfo {
  id: string; name: string; schedule: string | null; timezone: string | null;
  workflow: Record<string, unknown>; enabled: boolean;
  lastRun: string | null; nextRun: string | null; attemptCount: number;
  createdAt: string; lastRunStatus?: string | null; lastRunError?: string | null;
}
export interface JobRunInfo {
  id: string; jobId: string; status: string;
  startedAt: string | null; finishedAt: string | null;
  output: string | null; error: string | null;
}
```

- `CoreClient.listJobs(): Promise<JobInfo[]>`
- `CoreClient.createJob(input: { name: string; schedule: string; timezone: string; workflow: Record<string, unknown>; enabled?: boolean }): Promise<JobInfo>`
- `CoreClient.updateJob(id: string, patch: Partial<...>): Promise<JobInfo>`
- `CoreClient.deleteJob(id: string): Promise<void>`
- `CoreClient.runJob(id: string): Promise<JobInfo>`
- `CoreClient.getJobRuns(id: string, limit?: number, offset?: number): Promise<JobRunInfo[]>`
- `CoreClient.previewSchedule(schedule: string, timezone: string): Promise<string[]>`

- [ ] **Step 1: Write the failing client test**

```ts
it('maps jobs and run history', async () => {
  const client = new CoreClient({ baseUrl: 'http://core', fetch: mockFetch });
  mockFetch.mockResolvedValue(jsonResponse({ jobs: [{ id: 'j1', name: 'j', schedule: '0 8 * * *', timezone: 'UTC', workflow: {}, enabled: true, last_run: null, next_run: null, attempt_count: 0, created_at: 'now' }] }));
  const jobs = await client.listJobs();
  expect(jobs[0].nextRun).toBeNull();
});
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `npx vitest run src/lib/core/client.test.ts -t "maps jobs"`

Expected: FAIL — methods missing.

- [ ] **Step 3: Implement the mappings**

Use the existing `requestJson`/wire mapping style; map snake_case to camelCase. Delete returns `void` and accepts 204.

- [ ] **Step 4: Run the test to verify it passes**

Run: `npx vitest run src/lib/core/client.test.ts`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/lib/core/types.ts src/lib/core/client.ts src/lib/core/client.test.ts
git commit -m "feat(client): add jobs and run-history API"
```

---

### Task 6: Crons tab UI

**Files:**
- Create: `src/components/tasks/tabs/CronsTab.tsx`
- Modify: `src/components/tasks/TaskWorkflowDrawer.tsx`
- Test: `src/components/tasks/CronsTab.test.tsx`
- Test: `src/components/tasks/TaskWorkflowDrawer.test.tsx`

**Interfaces:**
- `CronsTab` props:

```ts
{
  jobs: JobInfo[];
  runs: Record<string, JobRunInfo[]>;
  loading: boolean;
  error: string | null;
  onCreate: (input: CreateJobInput) => Promise<void>;
  onUpdate: (id: string, patch: UpdateJobPatch) => Promise<void>;
  onDelete: (id: string) => Promise<void>;
  onRun: (id: string) => Promise<void>;
  onLoadRuns: (id: string) => Promise<void>;
  onRefresh: () => void;
}
```

- The drawer adds `'crons'` to `TabKey` and a fifth tab; on phones the tab grid becomes 2 columns with the fifth spanning both columns or a 2/3 wrap. It must remain reachable.

- [ ] **Step 1: Write the failing UI test**

```tsx
it('toggles, runs, and opens history for a job', async () => {
  const onUpdate = vi.fn().mockResolvedValue(undefined);
  const onRun = vi.fn().mockResolvedValue(undefined);
  const onLoadRuns = vi.fn().mockResolvedValue(undefined);
  render(<CronsTab jobs={[job]} runs={{}} loading={false} error={null}
    onCreate={vi.fn()} onUpdate={onUpdate} onDelete={vi.fn()}
    onRun={onRun} onLoadRuns={onLoadRuns} onRefresh={vi.fn()} />);
  fireEvent.click(screen.getByRole('switch', { name: /enabled/i }));
  expect(onUpdate).toHaveBeenCalledWith('j1', { enabled: false });
  fireEvent.click(screen.getByText('Run now'));
  expect(onRun).toHaveBeenCalledWith('j1');
  fireEvent.click(screen.getByText('History'));
  expect(onLoadRuns).toHaveBeenCalledWith('j1');
});
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `npx vitest run src/components/tasks/CronsTab.test.tsx`

Expected: FAIL — component missing.

- [ ] **Step 3: Implement the tab**

- List rows: name, schedule, timezone, next run, last run/status, enabled switch.
- Actions: Run now, Edit, Delete (confirm), History (expand run rows).
- Create/Edit dialog: name, 5-field cron, timezone, workflow template (`noop`, `notify`, `llm`, `memory_add`, `tool`) + JSON editor; show preview next 3 runs; submit error.
- Empty state: “No scheduled jobs” + Create.
- Error banner from `error`; loading skeleton.
- Use `max-h-[60dvh] overflow-y-auto` for the list/dialog on phones.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `npx vitest run src/components/tasks/CronsTab.test.tsx src/components/tasks/TaskWorkflowDrawer.test.tsx`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/components/tasks/tabs/CronsTab.tsx src/components/tasks/CronsTab.test.tsx src/components/tasks/TaskWorkflowDrawer.tsx src/components/tasks/TaskWorkflowDrawer.test.tsx
git commit -m "feat(ui): add usable crons and timer controls"
```

---

### Task 7: Regression and phone verification

- [ ] Run `cd apps/orchestrator && uv run --extra dev pytest -q` → all pass.
- [ ] Run `npx vitest run` → all pass.
- [ ] Run `npm run build && node scripts/check-static-export.mjs && bash scripts/smoke.sh` → all pass.
- [ ] On the phone: create a job, disable it, re-enable it, run-now, open history, delete it. Verify no duplicate run after run-now.
- [ ] Commit any test-only fixes.

## Self-Review

- **Spec coverage:** Tasks 1–4 cover the backend and runner; Task 5 covers the client; Task 6 covers the UI; Task 7 covers regression and phone.
- **Type consistency:** `JobInfo`, `JobRunInfo`, `CreateJobInput`, and `UpdateJobPatch` are defined in Task 5 and used in Task 6.
- **Review Focus:** Each risk in the Review Focus section maps to a test or a phone verification step.
