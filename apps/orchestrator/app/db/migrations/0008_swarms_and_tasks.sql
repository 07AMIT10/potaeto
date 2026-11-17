-- 0008_swarms_and_tasks.sql
-- Autonomous Multi-Agent Swarms, Background Task Engine, and Visual DAG Workflows

-- 1. Master Background Tasks Table
CREATE TABLE IF NOT EXISTS task_runs (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    workflow_id TEXT,
    parent_task_id TEXT REFERENCES task_runs(id) ON DELETE SET NULL,
    user_id TEXT NOT NULL DEFAULT 'local-user',
    conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    status TEXT NOT NULL CHECK(status IN ('queued', 'running', 'paused_approval', 'waiting_approval', 'completed', 'failed', 'cancelled')),
    priority INTEGER NOT NULL DEFAULT 1 CHECK(priority IN (0, 1, 2)),
    progress INTEGER NOT NULL DEFAULT 0 CHECK(progress >= 0 AND progress <= 100),
    lease_owner TEXT,
    lease_until REAL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 2,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    started_at REAL,
    completed_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_task_runs_status_priority ON task_runs(status, priority);
CREATE INDEX IF NOT EXISTS idx_task_runs_lease ON task_runs(lease_until) WHERE status = 'running';
CREATE INDEX IF NOT EXISTS idx_task_runs_workflow ON task_runs(workflow_id);
CREATE INDEX IF NOT EXISTS idx_task_runs_user ON task_runs(user_id, created_at DESC);

-- 2. Granular Task Steps (DAG Node Executions)
CREATE TABLE IF NOT EXISTS task_steps (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES task_runs(id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    step_key TEXT,
    subagent_role TEXT,
    status TEXT NOT NULL CHECK(status IN ('pending', 'running', 'paused_approval', 'waiting_approval', 'completed', 'failed', 'skipped', 'cancelled')),
    inputs_json TEXT NOT NULL DEFAULT '{}',
    outputs_json TEXT,
    approval_id TEXT REFERENCES approvals(id) ON DELETE SET NULL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    started_at REAL,
    completed_at REAL,
    elapsed_sec REAL,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_task_steps_task_node ON task_steps(task_id, node_id);
CREATE INDEX IF NOT EXISTS idx_task_steps_status ON task_steps(status);

-- 3. Visual DAG Workflow Definitions
CREATE TABLE IF NOT EXISTS workflow_definitions (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    dag_json TEXT NOT NULL DEFAULT '{"nodes": [], "edges": []}',
    enabled INTEGER NOT NULL DEFAULT 1,
    user_id TEXT DEFAULT 'local-user',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_workflow_defs_enabled ON workflow_definitions(enabled);

-- 4. Subagent Profiles Catalog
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
  'You are the Memory Gardener for Potaeto. You synthesize related memories, identify stale facts, and maintain the health of the durable memory graph.',
  '["memory_search", "memory_recall", "memory_add", "memory_retract", "memory_supersede", "vector_cluster_eval"]',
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
