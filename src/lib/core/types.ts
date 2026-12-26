/**
 * Shared wire/domain types for the PWA core client, the IndexedDB cache, and
 * the sync outbox.
 *
 * Client-side shapes use camelCase; `CoreClient` converts to the snake_case
 * wire shapes emitted by the FastAPI core (see `apps/orchestrator/app/api/`).
 */

import type { WorkflowEdge, WorkflowNode } from '@/lib/workflow/types';

/** Display-only route card attached to an assistant chat row. */
export interface MovementCard {
  type: 'movement_route';
  activityId: string;
  title: string;
  subtitle: string;
  href: string;
}

/** Display-only paper explainer card attached to an assistant chat row. */
export interface PaperExplainerCard {
  type: 'paper_explainer';
  paperId: string;
  explainerId: string;
  title: string;
  subtitle: string;
  href: string;
}

/** Display-only cards attached to an assistant chat row. */
export type ChatCard = MovementCard | PaperExplainerCard;

export type AgentEventType = 'token' | 'tool_call' | 'tool_result' | 'done' | 'error' | 'approval_required' | 'tool_approval_required';

export interface AgentEvent {
  type: AgentEventType;
  data: Record<string, unknown>;
}

export type StreamEvent =
  | { type: 'token'; data: { text: string } }
  | { type: 'tool_call'; data: { id: string; name: string; arguments: Record<string, unknown> } }
  | { type: 'tool_result'; data: { id: string; name: string; result: unknown } }
  | { type: 'approval_required'; data: { approval_id: string; tool_name: string; arguments: Record<string, unknown> } }
  | { type: 'done'; data: { message_id?: string; [key: string]: unknown } }
  | { type: 'error'; data: { message?: string; code?: string; [key: string]: unknown } };

export interface ApprovalRequest {
  id: string;
  action_hash: string;
  tool_name: string;
  arguments: Record<string, unknown>;
  status: 'pending' | 'approved' | 'rejected' | 'expired';
  expires_at: number;
  created_at: number;
  requested_by?: string;
  resolved_by?: string | null;
  resolved_at?: number | null;
}

export interface ChatStreamInput {
  conversationId: string;
  message: string;
  /** Client-generated ULID used as the server-side message id (dedupe). */
  clientMessageId?: string;
  /**
   * True when the UI is in voice/hands-free mode and will speak the reply.
   * Asks the model for emoji-free, spoken-style output.
   */
  voiceMode?: boolean;
}

export type PushStatus = 'applied' | 'duplicate' | 'conflict' | 'unsupported' | 'error';

export interface PushOperation {
  idempotencyKey: string;
  entityType: string;
  entityId: string;
  baseRev: number;
  payload: Record<string, unknown>;
}

export interface PushResult {
  idempotencyKey: string;
  status: PushStatus;
  rev: number | null;
  seq: number | null;
  error: string | null;
}

export interface SyncChange {
  seq: number;
  entityType: string;
  entityId: string;
  operation: string;
  payload: Record<string, unknown>;
  serverCreatedAt: string;
}

export interface SyncResponse {
  changes: SyncChange[];
  nextSeq: number;
  hasMore: boolean;
}

export interface PushConflict {
  idempotencyKey: string;
  entityType: string;
  entityId: string;
  baseRev: number;
  serverRev: number | null;
  error: string | null;
  localPayload: Record<string, unknown>;
}

export interface FlushResult {
  applied: number;
  failed: number;
  conflicts: PushConflict[];
}

export interface PrimaryAgent {
  id: string;
  name: string;
  slug: string;
  avatar: string | null;
}

export interface ConversationInfo {
  id: string;
  entityId: string;
}

/** One normalized catalog entry (never contains an API key). */
export interface CatalogModel {
  provider: string;
  id: string;
  name: string;
  contextLength: number | null;
  maxOutputTokens: number | null;
  supportsTools: boolean;
  protocol: string;
  pricing: Record<string, unknown> | null;
  retention: string | null;
  releasedAt?: string | null;
  featured?: boolean;
}

export interface ModelCatalog {
  models: CatalogModel[];
  activeModel: string | null;
  activeProvider: string | null;
  fetchedAt?: string | null;
  stale?: boolean;
}

export interface ProviderStat {
  tokens_in: number;
  tokens_out: number;
  cost: number;
  call_count: number;
}

export interface ModelStat {
  tokens_in: number;
  tokens_out: number;
  cost: number;
  call_count: number;
}

export interface ProviderUsageSummary {
  total_tokens_in: number;
  total_tokens_out: number;
  total_cost: number;
  call_count: number;
  by_provider: Record<string, ProviderStat>;
  by_model: Record<string, ModelStat>;
}

export type MessageRole = 'user' | 'assistant';

export type MemoryStatus = 'active' | 'superseded' | 'retracted';

/** Result of a restore call; `validTo` tells the UI whether the memory is live again. */
export interface RestoreMemoryResult {
  status: MemoryStatus;
  id: string;
  validTo: string | null;
}

export interface MemoryItem {
  id: string;
  userId: string;
  entityId: string | null;
  kind: string;
  content: string;
  source: string | null;
  sourceRef: string | null;
  confidence: number;
  sensitivity: string;
  scope: string;
  status: MemoryStatus;
  validFrom: string | null;
  validTo: string | null;
  supersedes: string | null;
  userConfirmed: boolean;
  createdAt: string;
  updatedAt: string;
}

export type GraphNodeType =
  | 'project'
  | 'decision'
  | 'observation'
  | 'reflection'
  | 'error'
  | 'pattern'
  | 'reference';

export type GraphLinkKind =
  | 'references'
  | 'parent'
  | 'causes'
  | 'supersedes'
  | 'contradicts'
  | 'derived-from';

export interface GraphNode {
  id: string;
  title: string;
  type: GraphNodeType;
  importance: number;
  confidence: number;
  degree: number;
  project: string;
  content?: string;
  /** Lifecycle state; `retracted` nodes stay visible but are not in use. */
  status: string;
}

export interface GraphLink {
  source: string;
  target: string;
  kind: GraphLinkKind;
}

export interface MemoryGraphData {
  nodes: GraphNode[];
  links: GraphLink[];
}

export interface TelemetryData {
  connected: boolean;
  temperature: number | null;
  humidity: number | null;
  pressure: number | null;
  light: number | null;
  accelerometer: [number, number, number] | number[] | null;
  sound?: number | null;
  proximity?: number | null;
  gesture?: number | string | null;
  gyroscope?: [number, number, number] | number[] | null;
  magnetometer?: [number, number, number] | number[] | null;
  color_rgb?: [number, number, number] | null;
  color_hex?: string | null;
  color_name?: string | null;
  robot_state?: string | null;
  s_pan?: number | null;
  s_tilt?: number | null;
  s_wave?: number | null;
  is_waving?: boolean | null;
  transport?: 'usb' | 'ble' | 'none' | string | null;
  raw?: Record<string, unknown> | null;
  /** Unix timestamp (seconds) of the most recent telemetry frame. */
  last_telemetry_at?: number | null;
  /** Most recent transport/handshake error, if any. */
  last_error?: string | null;
  /** Protocol version reported by firmware (1 = Protocol v1). */
  protocol_version?: number | null;
  ok?: boolean;
}

export interface VisionAnalyzeInput {
  imageBase64: string;
  prompt?: string;
  includeTelemetry?: boolean;
  /** Downsample target; the core clamps it to 64–1024. */
  maxDimension?: number;
}

/** Options for a multipart vision upload (the file itself carries the pixels). */
export interface VisionAnalyzeFileInput {
  prompt?: string;
  includeTelemetry?: boolean;
  /** Downsample target; the core clamps it to 64–1024. */
  maxDimension?: number;
}

export interface VisionDimensions {
  original_width: number;
  original_height: number;
  processed_width: number;
  processed_height: number;
}

export interface VisionAnalyzeResult {
  ok: boolean;
  description: string;
  telemetry: Record<string, unknown> | null;
  provider: string;
  model: string;
  dimensions: VisionDimensions;
}

export interface HardwareStatus {
  connected: boolean;
  transport: 'usb' | 'ble' | 'none' | string;
  usb_connected: boolean;
  ble_connected: boolean;
  port: string | null;
  last_telemetry_at: number | null;
  last_command_at: number | null;
  last_error: string | null;
  protocol_version: number | null;
  ok?: boolean;
}

export type TelemetryWindow = '5m' | '1h' | '24h' | '7d';

export interface TelemetryHistoryPoint {
  /** Unix timestamp (seconds) at the start of the bucket. */
  t: number;
  values: Record<string, number | null>;
}

export interface TelemetryHistory {
  points: TelemetryHistoryPoint[];
  fields: string[];
  bucket: number;
  since: number;
  until: number;
  ok?: boolean;
}

export interface TelemetryAlert {
  field: string;
  /** Unix timestamp (seconds) when the alert triggered. */
  t: number;
  message: string;
  level?: string;
  active?: boolean;
}

export interface ActiveTaskItem {
  id: string;
  name: string;
  status: 'running' | 'completed' | 'queued' | 'failed' | string;
  progress?: number;
  details?: string | null;
  started_at?: string | null;
}

export interface ScheduledTimerItem {
  id: string;
  name: string;
  schedule: string;
  next_run?: string | null;
  enabled?: boolean;
}

export interface MonitorStatus {
  status: string;
  cpu_pct: number;
  memory_rss_mb: number;
  temperature_c: number | null;
  load_1m?: number | null;
  active_tasks: ActiveTaskItem[];
  scheduled_timers: ScheduledTimerItem[];
  pending_approvals: ApprovalRequest[];
  uptime_seconds?: number;
  timestamp?: string;
}

export interface WorkflowInfo {
  id: string;
  name: string;
  icon: string;
  description: string;
  endpoint: string;
}

/** A scheduled cron job from `GET /v1/jobs`. */
export interface JobInfo {
  id: string;
  name: string;
  schedule: string | null;
  timezone: string | null;
  workflow: Record<string, unknown>;
  enabled: boolean;
  lastRun: string | null;
  nextRun: string | null;
  attemptCount: number;
  createdAt: string;
  lastRunStatus?: string | null;
  lastRunError?: string | null;
}

/** One entry in a job's run history from `GET /v1/jobs/{id}/runs`. */
export interface JobRunInfo {
  id: string;
  jobId: string;
  status: string;
  startedAt: string | null;
  finishedAt: string | null;
  output: string | null;
  error: string | null;
}

export interface CreateJobInput {
  name: string;
  schedule: string;
  timezone: string;
  workflow: Record<string, unknown>;
  enabled?: boolean;
}

export type UpdateJobPatch = Partial<{
  name: string;
  schedule: string;
  timezone: string;
  workflow: Record<string, unknown>;
  enabled: boolean;
}>;

/** Timestamps arrive as ISO strings from Python or epoch seconds from SQLite. */
export type TaskTimestamp = string | number | null | undefined;

/** A real background task row from `GET /v1/tasks`. */
export interface TaskSummary {
  id: string;
  title: string;
  status: string;
  progress?: number | null;
  started_at?: TaskTimestamp;
  finished_at?: TaskTimestamp;
  error?: string | null;
  /** Natural-language goal for agent tasks; older DAG runs leave it null. */
  goal?: string | null;
  /** Read-only runner profile (`ops`, `research`, or `repo`). */
  profile?: string | null;
  /** Number of stored artifacts; 0 when the API omits it. */
  artifact_count?: number;
  /** Short agent result summary, present once a task completes. */
  result?: string | null;
  created_at?: TaskTimestamp;
  updated_at?: TaskTimestamp;
  /** SQLite names the finish column `completed_at`; older mocks use `finished_at`. */
  completed_at?: TaskTimestamp;
}

/** One step in a task's persisted timeline (`task_steps`). */
export interface TaskStep {
  id: string;
  task_id: string;
  node_id: string;
  step_key?: string | null;
  subagent_role?: string | null;
  status: string;
  inputs?: Record<string, unknown> | null;
  outputs?: Record<string, unknown> | null;
  approval_id?: string | null;
  retry_count?: number;
  started_at?: TaskTimestamp;
  completed_at?: TaskTimestamp;
  elapsed_sec?: number | null;
  error?: string | null;
}

/** Metadata for one stored task artifact (`task_artifacts`). */
export interface TaskArtifact {
  id: string;
  task_id: string;
  name: string;
  mime_type: string;
  size_bytes: number;
  created_at?: TaskTimestamp;
  /** Present only when the server returns the content inline. */
  content?: string;
}

/** A task's full detail row: the summary plus steps, artifacts, result, usage. */
export interface TaskDetail extends TaskSummary {
  steps: TaskStep[];
  artifacts: TaskArtifact[];
  usage: Record<string, unknown>;
  result: string | null;
}

/** Content of one artifact fetched from `GET /v1/tasks/{id}/artifacts/{aid}`. */
export interface TaskArtifactContent {
  id: string;
  name: string;
  mimeType: string;
  content: string;
}

/** A stored visual DAG definition from `GET /v1/workflows/dag`. */
export interface DagWorkflowDefinition {
  id: string;
  name: string;
  description: string;
  dag: { nodes: WorkflowNode[]; edges: WorkflowEdge[] };
  enabled: boolean;
  created_at?: string;
}

/** The task instance returned when a DAG definition is executed. */
export interface TaskRun {
  id: string;
  title: string;
  status: string;
  progress?: number | null;
}

/** Live swarm coordinator status from `GET /v1/swarms/status`. */
export interface SwarmStatus {
  max_concurrency: number;
  active_slots: number;
  available_slots?: number;
  subagents: Array<{ role: string; status: string; task_id?: string }>;
}

export interface WorkflowExecutionResponse {
  workflow: string;
  status: 'completed' | 'failed' | 'running' | string;
  summary: string;
  timestamp: string;
  data: Record<string, unknown>;
}

/**
 * A JSON blob from the awareness engine (`signature_json`, `schedule_json`,
 * `signals_json`, `evidence_json`). SQLite stores these as JSON strings; the
 * client parses them into objects.
 */
export type PatternJson = Record<string, unknown>;

/**
 * A recurring behaviour the awareness engine has observed.
 *
 * Candidates, named patterns, paused patterns, and merged-away patterns all
 * share this shape; `status` says which one it is.
 */
export interface PatternInfo {
  id: string;
  /** Null until the user names a candidate. */
  name: string | null;
  scope: string;
  kind: string;
  /** `candidate`, `named`, `paused`, `ignored`, or `merged`. */
  status: string;
  /** 0..1 detection confidence. */
  confidence: number;
  occurrenceCount: number;
  /** Epoch milliseconds when the behaviour was first seen. */
  firstSeenMs: number | null;
  /** Epoch milliseconds when the behaviour was last seen. */
  lastSeenMs: number | null;
  /** Epoch milliseconds when the schedule says it should happen next. */
  nextExpectedMs: number | null;
  summary: string;
  /** Feature fingerprint used to match new episodes. */
  signature: PatternJson;
  /** Recurrence schedule (cadence, time of day, duration). */
  schedule: PatternJson | null;
  /** `user`, `agent`, or `detector`. */
  createdBy: string;
  notes: string | null;
  updatedAt: string | null;
}

/** How strongly a candidate is supported by its occurrences. */
export type CandidateStrength = 'strong' | 'moderate' | 'weak';

/**
 * A pattern the detector found but the user has not named yet.
 *
 * `strength` is derived by the client from `confidence` (>= 0.75 strong,
 * >= 0.5 moderate, otherwise weak); the wire contract sends no strength field.
 */
export interface PatternCandidate extends PatternInfo {
  strength: CandidateStrength;
}

/** One observed occurrence of a pattern. */
export interface EpisodeInfo {
  id: string;
  /** Null while the episode is still an unclustered candidate occurrence. */
  patternId: string | null;
  scope: string;
  kind: string;
  /** Epoch milliseconds. */
  startMs: number;
  endMs: number;
  /** 0..1 detection score. */
  score: number;
  /** 0..1 data-quality score for the underlying buckets. */
  quality: number;
  /** Detector inputs that triggered the episode. */
  signals: PatternJson;
  /** Supporting rows or counts shown as evidence. */
  evidence: PatternJson;
  /** `new`, `confirmed`, or `rejected`. */
  status: string;
  /** ISO timestamp of the proactive notification, if one was sent. */
  notifiedAt: string | null;
}

/** One metric that moved alongside a pattern in the same window. */
export interface WhatElseChanged {
  metric: string;
  delta: number;
  window: string;
}

/** A pattern plus the episodes and correlated metrics behind it. */
export interface PatternDetail {
  pattern: PatternInfo;
  occurrences: EpisodeInfo[];
  whatElseChanged: WhatElseChanged[];
}

/**
 * Snapshot handed to the agent and the Patterns page.
 *
 * `room`, `host`, and `dataQuality` are backend-defined blocks: the room/host
 * values come from the newest telemetry and host rows, and `dataQuality`
 * carries coverage/gap diagnostics. They stay loosely typed so a new sensor
 * field does not need a client change.
 */
export interface AwarenessContext {
  room: Record<string, unknown> | null;
  host: Record<string, unknown> | null;
  episodes: EpisodeInfo[];
  patterns: PatternInfo[];
  alerts: TelemetryAlert[];
  dataQuality: Record<string, unknown>;
  generatedAt: string | null;
}

/**
 * Server-side awareness capabilities from `GET /v1/awareness/config`.
 *
 * The Patterns page reads this first so an older core (no Insights routes) or
 * a server with the feature switched off can explain itself without calling
 * the catalogue endpoints. It carries no filesystem paths or credentials.
 */
export interface AwarenessConfig {
  enabled: boolean;
  /** IANA zone used for "today", quiet hours, and local pattern times. */
  timezone: string;
  maxNotesPerDay: number;
  /** `HH:MM-HH:MM` local window; equal endpoints mean no quiet hours. */
  quietHours: string;
  /** Which history reader the server prefers (`new` rollups or `legacy`). */
  telemetrySource: string;
  /** False when the telemetry stores are not configured on this server. */
  patternsAvailable: boolean;
  version: string;
}

