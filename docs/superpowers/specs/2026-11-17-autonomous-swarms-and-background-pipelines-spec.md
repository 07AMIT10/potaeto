# Autonomous Multi-Agent Swarms & Background Pipelines Specification

**Date:** 2026-11-17  
**Status:** Proposal for Implementation  
**Owner:** maintainer  
**Target Release:** Next Minor / Capabilities Iteration  
**Repo:** `Anveshak` (`Potaeto`)  

---

## 1. Executive Summary & Architectural Intent

Potaeto currently operates as a persistent, single-loop personal agent with scheduled cron jobs and linear workflow step lists (`WorkflowEngine`). While reliable for turn-by-turn chat and sequential automation, real-world autonomous tasks—such as deep scientific literature synthesis, multi-file code refactoring, background memory gardening, and multi-sensor environmental sweeps—frequently exceed single-turn token budgets, encounter provider rate limits, and block the interactive user interface.

This specification introduces a **Hierarchical Multi-Agent Runtime, Asynchronous Task Engine, and Visual DAG Workflow Canvas** into Potaeto:

1. **Hierarchical Swarm Delegation:** Coordinator Agent (**Po**) delegates complex sub-goals to specialized, ephemeral subagents (`sub_research`, `sub_coder`, `sub_gardener`, `sub_actuator`) operating in isolated contexts with bounded host concurrency (strict limit: **2 concurrent subagents on host**).
2. **Asynchronous Long-Running Task Engine:** Decouples task execution from active HTTP/SSE client connections. Tasks are backed by SQLite persistence (`task_runs`, `task_steps`), lease-based crash recovery, multi-channel notifications (Telegram Bot & Android/Desktop local push via `@tauri-apps/plugin-notification`), and reconnectable SSE / WebSocket progress streaming.
3. **Visual DAG Workflow Canvas & Interactive Approvals:** Evolves `TaskWorkflowDrawer.tsx` into an interactive Directed Acyclic Graph (DAG) builder and runtime execution tracker. Incorporates fine-grained cryptographic security gates (`approvals` table) with dual-surface resolution via the web/mobile HUD and Telegram inline buttons.
4. **Resilient Rate-Limiting & Model Routing:** Distributes subagent workloads across heterogeneous free AI providers (Groq, Cerebras, SambaNova, OpenRouter, Gemini) with provider-aware token buckets, jittered backoff, and strict subagent turn caps.

```
                     ┌──────────────────────────────────────────────────┐
                     │          Client Applications (Web / App)         │
                     │   Chat UI  │  Task Drawer (DAG)  │  Vitals HUD   │
                     └─────────▲──────────────────▲─────────────▲───────┘
                               │ SSE / WS         │ Stream/Poll │ REST
                               ▼                  ▼             ▼
┌────────────────────────────────────────────────────────────────────────────────────────┐
│                                FastAPI Core Orchestrator                               │
│                                                                                        │
│  ┌─────────────────────────┐     ┌──────────────────────────────────────────────────┐  │
│  │   Coordinator Po        │     │              TaskEngine Worker Pool              │  │
│  │   Primary Conversational│────▶│  - Lease-based Task Runner                       │  │
│  │   Agent (Context-Budget)│     │  - Bounded Concurrency Semaphore (max 2 workers) │  │
│  └───────────┬─────────────┘     └────────────────────────┬─────────────────────────┘  │
│              │ delegate_task                              │ runs nodes                 │
│              ▼                                            ▼                            │
│  ┌──────────────────────────────────────────────────────────────────────────────────┐  │
│  │                            Specialized Subagent Pool                             │  │
│  │  ┌───────────────┐  ┌───────────────┐  ┌───────────────────┐  ┌───────────────┐  │  │
│  │  │ sub_research  │  │   sub_coder   │  │   sub_gardener    │  │ sub_actuator  │  │  │
│  │  │ (Lens / arXiv)│  │ (AST / Diff)  │  │ (Memory Syntheses)│  │ (Arduino / IMU│  │  │
│  │  └───────┬───────┘  └───────┬───────┘  └─────────┬─────────┘  └───────┬───────┘  │  │
│  └──────────┼──────────────────┼────────────────────┼────────────────────┼──────────┘  │
│             └──────────────────┴─────────┬──────────┴────────────────────┘             │
│                                          │ compaction & artifacts                      │
│                                          ▼                                             │
│  ┌──────────────────────────────────────────────────────────────────────────────────┐  │
│  │                               Governance & Storage                               │  │
│  │   SQLite (task_runs, task_steps, approvals)  │  Telegram Bot  │  Local Push API  │  │
│  └──────────────────────────────────────────────────────────────────────────────────┘  │
└────────────────────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Hierarchical Agent Runtime & Delegation

### 2.1 The Coordinator Agent (Po)
Po (`e_potaeto`) remains the authoritative conversational interface. When faced with an expansive request (e.g., *"Audit our security dependencies, research the latest CVE mitigations on arXiv, and write a patched configuration"*), Po does not execute dozens of tool calls in its primary context. Instead, Po acts as an **Executive Dispatcher**:
- Evaluates the plan and decomposes it into discrete subagent tasks.
- Spawns specialized subagents via the new `spawn_subagent` / `delegate_task` tool.
- Suspends or continues conversational turns while delegating long-running operations to the `TaskEngine`.
- Synthesizes completed subagent results into natural, persona-aligned answers.

### 2.2 Specialized Subagent Roster

| Subagent Role | Target Capabilities & Tools | System Persona & Directive | Default Provider / Model |
| :--- | :--- | :--- | :--- |
| **`sub_research`**<br>(Research Specialist) | `lens_research`, `lens_fetch`, `lens_verify`, `web_extract`, `academic_search` | Rigorous, citation-mandated researcher. Never hallucinates sources; verifies claims against academic preprints/literature. | High-context provider (e.g., `gemini-2.0-flash` or `openrouter/deepseek`) |
| **`sub_coder`**<br>(Code & File Specialist) | `read_workspace_file`, `write_workspace_file` (approval-gated), `ast_grep`, `run_command` (sandboxed), `git_diff` | Methodical software engineer. Operates in isolated scratch directories; checks syntax; enforces diff minimality. | High-reasoning provider (e.g., `groq/llama-3.3-70b` or `cerebras/llama-3.3-70b`) |
| **`sub_gardener`**<br>(Memory Gardener) | `memory_search`, `memory_recall`, `memory_add`, `memory_retract`, `memory_supersede`, `vector_cluster_eval` | Autonomous curator of knowledge graph. Clusters related memories, deprecates stale facts, synthesizes reflection summaries. | Fast lightweight provider (e.g., `groq/llama-3.1-8b` or `cerebras/llama-3.1-8b`) |
| **`sub_actuator`**<br>(Hardware Actuator) | `arduino_led`, `arduino_read`, `arduino_pattern`, `sensor_threshold_check` | Physical interface specialist. Validates telemetry boundaries, enforces 115200 baud serial packet safety, manages RGB LED indicators. | Local deterministic rule engine / fast low-latency model |

### 2.3 Subagent Lifecycle Management

#### Bounded Host Concurrency
To ensure the host (`agent-host`, dual-core/quad-thread CPU, shared with systemd audio/whisper services) remains completely responsive and avoids provider rate-limit exhaustion:
- Host-level concurrency limit: strictly **max 2 parallel active subagents** across all tasks.
- Implemented via a central async semaphore: `asyncio.Semaphore(2)` in `SubagentPoolManager`.
- Task prioritization:
  - **P0 (Interactive)**: User is actively in a live chat turn waiting for an inline result.
  - **P1 (User Background Task)**: User initiated an asynchronous workflow from the DAG drawer.
  - **P2 (Maintenance)**: Memory gardening, periodic backups, background sweeps.

#### Memory & Workspace Isolation
- **Context Isolation:** Subagents do **not** inherit the parent conversation's chat history. Each subagent runs a fresh, lightweight `AgentLoop` initialized strictly with its assigned prompt, task instruction, and relevant task variables.
- **Memory Scope Sandboxing:** Subagents are given a bounded `memory_scope` (e.g., `project:subagent_task`). They cannot mutate the root persona or delete global user memories without explicit approval.
- **Scratch Workspace:** Any file writing or temporary compilation occurs within an ephemeral, sandboxed directory:
  `/tmp/potaeto-scratch/{task_id}/{subagent_id}/`.
  Upon subagent completion, artifacts are either committed to the repository (if approved) or purged during task finalization.

#### Execution Timeouts & Cancellation
- Hard subagent turn timeout: **60 seconds** per individual turn (configurable up to **180 seconds**).
- Subagent maximum turns: **6 turns** maximum. If an agent loops without reaching a final answer, the manager aborts the run and flags `status="max_turns_exceeded"`.
- Cooperative cancellation: Propagates `asyncio.CancelledError` immediately down to subagent provider streams and tool calls when a task is cancelled.

### 2.4 Inter-Agent Message Passing & Context Compaction

#### The Context Explosion Challenge
Po's context window is bounded (default 8,000 tokens computed via `ContextBuilder`). If Po ingested full subagent execution traces (e.g., an 8-page literature search text, multi-KB compiler diagnostics, or raw sensor telemetry dumps), Po's token budget would saturate within a single turn, triggering aggressive truncation and loss of conversation history.

#### The DelegationArtifact Contract
Subagents communicate back to the Coordinator strictly via structured **Delegation Artifacts**:

```json
{
  "artifact_version": "1.0",
  "task_id": "tsk_01JDJ89K20P3",
  "subagent_role": "sub_research",
  "status": "completed",
  "executive_summary": "Identified 3 relevant papers on neuromorphic edge sensor fusion. Spiking neural nets reduce telemetry processing energy by 78% on Cortex-M/nRF52840 hardware while retaining 96.2% anomaly accuracy.",
  "key_findings": [
    "Paper 1 (arXiv:2403.0112) establishes energy trade-offs for on-device IMU inference.",
    "Paper 2 (DOI:10.1109/...) outlines quantized event filters compatible with Arduino BLE Sense."
  ],
  "outputs": {
    "recommended_cobs_framing": true,
    "quantization_bits": 8,
    "model_candidate": "tflite-micro-neuromorphic-v1"
  },
  "artifact_refs": [
    {
      "name": "literature_synthesis.md",
      "uri": "sqlite://task_steps/stp_01JDJ89K22/output",
      "bytes": 14280
    }
  ],
  "resource_metrics": {
    "turns": 3,
    "total_tokens": 2840,
    "elapsed_seconds": 6.8,
    "provider": "cerebras"
  }
}
```

#### Compactor Pipeline
When a subagent completes:
1. The subagent's internal loop outputs a final response.
2. The `ContextCompactor` extracts the structured summary and key findings. If raw text was produced, a 1-turn fast summarizer model compresses the trace into the `DelegationArtifact` schema.
3. Only the `executive_summary`, `key_findings`, and `artifact_refs` are injected into Po's context (costing < 200 tokens).
4. Full execution logs, raw tool outputs, and AST diffs are stored durably in the `task_steps` database table, accessible on-demand via UI or reference query.

---

## 3. Asynchronous Long-Running Task Engine

### 3.1 Background Task Execution & Persistence
Currently, chat turns stream over a single HTTP connection. If a mobile device switches apps, disconnects from Wi-Fi, or sleeps, the turn stream is interrupted. 

The `TaskEngine` runs as a dedicated background worker within the FastAPI application lifecycle (alongside `JobRunner`), executing tasks autonomously regardless of client connectivity.

#### Task Lifecycle State Machine
```
   [Submitted] ─────────▶ QUEUED
                            │
                            ▼
                         RUNNING ◀─────────────────────────┐
                            │                              │
             ┌──────────────┴──────────────┐               │
             ▼                             ▼               │
      WAITING_APPROVAL                  RUNNING            │
             │                         (Subagent)          │
       [Approve/Reject]                    │               │
             ├──────────────┬──────────────┤               │
             │ Approved     │ Rejected     │ Next Node     │
             ▼              ▼              ▼               │
         (Resumes)      CANCELLED/     (Loop) ─────────────┘
                          FAILED           │
                                           ▼ All nodes done
                                       COMPLETED
```

#### Lease-Based Crash Recovery
Tasks claimed by workers use atomic SQLite conditional leases:
```sql
UPDATE task_runs
SET status = 'running',
    lease_owner = :worker_id,
    lease_until = :lease_expiry,
    started_at = COALESCE(started_at, :now)
WHERE id = :task_id AND (status = 'queued' OR (status = 'running' AND lease_until < :now));
```
- Every running task is refreshed with a heartbeat extending `lease_until` by 60 seconds every 20 seconds.
- If the host daemon crashes or restarts, orphaned tasks (`lease_until < now`) are detected at boot by `TaskEngine.recover_orphans()`:
  - If retry count < max retries (default: 2), the task is restored to `queued` with an audit warning.
  - If retry count exceeded, the task is marked `failed` with error `"Host process terminated unexpectedly; lease expired"`.

### 3.2 Dual-Protocol Live Progress Event Streaming

To provide immediate, battery-conscious feedback across mobile PWA and desktop applications, the task engine provides both SSE and WebSocket transports.

#### SSE Progress Stream (`GET /v1/tasks/{id}/stream`)
- Follows standard Server-Sent Events with heartbeat (`: ping\n\n`) every 15s.
- Supports **Reconnection via `Last-Event-ID`**:
  - The client transmits the header `Last-Event-ID: stp_01JDJ8...`.
  - The server queries `task_steps` and event logs to replay all events generated since that ID before streaming live events.
  - Result: Mobile phone reconnects after 2 minutes in a tunnel and receives the exact current progress without missing step state!

#### WebSocket Stream (`WS /v1/tasks/events`)
- Multiplexed channel for active desktop and multi-task monitoring.
- Enables bi-directional control messages:
  - `{"action": "subscribe", "task_id": "tsk_123"}`
  - `{"action": "pause", "task_id": "tsk_123"}`
  - `{"action": "cancel", "task_id": "tsk_123"}`
  - `{"action": "resolve_approval", "approval_id": "app_456", "decision": "approved"}`

#### Standard Event Protocol
```json
event: task_event
data: {
  "id": "evt_01JDJ89XYZ",
  "task_id": "tsk_01JDJ89K20P3",
  "step_key": "literature_review",
  "subagent_role": "sub_research",
  "type": "subagent_progress",
  "timestamp": 1731838842.124,
  "data": {
    "phase": "fetching_sources",
    "progress_pct": 45,
    "message": "Analyzing arXiv:2403.0112 metadata and citation graph...",
    "active_tool": "lens_fetch"
  }
}
```

### 3.3 Multi-Channel Notification Dispatch

When a long-running background task finishes or requires urgent human intervention, notifications are dispatched across configured channels:

```
                          ┌───────────────────────────┐
                          │   Task State Transition   │
                          │(Completed / NeedsApproval)│
                          └─────────────┬─────────────┘
                                        │
                         NotificationRouter.dispatch()
                                        │
           ┌────────────────────────────┼────────────────────────────┐
           ▼                            ▼                            ▼
┌─────────────────────┐      ┌─────────────────────┐      ┌─────────────────────┐
│    Telegram Bot     │      │   Android Native    │      │    Proactive Chat   │
│  (Markdown Card +   │      │(Tauri Notification │      │ (Assistant Message  │
│  Inline Keyboards)  │      │   + Push Payload)   │      │ Injected in Convo)  │
└─────────────────────┘      └─────────────────────┘      └─────────────────────┘
```

1. **Telegram Bot Dispatch:**
   - Evaluates `settings.telegram.enabled`.
   - Sends rich formatted Markdown message:
     ```markdown
     ⚡ *Task Completed: Neuromorphic Sensor Research*
     • *Duration:* 14.2s  • *Subagents:* 2  • *Status:* ✅ Success
     
     *Key Takeaway:* Spiking neural networks achieve 78% energy reduction on Arduino BLE Sense IMU sweeps.
     
     [View in Executive Center](https://potaeto.example.com/tasks/tsk_01JDJ89K20P3)
     ```
   - If `status == 'waiting_approval'`, sends inline keyboard buttons:
     `[ ✅ Approve Action ]`   `[ ❌ Reject & Abort ]`
2. **Android & Desktop Local Notification:**
   - Interacts with `@tauri-apps/plugin-notification` via `src/lib/native/notifications.ts`.
   - Dispatches a system notification with title, short body, and deep-link payload `potaeto://tasks/{id}`.
   - Falls back cleanly to Web Notification API in standard PWA browser sessions.
3. **Proactive In-Chat Synthesis:**
   - Injects a synthetic assistant message into the parent conversation:
     `"Po: I finished researching neuromorphic sensor architectures while you were away! Here is the briefing..."`
   - Updates conversation timestamps so the chat drawer flags an unread update badge.

---

## 4. Visual DAG Workflow Builder & Interactive Approvals

### 4.1 Visual DAG Canvas Architecture

The existing `TaskWorkflowDrawer.tsx` is transformed from a static list of pre-canned buttons into a dual-mode canvas:
1. **Interactive Workflow Canvas (DAG Editor & Monitor):** Real-time visual representation of execution nodes and dependency edges.
2. **Executive Vitals & Approvals HUD:** Hardware vitals, system resource charts, and pending security checkpoints.

```
┌─────────────────────────────────────────────────────────────────────────────┐
│ [← Back]  Autonomous Workflow: Daily Knowledge & Sensor Sweep    [▶ Run Now]│
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                             │
│  ┌──────────────┐          ┌───────────────────┐          ┌──────────────┐  │
│  │ Trigger: 8AM │─────────▶│ sub_research      │─────────▶│ sub_gardener │  │
│  │ (Cron)   [✓] │          │ (Search Preprints)│          │ (Consolidate)│  │
│  └──────────────┘          └─────────┬─────────┘          └──────┬───────┘  │
│                                      │                           │          │
│                                      ▼                           ▼          │
│                            ┌───────────────────┐        ┌────────────────┐  │
│                            │ Approval Gate     │        │ sub_actuator   │  │
│                            │ (File Write)  [!] │        │ (LED Pulse)    │  │
│                            └─────────┬─────────┘        └────────────────┘  │
│                                      │                                      │
│                                      ▼                                      │
│                            ┌───────────────────┐                            │
│                            │ sub_coder         │                            │
│                            │ (Commit Patches)  │                            │
│                            └───────────────────┘                            │
│                                                                             │
├─────────────────────────────────────────────────────────────────────────────┤
│ 🛡️ PENDING APPROVAL (1)                                                     │
│ Step: commit_patches (sub_coder)                                            │
│ Target: write_workspace_file -> "apps/orchestrator/data/summary.md"         │
│ Action Hash: sha256:4a8b1...  Expires in: 12m 44s                           │
│ [ Review Diff (42 lines) ]    [ ❌ Reject ]    [ ✅ Approve & Resume ]       │
└─────────────────────────────────────────────────────────────────────────────┘
```

#### Graph Data Model & Topological Validation
Workflows are represented as Directed Acyclic Graphs:
- **`WorkflowNode`**:
  - `id`: Unique string (`node_trigger_1`, `node_research_2`).
  - `type`: `trigger` | `subagent` | `approval_gate` | `action` | `condition`.
  - `config`: Role, model override, prompt templates, tool whitelist, threshold formulas.
  - `position`: `{ x: number, y: number }` for visual canvas coordinates.
- **`WorkflowEdge`**:
  - `id`: Edge identifier.
  - `source`: Source node ID.
  - `target`: Target node ID.
  - `condition_expr`: Optional variable predicate (e.g. `{{outputs.research.confidence > 0.7}}`).
- **DAG Cycle Validation:** Prior to saving or execution, the backend runs Kahn's Algorithm / DFS cycle detection. Graphs containing cycles are rejected with HTTP 422 (`"DAG cycle detected: node_a -> node_b -> node_a"`).

#### Dependency-Free, Accessible Canvas Implementation
To avoid heavy third-party bundle bloat (such as large React Flow builds):
- The visual canvas is constructed with native HTML5 SVG and CSS Flexbox/Grid.
- Smooth cubic Bezier curves connect source output ports to target input ports:
  `M ${x1} ${y1} C ${x1 + 60} ${y1}, ${x2 - 60} ${y2}, ${x2} ${y2}`
- Real-time animated status strokes:
  - `pending`: Slate muted dashed stroke.
  - `running`: Pulsing amber stroke with animated `stroke-dashoffset`.
  - `waiting_approval`: Gold warning stroke with badge.
  - `completed`: Solid emerald green stroke.
  - `failed`: Solid rose red stroke with alert icon.
- Full keyboard navigation and ARIA landmarks ensuring accessibility across mobile touch and desktop trackpads.

### 4.2 Fine-Grained Human-in-the-Loop Security Gates

#### Threat Model & Security Tiers

```
   RISK LEVEL                ACTION TYPES                        GATE BEHAVIOR
┌──────────────┐ ┌───────────────────────────────────┐ ┌─────────────────────────────────┐
│ TIER 3: HIGH │ │ • Shell commands (run_command)    │ │ Mandatory cryptographic approval│
│              │ │ • File writes outside /tmp        │ │ with diff preview. Expiring   │
│              │ │ • Code execution / Git commit     │ │ 15-min TTL. Hard pause.       │
├──────────────┼─┼───────────────────────────────────┼─┼─────────────────────────────────┤
│ TIER 2: MED  │ │ • External API calls / Webhook    │ │ Policy-gated: auto-allowed if   │
│              │ │ • Hardware Relay / Actuator power │ │ domain/pin whitelisted, else    │
│              │ │ • Memory Retraction / Deletion    │ │ prompt approval.                │
├──────────────┼─┼───────────────────────────────────┼─┼─────────────────────────────────┤
│ TIER 1: LOW  │ │ • Read-only literature search     │ │ Autonomous execution.           │
│              │ │ • Read-only sensor telemetry      │ │ Audited in `tool_calls` table. │
│              │ │ • Memory vector search & recall   │ │ No approval required.           │
└──────────────┘ └───────────────────────────────────┘ └─────────────────────────────────┘
```

#### Execution Checkpointing & Dual-Surface Resolution
When a workflow node requests an action classified as Tier 3 (or an explicit `ApprovalGateNode`):
1. **Checkpointing:** The `TaskEngine` persists all execution outputs from completed nodes into `task_steps`. The active node halts and enters `status="waiting_approval"`.
2. **Cryptographic Action Hash:** 
   `action_hash = SHA256(tool_name + ":" + canonical_json(arguments))`
3. **Approval Record Created:** Inserted into the existing `approvals` table with a 15-minute expiration timestamp (`expires_at = now + 900`).
4. **Independent Branch Progression:** If other parallel branches in the DAG do not depend on this gated node, they continue executing unimpeded.
5. **Resolution Event:**
   - **From Drawer UI:** User inspects the visual diff viewer and clicks "Approve". `POST /v1/approvals/{id}/resolve` marks the approval record `approved` and notifies `TaskEngine`.
   - **From Telegram:** User taps `[ ✅ Approve ]` inline button. Telegram webhook/poller verifies the user ID and triggers the same approval resolver.
6. **Instant Resumption:** `TaskEngine` wakes up the suspended worker via an async event trigger (`asyncio.Event`), executes the approved tool, and resumes DAG evaluation without re-running earlier completed steps!

---

## 5. Concrete Database Schema & Migrations

### 5.1 Migration File: `0008_swarms_and_tasks.sql`

```sql
-- Migration 0008_swarms_and_tasks.sql
-- Autonomous Multi-Agent Swarms, Background Tasks, and DAG Workflow Definitions

-- 1. Master Background Tasks Table
CREATE TABLE IF NOT EXISTS task_runs (
    id TEXT PRIMARY KEY,
    parent_task_id TEXT REFERENCES task_runs(id) ON DELETE SET NULL,
    workflow_id TEXT,
    user_id TEXT NOT NULL REFERENCES users(id),
    conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued', 'running', 'waiting_approval', 'completed', 'failed', 'cancelled')),
    progress INTEGER NOT NULL DEFAULT 0 CHECK(progress >= 0 AND progress <= 100),
    priority INTEGER NOT NULL DEFAULT 1 CHECK(priority IN (0, 1, 2)),
    lease_owner TEXT,
    lease_until REAL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 2,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    started_at REAL,
    completed_at REAL,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_task_runs_status_priority ON task_runs(status, priority);
CREATE INDEX IF NOT EXISTS idx_task_runs_lease ON task_runs(lease_until) WHERE status = 'running';
CREATE INDEX IF NOT EXISTS idx_task_runs_user ON task_runs(user_id, created_at DESC);

-- 2. Granular Task Steps (DAG Node Executions)
CREATE TABLE IF NOT EXISTS task_steps (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES task_runs(id) ON DELETE CASCADE,
    step_key TEXT NOT NULL,
    step_type TEXT NOT NULL,
    subagent_role TEXT,
    status TEXT NOT NULL CHECK(status IN ('pending', 'running', 'waiting_approval', 'completed', 'failed', 'skipped')),
    input_json TEXT NOT NULL DEFAULT '{}',
    output_json TEXT,
    approval_id TEXT REFERENCES approvals(id) ON DELETE SET NULL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    started_at REAL,
    finished_at REAL,
    elapsed_sec REAL,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_task_steps_task_key ON task_steps(task_id, step_key);
CREATE INDEX IF NOT EXISTS idx_task_steps_status ON task_steps(status);

-- 3. Visual DAG Workflow Definitions
CREATE TABLE IF NOT EXISTS workflow_definitions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    description TEXT,
    icon TEXT NOT NULL DEFAULT '⚡',
    nodes_json TEXT NOT NULL DEFAULT '[]',
    edges_json TEXT NOT NULL DEFAULT '[]',
    trigger_config_json TEXT NOT NULL DEFAULT '{}',
    is_builtin INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_workflow_defs_user ON workflow_definitions(user_id, enabled);

-- 4. Subagent Profiles & Capability Catalog
CREATE TABLE IF NOT EXISTS subagent_profiles (
    id TEXT PRIMARY KEY,
    role TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT,
    system_prompt TEXT NOT NULL,
    allowed_tools_json TEXT NOT NULL DEFAULT '[]',
    preferred_providers_json TEXT NOT NULL DEFAULT '[]',
    max_turns INTEGER NOT NULL DEFAULT 6,
    timeout_sec REAL NOT NULL DEFAULT 120.0,
    created_at REAL NOT NULL
);

-- Seed Default Subagent Profiles
INSERT OR IGNORE INTO subagent_profiles (id, role, name, description, system_prompt, allowed_tools_json, preferred_providers_json, max_turns, timeout_sec, created_at)
VALUES 
(
  'sap_research',
  'sub_research',
  'Research Specialist',
  'Searches Lens MCP, arXiv, OpenAlex, and PubMed for empirical evidence and verifies claims.',
  'You are the Research Specialist for Potaeto. Your objective is rigorous scientific and technical research. Always cite real identifiers (arXiv, DOI, PMID). Never hallucinate papers or facts.',
  '["lens_research", "lens_fetch", "lens_verify", "web_extract", "academic_search"]',
  '["cerebras", "groq", "gemini"]',
  6,
  120.0,
  strftime('%s', 'now')
),
(
  'sap_coder',
  'sub_coder',
  'Code & File Specialist',
  'Inspects codebases, edits workspace files with approval gates, and runs isolated tests.',
  'You are the Code & File Specialist for Potaeto. You make precise, syntax-checked edits. Destructive edits and commands require approval. Keep diffs minimal and clean.',
  '["read_workspace_file", "write_workspace_file", "ast_grep", "run_command", "git_diff"]',
  '["groq", "cerebras", "openrouter"]',
  6,
  120.0,
  strftime('%s', 'now')
),
(
  'sap_gardener',
  'sub_gardener',
  'Memory Gardener',
  'Curates, clusters, updates, and deduplicates long-term agent memory nodes.',
  'You are the Memory Gardener for Potaeto. You synthesize related memories, identify stale contradictions, and maintain the health of the durable memory graph.',
  '["memory_search", "memory_recall", "memory_add", "memory_retract", "memory_supersede"]',
  '["cerebras", "groq", "sambanova"]',
  4,
  90.0,
  strftime('%s', 'now')
),
(
  'sap_actuator',
  'sub_actuator',
  'Hardware Actuator',
  'Interfaces with Arduino serial bus, manages RGB LED indicators, and verifies telemetry.',
  'You are the Hardware Actuator for Potaeto. You safely control Arduino peripherals, poll sensor health, and enforce telemetry safety thresholds.',
  '["arduino_led", "arduino_read", "arduino_pattern", "sensor_threshold_check"]',
  '["local_fast", "cerebras"]',
  4,
  60.0,
  strftime('%s', 'now')
);
```

---

## 6. API Specification & Wire Protocols

### 6.1 Endpoints Summary

| Endpoint | Method | Auth | Description |
| :--- | :--- | :--- | :--- |
| `/v1/swarms/spawn` | `POST` | Device Auth | Spawns a dedicated subagent to execute a sub-task. |
| `/v1/swarms/status` | `GET` | Device Auth | Returns current host concurrency, active slots, and queue depth. |
| `/v1/tasks` | `POST` | Device Auth | Creates and enqueues a new background task run. |
| `/v1/tasks/{id}` | `GET` | Device Auth | Returns task status, progress, step details, and outputs. |
| `/v1/tasks/{id}/stream` | `GET` | Device Auth | SSE endpoint streaming real-time task progress and step events. |
| `/v1/tasks/{id}/cancel` | `POST` | Device Auth | Cancels a running or queued background task. |
| `/v1/workflows/dag` | `GET` | Device Auth | Lists all available DAG workflow definitions. |
| `/v1/workflows/dag` | `POST` | Device Auth | Creates or updates a DAG workflow definition (with cycle check). |
| `/v1/workflows/dag/{id}/execute` | `POST` | Device Auth | Instantiates a workflow definition as an active background task. |
| `/v1/approvals/{id}/resolve` | `POST` | Device Auth | Approves or rejects a pending security gate checkpoint. |

### 6.2 Detailed Request & Response Payloads

#### `POST /v1/swarms/spawn`
Request:
```json
{
  "subagent_role": "sub_research",
  "instruction": "Search recent 2024-2026 preprints for edge neuromorphic sensor fusion algorithms compatible with ARM Cortex-M4.",
  "parent_task_id": "tsk_01JDJ89K20P3",
  "context_variables": {
    "target_mcu": "nRF52840",
    "max_flash_kb": 1024
  },
  "timeout_sec": 90.0
}
```
Response (`202 Accepted`):
```json
{
  "subagent_id": "sub_01JDJ9A1B2C",
  "task_run_id": "tsk_01JDJ89K20P3",
  "status": "running",
  "concurrency_slot": 1,
  "stream_url": "/v1/tasks/tsk_01JDJ89K20P3/stream"
}
```

#### `GET /v1/swarms/status`
Response (`200 OK`):
```json
{
  "host_concurrency": {
    "active_subagents": 1,
    "max_concurrency": 2,
    "available_slots": 1,
    "queued_tasks": 0
  },
  "active_instances": [
    {
      "subagent_id": "sub_01JDJ9A1B2C",
      "role": "sub_research",
      "task_id": "tsk_01JDJ89K20P3",
      "started_at": 1731838840.5,
      "elapsed_sec": 8.2,
      "provider": "cerebras",
      "active_tool": "lens_fetch"
    }
  ],
  "host_metrics": {
    "cpu_load_1m": 0.42,
    "ram_rss_mb": 420.5,
    "cpu_temp_c": 44.5
  }
}
```

#### `GET /v1/tasks/{id}/stream` (SSE Event Stream)
Headers:
`Accept: text/event-stream`  
`Last-Event-ID: stp_01JDJ89K21` (optional reconnect header)

Stream Format:
```
event: task_heartbeat
data: {"timestamp": 1731838850.0}

event: step_progress
data: {"step_key": "fetch_preprints", "subagent_role": "sub_research", "progress_pct": 60, "active_tool": "lens_fetch", "message": "Parsed abstract for arXiv:2403.0112"}

event: approval_required
data: {"approval_id": "app_01JDJ89K33", "step_key": "write_patch", "tool_name": "write_workspace_file", "arguments": {"path": "src/firmware/filter.c"}, "action_hash": "sha256:4a8b1...", "expires_at": 1731839750.0}

event: task_completed
data: {"task_id": "tsk_01JDJ89K20P3", "status": "completed", "elapsed_sec": 14.8, "executive_summary": "Synthesized 3 papers and generated recommended C filter implementation."}
```

---

## 7. Frontend React Architecture & Components

### 7.1 Component Tree & File Layout
```
src/components/tasks/
├── TaskWorkflowDrawer.tsx         # Root container drawer (Vitals, Canvas, HUD)
├── TaskWorkflowDrawer.test.tsx    # Drawer lifecycle and tab switching tests
├── WorkflowCanvas.tsx             # Interactive SVG/CSS DAG visualization
├── WorkflowCanvas.test.tsx        # DAG topology and edge curve rendering tests
├── WorkflowNodeCard.tsx           # Individual node card with state indicators
├── ApprovalGateModal.tsx          # Visual diff inspector and approve/reject modal
├── ActiveTasksHUD.tsx             # Floating status badge and live background task drawer
└── hooks/
    ├── useTaskStream.ts           # Reconnectable SSE stream manager hook
    └── useWorkflowDAG.ts          # Graph state, layout engine, and node dispatcher
```

### 7.2 The `useTaskStream` Hook Specification
```typescript
export interface UseTaskStreamOptions {
  taskId: string | null;
  onStepProgress?: (event: StepProgressEvent) => void;
  onApprovalRequired?: (approval: ApprovalRequest) => void;
  onCompleted?: (result: TaskResult) => void;
  onError?: (err: Error) => void;
}

export function useTaskStream({
  taskId,
  onStepProgress,
  onApprovalRequired,
  onCompleted,
  onError,
}: UseTaskStreamOptions) {
  const [taskState, setTaskState] = useState<TaskRunState | null>(null);
  const [isConnected, setIsConnected] = useState(false);
  const lastEventIdRef = useRef<string | null>(null);

  useEffect(() => {
    if (!taskId) return;
    let eventSource: EventSource | null = null;
    let retryTimeout: NodeJS.Timeout;

    const connect = () => {
      const url = new URL(`/v1/tasks/${taskId}/stream`, coreBaseUrl());
      if (lastEventIdRef.current) {
        url.searchParams.set('last_event_id', lastEventIdRef.current);
      }

      eventSource = new EventSource(url.toString(), { withCredentials: true });

      eventSource.addEventListener('step_progress', (e) => {
        lastEventIdRef.current = e.lastEventId;
        const data = JSON.parse(e.data);
        onStepProgress?.(data);
      });

      eventSource.addEventListener('approval_required', (e) => {
        lastEventIdRef.current = e.lastEventId;
        const data = JSON.parse(e.data);
        onApprovalRequired?.(data);
      });

      eventSource.addEventListener('task_completed', (e) => {
        const data = JSON.parse(e.data);
        onCompleted?.(data);
        eventSource?.close();
      });

      eventSource.onerror = () => {
        setIsConnected(false);
        eventSource?.close();
        // Exponential backoff reconnect
        retryTimeout = setTimeout(connect, 3000);
      };
    };

    connect();

    return () => {
      clearTimeout(retryTimeout);
      eventSource?.close();
    };
  }, [taskId]);

  return { taskState, isConnected };
}
```

### 7.3 Workflow Canvas SVG Connector Math
Connecting output socket `(x1, y1)` of source node to input socket `(x2, y2)` of target node:
```typescript
export function renderBezierConnector(
  x1: number,
  y1: number,
  x2: number,
  y2: number,
  status: 'idle' | 'running' | 'waiting' | 'completed' | 'failed'
) {
  const dx = Math.max(40, Math.abs(x2 - x1) * 0.5);
  const path = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;

  const strokeColors = {
    idle: 'var(--card-border, #334155)',
    running: 'var(--accent, #f59e0b)',
    waiting: '#eab308',
    completed: '#10b981',
    failed: '#ef4444',
  };

  return (
    <g className="dag-edge">
      <path
        d={path}
        fill="none"
        stroke={strokeColors[status]}
        strokeWidth="2.5"
        strokeDasharray={status === 'running' ? '6 4' : undefined}
        className={status === 'running' ? 'animate-marching-ants' : undefined}
      />
      <circle cx={x2} cy={y2} r="4" fill={strokeColors[status]} />
    </g>
  );
}
```

---

## 8. Failure Modes, Rate Limiting & Verification

### 8.1 Provider Rate-Limiting & Quota Management

Many deployed instances rely on free-tier LLM endpoints with stringent rate limits:
- **Groq Free:** ~30 RPM, 6k TPM
- **Cerebras Free:** ~30 RPM, 60k TPM
- **Gemini Free:** ~15 RPM
- **OpenRouter Free:** Variable burst limits

#### Mitigation Strategy
1. **Heterogeneous Subagent Model Routing:**
   - Instead of routing both concurrent subagents to the same provider, the `ModelSelectionEngine` assigns distinct provider families:
     - Coordinator (Po): Gemini 2.0 Flash
     - Subagent 1 (`sub_research`): Cerebras Llama 3.3 70B
     - Subagent 2 (`sub_coder`): Groq Llama 3.3 70B
2. **Provider-Aware Token Bucket Limiter:**
   - Enhances `app.security.ratelimit.RateLimiter` with per-provider tracking.
   - If a provider reaches 80% of its rated window capacity, new subagent turns automatically queue or fall back to secondary candidates.
3. **Adaptive Jittered Backoff on HTTP 429:**
   - Intercepts 429 rate limit exceptions:
     - Retry 1: wait 1.5s + random(0.1s, 0.5s)
     - Retry 2: wait 3.5s + random(0.2s, 0.8s)
     - Retry 3: dynamic failover to next provider candidate in `state.provider_candidates`.

### 8.2 Failure Modes Matrix

| Failure Mode | Detection Mechanism | Immediate Fallback Action | Final System State |
| :--- | :--- | :--- | :--- |
| **Subagent Provider 429 Exhaustion** | HTTP 429 status from provider client | Jittered backoff -> Failover to alternate model candidate in catalog | Task succeeds with alternate provider; logged in `provider_usage` |
| **Subagent Infinite Loop** | Turn counter reaches `max_turns` (default: 6) | Abort subagent turn loop immediately | Subagent marks step `failed`; parent Coordinator receives partial summary |
| **Subagent Hang / Stalled I/O** | `asyncio.timeout(timeout_sec)` fires | Cancels subagent coroutine; frees host semaphore slot | Step marked `failed` (`"execution timeout"`); task halts or takes fallback branch |
| **Host Crash During Task Run** | Startup scan detects `lease_until < now` on `task_runs` | Re-queue if `retry_count < max_retries`, else mark `failed` | No hung or invisible orphan tasks; audit event emitted |
| **Approval Expired (No Human Response)** | Cron tick checks `expires_at < now` on pending approval | Default to `rejected`; cancel dependent downstream steps | Task transitions to `cancelled`; notification sent explaining TTL expiration |
| **DAG Cycle Injection** | Cycle validation on workflow save/execute | Rejection with HTTP 422 before any task or step is persisted | Database untouched; error highlighted on visual canvas |

### 8.3 Automated Verification Test Suite

A comprehensive test suite verifies each subsystem before deployment:

1. **Backend Integration Tests (`apps/orchestrator/tests/`):**
   - `test_swarms_concurrency.py`: Spawns 4 concurrent subagent requests; asserts that at most 2 execute in parallel while 2 remain queued in semaphore.
   - `test_task_engine_leases.py`: Simulates simulated worker crash; verifies orphan recovery reclaims tasks after lease expiration.
   - `test_dag_execution.py`: Executes a 4-node branching DAG with condition step; verifies topological execution order and variable interpolation (`{{outputs.x.y}}`).
   - `test_approval_checkpoint_resume.py`: Tests that a task pausing at an approval gate persists state, resumes instantly on resolution, and does not re-execute completed nodes.
   - `test_context_compaction.py`: Verifies that a 12,000-token subagent research output is compacted into a < 250-token `DelegationArtifact` before delivery to the Coordinator.
2. **Frontend Component Tests (`src/components/tasks/`):**
   - `WorkflowCanvas.test.tsx`: Verifies SVG Bezier curve calculation, node status class bindings, and drag interaction.
   - `useTaskStream.test.ts`: Mocks EventSource; tests event dispatching, reconnection with `last_event_id`, and error backoff.
   - `ApprovalGateModal.test.tsx`: Tests visual diff rendering and approval resolution API call.

---

## 9. Conclusion & Implementation Sequence

This specification provides a modular, low-overhead blueprint for autonomous swarms and background workflows designed specifically for Potaeto’s low-power, single-host environment.

### Recommended Implementation Phasing:
- **Phase 1: Database Migration & Core Task Engine (`task_runs`, `task_steps`, `TaskEngine` worker).**
- **Phase 2: Subagent Pool Manager & Context Compactor (`SubagentPoolManager`, `DelegationArtifact`).**
- **Phase 3: Dual-Protocol Streaming & Approval Gate Checkpointing (`/v1/tasks/{id}/stream`, SSE replay).**
- **Phase 4: Visual DAG Canvas & Drawer HUD Integration (`WorkflowCanvas.tsx`, `useTaskStream.ts`).**
- **Phase 5: Notification Routing (Telegram inline approval buttons & `@tauri-apps/plugin-notification`).**
