/**
 * Typed Papers API client.
 *
 * Mirrors the Journal/Polestar API conventions: the base URL comes from
 * `resolveCoreBaseUrl()`, every request sends `credentials: 'include'`, and
 * the paired-device bearer from `localStorage['potaeto_device_token']` is
 * attached when present. Wire rows are snake_case and normalize here into the
 * camelCase shapes in `./types`.
 *
 * Upload goes through `requestForm`, which deliberately omits Content-Type so
 * the browser sets the multipart boundary.
 */

import { resolveCoreBaseUrl } from '@/lib/core/config';
import {
  ARTIFACT_SIZE_WARN_BYTES,
  CERTAINTY_OPTIONS,
  DEFAULT_MAX_PDF_BYTES,
  DEPTH_TIER_OPTIONS,
  DEPTH_TIERS,
  PAPER_GOALS,
  PAPER_GOAL_OPTIONS,
  PAPER_STATUSES,
  type AnchorDomainSeed,
  type CalibrationAnswer,
  type CalibrationAnswerResult,
  type CalibrationDagNode,
  type CalibrationStart,
  type CalibrationStep,
  type CalibrationStepKind,
  type CalibrationVector,
  type Certainty,
  type CreateExplainerResult,
  type DepthTier,
  type ExplainSelectionInput,
  type ExplainSelectionResult,
  type ExplainerDownload,
  type ExplainerDownloadToken,
  type ExplainerInfo,
  type ExplainerViewToken,
  type MasteredSummary,
  type PaperCaps,
  type PaperDetail,
  type PaperEquation,
  type PaperEventInput,
  type PaperFigure,
  type PaperGoal,
  type PaperInsightInput,
  type PaperInsightItem,
  type PaperInsightResult,
  type PaperMetadata,
  type PaperPrerequisite,
  type PaperQA,
  type PaperSearchHit,
  type PaperStatus,
  type PaperStructural,
  type PaperSummary,
  type PaperTable,
  type PapersConfig,
  type QuickOverrideTier,
  type SkippedConcept,
} from './types';

type Wire = Record<string, unknown>;

/**
 * Error thrown for non-2xx Papers responses. Carries the HTTP status and the
 * clearest message the server supplied (`detail`, validation array, or
 * `{error: {message}}`).
 */
export class PapersApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = 'PapersApiError';
  }
}

function isRecord(value: unknown): value is Wire {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function wire(value: unknown): Wire {
  return isRecord(value) ? value : {};
}

function pick(row: Wire, ...keys: string[]): unknown {
  for (const key of keys) {
    const value = row[key];
    if (value !== undefined && value !== null) return value;
  }
  return undefined;
}

function str(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value : null;
}

function text(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback;
}

function num(value: unknown, fallback = 0): number {
  const parsed = typeof value === 'string' ? Number(value) : value;
  return typeof parsed === 'number' && Number.isFinite(parsed) ? parsed : fallback;
}

function integer(value: unknown, fallback = 0): number {
  return Math.trunc(num(value, fallback));
}

function optionalNumber(value: unknown): number | null {
  if (value === undefined || value === null || value === '') return null;
  const parsed = typeof value === 'string' ? Number(value) : value;
  return typeof parsed === 'number' && Number.isFinite(parsed) ? parsed : null;
}

function bool(value: unknown, fallback = false): boolean {
  if (typeof value === 'boolean') return value;
  if (typeof value === 'number') return value !== 0;
  if (typeof value === 'string') {
    const lowered = value.trim().toLowerCase();
    if (lowered === 'true' || lowered === '1') return true;
    if (lowered === 'false' || lowered === '0' || lowered === '') return false;
  }
  return fallback;
}

function oneOf<T extends string>(value: unknown, choices: readonly T[], fallback: T): T {
  return typeof value === 'string' && (choices as readonly string[]).includes(value)
    ? (value as T)
    : fallback;
}

function stringList(value: unknown): string[] {
  if (typeof value === 'string') return value.trim() ? [value.trim()] : [];
  if (!Array.isArray(value)) return [];
  const out: string[] = [];
  for (const item of value) {
    if (typeof item === 'string' && item.trim()) out.push(item.trim());
  }
  return out;
}

function textList(value: unknown): string[] {
  if (typeof value === 'string') return value.trim() ? [value.trim()] : [];
  if (!Array.isArray(value)) return [];
  const out: string[] = [];
  for (const item of value) {
    if (typeof item === 'string' && item.trim()) {
      out.push(item.trim());
    } else if (isRecord(item)) {
      const label = str(pick(item, 'text', 'title', 'label', 'name', 'description', 'message'));
      if (label) out.push(label);
    }
  }
  return out;
}

function parseAuthors(value: unknown): string[] {
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!trimmed) return [];
    return trimmed
      .split(/\s*;\s*/)
      .map((part) => part.trim())
      .filter(Boolean);
  }
  if (!Array.isArray(value)) return [];
  const out: string[] = [];
  for (const item of value) {
    if (typeof item === 'string' && item.trim()) {
      out.push(item.trim());
    } else if (isRecord(item)) {
      const name = str(pick(item, 'name', 'full_name', 'fullName', 'display_name'));
      if (name) out.push(name);
    }
  }
  return out;
}

function rowsOf(value: unknown, ...keys: string[]): unknown[] {
  if (Array.isArray(value)) return value;
  if (isRecord(value)) {
    for (const key of keys) {
      if (Array.isArray(value[key])) return value[key] as unknown[];
    }
  }
  return [];
}

function slugifyDomain(value: string): string {
  return value
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '');
}

function humanizeDomain(value: string): string {
  return value
    .trim()
    .replace(/[_-]+/g, ' ')
    .replace(/\s+/g, ' ')
    .replace(/^\w/, (char) => char.toUpperCase());
}

function clampProgress(value: unknown): number {
  const parsed = num(value, 0);
  // The core stores progress as a 0..1 fraction; older fixtures may send 0..100.
  const pct = parsed > 0 && parsed <= 1 ? parsed * 100 : parsed;
  return Math.max(0, Math.min(100, pct));
}

// ---------------------------------------------------------------------------
// Normalizers
// ---------------------------------------------------------------------------

export function normalizePaperSummary(raw: unknown): PaperSummary {
  const row = wire(raw);
  const id = str(pick(row, 'id', 'paper_id', 'paperId')) ?? '';
  const explainerId = str(pick(row, 'explainer_id', 'explainerId'));
  const status = oneOf<PaperStatus>(pick(row, 'status'), PAPER_STATUSES, 'queued');
  const warnings = pick(row, 'warnings') !== undefined ? textList(pick(row, 'warnings')) : undefined;
  const qualityTier = str(pick(row, 'quality_tier', 'qualityTier'));
  const sourceFormat = str(pick(row, 'source_format', 'sourceFormat'));
  const lastFailedStage = str(pick(row, 'last_failed_stage', 'lastFailedStage'));
  return {
    id,
    title: text(pick(row, 'title'), ''),
    authors: parseAuthors(pick(row, 'authors')),
    status,
    stage: text(pick(row, 'stage'), ''),
    progress: clampProgress(pick(row, 'progress')),
    message: text(pick(row, 'message'), ''),
    error: str(pick(row, 'error')),
    sourceKind: text(pick(row, 'source_kind', 'sourceKind'), ''),
    sourceRef: text(pick(row, 'source_ref', 'sourceRef'), ''),
    createdAt: text(pick(row, 'created_at', 'createdAt'), ''),
    updatedAt: text(pick(row, 'updated_at', 'updatedAt'), ''),
    explainerId,
    explainerReady: bool(pick(row, 'explainer_ready', 'explainerReady'), Boolean(explainerId)),
    ...(warnings && warnings.length > 0 ? { warnings } : {}),
    ...(qualityTier ? { qualityTier } : {}),
    ...(sourceFormat ? { sourceFormat } : {}),
    ...(lastFailedStage ? { lastFailedStage } : {}),
  };
}

export function normalizeAnchorDomainSeeds(value: unknown): AnchorDomainSeed[] {
  const rows = Array.isArray(value)
    ? value
    : isRecord(value) && Array.isArray(value.seeds)
      ? value.seeds
      : [];
  const out: AnchorDomainSeed[] = [];
  const seen = new Set<string>();
  for (const item of rows) {
    let seed: AnchorDomainSeed | null = null;
    if (typeof item === 'string' && item.trim()) {
      const domain = slugifyDomain(item) || item.trim();
      seed = {
        domain,
        label: humanizeDomain(item),
        weight: null,
        source: 'unknown',
      };
    } else if (isRecord(item)) {
      const rawDomain = str(pick(item, 'domain', 'id', 'name', 'label'));
      if (!rawDomain) continue;
      const domain = slugifyDomain(rawDomain) || rawDomain;
      const source = str(pick(item, 'source', 'origin', 'from')) ?? 'unknown';
      seed = {
        domain,
        label: str(pick(item, 'label', 'title', 'display')) ?? humanizeDomain(rawDomain),
        weight: optionalNumber(item.weight),
        source,
      };
    }
    if (!seed || seen.has(seed.domain)) continue;
    seen.add(seed.domain);
    out.push(seed);
  }
  return out;
}

function normalizeSkippedConcepts(value: unknown): SkippedConcept[] {
  let rows: unknown[] = [];
  if (Array.isArray(value)) {
    rows = value;
  } else if (isRecord(value)) {
    for (const key of ['skipped', 'concepts', 'mastered', 'items']) {
      if (Array.isArray(value[key])) {
        rows = value[key] as unknown[];
        break;
      }
    }
  }
  const out: SkippedConcept[] = [];
  for (const item of rows) {
    if (typeof item === 'string' && item.trim()) {
      out.push({
        conceptId: item.trim(),
        title: humanizeDomain(item),
        reason: 'mastered',
        stage: null,
        retrievability: null,
      });
    } else if (isRecord(item)) {
      const conceptId =
        str(pick(item, 'concept_id', 'conceptId', 'id', 'concept')) ?? '';
      const title =
        str(pick(item, 'title', 'name', 'label')) ?? (conceptId ? humanizeDomain(conceptId) : '');
      if (!conceptId && !title) continue;
      const stage = str(pick(item, 'stage', 'mastery_stage', 'masteryStage'));
      const retrievability = optionalNumber(
        pick(item, 'retrievability', 'recall', 'retrievability_r'),
      );
      const rawReason = str(pick(item, 'reason', 'skip_reason', 'skipReason'));
      const reason =
        rawReason ??
        (stage || retrievability !== null
          ? `Mastered${stage ? ` · stage ${humanizeDomain(stage)}` : ''}${
              retrievability !== null ? ` · retrievability ${Math.round(retrievability * 100)}%` : ''
            }`
          : 'Already mastered');
      out.push({
        conceptId: conceptId || slugifyDomain(title),
        title: title || conceptId,
        reason,
        stage,
        retrievability,
      });
    }
  }
  return out;
}

function normalizeMasteredSummary(value: unknown): MasteredSummary | null {
  if (value === undefined || value === null) return null;
  if (typeof value === 'string') {
    const trimmed = value.trim();
    if (!trimmed) return null;
    return {
      skipped: [],
      probed: [],
      total: null,
      masteredCount: null,
      summary: trimmed,
    };
  }
  if (Array.isArray(value)) {
    const skipped = normalizeSkippedConcepts(value);
    if (skipped.length === 0) return null;
    return {
      skipped,
      probed: [],
      total: skipped.length,
      masteredCount: skipped.length,
      summary: null,
    };
  }
  if (!isRecord(value)) return null;
  const detailed = normalizeSkippedConcepts(pick(value, 'concepts', 'mastered', 'items'));
  const skippedFromDenoms = normalizeSkippedConcepts(
    pick(value, 'skipped', 'skipped_concepts', 'skippedConcepts', 'auto_skipped'),
  );
  const skipped = detailed.length > 0 ? detailed : skippedFromDenoms;
  const probed = normalizeSkippedConcepts(pick(value, 'probed', 'probes', 'active', 'probing'));
  const total = optionalNumber(pick(value, 'total', 'total_concepts', 'totalConcepts'));
  const masteredCount = optionalNumber(
    pick(value, 'mastered_count', 'masteredCount', 'count', 'skipped_count'),
  );
  const summary = str(pick(value, 'summary', 'text', 'note', 'message'));
  if (skipped.length === 0 && probed.length === 0 && total === null && !summary) return null;
  return {
    skipped,
    probed,
    total: total === null ? null : Math.trunc(total),
    masteredCount: masteredCount === null ? null : Math.trunc(masteredCount),
    summary,
  };
}

function normalizeQuickOverrideTiers(value: unknown): QuickOverrideTier[] {
  const rows = Array.isArray(value)
    ? value
    : isRecord(value) && Array.isArray(value.tiers)
      ? value.tiers
      : [];
  const byId = new Map<DepthTier, QuickOverrideTier>();
  for (const item of rows) {
    let id: DepthTier | null = null;
    let label: string | null = null;
    let description: string | null = null;
    if (typeof item === 'string') {
      id = oneOf<DepthTier>(item, DEPTH_TIERS, 'first_principles');
      if (item !== id) id = null;
    } else if (isRecord(item)) {
      const rawId = str(pick(item, 'id', 'tier', 'value', 'depth_tier', 'depthTier'));
      if (rawId) {
        const candidate = oneOf<DepthTier>(rawId, DEPTH_TIERS, rawId as DepthTier);
        if ((DEPTH_TIERS as readonly string[]).includes(candidate)) id = candidate;
      }
      label = str(pick(item, 'label', 'title', 'name'));
      description = str(pick(item, 'description', 'hint', 'summary'));
    }
    if (!id) continue;
    const fallback = DEPTH_TIER_OPTIONS.find((option) => option.value === id);
    byId.set(id, {
      id,
      label: label ?? fallback?.label ?? formatTierFallback(id),
      description: description ?? fallback?.description ?? '',
    });
  }
  return DEPTH_TIER_OPTIONS.map((option) => {
    const custom = byId.get(option.value);
    return (
      custom ?? {
        id: option.value,
        label: option.label,
        description: option.description,
      }
    );
  });
}

function formatTierFallback(id: DepthTier): string {
  return DEPTH_TIER_OPTIONS.find((option) => option.value === id)?.label ?? id;
}

function normalizeStepOptions(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  const out: string[] = [];
  for (const item of value) {
    if (typeof item === 'string' && item.trim()) {
      out.push(item);
    } else if (isRecord(item)) {
      const label = str(pick(item, 'text', 'label', 'option', 'value', 'title'));
      if (label) out.push(label);
    }
  }
  return out;
}

function normalizeStepKind(value: unknown): CalibrationStepKind | null {
  if (typeof value !== 'string') return null;
  const normalized = value.trim().toLowerCase().replace(/[-\s]+/g, '_');
  if (normalized === 'goal' || normalized === 'goal_depth' || normalized === 'depth_goal') {
    return 'goal';
  }
  if (
    normalized === 'anchor_domains' ||
    normalized === 'anchors' ||
    normalized === 'anchor_domain' ||
    normalized === 'domains'
  ) {
    return 'anchor_domains';
  }
  if (normalized === 'probe' || normalized === 'split_probe') return 'probe';
  if (normalized === 'counterfactual' || normalized === 'perturbation' || normalized === 'counter_factual') {
    return 'counterfactual';
  }
  if (
    normalized === 'feynman' ||
    normalized === 'feynman_check' ||
    normalized === 'feynman_sanity_check'
  ) {
    return 'feynman';
  }
  return null;
}

export function normalizeCalibrationStep(raw: unknown): CalibrationStep | null {
  const row = wire(raw);
  if (Object.keys(row).length === 0) return null;
  const options = normalizeStepOptions(pick(row, 'options', 'choices', 'answers'));
  const kind =
    normalizeStepKind(pick(row, 'kind', 'step_kind', 'stepKind', 'type', 'step_type')) ??
    (options.length > 0 ? 'probe' : 'feynman');
  // The core numbers steps from 1 (`len(history) + 1`).
  const index = Math.max(
    1,
    integer(pick(row, 'index', 'step_index', 'stepIndex', 'position'), 1),
  );
  const id =
    str(pick(row, 'id', 'step_id', 'stepId', 'key')) ?? `step-${index}`;
  const conceptTitle = str(
    pick(row, 'concept_title', 'concept_name', 'conceptTitle', 'conceptName', 'concept'),
  );
  const title = str(pick(row, 'title', 'name')) ?? conceptTitle;
  const suggestedRaw = pick(row, 'suggested_domains', 'suggestedDomains', 'domain_suggestions');
  const suggestedSeeds = normalizeAnchorDomainSeeds(suggestedRaw);
  const anchorSeeds = normalizeAnchorDomainSeeds(
    pick(row, 'anchor_domain_seeds', 'anchorDomainSeeds', 'seeds'),
  );
  const seeds = suggestedSeeds.length > 0 ? suggestedSeeds : anchorSeeds;
  const suggestedDomains = Array.isArray(suggestedRaw)
    ? suggestedRaw
        .map((item) =>
          typeof item === 'string'
            ? item.trim()
            : isRecord(item)
              ? (str(pick(item, 'domain', 'name', 'label')) ?? '')
              : '',
        )
        .filter(Boolean)
    : stringList(suggestedRaw);
  const prompt = str(pick(row, 'prompt', 'instruction', 'question', 'text'));
  const scenario = str(pick(row, 'scenario', 'situation', 'context'));
  return {
    id,
    kind,
    index,
    maxSteps: optionalNumber(pick(row, 'max_steps', 'maxSteps')),
    estimatedTotal: optionalNumber(pick(row, 'estimated_total', 'estimatedTotal')),
    title,
    prompt,
    anchorDomainSeeds: seeds,
    suggestedDomains,
    conceptId: str(pick(row, 'concept_id', 'conceptId', 'concept')) ?? null,
    conceptTitle,
    conceptDescription: str(
      pick(row, 'concept_description', 'conceptDescription', 'description'),
    ),
    scenario,
    question: str(pick(row, 'question')) ?? str(pick(row, 'prompt', 'instruction')),
    options,
    counterfactual:
      bool(pick(row, 'counterfactual', 'is_counterfactual', 'isCounterfactual'), false) ||
      kind === 'counterfactual',
    hint: str(pick(row, 'hint', 'help', 'confidence_hint', 'certainty_hint')),
    minLength: optionalNumber(pick(row, 'min_length', 'minLength', 'minimum_length')),
  };
}

export function normalizeDag(value: unknown): CalibrationDagNode[] {
  const rows = rowsOf(value, 'nodes', 'concepts', 'dag', 'prerequisites');
  const out: CalibrationDagNode[] = [];
  for (const item of rows) {
    if (!isRecord(item)) continue;
    const conceptId = str(pick(item, 'concept_id', 'conceptId', 'id', 'node_id', 'nodeId'));
    const title = str(pick(item, 'title', 'name', 'label', 'concept')) ?? conceptId;
    if (!conceptId && !title) continue;
    const parentsRaw = pick(item, 'parents', 'prerequisites', 'deps', 'depends_on');
    const parents = Array.isArray(parentsRaw)
      ? parentsRaw
          .map((parent) =>
            typeof parent === 'string'
              ? parent
              : isRecord(parent)
                ? (str(pick(parent, 'concept_id', 'conceptId', 'id')) ?? null)
                : null,
          )
          .filter((parent): parent is string => Boolean(parent))
      : [];
    out.push({
      conceptId: conceptId ?? slugifyDomain(title ?? ''),
      title: title ?? conceptId ?? '',
      parents,
      mastered: bool(pick(item, 'mastered', 'is_mastered'), false),
      skipped: bool(pick(item, 'skipped', 'auto_skipped'), false),
      probed: bool(pick(item, 'probed', 'is_probed'), false),
      raw: item,
    });
  }
  return out;
}

export function normalizeCalibrationStart(raw: unknown): CalibrationStart {
  const row = wire(raw);
  const step = normalizeCalibrationStep(pick(row, 'step', 'next_step', 'nextStep'));
  const calibrationId =
    str(pick(row, 'calibration_id', 'calibrationId', 'id')) ?? '';
  const estimatedTotal =
    integer(pick(row, 'estimated_total', 'estimatedTotal', 'total_steps'), 0) ||
    step?.estimatedTotal ||
    0;
  const maxSteps =
    integer(pick(row, 'max_steps', 'maxSteps'), 0) || step?.maxSteps || estimatedTotal || 6;
  const masteredSummary = normalizeMasteredSummary(
    pick(row, 'mastered_summary', 'masteredSummary'),
  );
  let skippedConcepts = masteredSummary?.skipped ?? [];
  if (skippedConcepts.length === 0) {
    skippedConcepts = normalizeSkippedConcepts(
      pick(row, 'skipped_concepts', 'skippedConcepts', 'auto_skipped'),
    );
  }
  const suggestedTop = normalizeAnchorDomainSeeds(
    pick(row, 'suggested_domains', 'suggestedDomains'),
  );
  const seedsFromTop = normalizeAnchorDomainSeeds(
    pick(row, 'anchor_domain_seeds', 'anchorDomainSeeds', 'seeds'),
  );
  const seeds =
    suggestedTop.length > 0
      ? suggestedTop
      : seedsFromTop.length > 0
        ? seedsFromTop
        : (step?.anchorDomainSeeds ?? []);
  return {
    calibrationId,
    step,
    estimatedTotal: estimatedTotal || maxSteps,
    maxSteps,
    skippedConcepts,
    masteredSummary,
    anchorDomainSeeds: seeds,
    quickOverrideTiers: normalizeQuickOverrideTiers(
      pick(row, 'quick_override_tiers', 'quickOverrideTiers', 'tiers'),
    ),
    includeJournal: bool(pick(row, 'include_journal', 'includeJournal'), false),
    dag: normalizeDag(pick(row, 'dag', 'prerequisite_dag', 'prerequisiteDag')),
  };
}

export function normalizeCalibrationVector(raw: unknown): CalibrationVector | null {
  if (!isRecord(raw)) return null;
  const dagMasteryRaw = pick(raw, 'dag_mastery', 'dagMastery');
  const dagMastery: Record<string, number> = {};
  if (isRecord(dagMasteryRaw)) {
    for (const [key, value] of Object.entries(dagMasteryRaw)) {
      const parsed = optionalNumber(value);
      if (parsed !== null) dagMastery[key] = parsed;
    }
  }
  const goal = oneOf<PaperGoal>(pick(raw, 'goal'), PAPER_GOALS, 'overview');
  const depthTier = oneOf<DepthTier>(pick(raw, 'depth_tier', 'depthTier'), DEPTH_TIERS, 'first_principles');
  return {
    goal,
    depthTier,
    anchorDomains: stringList(pick(raw, 'anchor_domains', 'anchorDomains')),
    dagMastery,
    skipConcepts: stringList(pick(raw, 'skip_concepts', 'skipConcepts')),
    ioedFlags: textList(pick(raw, 'ioed_flags', 'ioedFlags', 'ioed')),
    misconceptions: textList(pick(raw, 'misconceptions', 'misconception_notes')),
    quickOverride: bool(pick(raw, 'quick_override', 'quickOverride'), false),
    calibratedAt: str(pick(raw, 'calibrated_at', 'calibratedAt')),
  };
}

function summaryText(value: unknown): string | null {
  if (value === undefined || value === null) return null;
  if (typeof value === 'string') return value.trim() ? value.trim() : null;
  if (Array.isArray(value)) {
    const parts = value.filter(
      (item): item is string => typeof item === 'string' && item.trim().length > 0,
    );
    return parts.length > 0 ? parts.join(' ') : null;
  }
  if (isRecord(value)) {
    return (
      str(pick(value, 'summary', 'text', 'message', 'note')) ??
      str(pick(value, 'headline', 'title')) ??
      null
    );
  }
  return null;
}

export function normalizeCalibrationAnswerResult(raw: unknown): CalibrationAnswerResult {
  const row = wire(raw);
  const vector = normalizeCalibrationVector(
    pick(row, 'vector', 'calibration_vector', 'calibrationVector'),
  );
  const nextStep = normalizeCalibrationStep(pick(row, 'next_step', 'nextStep', 'step'));
  const done = bool(pick(row, 'done', 'complete', 'completed'), nextStep === null && vector !== null);
  return {
    done,
    nextStep,
    vector,
    summary: summaryText(pick(row, 'summary', 'completion_summary', 'completionSummary')),
  };
}

export function normalizeExplainerInfo(raw: unknown): ExplainerInfo {
  const row = wire(raw);
  const viewUrl = str(pick(row, 'view_url', 'viewUrl'));
  const downloadUrl = str(pick(row, 'download_url', 'downloadUrl'));
  const hasPublicAvailable = pick(row, 'public_available', 'publicAvailable') !== undefined;
  const blueprintSource = str(pick(row, 'blueprint_source', 'blueprintSource'));
  const warnings = pick(row, 'warnings') !== undefined ? textList(pick(row, 'warnings')) : undefined;
  return {
    explainerId: str(pick(row, 'explainer_id', 'explainerId', 'id')) ?? '',
    createdAt: str(pick(row, 'created_at', 'createdAt')),
    qaOk: bool(pick(row, 'qa_ok', 'qaOk', 'ok'), false),
    sizeBytes: integer(pick(row, 'size_bytes', 'sizeBytes'), 0),
    viewUrl,
    viewTokenUrl: str(pick(row, 'view_token_url', 'viewTokenUrl')) ?? viewUrl,
    downloadUrl,
    publicDownloadUrl: str(pick(row, 'public_download_url', 'publicDownloadUrl')) ?? downloadUrl,
    ...(hasPublicAvailable
      ? { publicAvailable: bool(pick(row, 'public_available', 'publicAvailable'), true) }
      : {}),
    ...(blueprintSource ? { blueprintSource } : {}),
    ...(warnings && warnings.length > 0 ? { warnings } : {}),
  };
}

function normalizeMetadata(raw: unknown, paper: PaperSummary): PaperMetadata {
  const row = wire(raw);
  const title = str(pick(row, 'title')) ?? paper.title;
  const authorsRaw = pick(row, 'authors');
  const authors = parseAuthors(authorsRaw);
  return {
    title,
    authors: authors.length > 0 ? authors : paper.authors,
    abstract: text(pick(row, 'abstract'), ''),
    year: (() => {
      const year = optionalNumber(pick(row, 'year', 'publication_year'));
      return year === null ? null : Math.trunc(year);
    })(),
    venue: text(pick(row, 'venue', 'journal', 'conference'), ''),
    doi: str(pick(row, 'doi')),
    arxivId: str(pick(row, 'arxiv_id', 'arxivId')),
    categories: stringList(pick(row, 'categories', 'subjects')),
    raw: row,
  };
}

function normalizeStructural(raw: unknown): PaperStructural {
  if (typeof raw === 'string') {
    return {
      description: raw,
      mechanismSummary: '',
      mechanismTags: [],
      domainTags: [],
      stateVariables: [],
      failureModes: [],
      raw: { description: raw },
    };
  }
  const row = wire(raw);
  return {
    description:
      str(pick(row, 'description', 'structural_description', 'structuralDescription', 'summary', 'overview')) ??
      '',
    mechanismSummary: text(pick(row, 'mechanism_summary', 'mechanismSummary'), ''),
    mechanismTags: stringList(pick(row, 'mechanism_tags', 'mechanismTags')),
    domainTags: stringList(pick(row, 'domain_tags', 'domainTags')),
    stateVariables: textList(pick(row, 'state_variables', 'stateVariables')),
    failureModes: textList(pick(row, 'failure_modes', 'failureModes')),
    raw: row,
  };
}

const MASTERED_STAGES = new Set(['working', 'can_derive', 'can_apply', 'critique']);

function normalizePrerequisites(raw: unknown): PaperPrerequisite[] {
  const rows = rowsOf(raw, 'concepts', 'prerequisites', 'items', 'nodes');
  const out: PaperPrerequisite[] = [];
  for (const item of rows) {
    if (!isRecord(item)) continue;
    const conceptId =
      str(pick(item, 'concept_id', 'conceptId', 'id', 'node_id')) ?? '';
    const title =
      str(pick(item, 'title', 'name', 'label', 'concept')) ??
      (conceptId ? humanizeDomain(conceptId) : '');
    if (!conceptId && !title) continue;
    const masteryRow = isRecord(item.mastery) ? item.mastery : null;
    const stage =
      str(pick(item, 'stage', 'mastery_stage', 'masteryStage')) ??
      (masteryRow ? str(pick(masteryRow, 'stage', 'mastery_stage')) : null);
    const retrievability =
      optionalNumber(pick(item, 'retrievability', 'recall', 'retrievability_r')) ??
      (masteryRow ? optionalNumber(pick(masteryRow, 'retrievability', 'recall')) : null);
    const explicitMastered =
      pick(item, 'mastered', 'is_mastered', 'skipped') ??
      (masteryRow ? pick(masteryRow, 'mastered', 'is_mastered') : undefined);
    const mastered =
      explicitMastered !== undefined
        ? bool(explicitMastered, false)
        : Boolean(stage && MASTERED_STAGES.has(stage)) ||
          (retrievability !== null && retrievability >= 0.85);
    const probeRaw = pick(item, 'probe');
    out.push({
      conceptId: conceptId || slugifyDomain(title),
      title: title || conceptId,
      description:
        str(pick(item, 'description', 'summary', 'why', 'reason')) ?? '',
      mastered,
      stage,
      retrievability,
      probe: isRecord(probeRaw) ? probeRaw : null,
      raw: item,
    });
  }
  return out;
}

function normalizeFigures(raw: unknown): PaperFigure[] {
  const rows = rowsOf(raw, 'figures', 'items');
  const out: PaperFigure[] = [];
  rows.forEach((item, index) => {
    if (!isRecord(item)) return;
    const id = str(pick(item, 'id', 'figure_id', 'figureId')) ?? `fig-${index + 1}`;
    const analysisRaw = pick(item, 'analysis', 'figure_analysis', 'figureAnalysis');
    out.push({
      id,
      label: str(pick(item, 'label', 'figure_label', 'number', 'title')) ?? `Figure ${index + 1}`,
      caption: text(pick(item, 'caption'), ''),
      imageUrl: str(pick(item, 'image_url', 'imageUrl', 'image', 'crop_url')),
      page: (() => {
        const page = optionalNumber(pick(item, 'page', 'page_number', 'pageNumber'));
        return page === null ? null : Math.trunc(page);
      })(),
      analysis: isRecord(analysisRaw) || typeof analysisRaw === 'string' ? analysisRaw : null,
    });
  });
  return out;
}

function normalizeTables(raw: unknown): PaperTable[] {
  const rows = rowsOf(raw, 'tables', 'items');
  const out: PaperTable[] = [];
  rows.forEach((item, index) => {
    if (!isRecord(item)) return;
    out.push({
      id: str(pick(item, 'id', 'table_id', 'tableId')) ?? `table-${index + 1}`,
      label: str(pick(item, 'label', 'table_label', 'number', 'title')) ?? `Table ${index + 1}`,
      caption: text(pick(item, 'caption'), ''),
      html: text(pick(item, 'html', 'table_html', 'tableHtml', 'html_table'), ''),
      page: (() => {
        const page = optionalNumber(pick(item, 'page', 'page_number', 'pageNumber'));
        return page === null ? null : Math.trunc(page);
      })(),
    });
  });
  return out;
}

function normalizeEquations(raw: unknown): PaperEquation[] {
  const rows = rowsOf(raw, 'equations', 'items');
  const out: PaperEquation[] = [];
  rows.forEach((item, index) => {
    if (!isRecord(item)) return;
    out.push({
      id: str(pick(item, 'id', 'equation_id', 'equationId')) ?? `eq-${index + 1}`,
      label: str(pick(item, 'label', 'equation_label', 'number', 'tag')) ?? `Equation ${index + 1}`,
      rawLatex: text(pick(item, 'raw_latex', 'rawLatex', 'latex', 'tex'), ''),
      context: text(pick(item, 'context', 'surrounding_text', 'description'), ''),
      page: (() => {
        const page = optionalNumber(pick(item, 'page', 'page_number', 'pageNumber'));
        return page === null ? null : Math.trunc(page);
      })(),
    });
  });
  return out;
}

function normalizeQA(raw: unknown): PaperQA | null {
  if (!isRecord(raw)) return null;
  return {
    ok: bool(pick(raw, 'ok', 'passed'), false),
    errors: textList(pick(raw, 'errors', 'error')),
    warnings: textList(pick(raw, 'warnings', 'warning')),
    checks: pick(raw, 'checks'),
    generatedAt: str(pick(raw, 'generated_at', 'generatedAt')),
  };
}

export function normalizePaperDetail(raw: unknown): PaperDetail {
  const body = wire(raw);
  const paperRaw = isRecord(body.paper) ? body.paper : body;
  const paper = normalizePaperSummary(paperRaw);
  const calibrationRow = wire(pick(body, 'calibration'));
  const vector = normalizeCalibrationVector(pick(calibrationRow, 'vector', 'calibration_vector'));
  const hasIncludeJournal = pick(calibrationRow, 'include_journal', 'includeJournal') !== undefined;
  const calibration = {
    available: bool(pick(calibrationRow, 'available', 'has_vector', 'ready'), Boolean(vector)),
    vector,
    ...(hasIncludeJournal
      ? { includeJournal: bool(pick(calibrationRow, 'include_journal', 'includeJournal'), false) }
      : {}),
  };
  const topWarnings = pick(body, 'warnings') !== undefined ? textList(pick(body, 'warnings')) : undefined;
  const warnings = topWarnings && topWarnings.length > 0 ? topWarnings : paper.warnings;
  const qualityTier = str(pick(body, 'quality_tier', 'qualityTier')) ?? paper.qualityTier;
  const sourceFormat = str(pick(body, 'source_format', 'sourceFormat')) ?? paper.sourceFormat;
  const lastFailedStage =
    str(pick(body, 'last_failed_stage', 'lastFailedStage')) ?? paper.lastFailedStage;
  const explainers = rowsOf(pick(body, 'explainers'), 'explainers', 'items')
    .map(normalizeExplainerInfo)
    .filter((explainer) => Boolean(explainer.explainerId));
  const latestRaw = pick(body, 'latest_explainer', 'latestExplainer');
  let latestExplainer: ExplainerInfo | null = null;
  if (isRecord(latestRaw)) {
    const normalized = normalizeExplainerInfo(latestRaw);
    latestExplainer = normalized.explainerId ? normalized : null;
  } else if (typeof latestRaw === 'string' && latestRaw.trim()) {
    latestExplainer =
      explainers.find((explainer) => explainer.explainerId === latestRaw.trim()) ?? null;
  }
  if (!latestExplainer && explainers.length > 0) latestExplainer = explainers[0];
  if (!latestExplainer && paper.explainerId) {
    latestExplainer =
      explainers.find((explainer) => explainer.explainerId === paper.explainerId) ?? null;
  }
  return {
    paper,
    metadata: normalizeMetadata(pick(body, 'metadata'), paper),
    structural: normalizeStructural(pick(body, 'structural', 'structure')),
    prerequisites: normalizePrerequisites(
      pick(body, 'prerequisites', 'prerequisite_concepts', 'concepts'),
    ),
    figures: normalizeFigures(pick(body, 'figures')),
    tables: normalizeTables(pick(body, 'tables')),
    equations: normalizeEquations(pick(body, 'equations')),
    calibration,
    explainers,
    latestExplainer,
    qa: normalizeQA(pick(body, 'qa', 'qa_report', 'qaReport')),
    ...(warnings && warnings.length > 0 ? { warnings } : {}),
    ...(qualityTier ? { qualityTier } : {}),
    ...(sourceFormat ? { sourceFormat } : {}),
    ...(lastFailedStage ? { lastFailedStage } : {}),
  };
}

export function normalizePaperCaps(raw: unknown): PaperCaps {
  const row = wire(raw);
  let maxPdfBytes = optionalNumber(
    pick(
      row,
      'max_pdf_bytes',
      'maxPdfBytes',
      'paper_max_pdf_bytes',
      'paperMaxPdfBytes',
      'max_upload_bytes',
      'maxUploadBytes',
    ),
  );
  if (maxPdfBytes === null) {
    const mb = optionalNumber(
      pick(row, 'max_upload_mb', 'maxUploadMb', 'max_pdf_mb', 'maxPdfMb'),
    );
    if (mb !== null && mb > 0) maxPdfBytes = mb * 1024 * 1024;
  }
  const maxArtifactBytes = optionalNumber(
    pick(
      row,
      'max_artifact_bytes',
      'maxArtifactBytes',
      'artifact_size_max_bytes',
      'artifactSizeMaxBytes',
    ),
  );
  const maxPages = optionalNumber(pick(row, 'max_pages', 'maxPages'));
  return {
    maxPdfBytes:
      maxPdfBytes !== null && maxPdfBytes > 0 ? Math.trunc(maxPdfBytes) : DEFAULT_MAX_PDF_BYTES,
    maxArtifactBytes:
      maxArtifactBytes !== null && maxArtifactBytes > 0
        ? Math.trunc(maxArtifactBytes)
        : ARTIFACT_SIZE_WARN_BYTES,
    maxPages: maxPages === null ? null : Math.trunc(maxPages),
    raw: row,
  };
}

export function normalizePapersConfig(raw: unknown): PapersConfig {
  const row = wire(raw);
  return {
    provider: text(pick(row, 'provider'), ''),
    textModel: text(pick(row, 'text_model', 'textModel', 'model'), ''),
    visionModel: text(pick(row, 'vision_model', 'visionModel'), ''),
    configured: bool(pick(row, 'configured', 'ok'), false),
    error: str(pick(row, 'error', 'detail')),
    caps: normalizePaperCaps(pick(row, 'caps', 'limits')),
  };
}

function absolutizeUrl(baseUrl: string, url: string): string {
  if (/^https?:\/\//i.test(url)) return url;
  const prefix = baseUrl.replace(/\/+$/, '');
  return `${prefix}${url.startsWith('/') ? '' : '/'}${url}`;
}

export function normalizeExplainerViewToken(
  raw: unknown,
  baseUrl: string,
  paperId: string,
  explainerId: string,
): ExplainerViewToken {
  const row = wire(raw);
  const token = str(pick(row, 'token')) ?? '';
  const rawUrl =
    str(pick(row, 'url', 'view_url', 'viewUrl', 'view_token_url')) ??
    (token ? `/v1/papers/media/${encodeURIComponent(token)}` : '');
  const expiresAt = optionalNumber(pick(row, 'expires_at', 'expiresAt'));
  const hasPublicAvailable = pick(row, 'public_available', 'publicAvailable') !== undefined;
  return {
    token,
    url: rawUrl ? absolutizeUrl(baseUrl, rawUrl) : '',
    explainerId: str(pick(row, 'explainer_id', 'explainerId')) ?? explainerId,
    paperId: str(pick(row, 'paper_id', 'paperId')) ?? paperId,
    sizeBytes: integer(pick(row, 'size_bytes', 'sizeBytes'), 0),
    qaOk: bool(pick(row, 'qa_ok', 'qaOk'), false),
    ...(expiresAt !== null ? { expiresAt } : {}),
    ...(hasPublicAvailable
      ? { publicAvailable: bool(pick(row, 'public_available', 'publicAvailable'), true) }
      : {}),
  };
}

export function normalizeExplainerDownloadToken(
  raw: unknown,
  baseUrl: string,
): ExplainerDownloadToken {
  const row = wire(raw);
  const rawUrl = str(pick(row, 'url', 'download_url', 'downloadUrl')) ?? '';
  const expiresAt = optionalNumber(pick(row, 'expires_at', 'expiresAt'));
  const hasPublicAvailable = pick(row, 'public_available', 'publicAvailable') !== undefined;
  return {
    url: rawUrl ? absolutizeUrl(baseUrl, rawUrl) : '',
    filename: text(pick(row, 'filename'), 'paper-explainer.html'),
    sizeBytes: integer(pick(row, 'size_bytes', 'sizeBytes'), 0),
    stripPersonal: bool(pick(row, 'strip_personal', 'stripPersonal'), false),
    qaOk: bool(pick(row, 'qa_ok', 'qaOk'), false),
    ...(expiresAt !== null ? { expiresAt } : {}),
    ...(hasPublicAvailable
      ? { publicAvailable: bool(pick(row, 'public_available', 'publicAvailable'), true) }
      : {}),
  };
}

export function normalizeCreateExplainerResult(raw: unknown): CreateExplainerResult {
  const row = wire(raw);
  const explainerId = str(pick(row, 'explainer_id', 'explainerId', 'id')) ?? '';
  const status = oneOf<PaperStatus>(pick(row, 'status'), PAPER_STATUSES, 'compiling');
  const taskId = str(pick(row, 'task_id', 'taskId'));
  const paperId = str(pick(row, 'paper_id', 'paperId'));
  return {
    explainerId,
    status,
    ...(taskId ? { taskId } : {}),
    ...(paperId ? { paperId } : {}),
  };
}

export function normalizePaperInsightResult(raw: unknown): PaperInsightResult {
  const row = wire(raw);
  const id = str(pick(row, 'id', 'insight_id', 'insightId'));
  const schemaTag = str(pick(row, 'schema_tag', 'schemaTag'));
  return {
    ok: bool(pick(row, 'ok'), true),
    savedToMemory: bool(pick(row, 'saved_to_memory', 'savedToMemory'), false),
    ...(id ? { id } : {}),
    ...(schemaTag ? { schemaTag } : {}),
  };
}

export function normalizePaperInsightItem(raw: unknown): PaperInsightItem | null {
  const row = wire(raw);
  const body = str(pick(row, 'text', 'insight', 'note', 'content'));
  if (!body) return null;
  const id = str(pick(row, 'id', 'insight_id', 'insightId')) ?? '';
  const schemaTag = str(pick(row, 'schema_tag', 'schemaTag'));
  const sectionId = str(pick(row, 'section_id', 'sectionId'));
  const analogyId = str(pick(row, 'analogy_id', 'analogyId'));
  const createdAt = str(pick(row, 'created_at', 'createdAt'));
  const hasSavedToMemory = pick(row, 'saved_to_memory', 'savedToMemory') !== undefined;
  return {
    id,
    text: body,
    ...(schemaTag ? { schemaTag } : {}),
    ...(sectionId ? { sectionId } : {}),
    ...(analogyId ? { analogyId } : {}),
    ...(createdAt ? { createdAt } : {}),
    ...(hasSavedToMemory
      ? { savedToMemory: bool(pick(row, 'saved_to_memory', 'savedToMemory'), false) }
      : {}),
  };
}

/** Parse `Content-Disposition` filename (including RFC 5987 `filename*`). */
export function parseContentDispositionFilename(header: string | null): string | null {
  if (!header) return null;
  const starMatch = /filename\*\s*=\s*([^;]+)/i.exec(header);
  if (starMatch) {
    let value = starMatch[1].trim().replace(/^["']|["']$/g, '');
    const encoded = /^[^']*'[^']*'(.*)$/.exec(value);
    if (encoded) value = encoded[1];
    try {
      const decoded = decodeURIComponent(value);
      if (decoded.trim()) return decoded;
    } catch {
      if (value.trim()) return value;
    }
  }
  const plainMatch = /filename\s*=\s*("([^"]*)"|([^;]*))/i.exec(header);
  if (plainMatch) {
    const rawValue = (plainMatch[2] ?? plainMatch[3] ?? '').trim();
    if (rawValue) {
      try {
        return decodeURIComponent(rawValue);
      } catch {
        return rawValue;
      }
    }
  }
  return null;
}

export function messageFromPapersErrorBody(body: unknown): string | null {
  if (typeof body === 'string' && body.trim()) return body.trim();
  if (!isRecord(body)) return null;
  const detail = body.detail;
  if (typeof detail === 'string' && detail.trim()) return detail.trim();
  if (Array.isArray(detail)) {
    const messages = detail
      .map((item) => {
        if (typeof item === 'string') return item;
        if (isRecord(item)) {
          const msg = str(item.msg) ?? str(item.message);
          if (msg) {
            const loc = Array.isArray(item.loc) ? item.loc.join('.') : '';
            return loc ? `${loc}: ${msg}` : msg;
          }
        }
        return null;
      })
      .filter((message): message is string => Boolean(message));
    if (messages.length > 0) return messages.join('; ');
  }
  if (isRecord(detail)) {
    const message = str(pick(detail, 'message', 'msg', 'error', 'detail'));
    if (message) return message;
  }
  const error = body.error;
  if (typeof error === 'string' && error.trim()) return error.trim();
  if (isRecord(error)) {
    const message = str(pick(error, 'message', 'detail', 'msg', 'code'));
    if (message) return message;
  }
  return str(pick(body, 'message', 'msg', 'reason'));
}

async function readErrorMessage(response: Response, fallback: string): Promise<string> {
  let rawText = '';
  try {
    rawText = await response.text();
  } catch {
    return fallback;
  }
  if (!rawText.trim()) return fallback;
  try {
    const parsed: unknown = JSON.parse(rawText);
    const message = messageFromPapersErrorBody(parsed);
    if (message) return message;
  } catch {
    // Plain-text error body (e.g. a proxy 502). Never surface raw HTML.
  }
  const plain = rawText.trim();
  if (plain && plain.length <= 500 && !plain.startsWith('<')) return plain;
  return fallback;
}

// ---------------------------------------------------------------------------
// Client
// ---------------------------------------------------------------------------

export class PapersApi {
  private readonly baseUrl: string;

  constructor(baseUrl?: string) {
    this.baseUrl = (baseUrl ?? resolveCoreBaseUrl()).replace(/\/+$/, '');
  }

  getBaseUrl(): string {
    return this.baseUrl;
  }

  /** Resolve a possibly-relative server URL against the configured core base. */
  absoluteUrl(url: string): string {
    return absolutizeUrl(this.baseUrl, url);
  }

  private authHeaders(json: boolean): Record<string, string> {
    const headers: Record<string, string> = {};
    if (json) headers['Content-Type'] = 'application/json';
    if (typeof window !== 'undefined') {
      try {
        const token = window.localStorage.getItem('potaeto_device_token');
        if (token) headers.Authorization = `Bearer ${token}`;
      } catch {
        // Storage can be blocked in private/Tauri contexts.
      }
    }
    return headers;
  }

  private async send(path: string, init: RequestInit = {}, json = true): Promise<Response> {
    const headers: Record<string, string> = {
      ...this.authHeaders(json),
      ...((init.headers as Record<string, string> | undefined) ?? {}),
    };
    return fetch(`${this.baseUrl}${path}`, {
      ...init,
      headers,
      credentials: 'include',
    });
  }

  private async requestJson<T>(path: string, init: RequestInit = {}): Promise<T> {
    const response = await this.send(path, init, true);
    if (!response.ok) {
      throw new PapersApiError(
        await readErrorMessage(response, `${path} failed (${response.status})`),
        response.status,
      );
    }
    const body = (await response.json()) as T;
    return body;
  }

  /** Multipart POST without a manual Content-Type (browser sets boundary). */
  private async requestForm(path: string, form: FormData): Promise<unknown> {
    const response = await this.send(path, { method: 'POST', body: form }, false);
    if (!response.ok) {
      throw new PapersApiError(
        await readErrorMessage(response, `${path} failed (${response.status})`),
        response.status,
      );
    }
    return (await response.json()) as unknown;
  }

  async listPapers(): Promise<PaperSummary[]> {
    const raw = await this.requestJson<unknown>('/v1/papers');
    return rowsOf(raw, 'papers', 'items').map(normalizePaperSummary);
  }

  async addPaper(input: string): Promise<PaperSummary> {
    const trimmed = input.trim();
    if (!trimmed) {
      throw new PapersApiError('Enter an arXiv ID, DOI, or paper URL.', 400);
    }
    const raw = await this.requestJson<unknown>('/v1/papers', {
      method: 'POST',
      body: JSON.stringify({ input: trimmed }),
    });
    const row = isRecord(raw) && isRecord(raw.paper) ? raw.paper : raw;
    return normalizePaperSummary(row);
  }

  async uploadPdf(file: File | Blob, title?: string): Promise<PaperSummary> {
    const form = new FormData();
    const named = file as Blob & { name?: unknown };
    const filename =
      typeof named.name === 'string' && named.name.trim() ? named.name : 'paper.pdf';
    form.append('file', file, filename);
    if (title && title.trim()) form.append('title', title.trim());
    const raw = await this.requestForm('/v1/papers/upload', form);
    const row = isRecord(raw) && isRecord(raw.paper) ? raw.paper : raw;
    return normalizePaperSummary(row);
  }

  async getDetail(paperId: string): Promise<PaperDetail> {
    const raw = await this.requestJson<unknown>(
      `/v1/papers/${encodeURIComponent(paperId)}`,
    );
    return normalizePaperDetail(raw);
  }

  async getConfig(): Promise<PapersConfig> {
    const raw = await this.requestJson<unknown>('/v1/papers/config');
    return normalizePapersConfig(raw);
  }

  async startCalibration(paperId: string, includeJournal = false): Promise<CalibrationStart> {
    const raw = await this.requestJson<unknown>(
      `/v1/papers/${encodeURIComponent(paperId)}/calibration/start`,
      {
        method: 'POST',
        body: JSON.stringify({ include_journal: Boolean(includeJournal) }),
      },
    );
    return normalizeCalibrationStart(raw);
  }

  async answerCalibration(
    paperId: string,
    calibrationId: string,
    stepId: string,
    answer: CalibrationAnswer,
  ): Promise<CalibrationAnswerResult> {
    const raw = await this.requestJson<unknown>(
      `/v1/papers/${encodeURIComponent(paperId)}/calibration/answer`,
      {
        method: 'POST',
        body: JSON.stringify({
          calibration_id: calibrationId,
          step_id: stepId,
          answer,
        }),
      },
    );
    return normalizeCalibrationAnswerResult(raw);
  }

  async quickOverride(
    paperId: string,
    depthTier: DepthTier,
    goal?: string,
    anchorDomains?: string[],
  ): Promise<CalibrationAnswerResult> {
    const body: Wire = { depth_tier: depthTier };
    if (goal && goal.trim()) body.goal = goal.trim();
    if (anchorDomains !== undefined) body.anchor_domains = anchorDomains;
    const raw = await this.requestJson<unknown>(
      `/v1/papers/${encodeURIComponent(paperId)}/calibration/override`,
      { method: 'POST', body: JSON.stringify(body) },
    );
    return normalizeCalibrationAnswerResult(raw);
  }

  async createExplainer(
    paperId: string,
    calibrationId?: string,
    includeJournal?: boolean,
  ): Promise<CreateExplainerResult> {
    const body: Wire = {};
    if (calibrationId) body.calibration_id = calibrationId;
    if (includeJournal !== undefined) body.include_journal = Boolean(includeJournal);
    const raw = await this.requestJson<unknown>(
      `/v1/papers/${encodeURIComponent(paperId)}/explainers`,
      { method: 'POST', body: JSON.stringify(body) },
    );
    return normalizeCreateExplainerResult(raw);
  }

  async listExplainers(paperId: string): Promise<ExplainerInfo[]> {
    const raw = await this.requestJson<unknown>(
      `/v1/papers/${encodeURIComponent(paperId)}/explainers`,
    );
    return rowsOf(raw, 'explainers', 'items')
      .map(normalizeExplainerInfo)
      .filter((explainer) => Boolean(explainer.explainerId));
  }

  async getViewToken(
    paperId: string,
    explainerId: string,
    stripPersonal = false,
  ): Promise<ExplainerViewToken> {
    const query = stripPersonal ? '?strip_personal=true' : '';
    const raw = await this.requestJson<unknown>(
      `/v1/papers/${encodeURIComponent(paperId)}/explainers/` +
        `${encodeURIComponent(explainerId)}/view-token${query}`,
    );
    return normalizeExplainerViewToken(raw, this.baseUrl, paperId, explainerId);
  }

  async getDownloadToken(
    paperId: string,
    explainerId: string,
    stripPersonal = false,
  ): Promise<ExplainerDownloadToken> {
    const query = `?strip_personal=${stripPersonal ? 'true' : 'false'}`;
    const raw = await this.requestJson<unknown>(
      `/v1/papers/${encodeURIComponent(paperId)}/explainers/` +
        `${encodeURIComponent(explainerId)}/download-token${query}`,
    );
    return normalizeExplainerDownloadToken(raw, this.baseUrl);
  }

  async downloadExplainer(
    paperId: string,
    explainerId: string,
    stripPersonal = false,
  ): Promise<ExplainerDownload> {
    const query = `?strip_personal=${stripPersonal ? 'true' : 'false'}`;
    const path =
      `/v1/papers/${encodeURIComponent(paperId)}/explainers/` +
      `${encodeURIComponent(explainerId)}/download${query}`;
    const response = await this.send(path, { method: 'GET' }, false);
    if (!response.ok) {
      throw new PapersApiError(
        await readErrorMessage(response, `Download failed (${response.status})`),
        response.status,
      );
    }
    const blob = await response.blob();
    let filename =
      parseContentDispositionFilename(response.headers.get('content-disposition')) ??
      `paper-${paperId}-${explainerId}${stripPersonal ? '-public' : ''}.html`;
    if (stripPersonal && !/[-_\s]public(?=\.[^.]+$|$)/i.test(filename)) {
      filename = /\.html?$/i.test(filename)
        ? filename.replace(/(\.html?)$/i, '-public$1')
        : `${filename}-public`;
    }
    return {
      blob,
      filename,
      contentType: response.headers.get('content-type') ?? 'text/html',
      sizeBytes: blob.size,
    };
  }

  async sendEvent(paperId: string, body: PaperEventInput): Promise<void> {
    const wireBody: Wire = {
      event_type: body.eventType,
      payload: body.payload ?? {},
    };
    if (body.explainerId !== undefined) wireBody.explainer_id = body.explainerId;
    await this.requestJson<unknown>(
      `/v1/papers/${encodeURIComponent(paperId)}/events`,
      { method: 'POST', body: JSON.stringify(wireBody) },
    );
  }

  async listInsights(paperId: string): Promise<PaperInsightItem[]> {
    const raw = await this.requestJson<unknown>(
      `/v1/papers/${encodeURIComponent(paperId)}/insights`,
    );
    return rowsOf(raw, 'insights', 'items')
      .map(normalizePaperInsightItem)
      .filter((item): item is PaperInsightItem => item !== null);
  }

  async saveInsight(paperId: string, body: PaperInsightInput): Promise<PaperInsightResult> {
    const wireBody: Wire = {
      text: body.text,
      save_to_memory: Boolean(body.saveToMemory),
    };
    if (body.explainerId) wireBody.explainer_id = body.explainerId;
    if (body.analogyId) wireBody.analogy_id = body.analogyId;
    if (body.schemaTag) wireBody.schema_tag = body.schemaTag;
    if (body.sectionId) wireBody.section_id = body.sectionId;
    const raw = await this.requestJson<unknown>(
      `/v1/papers/${encodeURIComponent(paperId)}/insights`,
      { method: 'POST', body: JSON.stringify(wireBody) },
    );
    return normalizePaperInsightResult(raw);
  }

  async explainSelection(
    paperId: string,
    input: ExplainSelectionInput,
  ): Promise<ExplainSelectionResult> {
    const wireBody: Wire = { text: input.text };
    if (input.term) wireBody.term = input.term;
    if (input.sectionId) wireBody.section_id = input.sectionId;
    if (input.explainerId) wireBody.explainer_id = input.explainerId;
    if (input.depthTier) wireBody.depth_tier = input.depthTier;
    const raw = await this.requestJson<unknown>(
      `/v1/papers/${encodeURIComponent(paperId)}/explain-selection`,
      { method: 'POST', body: JSON.stringify(wireBody) },
    );
    const row = wire(raw);
    return {
      title: str(pick(row, 'title', 'term')) ?? input.term ?? 'Selected passage',
      explanation: text(pick(row, 'explanation', 'text', 'summary'), ''),
      source: str(pick(row, 'source')) ?? 'ir',
    };
  }

  async retryIngest(paperId: string): Promise<PaperSummary | null> {
    const raw = await this.requestJson<unknown>(
      `/v1/papers/${encodeURIComponent(paperId)}/ingest/retry`,
      { method: 'POST' },
    );
    const row = isRecord(raw) && isRecord(raw.paper) ? raw.paper : raw;
    if (!isRecord(row)) return null;
    if (!('id' in row) && !('paper_id' in row) && !('status' in row)) return null;
    return normalizePaperSummary(row);
  }

  async searchPapers(query: string, limit = 10): Promise<PaperSearchHit[]> {
    const raw = await this.requestJson<unknown>(
      `/v1/papers/search?q=${encodeURIComponent(query)}&limit=${encodeURIComponent(String(limit))}`,
    );
    return rowsOf(raw, 'results', 'hits', 'papers', 'items').map((item) => {
      const row = wire(item);
      return {
        paperId: str(pick(row, 'paper_id', 'paperId', 'id')) ?? '',
        title: text(pick(row, 'title'), ''),
        snippet: text(pick(row, 'snippet', 'text', 'content', 'excerpt'), ''),
        score: num(pick(row, 'score', 'rank', 'similarity'), 0),
      };
    });
  }
}

/** Exposed for the calibration UI: seed certainty labels when payload omits them. */
export const DEFAULT_CERTAINTY_OPTIONS = CERTAINTY_OPTIONS;
export const DEFAULT_DEPTH_TIER_OPTIONS = DEPTH_TIER_OPTIONS;
export const DEFAULT_GOAL_OPTIONS = PAPER_GOAL_OPTIONS;

export type { Certainty };
