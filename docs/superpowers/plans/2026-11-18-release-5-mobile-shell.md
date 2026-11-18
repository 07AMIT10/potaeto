# Release 5 Mobile Shell & Truthful Panels — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the Executive Center usable on a phone and replace the placeholder Vitals, Workflow, DAG, and Swarm panels with real data or honest empty/error states.

**Architecture:** Replace the scroll-snap drawer with a single full-screen overlay on phones and a left sheet on desktop. Split the monolithic drawer into focused tab components. Make the DAG pointer-driven with pan/pinch/fit. Wire the tabs to the existing task, workflow, DAG, and swarm APIs; remove synthetic data.

**Tech Stack:** Next.js 16 static export, React 19, TypeScript, Tailwind, Vitest + Testing Library, FastAPI, pytest.

**Spec:** `docs/superpowers/specs/2026-11-18-release-5-mobile-recovery-design.md`

## Global Constraints

- Phone-first: 360×640 is the baseline; no feature may require horizontal page scrolling.
- No horizontal swipe-to-close. Close only via X, Escape, or backdrop.
- No fake data: every panel shows real data, an empty state, or an error state.
- Keep the existing `dialog` focus trap and `aria-modal` behavior.
- Preserve cookie/bearer auth; every new client call must use `CoreClient`.
- TDD: write the failing test, run it, implement, run it, commit.
- No PII in code, tests, docs, or commit messages; use placeholders.

## Review Focus

- Narrow phone + soft keyboard: the sheet must scroll, not clip or close.
- Touch pan and pinch on the DAG; page cannot scroll while panning the canvas.
- Core offline or 401: each tab must show an error, not “0 tasks” or “Active & Healthy”.
- Empty backend (no DAG definitions, no tasks, no swarms): explicit empty state with a next action.
- Long workflow: cancel/abort must stop the UI wait and surface the server error.

---

### Task 1: Replace the scroll-snap drawer shell

**Files:**
- Modify: `src/app/globals.css:150-237`
- Modify: `src/components/tasks/TaskWorkflowDrawer.tsx:154-270,338-354`
- Test: `src/components/tasks/TaskWorkflowDrawer.test.tsx`

**Interfaces:**
- Consumes: `TaskWorkflowDrawerProps` unchanged.
- Produces: `data-testid="drawer-sheet"` on the sheet; no `.Drawer-scroller` element.

- [ ] **Step 1: Write the failing test**

Add to `TaskWorkflowDrawer.test.tsx`:

```tsx
it('renders a single scrollable sheet without the swipe carousel', () => {
  const { container } = render(
    <TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />
  );
  expect(container.querySelector('.Drawer-scroller')).toBeNull();
  const sheet = screen.getByTestId('drawer-sheet');
  expect(sheet).toHaveClass('overflow-y-auto');
  expect(screen.getByTestId('drawer-close-btn')).toBeInTheDocument();
});
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `npx vitest run src/components/tasks/TaskWorkflowDrawer.test.tsx -t "single scrollable sheet"`

Expected: FAIL — `.Drawer-scroller` exists / `drawer-sheet` test id missing.

- [ ] **Step 3: Implement the single-sheet shell**

In `globals.css`, delete `.Drawer-scroller`, its `::after`, the scroll-timeline block, and the mobile `--drawer-width` carousel. Use:

```css
.Drawer {
  inset: 0;
  width: 100dvw;
  height: 100dvh;
  max-width: none;
  max-height: none;
  margin: 0;
  padding: 0;
  background: transparent;
  border: 0;
}

.Drawer::backdrop {
  background: #000;
  opacity: 0.5;
}

.Drawer-sheet {
  display: flex;
  flex-direction: column;
  width: 100%;
  height: 100dvh;
  background: var(--card);
  color: var(--foreground);
  overflow-y: auto;
  overscroll-behavior: contain;
}

@media (min-width: 640px) {
  .Drawer-sheet {
    width: min(32em, 480px);
    margin-right: auto;
    border-right: 1px solid var(--card-border);
    box-shadow: 4px 0 24px rgba(0, 0, 0, 0.25);
  }
}
```

In `TaskWorkflowDrawer.tsx`, remove `scrollerRef` and the scroll-to logic in the show/close effect. Render:

```tsx
<dialog ... className="Drawer" ...>
  <nav
    ref={sheetRef}
    data-testid="drawer-sheet"
    aria-label="Executive Center Sheet"
    className="Drawer-sheet"
  >
    ...
  </nav>
</dialog>
```

Keep `dialog.showModal()` / `dialog.close()`, backdrop click, Escape, and the close button.

- [ ] **Step 4: Run the test to verify it passes**

Run: `npx vitest run src/components/tasks/TaskWorkflowDrawer.test.tsx`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/app/globals.css src/components/tasks/TaskWorkflowDrawer.tsx src/components/tasks/TaskWorkflowDrawer.test.tsx
git commit -m "fix(ui): replace swipe drawer with a single accessible sheet"
```

---

### Task 2: Responsive tabs and focused tab components

**Files:**
- Create: `src/components/tasks/tabs/VitalsTab.tsx`
- Create: `src/components/tasks/tabs/WorkflowsTab.tsx`
- Create: `src/components/tasks/tabs/DagTab.tsx`
- Create: `src/components/tasks/tabs/SwarmsTab.tsx`
- Modify: `src/components/tasks/TaskWorkflowDrawer.tsx:388-1052`
- Test: `src/components/tasks/TaskWorkflowDrawer.test.tsx`

**Interfaces:**
- Produces: `type TabKey = 'vitals' | 'workflows' | 'dag' | 'swarms'`.
- Produces: tab components with explicit props, no `CoreClient` inside them.
- `VitalsTab` props: `{ monitorStatus, tasks, telemetry, loading, error, approvalsResolving, onRefresh, onResolveApproval }`.
- `WorkflowsTab` props: `{ workflows, states, loading, error, onExecute, onCancel }`.
- `DagTab` props: `{ definitions, activeId, nodes, edges, selectedNode, loading, error, running, onSelect, onNodeClick, onNodeMove, onExecute, onSave, onRefresh }`.
- `SwarmsTab` props: `{ status, loading, error, onRefresh }`.

- [ ] **Step 1: Write the failing test**

Add to `TaskWorkflowDrawer.test.tsx`:

```tsx
it('keeps all four tabs reachable on a phone-width tab list', () => {
  render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
  expect(screen.getByTestId('tab-list')).toHaveClass('grid-cols-2');
  for (const id of ['tab-vitals', 'tab-workflows', 'tab-dag', 'tab-swarms']) {
    expect(screen.getByTestId(id)).toBeInTheDocument();
  }
});
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `npx vitest run src/components/tasks/TaskWorkflowDrawer.test.tsx -t "four tabs reachable"`

Expected: FAIL — no `tab-list` test id / no `grid-cols-2`.

- [ ] **Step 3: Extract and re-layout**

Create the four tab components by moving the existing JSX blocks. Keep their current `data-testid`s (`vitals-tab-content`, `workflows-tab-content`, `dag-tab-content`, `swarms-tab-content`). Replace the tab list with:

```tsx
<div
  data-testid="tab-list"
  role="tablist"
  className="grid grid-cols-2 gap-1 p-2 border-b border-[var(--card-border)] bg-[var(--card)] sm:flex sm:items-center sm:gap-0 sm:p-0"
>
  {/* buttons: w-full sm:w-auto; no shrink-0 or overflow-x-auto */}
</div>
```

Move all data fetching/state to `TaskWorkflowDrawer`; tab components receive props and render. Do not change backend calls yet.

- [ ] **Step 4: Run the test to verify it passes**

Run: `npx vitest run src/components/tasks/TaskWorkflowDrawer.test.tsx`

Expected: PASS; all existing tab tests still pass.

- [ ] **Step 5: Commit**

```bash
git add src/components/tasks/TaskWorkflowDrawer.tsx src/components/tasks/tabs src/components/tasks/TaskWorkflowDrawer.test.tsx
git commit -m "refactor(ui): split executive tabs and make them phone-safe"
```

---

### Task 3: Touch pan, pinch, and fit-to-screen for the DAG

**Files:**
- Create: `src/components/tasks/usePanZoom.ts`
- Test: `src/components/tasks/usePanZoom.test.ts`
- Modify: `src/components/tasks/WorkflowCanvas.tsx:74-282`
- Test: `src/components/tasks/WorkflowCanvas.test.tsx`

**Interfaces:**
- Produces:

```ts
export interface ViewTransform { x: number; y: number; scale: number }
export function fitView(nodes: WorkflowNode[], width: number, height: number, padding?: number): ViewTransform
export function panBy(view: ViewTransform, dx: number, dy: number): ViewTransform
export function zoomAt(view: ViewTransform, delta: number, point: { x: number; y: number }): ViewTransform
```

- `fitView` uses `NODE_WIDTH=180`, `NODE_HEIGHT=80`, computes bounds, and returns a centered transform with `scale <= 1`.
- `zoomAt` keeps the point under the cursor/finger fixed.
- `WorkflowCanvas` uses pointer events, `touch-action: none`, and `setPointerCapture`.

- [ ] **Step 1: Write the failing tests**

`usePanZoom.test.ts`:

```ts
it('fits an 870px-wide graph into a 360px viewport', () => {
  const view = fitView([{ id: 'a', position: { x: 690, y: 80 } } as WorkflowNode], 360, 520);
  expect(view.scale).toBeLessThan(1);
  expect(view.x + (690 + 180) * view.scale).toBeLessThanOrEqual(360);
});
```

`WorkflowCanvas.test.tsx`:

```tsx
it('uses a non-scrolling touch surface and exposes a fit control', () => {
  render(<WorkflowCanvas nodes={[]} edges={[]} />);
  expect(screen.getByTestId('workflow-canvas')).toHaveStyle({ touchAction: 'none' });
  expect(screen.getByTestId('fit-view-btn')).toBeInTheDocument();
});
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `npx vitest run src/components/tasks/usePanZoom.test.ts src/components/tasks/WorkflowCanvas.test.tsx`

Expected: FAIL — modules/functions/controls missing.

- [ ] **Step 3: Implement the transform helpers and pointer canvas**

Implement `usePanZoom.ts` as pure functions (no React state). In `WorkflowCanvas`:

- Keep `view` state (`{x,y,scale}`); call `fitView` on mount and when `nodes` change (use `containerRef.current.clientWidth/clientHeight`).
- Add `onPointerDown`, `onPointerMove`, `onPointerUp`, `onPointerCancel`; track active pointers in a `Map`.
- One pointer: `panBy`; two pointers: compute distance and `zoomAt` around the midpoint.
- `onPointerDown` on the container calls `setPointerCapture`; guard for jsdom.
- Node cards use pointer events for drag; `stopPropagation` on pointerdown/click.
- Remove mouse handlers and the fixed 50% minimum.
- Add `data-testid="fit-view-btn"`; zoom +/- and Reset use the helpers.
- Set `style={{ touchAction: 'none' }}` on the canvas container.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `npx vitest run src/components/tasks/usePanZoom.test.ts src/components/tasks/WorkflowCanvas.test.tsx`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/components/tasks/usePanZoom.ts src/components/tasks/usePanZoom.test.ts src/components/tasks/WorkflowCanvas.tsx src/components/tasks/WorkflowCanvas.test.tsx
git commit -m "feat(ui): add touch pan, pinch, and fit-to-view to the DAG"
```

---

### Task 4: Real active tasks and honest Vitals errors

**Files:**
- Modify: `apps/orchestrator/app/api/monitor.py:120-160`
- Modify: `src/lib/core/types.ts:235-263`
- Modify: `src/lib/core/client.ts` (add `listTasks`)
- Modify: `src/components/tasks/TaskWorkflowDrawer.tsx`
- Modify: `src/components/tasks/tabs/VitalsTab.tsx`
- Test: `apps/orchestrator/tests/test_workflows_api.py` (monitor section)
- Test: `src/components/tasks/TaskWorkflowDrawer.test.tsx`

**Interfaces:**
- Produces: `TaskSummary { id: string; title: string; status: string; progress?: number | null; started_at?: string | null; finished_at?: string | null; error?: string | null }`.
- Produces: `CoreClient.listTasks(status?: string, limit?: number): Promise<TaskSummary[]>` calling `GET /v1/tasks?status=...&limit=...`.
- Produces: `VitalsTab` props include `tasks: TaskSummary[]`, `tasksLoading: boolean`, `tasksError: string | null`.

- [ ] **Step 1: Write the failing backend test**

In `test_workflows_api.py`, assert the monitor response no longer contains the synthetic task IDs:

```python
def test_monitor_status_has_no_synthetic_active_tasks(client):
    body = client.get("/v1/monitor/status").json()
    assert body["active_tasks"] == []
```

- [ ] **Step 2: Write the failing frontend test**

In `TaskWorkflowDrawer.test.tsx`, mock `client.listTasks` to resolve one task and assert it renders; then mock rejection and assert an error banner:

```tsx
it('renders real tasks and shows a task error', async () => {
  client.listTasks = vi.fn().mockResolvedValue([
    { id: 't1', title: 'Real background task', status: 'running', progress: 42 },
  ]);
  render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
  expect(await screen.findByText('Real background task')).toBeInTheDocument();
});
```

- [ ] **Step 3: Run the tests to verify they fail**

Run:

```bash
cd apps/orchestrator && uv run --extra dev pytest tests/test_workflows_api.py -q
cd ../.. && npx vitest run src/components/tasks/TaskWorkflowDrawer.test.tsx -t "real tasks"
```

Expected: FAIL — synthetic tasks still returned; `listTasks` missing.

- [ ] **Step 4: Implement**

- Remove the hardcoded supervisor task list from `monitor.py`; set `active_tasks: []` (keep the response field for compatibility).
- Add `listTasks` to `CoreClient` as above.
- In `TaskWorkflowDrawer`, call `client.listTasks('running', 20)` in `fetchStatus`; track `tasks`, `tasksLoading`, `tasksError`.
- `VitalsTab` renders the task list; each task is a `<button>` with `aria-expanded` and a details panel (id, status, progress, started_at, error). Render `vitalsError`/`tasksError` in a visible banner. Empty state: “No active background tasks.”

- [ ] **Step 5: Run the tests to verify they pass**

Run the commands from Step 3. Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add apps/orchestrator/app/api/monitor.py apps/orchestrator/tests/test_workflows_api.py src/lib/core/types.ts src/lib/core/client.ts src/components/tasks/TaskWorkflowDrawer.tsx src/components/tasks/tabs/VitalsTab.tsx src/components/tasks/TaskWorkflowDrawer.test.tsx
git commit -m "feat(ui): show real active tasks and expose vitals errors"
```

---

### Task 5: Workflow Launcher uses the real catalog and shows results

**Files:**
- Modify: `src/components/tasks/TaskWorkflowDrawer.tsx`
- Modify: `src/components/tasks/tabs/WorkflowsTab.tsx`
- Modify: `src/lib/core/client.ts` (optional `AbortSignal`)
- Test: `src/components/tasks/TaskWorkflowDrawer.test.tsx`

**Interfaces:**
- `CoreClient.executeWorkflow(workflow: string, payload?: Record<string, unknown>, signal?: AbortSignal): Promise<WorkflowExecutionResponse>`.
- `WorkflowsTab` props: `{ workflows: WorkflowInfo[]; states: Record<string, ExecutionState>; loading: boolean; error: string | null; onExecute: (id: string) => void; onCancel: (id: string) => void }`.

- [ ] **Step 1: Write the failing test**

```tsx
it('renders the backend workflow catalog and shows result data', async () => {
  client.listWorkflows = vi.fn().mockResolvedValue([
    { id: 'brief', name: 'Brief', icon: '🌅', description: 'Real workflow', endpoint: '' },
  ]);
  client.executeWorkflow = vi.fn().mockResolvedValue({
    workflow: 'brief', status: 'completed', summary: 'done', timestamp: 'now',
    data: { findings: ['one'] },
  });
  render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
  fireEvent.click(screen.getByTestId('tab-workflows'));
  expect(await screen.findByText('Brief')).toBeInTheDocument();
  fireEvent.click(screen.getByText('Execute'));
  expect(await screen.findByText(/findings/)).toBeInTheDocument();
});
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `npx vitest run src/components/tasks/TaskWorkflowDrawer.test.tsx -t "backend workflow catalog"`

Expected: FAIL — hardcoded list / `data` not rendered.

- [ ] **Step 3: Implement**

- Delete `DEFAULT_WORKFLOWS`; fetch `client.listWorkflows()` when the drawer opens.
- Handle loading/error/empty states in `WorkflowsTab`.
- Add an `AbortController` per execution; pass `signal` to `executeWorkflow`; add a Cancel button while running.
- Render `state.data` as a formatted `<pre>` or key/value list, not just `summary`.
- Keep the existing `data-testid="workflows-tab-content"`.

- [ ] **Step 4: Run the test to verify it passes**

Run: `npx vitest run src/components/tasks/TaskWorkflowDrawer.test.tsx`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/components/tasks/TaskWorkflowDrawer.tsx src/components/tasks/tabs/WorkflowsTab.tsx src/lib/core/client.ts src/components/tasks/TaskWorkflowDrawer.test.tsx
git commit -m "feat(ui): use the real workflow catalog and show results"
```

---

### Task 6: Visual DAG uses real definitions, validation, execution, and events

**Files:**
- Modify: `src/lib/core/types.ts`
- Modify: `src/lib/core/client.ts`
- Modify: `src/components/tasks/TaskWorkflowDrawer.tsx`
- Modify: `src/components/tasks/tabs/DagTab.tsx`
- Test: `src/components/tasks/TaskWorkflowDrawer.test.tsx`
- Test: `src/lib/core/client.test.ts`

**Interfaces:**
- `DagWorkflowDefinition { id: string; name: string; description: string; dag: { nodes: WorkflowNode[]; edges: WorkflowEdge[] }; enabled: boolean; created_at?: string }`.
- `TaskRun { id: string; title: string; status: string; progress?: number | null }`.
- `CoreClient.listDagWorkflows(): Promise<DagWorkflowDefinition[]>` → `GET /v1/workflows/dag`.
- `CoreClient.createDagWorkflow(input: { name: string; description?: string; nodes: WorkflowNode[]; edges: WorkflowEdge[] }): Promise<DagWorkflowDefinition>` → `POST /v1/workflows/dag`.
- `CoreClient.executeDagWorkflow(id: string): Promise<TaskRun>` → `POST /v1/workflows/dag/{id}/execute`.
- `CoreClient.subscribeTask(id: string, onEvent: (event: unknown) => void): () => void` → `GET /v1/tasks/{id}/stream` using the existing SSE parser pattern.

- [ ] **Step 1: Write the failing tests**

```tsx
it('loads a real DAG, validates it, and executes it', async () => {
  client.listDagWorkflows = vi.fn().mockResolvedValue([{
    id: 'wf1', name: 'Real DAG', description: '', enabled: true,
    dag: {
      nodes: [
        { id: 'a', type: 'trigger', label: 'Start', position: { x: 20, y: 20 } },
        { id: 'b', type: 'action', label: 'Finish', position: { x: 240, y: 20 } },
      ],
      edges: [{ id: 'e1', source: 'a', target: 'b' }],
    },
  }]);
  client.executeDagWorkflow = vi.fn().mockResolvedValue({ id: 'task1', title: 'Execute: Real DAG', status: 'queued' });
  render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
  fireEvent.click(screen.getByTestId('tab-dag'));
  expect(await screen.findByText('Real DAG')).toBeInTheDocument();
  expect(screen.getByText(/2 nodes/)).toBeInTheDocument();
  fireEvent.click(screen.getByTestId('run-dag-btn'));
  expect(client.executeDagWorkflow).toHaveBeenCalledWith('wf1');
});
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `npx vitest run src/components/tasks/TaskWorkflowDrawer.test.tsx -t "real DAG"`

Expected: FAIL — demo nodes / fake run.

- [ ] **Step 3: Implement**

- Remove `DEFAULT_DAG_NODES`, `DEFAULT_DAG_EDGES`, and `handleSimulateDagRun`.
- Fetch `listDagWorkflows()` on open; select the first definition; render its nodes/edges.
- Use `validateDAG(nodes, edges)` and show the real node/edge counts and cycle result.
- If the list is empty, show an empty state with a **Create starter DAG** button that POSTs a two-node starter.
- Execute via `executeDagWorkflow`; subscribe to the returned task stream; update node statuses from events; show task id/status.
- Keep node selection and node drag, now pointer-based from Task 3.
- Show loading/error states; no literal Kahn badge.

- [ ] **Step 4: Run the test to verify it passes**

Run: `npx vitest run src/components/tasks/TaskWorkflowDrawer.test.tsx src/lib/core/client.test.ts`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/lib/core/types.ts src/lib/core/client.ts src/components/tasks/TaskWorkflowDrawer.tsx src/components/tasks/tabs/DagTab.tsx src/components/tasks/TaskWorkflowDrawer.test.tsx src/lib/core/client.test.ts
git commit -m "feat(ui): wire the DAG to real definitions, execution, and events"
```

---

### Task 7: Swarm and Coordinator use real status

**Files:**
- Modify: `src/lib/core/types.ts`
- Modify: `src/lib/core/client.ts`
- Modify: `src/components/tasks/TaskWorkflowDrawer.tsx`
- Modify: `src/components/tasks/tabs/SwarmsTab.tsx`
- Test: `src/components/tasks/TaskWorkflowDrawer.test.tsx`

**Interfaces:**
- `SwarmStatus { max_concurrency: number; active_slots: number; subagents: Array<{ role: string; status: string; task_id?: string }>; }` (match the backend response; add fields only as needed).
- `CoreClient.getSwarmStatus(): Promise<SwarmStatus>` → `GET /v1/swarms/status`.

- [ ] **Step 1: Write the failing test**

```tsx
it('renders real swarm status and an error state', async () => {
  client.getSwarmStatus = vi.fn()
    .mockResolvedValueOnce({ max_concurrency: 2, active_slots: 1, subagents: [] })
    .mockRejectedValueOnce(new Error('swarm offline'));
  render(<TaskWorkflowDrawer isOpen onClose={vi.fn()} client={client} />);
  fireEvent.click(screen.getByTestId('tab-swarms'));
  expect(await screen.findByText(/1 \/ 2/)).toBeInTheDocument();
  fireEvent.click(screen.getByTestId('swarm-refresh-btn'));
  expect(await screen.findByText(/swarm offline/)).toBeInTheDocument();
});
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `npx vitest run src/components/tasks/TaskWorkflowDrawer.test.tsx -t "real swarm status"`

Expected: FAIL — static cards / no refresh.

- [ ] **Step 3: Implement**

- Add `getSwarmStatus` to `CoreClient` and `SwarmStatus` to types.
- Fetch on open and on Refresh; poll every 4 s while the tab is active.
- Render `active_slots / max_concurrency`, real subagent rows (role, status, task id), and the real lease values if returned.
- Remove “Active & Healthy” literals; show error/empty/loading states.
- Keep the roster descriptions as static reference text only if the API does not provide them; label them “Profiles”, not live status.

- [ ] **Step 4: Run the test to verify it passes**

Run: `npx vitest run src/components/tasks/TaskWorkflowDrawer.test.tsx`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/lib/core/types.ts src/lib/core/client.ts src/components/tasks/TaskWorkflowDrawer.tsx src/components/tasks/tabs/SwarmsTab.tsx src/components/tasks/TaskWorkflowDrawer.test.tsx
git commit -m "feat(ui): show real swarm status and errors"
```

---

### Task 8: Regression and phone verification

**Files:**
- No production changes unless a test exposes a bug.
- Manual: `src-tauri/gen/android/app/build/outputs/apk/universal/debug/app-universal-debug.apk`

- [ ] **Step 1: Run the frontend suite**

Run: `npx vitest run`

Expected: all tests pass.

- [ ] **Step 2: Run the backend suite**

Run: `cd apps/orchestrator && uv run --extra dev pytest -q`

Expected: all tests pass.

- [ ] **Step 3: Build and static-export check**

Run:

```bash
npm run build
node scripts/check-static-export.mjs
bash scripts/smoke.sh
```

Expected: build succeeds; `static export OK`; smoke passes.

- [ ] **Step 4: Build and install the Android APK**

Run the project’s existing Tauri Android build command, install on the phone, and verify:

- Open ⚡: drawer opens full-screen, no swipe-to-close.
- Vitals: real tasks or an honest empty/error state; tapping a task expands it.
- Workflows: real list; Execute shows result data; cancel works.
- DAG: all nodes reachable by pan/pinch/fit; Run executes a real task and updates status.
- Swarms: active slots and rows match the backend; Refresh and error states work.
- Tabs: all four visible without horizontal scrolling.
- Soft keyboard open: sheet still scrolls and does not close.

- [ ] **Step 5: Commit any test-only fixes**

```bash
git add -A
git commit -m "test: verify release 5 mobile shell on device"
```

---

## Self-Review

- **Spec coverage:** Tasks 1–3 cover the mobile shell, tabs, and DAG gesture/clipping; Task 4 covers synthetic active tasks and error honesty; Tasks 5–7 cover the real workflow, DAG, and swarm data; Task 8 covers regression and phone verification. Crons, models, memory, Kokoro, and hardware remain in separate plans.
- **Placeholders:** The plan uses `TBD` nowhere; backend response types that are not fully known are described as “match the backend response” with the endpoint named.
- **Type consistency:** `ViewTransform`, `TaskSummary`, `DagWorkflowDefinition`, `TaskRun`, and `SwarmStatus` are introduced in the task that consumes them and reused by later tasks.
- **Review Focus:** Narrow phone, soft keyboard, offline/401, empty backend, and long workflow cancellation each have a test or a manual verification step.
