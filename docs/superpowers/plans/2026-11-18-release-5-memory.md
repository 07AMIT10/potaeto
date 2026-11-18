# Memory Graph — Retract, Restore, and Honest Lifecycle — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make “retract” understandable, visible in the 3D graph, and reversible without resurrecting expired or superseded memories.

**Architecture:** Preserve the pre-retract status and validity on the memory row, add a `restore` service/API, expose `status` on graph nodes, render retracted nodes distinctly, and fix retrieval paths that still return retracted rows.

**Tech Stack:** FastAPI, SQLite, pytest; Next.js 16, React 19, TypeScript, three.js, Vitest.

**Spec:** `docs/superpowers/specs/2026-11-18-release-5-mobile-recovery-design.md`

## Global Constraints

- Restore must only apply to `status='retracted'`; other statuses return 409.
- Restore must preserve `valid_to`; an already-expired memory must stay expired.
- Restore must preserve `supersedes`/`superseded` semantics; never reactivate a superseded row.
- Every retract/restore writes an audit event in the same transaction as the update.
- Retracted memories must not appear in active retrieval, the 3D graph’s active styling, or workflow briefings.
- Copy uses plain language: “Stop using this memory” / “Put it back”.
- TDD; commit after each task.

## Review Focus

- Retract an active memory, restore it: it returns to active and is retrieved again.
- Retract an expired memory, restore it: it remains expired.
- Retract a superseded memory, restore it: it remains superseded.
- Double retract / restore twice: idempotent or 409, no corruption.
- Graph after retract: node changes visibly; no “looks like a no-op”.
- Search fallback and workflow briefing never include retracted content.

---

### Task 1: Persist pre-retract state

**Files:**
- Create: `apps/orchestrator/app/db/migrations/0009_memory_retract_state.sql`
- Modify: `apps/orchestrator/app/db/repositories/memories.py:26-75`
- Test: `apps/orchestrator/tests/test_memory.py`

**Interfaces:**
- `Memory` adds `status_before_retract: str | None`, `valid_to_before_retract: str | None`, `retracted_at: str | None`.
- `MemoryRepo._UPDATABLE` includes the three fields.

- [ ] **Step 1: Write the failing test**

```python
def test_retract_preserves_prior_state(db):
    svc = MemoryService(db)
    m = svc.add("u1", "e1", "fact", "Alex likes tea", "user", None, 0.9, "global", "normal", True)
    svc.retract(m.id)
    row = MemoryRepo(db).get(m.id)
    assert row.status == "retracted"
    assert row.status_before_retract == "active"
    assert row.retracted_at is not None
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_memory.py -q -k "preserves_prior_state"`

Expected: FAIL — columns/fields missing.

- [ ] **Step 3: Implement the migration and fields**

```sql
ALTER TABLE memories ADD COLUMN status_before_retract TEXT;
ALTER TABLE memories ADD COLUMN valid_to_before_retract TEXT;
ALTER TABLE memories ADD COLUMN retracted_at TEXT;
```

Add the dataclass fields and `_UPDATABLE` entries.

- [ ] **Step 4: Run the test to verify it passes**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_memory.py -q -k "preserves_prior_state"`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/db/migrations/0009_memory_retract_state.sql apps/orchestrator/app/db/repositories/memories.py apps/orchestrator/tests/test_memory.py
git commit -m "feat(memory): persist pre-retract state"
```

---

### Task 2: Retract and restore service methods

**Files:**
- Modify: `apps/orchestrator/app/memory/service.py:216-239`
- Test: `apps/orchestrator/tests/test_memory.py`

**Interfaces:**
- `MemoryService.retract(memory_id: str | Memory) -> None` writes `status_before_retract`, `valid_to_before_retract`, `retracted_at`, `status='retracted'`, `valid_to=utc_now()`.
- `MemoryService.restore(memory_id: str | Memory) -> Memory` requires `status='retracted'`; sets `status` to the prior status, `valid_to` to the prior value, clears the three retract fields, and audits `memory_restore`.
- Both use one `repo.write_transaction()` for update + audit.

- [ ] **Step 1: Write the failing tests**

```python
def test_restore_active_memory(db):
    svc = MemoryService(db)
    m = svc.add("u1", "e1", "fact", "Alex likes tea", "user", None, 0.9, "global", "normal", True)
    svc.retract(m.id)
    restored = svc.restore(m.id)
    assert restored.status == "active"
    assert restored.valid_to is None
    assert m.id in [r.id for r in svc.search("u1", "tea")]

def test_restore_expired_memory_stays_expired(db):
    svc = MemoryService(db)
    m = svc.add("u1", "e1", "fact", "Alex used Provider C", "user", None, 0.9, "global", "normal", True,
                valid_to="2000-01-01 00:00:00")
    svc.retract(m.id)
    restored = svc.restore(m.id)
    assert restored.status == "active"
    assert restored.valid_to == "2000-01-01 00:00:00"
    assert svc.search("u1", "Provider") == []

def test_restore_superseded_memory_stays_superseded(db):
    svc = MemoryService(db)
    old = svc.add("u1", "e1", "fact", "Alex uses Provider A", "user", None, 0.9, "global", "normal", True)
    new = svc.add("u1", "e1", "fact", "Alex uses Provider B", "user", None, 0.9, "global", "normal", True)
    svc.supersede(old.id, new.id)
    svc.retract(old.id)
    restored = svc.restore(old.id)
    assert restored.status == "superseded"
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_memory.py -q -k "restore_"`

Expected: FAIL — `restore` missing.

- [ ] **Step 3: Implement**

- `retract`: if already retracted, return (idempotent); otherwise write fields and audit in one transaction.
- `restore`: recall; if not retracted raise `ValueError("memory is not retracted")`; update status/valid_to; clear retract fields; audit `memory_restore` with `restored_status` and `restored_valid_to`.
- `api/memory.py` maps `ValueError` to 409.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_memory.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/memory/service.py apps/orchestrator/tests/test_memory.py
git commit -m "feat(memory): add safe restore for retracted memories"
```

---

### Task 3: Restore API route

**Files:**
- Modify: `apps/orchestrator/app/api/memory.py:141-198`
- Test: `apps/orchestrator/tests/test_api.py`

**Interfaces:**
- `POST /v1/memory/{memory_id}/restore` → `{"status": "active|superseded", "id": ...}`.
- 404 for missing; 409 for not retracted.

- [ ] **Step 1: Write the failing API test**

```python
def test_restore_endpoint(client, auth_headers):
    created = client.post("/v1/memory", json={...}, headers=auth_headers).json()
    client.post(f"/v1/memory/{created['id']}/retract", headers=auth_headers)
    res = client.post(f"/v1/memory/{created['id']}/restore", headers=auth_headers)
    assert res.status_code == 200
    assert res.json()["status"] == "active"
```

- [ ] **Step 2: Run to verify it fails**
- [ ] **Step 3: Implement the route**
- [ ] **Step 4: Run to verify it passes**
- [ ] **Step 5: Commit**

```bash
git commit -am "feat(api): add memory restore endpoint"
```

---

### Task 4: Graph status and distinct retracted nodes

**Files:**
- Modify: `apps/orchestrator/app/memory/graph.py:154-185`
- Modify: `apps/orchestrator/app/api/memory.py:67-75`
- Modify: `src/lib/core/types.ts:188-197`
- Modify: `src/components/memory/MemoryGraphView.tsx`
- Test: `apps/orchestrator/tests/test_memory_graph.py`
- Test: `src/components/memory/MemoryGraphView.test.tsx`

**Interfaces:**
- `GraphNodeResponse` adds `status: str`.
- `GraphNode` adds `status: string`.
- Graph nodes pass `status` through; retracted nodes render dimmed/dashed with a badge.

- [ ] **Step 1: Write the failing backend test**

```python
def test_graph_includes_memory_status(db):
    svc = MemoryService(db)
    m = svc.add("u1", "e1", "fact", "Alex likes tea", "user", None, 0.9, "global", "normal", True)
    svc.retract(m.id)
    graph = build_memory_graph(db=db)
    node = next(n for n in graph["nodes"] if n["id"] == m.id)
    assert node["status"] == "retracted"
```

- [ ] **Step 2: Write the failing frontend test**

```tsx
it('marks a retracted node as not in use', () => {
  render(<MemoryGraphView data={{ nodes: [{ ...node, status: 'retracted' }], links: [] }} />);
  expect(screen.getByText(/not in use/i)).toBeInTheDocument();
});
```

- [ ] **Step 3: Run both tests to verify they fail**
- [ ] **Step 4: Implement**

- Graph SQL selects `status`; node dict includes it; synthetic nodes default `status='active'`.
- Type and payload include `status`.
- `MemoryGraphView` colors/dims retracted nodes; inspector badge “Retracted / Not in use”; action becomes “Put back” when retracted.
- Drawer footer for active: “Stop using this memory” with copy explaining it stays saved.
- After retract, show an inline “Memory hidden. Put it back” banner; after restore, “Memory is in use again.”

- [ ] **Step 5: Run both tests to verify they pass**
- [ ] **Step 6: Commit**

```bash
git commit -am "feat(memory): show lifecycle status in the graph"
```

---

### Task 5: Governance table restore action and copy

**Files:**
- Modify: `src/components/memory/MemoryGovernance.tsx`
- Modify: `src/app/memory/page.tsx:76`
- Test: `src/components/memory/MemoryGovernance.test.tsx`

**Interfaces:**
- `CoreClient.restoreMemory(memoryId: string): Promise<void>` posts the restore route.
- Retracted rows render a **Put back** button; active rows keep Confirm/Supersede/Retract.

- [ ] **Step 1: Write the failing test**

```tsx
it('restores a retracted memory', async () => {
  render(<MemoryGovernance client={client} />);
  fireEvent.click(await screen.findByRole('button', { name: /put back/i }));
  expect(client.restoreMemory).toHaveBeenCalledWith('mem_1');
});
```

- [ ] **Step 2: Run to verify it fails**
- [ ] **Step 3: Implement the button, copy, and client method**
- [ ] **Step 4: Run to verify it passes**
- [ ] **Step 5: Commit**

```bash
git commit -am "feat(ui): add memory restore action and plain-language copy"
```

---

### Task 6: Fix retracted leaks

**Files:**
- Modify: `apps/orchestrator/app/db/repositories/memories.py:227-257`
- Modify: `apps/orchestrator/app/api/workflows.py:130-132`
- Test: `apps/orchestrator/tests/test_memory.py`
- Test: `apps/orchestrator/tests/test_workflows_api.py`

**Interfaces:**
- `MemoryRepo.search` filters `deleted=0 AND status='active'`.
- Workflow briefing memory query filters `deleted=0 AND status='active'`.

- [ ] **Step 1: Write the failing tests**

```python
def test_search_fallback_excludes_retracted(db, monkeypatch):
    # force vector path unavailable; retract a memory; assert search returns []
    ...

def test_workflow_briefing_excludes_retracted(client, auth_headers):
    # create + retract a memory; assert it is absent from the briefing payload
    ...
```

- [ ] **Step 2: Run to verify they fail**
- [ ] **Step 3: Add the filters**
- [ ] **Step 4: Run to verify they pass**
- [ ] **Step 5: Commit**

```bash
git commit -am "fix(memory): exclude retracted rows from search fallback and briefings"
```

---

### Task 7: Regression and phone verification

- [ ] `cd apps/orchestrator && uv run --extra dev pytest -q`
- [ ] `npx vitest run`
- [ ] `npm run build && node scripts/check-static-export.mjs`
- [ ] On the phone: retract a memory from the graph, see the node change, put it back, confirm it is retrieved again; retract an expired memory and confirm it stays expired.
- [ ] Commit any test-only fixes.

## Self-Review

- **Spec coverage:** Tasks 1–3 persist/restore; Task 4 exposes status in the graph; Task 5 adds the governance action/copy; Task 6 fixes leaks; Task 7 verifies.
- **Type consistency:** `status_before_retract`, `valid_to_before_retract`, `retracted_at`, and `GraphNode.status` are defined once.
- **Review Focus:** Each lifecycle risk has a test.
