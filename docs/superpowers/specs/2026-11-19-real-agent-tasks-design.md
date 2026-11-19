# Real Agent Tasks v1 — Design

**Date:** 2026-11-19
**Status:** Approved direction; implementation in `feat/r5-task-runner` and `feat/r5-task-ui`.
**Goal:** replace simulated task execution with one real background agent run that uses tools, produces a
markdown deliverable, and is visible in the phone's task timeline.

## 1. Why

The current task engine has real leases, steps, SSE, and approvals, but the work is simulated:

- `subagent` nodes return canned text and invented findings.
- `action` nodes return `{"result":"ok"}` without calling the tool registry.
- Research can fabricate sources and report `grounding_verified: true`.
- Chat cannot start a task, and the prompt says the agent only has memory/monitor tools.
- The UI lists only `status=running`, so completed work is invisible.
- No artifacts, no completion notification, and orphaned tasks are never claimed.

This v1 fixes the credibility gap first. It is deliberately narrower than a full planner/runbook system.

## 2. Goals

- A task can be created from a natural-language **goal** (API and chat/voice).
- The task runs a real `AgentLoop` with a filtered, read-only tool set.
- The agent produces a **markdown artifact** and a short result summary.
- Every step has evidence: tool result, artifact, or an explicit failure. No fake success.
- The phone can list `Needs you / Running / Done`, open a task, and read the artifact.
- Completion/failure is stored and can notify through the existing Telegram notifier.
- A task can be started from chat with `start_task` and queried with `task_status`.

## 3. Non-goals (v1)

- Multi-step plan generation/approval, re-planning, runbooks, retries, branch conditions.
- Write-capable autonomy or `run_command`; all profiles are read-only.
- Native push notifications; Telegram plus in-app task status only.
- Binary/large artifacts; text/markdown up to 200 KB in SQLite.
- Replacing the DAG editor; existing workflows keep working, but `action` nodes must call real tools.
- Full task event replay beyond the persisted steps/artifacts.

## 4. Data model (migration `0012_task_artifacts.sql`)

`task_runs` add:
- `goal TEXT`
- `profile TEXT`
- `autonomy TEXT NOT NULL DEFAULT 'read_only'`
- `result TEXT`
- `usage_json TEXT NOT NULL DEFAULT '{}'`

`task_steps` already has `outputs_json`; use it for the agent transcript summary and tool evidence.

New `task_artifacts`:
```sql
CREATE TABLE task_artifacts (
  id TEXT PRIMARY KEY,
  task_id TEXT NOT NULL,
  name TEXT NOT NULL,
  mime_type TEXT NOT NULL DEFAULT 'text/markdown',
  size_bytes INTEGER NOT NULL DEFAULT 0,
  content TEXT NOT NULL,
  created_at REAL NOT NULL,
  FOREIGN KEY(task_id) REFERENCES task_runs(id) ON DELETE CASCADE
);
CREATE INDEX idx_task_artifacts_task ON task_artifacts(task_id);
```

`subagent_profiles` already exists; v1 reads it if present, otherwise uses the built-in read-only
profiles. No destructive change to seeded rows.

## 5. Profiles (read-only)

| Profile | Tools |
|---|---|
| `ops` | `system_health`, `http_ping`, `arduino_read`, `memory_search`, `memory_recall` |
| `research` | `lens_research`, `lens_fetch`, `lens_verify`, `memory_search`, `memory_recall`, `http_ping` |
| `repo` | `memory_search`, `memory_recall`, `system_health`, `http_ping` (no `run_command` in v1) |

If a profile tool is unavailable, the agent must report that honestly and must not invent a result.
`lens_*` failures are failures, not fabricated sources.

## 6. Runner contract

New `apps/orchestrator/app/agent/runner.py`:

```python
@dataclass
class AgentTaskResult:
    summary: str
    artifact_markdown: str
    transcript: list[dict[str, Any]]
    usage: dict[str, Any]
    evidence: list[dict[str, Any]]

async def run_agent_task(
    db: sqlite3.Connection,
    *,
    goal: str,
    profile: str,
    provider: Any,
    model: str,
    settings: Settings,
    max_turns: int = 6,
) -> AgentTaskResult:
    ...
```

- Builds a fresh `AgentLoop` with `build_tool_registry(db, allowed=profile_tools, task_engine=...)`.
- System prompt: background task agent; use tools; return a markdown report; never invent evidence.
- Max 6 tool turns. Capture tool names/results and usage.
- Final assistant text becomes `report.md` (trim to 200 KB).
- On provider/tool failure, raise; the task becomes `failed`, never completed with a fake summary.

`TaskEngine.enqueue_task(..., goal=None, profile=None, autonomy='read_only')`:
- Goal and DAG are mutually exclusive.
- Goal mode creates the task and starts `_run_agent_task_lifecycle`.
- Persists one `agent` step with status/progress, the transcript summary, evidence, usage, result, and artifact.
- Emits `task_completed`/`task_failed`.
- Notification callback: optional `notify(text)` injected into `TaskEngine`; Telegram when configured.

`SwarmCoordinator.spawn_subagent` must require a `runner`; the canned fallback is removed. Tests inject a
fake runner. `action` nodes call the injected tool registry; a missing tool is an explicit failure.
`research-drill` must not fabricate sources.

## 7. API

`POST /v1/tasks` adds:
```json
{ "goal": "string", "profile": "ops|research|repo", "autonomy": "read_only", "title": "optional" }
```
Goal and existing DAG/workflow fields are mutually exclusive.

- `GET /v1/tasks?status=all|running|completed|failed|queued` returns goal, profile, artifact_count.
- `GET /v1/tasks/{id}` returns task + steps + artifacts + usage + result.
- `GET /v1/tasks/{id}/artifacts` lists metadata.
- `GET /v1/tasks/{id}/artifacts/{aid}` returns the content with `text/markdown`.
- `POST /v1/tasks/{id}/cancel` unchanged.

Chat tools (registered only when a TaskEngine is available):
- `start_task(goal, profile='ops', title=None) -> {task_id, status, goal}`
- `task_status(task_id) -> {status, result, artifacts:[names]}`

Update the persona prompt to state honestly that it can start background tasks and schedules. Do not
claim tools that are not registered.

## 8. Frontend

- `TaskSummary` gains `goal`, `profile`, `artifact_count`; add `TaskArtifact` and `TaskDetail`.
- `CoreClient.createTask` accepts `{goal, profile, title}`; `listTasks` accepts `status='all'`;
  `getTask`/`getTaskArtifacts`/`artifactUrl`.
- Tasks surface in the Executive Center's existing "Active Tasks & Vitals" tab:
  - Segmented `Needs you` (paused/approval), `Running`, `Done` (completed/failed).
  - Rows: goal or title, profile chip, age, artifact count, status.
  - Tap opens `TaskDetailSheet`: result summary, vertical steps/timeline, artifact viewer
    (markdown render + raw toggle + download), cancel for queued/running.
- Chat: no inline card in v1. The chat tool returns a short text confirmation with the task id;
  the user can open the Tasks tab.
- Truthful status labels; no "Live" badge for a finished or failed task.

## 9. Tests

Backend:
- Fake provider that emits a tool call; assert the tool result is in the step evidence and the
  markdown artifact is stored.
- Goal task completion, failure, cancel, history (`status=all`), artifact list/content.
- `start_task`/`task_status` tools registered and callable; prompt includes tasks.
- Canned subagent fallback raises; `action` node calls the registry; missing tool fails.
- Research fallback cannot report fabricated success.
- Orphan recovery: a queued goal task is claimed by a poller (or documented as v1 limitation if the
  poller is deferred; do not silently leave it).

Frontend:
- Task list segments, status labels, artifact count.
- Detail sheet renders result, steps, artifact markdown/raw.
- Client methods/build with the new types.
- No regression in the existing drawer tabs.

## 10. Acceptance

- From chat: "Start a background task to check system health and write a short report" -> tool call,
  task id, real `system_health` evidence, `report.md`, completed status.
- From the API: same with `POST /v1/tasks`.
- Phone: Tasks tab shows Running then Done; detail shows the evidence/artifact; no fake content.
- A simulated path (missing tool/provider) ends `failed` with a clear error, never `completed`.
- Full local gate (pytest/Vitest/tsc/build/PII) and a phone E2E.

## 11. Decisions

- v1 is one real agent run, not a planner. Artifacts are markdown text in SQLite.
- Read-only profiles; `run_command` and write actions are deferred.
- Telegram + in-app status; no native push.
- Existing DAGs remain, but fake `action`/`subagent` paths become failures.
- The first demo goal is an ops report; a repo sentinel/runbook follows.
