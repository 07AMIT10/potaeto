/**
 * `CoreClient`: the PWA's typed HTTP client for the FastAPI core.
 *
 * Every request sends `credentials: 'include'` so the HttpOnly
 * `potaeto_device` cookie (set by `POST /v1/auth/pair`) authenticates the
 * device. In production the PWA and core are same-origin (Caddy proxies
 * `/v1/*`) and the base URL is empty, so requests are relative; in development
 * `NEXT_PUBLIC_CORE_URL` points at the core and the core's CORS middleware
 * allows the dev origin with credentials.
 */

import type {
  ActiveTaskItem,
  AgentEvent,
  ApprovalRequest,
  AwarenessConfig,
  AwarenessContext,
  CandidateStrength,
  CatalogModel,
  ChatStreamInput,
  ConversationInfo,
  CreateJobInput,
  DagWorkflowDefinition,
  EpisodeInfo,
  HardwareStatus,
  JobInfo,
  JobRunInfo,
  MemoryGraphData,
  MemoryItem,
  MemoryStatus,
  ModelCatalog,
  MonitorStatus,
  PatternCandidate,
  PatternDetail,
  PatternInfo,
  PatternJson,
  PrimaryAgent,
  ProviderUsageSummary,
  PushOperation,
  PushResult,
  PushStatus,
  RestoreMemoryResult,
  ScheduledTimerItem,
  SwarmStatus,
  SyncResponse,
  TaskArtifact,
  TaskArtifactContent,
  TaskDetail,
  TaskRun,
  TaskSummary,
  TelemetryAlert,
  TelemetryData,
  TelemetryHistory,
  UpdateJobPatch,
  VisionAnalyzeFileInput,
  VisionAnalyzeInput,
  VisionAnalyzeResult,
  WhatElseChanged,
  WorkflowExecutionResponse,
  WorkflowInfo,
} from './types';
import type { WorkflowEdge, WorkflowNode } from '@/lib/workflow/types';

export interface CoreClientOptions {
  baseUrl: string;
}

export class CoreError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = 'CoreError';
  }
}

// snake_case wire shapes (the FastAPI pydantic models).
interface WireSyncChange {
  seq: number;
  entity_type: string;
  entity_id: string;
  operation: string;
  payload: Record<string, unknown>;
  server_created_at: string;
}
interface WireSyncResponse {
  changes: WireSyncChange[];
  next_seq: number;
  has_more: boolean;
}
interface WirePushResult {
  idempotency_key: string;
  status: PushStatus;
  rev: number | null;
  seq: number | null;
  error: string | null;
}
interface WirePushResponse {
  results: WirePushResult[];
}
interface WireCatalogModel {
  provider: string;
  id: string;
  name: string;
  context_length: number | null;
  max_output_tokens: number | null;
  supports_tools: boolean;
  protocol: string;
  pricing: Record<string, unknown> | null;
  retention: string | null;
  released_at?: string | null;
  featured?: boolean;
}
interface WireModelCatalog {
  models: WireCatalogModel[];
  active_model: string | null;
  active_provider: string | null;
  fetched_at?: string | null;
  stale?: boolean;
}
interface WireMemoryItem {
  id: string;
  user_id: string;
  entity_id: string | null;
  kind: string;
  content: string;
  source: string | null;
  source_ref: string | null;
  confidence: number;
  sensitivity: string;
  scope: string;
  status: MemoryStatus;
  valid_from: string | null;
  valid_to: string | null;
  supersedes: string | null;
  user_confirmed: boolean;
  created_at: string;
  updated_at: string;
}
interface WireMemoryListResponse {
  memories: WireMemoryItem[];
}

// Awareness wire shapes; JSON blobs arrive as strings from SQLite.
interface WirePattern {
  id: string;
  name?: string | null;
  scope?: string | null;
  kind?: string | null;
  status?: string | null;
  confidence?: number | null;
  occurrence_count?: number | null;
  first_seen_ms?: number | null;
  last_seen_ms?: number | null;
  next_expected_ms?: number | null;
  summary?: string | null;
  signature?: unknown;
  schedule?: unknown;
  created_by?: string | null;
  notes?: string | null;
  updated_at?: string | null;
}
interface WirePatternListResponse {
  patterns?: WirePattern[];
}
interface WireCandidateListResponse {
  candidates?: WirePattern[];
}
interface WireEpisode {
  id: string;
  pattern_id?: string | null;
  scope?: string | null;
  kind?: string | null;
  start_ms?: number | null;
  end_ms?: number | null;
  score?: number | null;
  quality?: number | null;
  signals?: unknown;
  evidence?: unknown;
  status?: string | null;
  notified_at?: string | null;
}
interface WireEpisodeListResponse {
  episodes?: WireEpisode[];
}
interface WireWhatElseChanged {
  metric: string;
  delta: number;
  window: string;
}
interface WirePatternDetail {
  pattern: WirePattern;
  occurrences?: WireEpisode[];
  what_else_changed?: WireWhatElseChanged[];
}
interface WireAwarenessContext {
  room?: Record<string, unknown> | null;
  host?: Record<string, unknown> | null;
  episodes?: WireEpisode[];
  patterns?: WirePattern[];
  alerts?: WireAlert[];
  data_quality?: Record<string, unknown> | null;
  generated_at?: string | null;
}
interface WireAwarenessConfig {
  enabled?: boolean | null;
  timezone?: string | null;
  max_notes_per_day?: number | null;
  quiet_hours?: string | null;
  telemetry_source?: string | null;
  patterns_available?: boolean | null;
  version?: string | null;
}
interface WireSwarmStatus {
  host_concurrency?: {
    active_subagents?: number;
    max_concurrency?: number;
    available_slots?: number;
    queued_tasks?: number;
  };
  active_instances?: Array<{
    subagent_id?: string;
    role?: string;
    status?: string;
    task_id?: string;
  }>;
}
interface WireTelemetryResponse {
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
  transport?: string | null;
  last_telemetry_at?: number | null;
  last_error?: string | null;
  protocol_version?: number | null;
  raw?: Record<string, unknown> | null;
  ok?: boolean;
}

interface WireAlert {
  id?: string;
  metric?: string;
  field?: string;
  level?: string;
  message: string;
  value?: number;
  threshold?: number;
  triggered_at?: string;
  active?: boolean;
}

interface WireAlertsHistory {
  alerts: WireAlert[];
  count?: number;
  ok?: boolean;
}

interface WireJob {
  id: string;
  name: string;
  schedule: string | null;
  timezone: string | null;
  workflow: Record<string, unknown>;
  enabled: boolean;
  last_run: string | null;
  next_run: string | null;
  attempt_count: number;
  created_at: string;
  last_run_status?: string | null;
  last_run_error?: string | null;
}

interface WireJobListResponse {
  jobs: WireJob[];
}

interface WireJobRun {
  id: string;
  job_id: string;
  status: string;
  started_at: string | null;
  finished_at: string | null;
  output: string | null;
  error: string | null;
}

interface WireJobRunListResponse {
  runs: WireJobRun[];
}

interface WireSchedulePreview {
  next_runs: string[];
}

function normalizeJob(job: WireJob): JobInfo {
  return {
    id: job.id,
    name: job.name,
    schedule: job.schedule,
    timezone: job.timezone,
    workflow: job.workflow ?? {},
    enabled: Boolean(job.enabled),
    lastRun: job.last_run,
    nextRun: job.next_run,
    attemptCount: job.attempt_count ?? 0,
    createdAt: job.created_at,
    lastRunStatus: job.last_run_status ?? null,
    lastRunError: job.last_run_error ?? null,
  };
}

function normalizeJobRun(run: WireJobRun): JobRunInfo {
  return {
    id: run.id,
    jobId: run.job_id,
    status: run.status,
    startedAt: run.started_at,
    finishedAt: run.finished_at,
    output: run.output,
    error: run.error,
  };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** `usage_json` is a JSON string in SQLite but the API may return an object. */
function normalizeUsage(value: unknown): Record<string, unknown> {
  if (typeof value === 'string') {
    try {
      const parsed: unknown = JSON.parse(value);
      return isRecord(parsed) ? parsed : {};
    } catch {
      return {};
    }
  }
  return isRecord(value) ? value : {};
}

function normalizeArtifact(raw: unknown): TaskArtifact | null {
  if (!isRecord(raw) || typeof raw.id !== 'string') return null;
  return {
    id: raw.id,
    task_id: typeof raw.task_id === 'string' ? raw.task_id : '',
    name: typeof raw.name === 'string' ? raw.name : 'artifact',
    mime_type: typeof raw.mime_type === 'string' ? raw.mime_type : 'text/markdown',
    size_bytes: typeof raw.size_bytes === 'number' ? raw.size_bytes : 0,
    ...(raw.created_at !== undefined
      ? { created_at: raw.created_at as TaskArtifact['created_at'] }
      : {}),
    ...(typeof raw.content === 'string' ? { content: raw.content } : {}),
  };
}

function normalizeArtifactList(raw: unknown): TaskArtifact[] {
  const list = Array.isArray(raw)
    ? raw
    : isRecord(raw) && Array.isArray(raw.artifacts)
      ? raw.artifacts
      : [];
  return list
    .map(normalizeArtifact)
    .filter((artifact): artifact is TaskArtifact => artifact !== null);
}

function normalizeTaskDetail(raw: unknown): TaskDetail {
  const wire = isRecord(raw) ? raw : {};
  const artifacts = normalizeArtifactList(wire.artifacts);
  const steps = Array.isArray(wire.steps)
    ? wire.steps.filter(isRecord).map((step) => ({ ...step }) as unknown as TaskDetail['steps'][number])
    : [];
  return {
    ...(wire as unknown as TaskDetail),
    steps,
    artifacts,
    usage: normalizeUsage(wire.usage ?? wire.usage_json),
    result: typeof wire.result === 'string' ? wire.result : null,
    artifact_count:
      typeof wire.artifact_count === 'number' ? wire.artifact_count : artifacts.length,
  };
}

function normalizeMemory(m: WireMemoryItem): MemoryItem {
  return {
    id: m.id,
    userId: m.user_id,
    entityId: m.entity_id,
    kind: m.kind,
    content: m.content,
    source: m.source,
    sourceRef: m.source_ref,
    confidence: m.confidence,
    sensitivity: m.sensitivity,
    scope: m.scope,
    status: m.status,
    validFrom: m.valid_from,
    validTo: m.valid_to,
    supersedes: m.supersedes,
    userConfirmed: m.user_confirmed,
    createdAt: m.created_at,
    updatedAt: m.updated_at,
  };
}

/** `signature_json` and friends are JSON strings in SQLite but may be objects. */
function normalizePatternJson(value: unknown): PatternJson | null {
  if (typeof value === 'string') {
    if (!value.trim()) return null;
    try {
      const parsed: unknown = JSON.parse(value);
      return isRecord(parsed) ? parsed : null;
    } catch {
      return null;
    }
  }
  return isRecord(value) ? value : null;
}

function normalizePattern(wire: WirePattern): PatternInfo {
  return {
    id: wire.id,
    name: wire.name ?? null,
    scope: wire.scope ?? '',
    kind: wire.kind ?? '',
    status: wire.status ?? 'candidate',
    confidence: wire.confidence ?? 0,
    occurrenceCount: wire.occurrence_count ?? 0,
    firstSeenMs: wire.first_seen_ms ?? null,
    lastSeenMs: wire.last_seen_ms ?? null,
    nextExpectedMs: wire.next_expected_ms ?? null,
    summary: wire.summary ?? '',
    signature: normalizePatternJson(wire.signature) ?? {},
    schedule: normalizePatternJson(wire.schedule),
    createdBy: wire.created_by ?? 'detector',
    notes: wire.notes ?? null,
    updatedAt: wire.updated_at ?? null,
  };
}

/** Rate a candidate from its confidence: the wire contract sends no strength. */
function candidateStrength(wire: WirePattern): CandidateStrength {
  const confidence = wire.confidence ?? 0;
  if (confidence >= 0.75) return 'strong';
  if (confidence >= 0.5) return 'moderate';
  return 'weak';
}

function normalizeCandidate(wire: WirePattern): PatternCandidate {
  return { ...normalizePattern(wire), strength: candidateStrength(wire) };
}

function normalizeEpisode(wire: WireEpisode): EpisodeInfo {
  return {
    id: wire.id,
    patternId: wire.pattern_id ?? null,
    scope: wire.scope ?? '',
    kind: wire.kind ?? '',
    startMs: wire.start_ms ?? 0,
    endMs: wire.end_ms ?? 0,
    score: wire.score ?? 0,
    quality: wire.quality ?? 0,
    signals: normalizePatternJson(wire.signals) ?? {},
    evidence: normalizePatternJson(wire.evidence) ?? {},
    status: wire.status ?? 'new',
    notifiedAt: wire.notified_at ?? null,
  };
}

function normalizeAlert(alert: WireAlert): TelemetryAlert {
  return {
    field: alert.field || alert.metric || 'unknown',
    t: alert.triggered_at ? Math.round(Date.parse(alert.triggered_at) / 1000) : 0,
    message: alert.message,
    ...(alert.level !== undefined ? { level: alert.level } : {}),
    ...(alert.active !== undefined ? { active: alert.active } : {}),
  };
}

function normalizeAwarenessContext(wire: WireAwarenessContext): AwarenessContext {
  return {
    room: wire.room ?? null,
    host: wire.host ?? null,
    episodes: (wire.episodes ?? []).map(normalizeEpisode),
    patterns: (wire.patterns ?? []).map(normalizePattern),
    alerts: (wire.alerts ?? []).map(normalizeAlert),
    dataQuality: wire.data_quality ?? {},
    generatedAt: wire.generated_at ?? null,
  };
}

function normalizeAwarenessConfig(wire: WireAwarenessConfig): AwarenessConfig {
  return {
    enabled: wire.enabled ?? false,
    timezone: wire.timezone ?? 'UTC',
    maxNotesPerDay: wire.max_notes_per_day ?? 0,
    quietHours: wire.quiet_hours ?? '',
    telemetrySource: wire.telemetry_source ?? '',
    patternsAvailable: wire.patterns_available ?? false,
    version: wire.version ?? '',
  };
}

export class CoreClient {
  private baseUrl: string;

  constructor(optionsOrUrl: CoreClientOptions | string = '') {
    const url = typeof optionsOrUrl === 'string' ? optionsOrUrl : optionsOrUrl?.baseUrl ?? '';
    this.baseUrl = url.replace(/\/+$/, '');
  }

  getBaseUrl(): string {
    return this.baseUrl;
  }

  setBaseUrl(url: string): void {
    this.baseUrl = url.replace(/\/+$/, '');
  }

  /** The seeded primary agent (`e_potaeto`). Requires a paired device. */
  async getPrimaryAgent(): Promise<PrimaryAgent> {
    return this.requestJson<PrimaryAgent>('/v1/agent');
  }

  /** Ensure and return the (user, primary agent) conversation. */
  async getConversation(): Promise<ConversationInfo> {
    return this.requestJson<ConversationInfo>('/v1/chat/conversation');
  }

  /** Normalized provider catalog for the model picker (no keys). */
  async listModels(refresh = false): Promise<ModelCatalog> {
    const qs = refresh ? '?refresh=true' : '';
    const wire = await this.requestJson<WireModelCatalog>(`/v1/models${qs}`);
    const models: CatalogModel[] = wire.models.map((model) => ({
      provider: model.provider,
      id: model.id,
      name: model.name,
      contextLength: model.context_length,
      maxOutputTokens: model.max_output_tokens,
      supportsTools: model.supports_tools,
      protocol: model.protocol,
      pricing: model.pricing,
      retention: model.retention,
      releasedAt: model.released_at ?? null,
      featured: model.featured ?? false,
    }));
    return {
      models,
      activeModel: wire.active_model,
      activeProvider: wire.active_provider,
      fetchedAt: wire.fetched_at ?? null,
      stale: wire.stale ?? false,
    };
  }

  /** Persist and activate the picker's model for future turns. */
  async setActiveModel(model: string, provider?: string): Promise<void> {
    await this.requestJson<unknown>('/v1/models/active', {
      method: 'POST',
      body: JSON.stringify({ model, provider: provider || undefined }),
    });
  }

  /** Aggregate token and cost usage summary across providers/models. */
  async getModelUsage(): Promise<ProviderUsageSummary> {
    return this.requestJson<ProviderUsageSummary>('/v1/models/usage');
  }

  /** Fetch memories for governance, optionally filtered by status. */
  async getMemories(status?: MemoryStatus): Promise<MemoryItem[]> {
    const qs = status ? `?status=${encodeURIComponent(status)}` : '';
    const res = await this.requestJson<WireMemoryListResponse | WireMemoryItem[]>(`/v1/memory${qs}`);
    const list = Array.isArray(res) ? res : res.memories;
    return list.map(normalizeMemory);
  }

  /** Fetch unified 3D/2D knowledge graph nodes and links. */
  async getMemoryGraph(): Promise<MemoryGraphData> {
    return this.requestJson<MemoryGraphData>('/v1/memory/graph');
  }

  /** Retract a memory so it no longer influences retrieval or prompts. */
  async retractMemory(memoryId: string): Promise<void> {
    await this.requestJson<unknown>(`/v1/memory/${encodeURIComponent(memoryId)}/retract`, {
      method: 'POST',
    });
  }

  /** Put a retracted memory back into use. */
  async restoreMemory(memoryId: string): Promise<RestoreMemoryResult> {
    const res = await this.requestJson<{
      status: MemoryStatus;
      id: string;
      valid_to?: string | null;
    }>(`/v1/memory/${encodeURIComponent(memoryId)}/restore`, {
      method: 'POST',
    });
    return { status: res.status, id: res.id, validTo: res.valid_to ?? null };
  }

  /** Supersede an older memory with new content. */
  async supersedeMemory(memoryId: string, content: string): Promise<void> {
    await this.requestJson<unknown>(`/v1/memory/${encodeURIComponent(memoryId)}/supersede`, {
      method: 'POST',
      body: JSON.stringify({ content }),
    });
  }

  /** Confirm a candidate memory, promoting it to user-confirmed. */
  async confirmMemory(memoryId: string): Promise<void> {
    await this.requestJson<unknown>(`/v1/memory/${encodeURIComponent(memoryId)}/confirm`, {
      method: 'POST',
    });
  }

  /** List patterns, optionally filtered by status and scope. */
  async listPatterns(params: { status?: string; scope?: string } = {}): Promise<PatternInfo[]> {
    const query = new URLSearchParams();
    if (params.scope) query.set('scope', params.scope);
    if (params.status) query.set('status', params.status);
    const suffix = query.toString() ? `?${query.toString()}` : '';
    const wire = await this.requestJson<WirePatternListResponse>(`/v1/patterns${suffix}`);
    return (wire.patterns ?? []).map(normalizePattern);
  }

  /** List candidate patterns the detector found but nobody has named. */
  async getCandidates(): Promise<PatternCandidate[]> {
    const wire = await this.requestJson<WireCandidateListResponse>('/v1/patterns/candidates');
    return (wire.candidates ?? []).map(normalizeCandidate);
  }

  /** Fetch one pattern with its occurrences and correlated metric changes. */
  async getPattern(id: string): Promise<PatternDetail> {
    const path = `/v1/patterns/${encodeURIComponent(id)}`;
    const wire = await this.requestJson<WirePatternDetail | null>(path);
    // A detail payload without a pattern cannot be rendered; fail loudly rather
    // than dereferencing `undefined` deep in the page.
    if (!isRecord(wire) || !isRecord(wire.pattern)) {
      // The HTTP call succeeded, so keep its status rather than inventing one.
      throw new CoreError(`${path} returned no pattern`, 200);
    }
    return {
      pattern: normalizePattern(wire.pattern),
      occurrences: (Array.isArray(wire.occurrences) ? wire.occurrences : []).map(
        normalizeEpisode,
      ),
      whatElseChanged: (Array.isArray(wire.what_else_changed)
        ? wire.what_else_changed
        : []
      ).map(
        (change): WhatElseChanged => ({
          metric: change.metric,
          delta: change.delta,
          window: change.window,
        }),
      ),
    };
  }

  /** Name a candidate pattern, promoting it to a tracked pattern. */
  async namePattern(
    id: string,
    input: { name: string; notes?: string },
  ): Promise<PatternInfo> {
    const wire = await this.requestJson<WirePattern>(
      `/v1/patterns/${encodeURIComponent(id)}/name`,
      {
        method: 'POST',
        body: JSON.stringify({
          name: input.name,
          ...(input.notes !== undefined ? { notes: input.notes } : {}),
        }),
      },
    );
    return normalizePattern(wire);
  }

  /** Rename, pause, resume, or annotate a pattern. */
  async updatePattern(
    id: string,
    patch: { name?: string; status?: string; notes?: string },
  ): Promise<PatternInfo> {
    const wire = await this.requestJson<WirePattern>(
      `/v1/patterns/${encodeURIComponent(id)}`,
      {
        method: 'PATCH',
        body: JSON.stringify({
          ...(patch.name !== undefined ? { name: patch.name } : {}),
          ...(patch.status !== undefined ? { status: patch.status } : {}),
          ...(patch.notes !== undefined ? { notes: patch.notes } : {}),
        }),
      },
    );
    return normalizePattern(wire);
  }

  /** Merge another pattern into this one; the other becomes `merged`. */
  async mergePatterns(id: string, otherId: string): Promise<PatternInfo> {
    const wire = await this.requestJson<WirePattern>(
      `/v1/patterns/${encodeURIComponent(id)}/merge`,
      {
        method: 'POST',
        body: JSON.stringify({ other_id: otherId }),
      },
    );
    return normalizePattern(wire);
  }

  /** Delete a pattern and its occurrences. */
  async deletePattern(id: string): Promise<void> {
    await this.requestVoid(`/v1/patterns/${encodeURIComponent(id)}`, { method: 'DELETE' });
  }

  /** Confirm or reject one occurrence, which adjusts the pattern's confidence. */
  async recordPatternFeedback(
    patternId: string,
    episodeId: string,
    verdict: 'confirmed' | 'rejected',
  ): Promise<EpisodeInfo> {
    const wire = await this.requestJson<WireEpisode>(
      `/v1/patterns/${encodeURIComponent(patternId)}/occurrences/${encodeURIComponent(episodeId)}/feedback`,
      {
        method: 'POST',
        body: JSON.stringify({ verdict }),
      },
    );
    return normalizeEpisode(wire);
  }

  /** List recent episodes across all patterns, newest first (`since` is epoch ms). */
  async getEpisodes(params: { since?: number; limit?: number } = {}): Promise<EpisodeInfo[]> {
    const query = new URLSearchParams();
    if (params.since !== undefined) query.set('since', String(params.since));
    if (params.limit !== undefined) query.set('limit', String(params.limit));
    const suffix = query.toString() ? `?${query.toString()}` : '';
    const wire = await this.requestJson<WireEpisodeListResponse>(`/v1/episodes${suffix}`);
    return (wire.episodes ?? []).map(normalizeEpisode);
  }

  /** Fetch the room/host snapshot the agent uses to reason about the present. */
  async getAwarenessContext(window?: string): Promise<AwarenessContext> {
    const suffix = window ? `?window=${encodeURIComponent(window)}` : '';
    const wire = await this.requestJson<WireAwarenessContext>(
      `/v1/awareness/context${suffix}`,
    );
    return normalizeAwarenessContext(wire);
  }

  /**
   * Fetch the server's Insights capabilities before loading the catalogue.
   *
   * A 404 `CoreError` means the server predates the awareness endpoints; the
   * Patterns page uses it to show an "unavailable" state rather than failing
   * through the pattern list, candidates, and episodes requests.
   */
  async getAwarenessConfig(): Promise<AwarenessConfig> {
    const wire = await this.requestJson<WireAwarenessConfig>('/v1/awareness/config');
    return normalizeAwarenessConfig(wire);
  }

  /**
   * Raw authenticated request.
   *
   * Delegates to the same header path as every typed JSON call: the
   * HttpOnly device cookie is `Secure` and is not sent over plain http, so the
   * `potaeto_device_token` bearer is what authenticates approvals and artifact
   * fetches on a LAN/WebView origin.
   */
  async fetch(path: string, init?: RequestInit): Promise<Response> {
    return this.request(path, init);
  }

  /** Resolve a pending tool-call approval. */
  async resolveApproval(
    approvalId: string,
    decision: 'approved' | 'rejected'
  ): Promise<ApprovalRequest> {
    const res = await this.fetch(`/v1/approvals/${approvalId}/resolve`, {
      method: 'POST',
      body: JSON.stringify({ decision }),
    });
    if (!res.ok) {
      throw new Error(`Failed to resolve approval: ${res.statusText}`);
    }
    return res.json();
  }

  /** Fetch pending unexpired tool-call approvals. */
  async getPendingApprovals(): Promise<ApprovalRequest[]> {
    const res = await this.fetch('/v1/approvals/pending');
    if (!res.ok) {
      throw new Error(`Failed to fetch approvals: ${res.statusText}`);
    }
    return res.json();
  }

  /** Fetch the latest sensor and robot telemetry readings from Arduino / Robot. */
  async getTelemetry(): Promise<TelemetryData> {
    const res = await this.requestJson<WireTelemetryResponse>('/v1/hardware/telemetry');
    return {
      connected: Boolean(res.connected),
      temperature: res.temperature ?? null,
      humidity: res.humidity ?? null,
      pressure: res.pressure ?? null,
      light: res.light ?? null,
      accelerometer: res.accelerometer ?? null,
      ...(res.sound !== undefined ? { sound: res.sound } : {}),
      ...(res.proximity !== undefined ? { proximity: res.proximity } : {}),
      ...(res.gesture !== undefined ? { gesture: res.gesture } : {}),
      ...(res.robot_state !== undefined ? { robot_state: res.robot_state } : {}),
      ...(res.s_pan !== undefined ? { s_pan: res.s_pan } : {}),
      ...(res.s_tilt !== undefined ? { s_tilt: res.s_tilt } : {}),
      ...(res.s_wave !== undefined ? { s_wave: res.s_wave } : {}),
      ...(res.is_waving !== undefined ? { is_waving: res.is_waving } : {}),
      ...(res.transport !== undefined ? { transport: res.transport } : {}),
      ...(res.gyroscope !== undefined ? { gyroscope: res.gyroscope } : {}),
      ...(res.magnetometer !== undefined ? { magnetometer: res.magnetometer } : {}),
      ...(res.color_rgb !== undefined ? { color_rgb: res.color_rgb } : {}),
      ...(res.color_hex !== undefined ? { color_hex: res.color_hex } : {}),
      ...(res.color_name !== undefined ? { color_name: res.color_name } : {}),
      ...(res.raw !== undefined ? { raw: res.raw } : {}),
      ...(res.last_telemetry_at !== undefined
        ? { last_telemetry_at: res.last_telemetry_at }
        : {}),
      ...(res.last_error !== undefined ? { last_error: res.last_error } : {}),
      ...(res.protocol_version !== undefined
        ? { protocol_version: res.protocol_version }
        : {}),
      ok: res.ok ?? true,
    };
  }

  /** Analyze an image (base64, no data-URL prefix required). Requires a device. */
  async analyzeVision(input: VisionAnalyzeInput): Promise<VisionAnalyzeResult> {
    return this.requestJson<VisionAnalyzeResult>('/v1/vision/analyze', {
      method: 'POST',
      body: JSON.stringify({
        image_base64: input.imageBase64,
        prompt: input.prompt,
        include_telemetry: input.includeTelemetry ?? true,
        ...(input.maxDimension !== undefined
          ? { max_dimension: input.maxDimension }
          : {}),
      }),
    });
  }

  /**
   * Analyze an uploaded image as multipart/form-data.
   *
   * The File is sent as-is: the renderer never decodes the original pixels, so
   * a multi-megapixel photo costs the WebView only the request streams. The
   * browser must set the multipart boundary, so no Content-Type header is set.
   */
  async analyzeVisionFile(
    file: File,
    options: VisionAnalyzeFileInput = {},
  ): Promise<VisionAnalyzeResult> {
    const form = new FormData();
    form.append('file', file, file.name);
    if (options.prompt !== undefined) form.append('prompt', options.prompt);
    form.append('include_telemetry', String(options.includeTelemetry ?? true));
    if (options.maxDimension !== undefined) {
      form.append('max_dimension', String(options.maxDimension));
    }
    return this.requestForm<VisionAnalyzeResult>('/v1/vision/analyze', form);
  }

  /** Fetch connection, transport, and firmware handshake status. */
  async getHardwareStatus(): Promise<HardwareStatus> {
    return this.requestJson<HardwareStatus>('/v1/hardware/status');
  }

  /**
   * Fetch bucketed telemetry history for a time window.
   *
   * The core caps the response at 2,000 points; `bucket` is in seconds.
   */
  async getTelemetryHistory(params: {
    since?: number;
    until?: number;
    fields?: string[];
    bucket?: number;
  } = {}): Promise<TelemetryHistory> {
    const query = new URLSearchParams();
    if (params.since !== undefined) query.set('since', String(params.since));
    if (params.until !== undefined) query.set('until', String(params.until));
    if (params.fields?.length) query.set('fields', params.fields.join(','));
    if (params.bucket !== undefined) query.set('bucket', String(params.bucket));
    const suffix = query.toString() ? `?${query.toString()}` : '';
    return this.requestJson<TelemetryHistory>(`/v1/hardware/telemetry/history${suffix}`);
  }

  /** Fetch recent environmental alerts recorded from ingested telemetry. */
  async getAlertHistory(limit = 50): Promise<TelemetryAlert[]> {
    const res = await this.requestJson<WireAlertsHistory>(
      `/v1/hardware/sensors/alerts/history?limit=${encodeURIComponent(String(limit))}`,
    );
    return (res.alerts ?? []).map(normalizeAlert);
  }

  /** Set the onboard RGB LED color and optional pattern (solid, breathe, blink). */
  async setLedColor(
    r: number,
    g: number,
    b: number,
    pattern: string = 'solid',
  ): Promise<{ ok: boolean; error?: string; acked?: boolean; transport?: string }> {
    return this.requestJson<{
      ok: boolean;
      error?: string;
      acked?: boolean;
      transport?: string;
    }>('/v1/hardware/led', {
      method: 'POST',
      body: JSON.stringify({ r, g, b, pattern }),
    });
  }

  /** Trigger head pitch nod gesture on the physical desk robot. */
  async robotNod(
    count: number = 1,
    angle: number = 25,
    durationMs: number = 400
  ): Promise<{ ok: boolean; error?: string; action?: string; transport?: string }> {
    return this.requestJson('/v1/hardware/nod', {
      method: 'POST',
      body: JSON.stringify({ count, angle, duration_ms: durationMs }),
    });
  }

  /** Trigger expressive arm wave gesture on the physical desk robot. */
  async robotWave(
    count: number = 3,
    durationMs: number = 800
  ): Promise<{ ok: boolean; error?: string; action?: string; transport?: string }> {
    return this.requestJson('/v1/hardware/wave', {
      method: 'POST',
      body: JSON.stringify({ count, duration_ms: durationMs }),
    });
  }

  /** Orient the physical robot head to specified yaw (pan) and pitch (tilt) in degrees. */
  async robotLookAt(
    pan: number = 90,
    tilt: number = 90,
    durationMs: number = 500
  ): Promise<{ ok: boolean; error?: string; action?: string; transport?: string }> {
    return this.requestJson('/v1/hardware/look_at', {
      method: 'POST',
      body: JSON.stringify({ pan, tilt, duration_ms: durationMs }),
    });
  }

  /** Trigger affective cognitive state expression on desk robot. */
  async robotExpress(
    state: string,
    durationMs?: number
  ): Promise<{ ok: boolean; error?: string; action?: string; transport?: string }> {
    return this.requestJson('/v1/hardware/express', {
      method: 'POST',
      body: JSON.stringify({ state, duration_ms: durationMs }),
    });
  }

  /** Play a recognizable chime on the robot piezo buzzer. */
  async robotChime(
    melody: string = 'ping'
  ): Promise<{ ok: boolean; error?: string; action?: string; transport?: string }> {
    return this.requestJson('/v1/hardware/chime', {
      method: 'POST',
      body: JSON.stringify({ melody }),
    });
  }

  /** Fetch live server vitals, active background tasks, timers, and pending approvals. */
  async getMonitorStatus(): Promise<MonitorStatus> {
    return this.requestJson<MonitorStatus>('/v1/monitor/status');
  }

  /** List every scheduled cron job. */
  async listJobs(): Promise<JobInfo[]> {
    const wire = await this.requestJson<WireJobListResponse>('/v1/jobs');
    return wire.jobs.map(normalizeJob);
  }

  /** Create a cron job; the server validates the schedule, timezone, and steps. */
  async createJob(input: CreateJobInput): Promise<JobInfo> {
    const wire = await this.requestJson<WireJob>('/v1/jobs', {
      method: 'POST',
      body: JSON.stringify(input),
    });
    return normalizeJob(wire);
  }

  /** Edit a cron job; enabling or rescheduling recomputes the next run. */
  async updateJob(id: string, patch: UpdateJobPatch): Promise<JobInfo> {
    const wire = await this.requestJson<WireJob>(`/v1/jobs/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify(patch),
    });
    return normalizeJob(wire);
  }

  /** Delete a job and its run history. */
  async deleteJob(id: string): Promise<void> {
    await this.requestVoid(`/v1/jobs/${encodeURIComponent(id)}`, { method: 'DELETE' });
  }

  /** Run a job immediately; respects a live lease so a due run is not duplicated. */
  async runJob(id: string): Promise<JobInfo> {
    const wire = await this.requestJson<WireJob>(
      `/v1/jobs/${encodeURIComponent(id)}/run`,
      { method: 'POST' },
    );
    return normalizeJob(wire);
  }

  /** Fetch a job's run history, newest first. */
  async getJobRuns(id: string, limit = 50, offset = 0): Promise<JobRunInfo[]> {
    const query = `?limit=${encodeURIComponent(String(limit))}&offset=${encodeURIComponent(String(offset))}`;
    const wire = await this.requestJson<WireJobRunListResponse>(
      `/v1/jobs/${encodeURIComponent(id)}/runs${query}`,
    );
    return wire.runs.map(normalizeJobRun);
  }

  /** Preview the next three runs of a schedule; a bad value throws a 422 CoreError. */
  async previewSchedule(schedule: string, timezone: string): Promise<string[]> {
    const wire = await this.requestJson<WireSchedulePreview>('/v1/jobs/preview', {
      method: 'POST',
      body: JSON.stringify({ schedule, timezone }),
    });
    return wire.next_runs;
  }

  /** List available one-tap workflows. */
  async listWorkflows(): Promise<WorkflowInfo[]> {
    return this.requestJson<WorkflowInfo[]>('/v1/workflows');
  }

  /**
   * List real background task runs.
   *
   * Defaults to `status=all` so completed/failed history stays visible; the
   * Tasks segments filter client-side from one truthful list.
   */
  async listTasks(status: string = 'all', limit?: number): Promise<TaskSummary[]> {
    const params = new URLSearchParams();
    params.set('status', status);
    if (limit !== undefined) params.set('limit', String(limit));
    return this.requestJson<TaskSummary[]>(`/v1/tasks?${params.toString()}`);
  }

  /** Start a real background agent task from a goal (API and chat share this). */
  async createTask(input: {
    goal: string;
    profile?: string;
    title?: string;
  }): Promise<TaskSummary> {
    return this.requestJson<TaskSummary>('/v1/tasks', {
      method: 'POST',
      body: JSON.stringify({
        goal: input.goal,
        ...(input.profile ? { profile: input.profile } : {}),
        ...(input.title ? { title: input.title } : {}),
      }),
    });
  }

  /**
   * Fetch a single background task run with steps, artifacts, result, and usage.
   *
   * Also used as the polling fallback when the task SSE stream drops before a
   * terminal event, so the UI never stays "running" forever.
   */
  async getTask(taskId: string): Promise<TaskDetail> {
    const wire = await this.requestJson<unknown>(
      `/v1/tasks/${encodeURIComponent(taskId)}`,
    );
    return normalizeTaskDetail(wire);
  }

  /** List an artifact's metadata; the content is fetched separately. */
  async getTaskArtifacts(taskId: string): Promise<TaskArtifact[]> {
    const wire = await this.requestJson<unknown>(
      `/v1/tasks/${encodeURIComponent(taskId)}/artifacts`,
    );
    return normalizeArtifactList(wire);
  }

  /**
   * Fetch one artifact's content (markdown/text).
   *
   * Accepts either a `text/markdown` body or a JSON envelope with `content`.
   */
  async getTaskArtifact(taskId: string, artifactId: string): Promise<TaskArtifactContent> {
    const path = this.artifactPath(taskId, artifactId);
    const response = await this.fetch(path);
    if (!response.ok) {
      throw new CoreError(
        await serverErrorMessage(response, `${path} failed (${response.status})`),
        response.status,
      );
    }

    const rawType = response.headers.get('content-type') ?? 'text/markdown';
    const mimeType = rawType.split(';')[0].trim() || 'text/markdown';
    if (mimeType.includes('application/json')) {
      const raw = (await response.json()) as Record<string, unknown>;
      // Accept either the artifact row directly or `{artifact: {...}}`.
      const body = isRecord(raw.artifact) ? raw.artifact : raw;
      return {
        id: typeof body.id === 'string' ? body.id : artifactId,
        name: typeof body.name === 'string' ? body.name : 'artifact',
        mimeType:
          typeof body.mime_type === 'string' ? body.mime_type : mimeType,
        content: typeof body.content === 'string' ? body.content : '',
      };
    }

    const disposition = response.headers.get('content-disposition') ?? '';
    const filename = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(disposition)?.[1];
    let name = artifactId;
    if (filename) {
      try {
        name = decodeURIComponent(filename);
      } catch {
        name = filename;
      }
    }
    return { id: artifactId, name, mimeType, content: await response.text() };
  }

  /** Absolute (or same-origin) download URL for one artifact. */
  artifactUrl(taskId: string, artifactId: string): string {
    return `${this.baseUrl}${this.artifactPath(taskId, artifactId)}`;
  }

  /** Cancel a queued or running task; the core reports whether it took effect. */
  async cancelTask(
    taskId: string,
  ): Promise<{ id: string; status: string; success: boolean }> {
    return this.requestJson<{ id: string; status: string; success: boolean }>(
      `/v1/tasks/${encodeURIComponent(taskId)}/cancel`,
      { method: 'POST' },
    );
  }

  private artifactPath(taskId: string, artifactId: string): string {
    return `/v1/tasks/${encodeURIComponent(taskId)}/artifacts/${encodeURIComponent(artifactId)}`;
  }

  /** List stored visual DAG workflow definitions. */
  async listDagWorkflows(): Promise<DagWorkflowDefinition[]> {
    return this.requestJson<DagWorkflowDefinition[]>('/v1/workflows/dag');
  }

  /** Create a visual DAG workflow definition (validated server-side). */
  async createDagWorkflow(input: {
    name: string;
    description?: string;
    nodes: WorkflowNode[];
    edges: WorkflowEdge[];
  }): Promise<DagWorkflowDefinition> {
    return this.requestJson<DagWorkflowDefinition>('/v1/workflows/dag', {
      method: 'POST',
      body: JSON.stringify(input),
    });
  }

  /** Execute a stored DAG definition as a background task. */
  async executeDagWorkflow(id: string): Promise<TaskRun> {
    return this.requestJson<TaskRun>(
      `/v1/workflows/dag/${encodeURIComponent(id)}/execute`,
      { method: 'POST' }
    );
  }

  /** Fetch the live swarm coordinator concurrency and active subagent rows. */
  async getSwarmStatus(): Promise<SwarmStatus> {
    const wire = await this.requestJson<WireSwarmStatus>('/v1/swarms/status');
    const host = wire.host_concurrency ?? {};
    return {
      max_concurrency: host.max_concurrency ?? 0,
      active_slots: host.active_subagents ?? 0,
      available_slots: host.available_slots ?? 0,
      subagents: (wire.active_instances ?? []).map((instance) => ({
        role: instance.role ?? 'unknown',
        status: instance.status ?? 'unknown',
        ...(instance.task_id ? { task_id: instance.task_id } : {}),
      })),
    };
  }

  /**
   * Subscribe to task progress events (`GET /v1/tasks/{id}/stream`).
   * Returns an unsubscribe function that aborts the stream.
   */
  subscribeTask(taskId: string, onEvent: (event: unknown) => void): () => void {
    const controller = new AbortController();
    const headers: Record<string, string> = { 'Content-Type': 'application/json' };
    if (typeof window !== 'undefined') {
      const token = localStorage.getItem('potaeto_device_token');
      if (token) headers['Authorization'] = `Bearer ${token}`;
    }

    void (async () => {
      try {
        const response = await fetch(
          `${this.baseUrl}/v1/tasks/${encodeURIComponent(taskId)}/stream`,
          { headers, credentials: 'include', signal: controller.signal }
        );
        if (!response.ok || !response.body) return;

        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        try {
          while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true });
            let sep: number;
            while ((sep = buffer.indexOf('\n\n')) >= 0) {
              const frame = buffer.slice(0, sep);
              buffer = buffer.slice(sep + 2);
              const event = parseSseFrame(frame);
              if (event) onEvent({ ...event.data, type: event.type });
            }
          }
        } finally {
          reader.releaseLock();
        }
      } catch {
        // Aborted or network failure: the caller keeps the last known status.
      }
    })();

    return () => controller.abort();
  }

  /** Trigger an executive workflow pipeline. */
  async executeWorkflow(
    workflow: string,
    payload: Record<string, unknown> = {},
    signal?: AbortSignal,
  ): Promise<WorkflowExecutionResponse> {
    return this.requestJson<WorkflowExecutionResponse>(`/v1/workflows/${workflow}`, {
      method: 'POST',
      body: JSON.stringify(payload),
      ...(signal ? { signal } : {}),
    });
  }

  /** Pull the change log after the device cursor. */
  async sync(afterSeq = 0): Promise<SyncResponse> {
    const wire = await this.requestJson<WireSyncResponse>(`/v1/sync?after_seq=${afterSeq}`);
    return {
      changes: wire.changes.map((c) => ({
        seq: c.seq,
        entityType: c.entity_type,
        entityId: c.entity_id,
        operation: c.operation,
        payload: c.payload,
        serverCreatedAt: c.server_created_at,
      })),
      nextSeq: wire.next_seq,
      hasMore: wire.has_more,
    };
  }

  /** Push idempotent client writes; returns one result per operation. */
  async push(operations: PushOperation[]): Promise<PushResult[]> {
    const wire = await this.requestJson<WirePushResponse>('/v1/sync/push', {
      method: 'POST',
      body: JSON.stringify({
        operations: operations.map((op) => ({
          idempotency_key: op.idempotencyKey,
          entity_type: op.entityType,
          entity_id: op.entityId,
          base_rev: op.baseRev,
          payload: op.payload,
        })),
      }),
    });
    return wire.results.map((r) => ({
      idempotencyKey: r.idempotency_key,
      status: r.status,
      rev: r.rev,
      seq: r.seq,
      error: r.error,
    }));
  }

  /** Stream one turn as parsed SSE `AgentEvent`s. */
  async *chatStream(input: ChatStreamInput): AsyncIterable<AgentEvent> {
    const headers: Record<string, string> = { 'Content-Type': 'application/json' };
    if (typeof window !== 'undefined') {
      const token = localStorage.getItem('potaeto_device_token');
      if (token) {
        headers['Authorization'] = `Bearer ${token}`;
      }
    }
    const response = await fetch(`${this.baseUrl}/v1/chat/stream`, {
      method: 'POST',
      headers,
      credentials: 'include',
      body: JSON.stringify({
        conversation_id: input.conversationId,
        message: input.message,
        client_message_id: input.clientMessageId,
        voice_mode: input.voiceMode ?? false,
      }),
    });
    if (!response.ok) {
      throw new CoreError(`chat stream failed (${response.status})`, response.status);
    }
    if (!response.body) {
      throw new CoreError('chat stream returned no body', response.status);
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let sep: number;
        while ((sep = buffer.indexOf('\n\n')) >= 0) {
          const frame = buffer.slice(0, sep);
          buffer = buffer.slice(sep + 2);
          const event = parseSseFrame(frame);
          if (event) yield event;
        }
      }
      if (buffer.trim()) {
        const event = parseSseFrame(buffer);
        if (event) yield event;
      }
    } finally {
      reader.releaseLock();
    }
  }

  private async request(path: string, init?: RequestInit): Promise<Response> {
    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      ...((init?.headers as Record<string, string>) ?? {}),
    };
    if (typeof window !== 'undefined') {
      const token = localStorage.getItem('potaeto_device_token');
      if (token && !headers['Authorization']) {
        headers['Authorization'] = `Bearer ${token}`;
      }
    }
    return fetch(`${this.baseUrl}${path}`, {
      ...init,
      credentials: 'include',
      headers,
    });
  }

  /**
   * Authenticated multipart request.
   *
   * Content-Type is deliberately omitted: the browser sets it with the
   * generated boundary, and overriding it with `application/json` would make
   * the core parse the body as JSON and fail.
   */
  private async requestForm<T>(path: string, form: FormData): Promise<T> {
    const headers: Record<string, string> = {};
    if (typeof window !== 'undefined') {
      const token = localStorage.getItem('potaeto_device_token');
      if (token) headers['Authorization'] = `Bearer ${token}`;
    }
    const response = await fetch(`${this.baseUrl}${path}`, {
      method: 'POST',
      body: form,
      credentials: 'include',
      headers,
    });
    if (!response.ok) {
      throw new CoreError(
        await serverErrorMessage(response, `${path} failed (${response.status})`),
        response.status,
      );
    }
    return (await response.json()) as T;
  }

  private async requestJson<T>(path: string, init?: RequestInit): Promise<T> {
    const response = await this.request(path, init);
    if (!response.ok) {
      throw new CoreError(
        await serverErrorMessage(response, `${path} failed (${response.status})`),
        response.status,
      );
    }
    return (await response.json()) as T;
  }

  private async requestVoid(path: string, init?: RequestInit): Promise<void> {
    const response = await this.request(path, init);
    if (!response.ok) {
      throw new CoreError(
        await serverErrorMessage(response, `${path} failed (${response.status})`),
        response.status,
      );
    }
  }
}

/** Prefer the core's 422/4xx `detail` over a generic status message. */
async function serverErrorMessage(response: Response, fallback: string): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === 'string' && body.detail.trim()) {
      return body.detail;
    }
    if (Array.isArray(body.detail)) {
      const messages = body.detail
        .map((item) => {
          if (typeof item === 'string') return item;
          const msg = (item as { msg?: unknown })?.msg;
          return typeof msg === 'string' ? msg : null;
        })
        .filter((message): message is string => Boolean(message));
      if (messages.length > 0) return messages.join('; ');
    }
  } catch {
    // Not JSON (or already consumed): keep the status-based fallback.
  }
  return fallback;
}

/** Parse one SSE frame (`event: <name>` + one or more `data:` lines). */
function parseSseFrame(frame: string): AgentEvent | null {
  let type = 'message';
  const dataLines: string[] = [];
  for (const raw of frame.split('\n')) {
    const line = raw.endsWith('\r') ? raw.slice(0, -1) : raw;
    if (line.startsWith('event:')) {
      type = line.slice('event:'.length).trim();
    } else if (line.startsWith('data:')) {
      dataLines.push(line.slice('data:'.length).replace(/^ /, ''));
    }
  }
  if (dataLines.length === 0) return null;

  const text = dataLines.join('\n');
  let data: Record<string, unknown>;
  try {
    data = JSON.parse(text) as Record<string, unknown>;
  } catch {
    data = { raw: text };
  }
  return { type: type as AgentEvent['type'], data };
}
