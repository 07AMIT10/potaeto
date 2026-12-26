/**
 * Domain types for the Research Papers pipeline.
 *
 * The FastAPI core speaks snake_case wire shapes; `PapersApi` normalizes them
 * into these camelCase shapes. Keep this file free of React and fetch so pages,
 * components, tests, and the postMessage bridge helpers can share it.
 */

export type PaperStatus =
  | 'queued'
  | 'acquiring'
  | 'parsing'
  | 'analyzing'
  | 'needs_calibration'
  | 'compiling'
  | 'ready'
  | 'failed';

export const PAPER_STATUSES: readonly PaperStatus[] = [
  'queued',
  'acquiring',
  'parsing',
  'analyzing',
  'needs_calibration',
  'compiling',
  'ready',
  'failed',
];

const ACTIVE_STATUSES = new Set<string>([
  'queued',
  'acquiring',
  'parsing',
  'analyzing',
  'compiling',
]);

export function isPaperStatus(value: unknown): value is PaperStatus {
  return typeof value === 'string' && (PAPER_STATUSES as readonly string[]).includes(value);
}

export function isActivePaperStatus(status: string): boolean {
  return ACTIVE_STATUSES.has(status);
}

export interface PaperSummary {
  id: string;
  title: string;
  authors: string[];
  status: PaperStatus;
  stage: string;
  progress: number;
  message: string;
  error: string | null;
  sourceKind: string;
  sourceRef: string;
  createdAt: string;
  updatedAt: string;
  explainerId: string | null;
  explainerReady: boolean;
  warnings?: string[];
  qualityTier?: string | null;
  sourceFormat?: string | null;
  lastFailedStage?: string | null;
}

export type PaperGoal =
  | 'overview'
  | 'first_principles'
  | 'reimplement'
  | 'critique'
  | 'cross_pollinate';

export const PAPER_GOALS: readonly PaperGoal[] = [
  'overview',
  'first_principles',
  'reimplement',
  'critique',
  'cross_pollinate',
];

export type DepthTier = 'eli12' | 'first_principles' | 'practitioner' | 'critic';

export const DEPTH_TIERS: readonly DepthTier[] = [
  'eli12',
  'first_principles',
  'practitioner',
  'critic',
];

export type Certainty = 'guess' | 'somewhat_sure' | 'certain';

export interface ChoiceOption<T extends string> {
  value: T;
  label: string;
  description: string;
}

export const PAPER_GOAL_OPTIONS: readonly ChoiceOption<PaperGoal>[] = [
  {
    value: 'overview',
    label: 'Intuitive overview',
    description: 'A clear mental model and the big idea, with minimal jargon.',
  },
  {
    value: 'first_principles',
    label: 'First-principles derivation',
    description: 'Build the mechanism and math from the ground up.',
  },
  {
    value: 'reimplement',
    label: 'Re-implement',
    description: 'Enough practical detail to code it up yourself.',
  },
  {
    value: 'critique',
    label: 'Peer-review critique',
    description: 'Interrogate claims, evidence, assumptions, and limitations.',
  },
  {
    value: 'cross_pollinate',
    label: 'Cross-pollinate to my field',
    description: 'Port the core mechanism into a domain you already know.',
  },
];

export const DEPTH_TIER_OPTIONS: readonly ChoiceOption<DepthTier>[] = [
  {
    value: 'eli12',
    label: 'ELI12',
    description: 'Plain-language intuition, concrete analogies, and light math.',
  },
  {
    value: 'first_principles',
    label: 'First Principles',
    description: 'Derivations and mechanisms from the ground up.',
  },
  {
    value: 'practitioner',
    label: 'Practitioner',
    description: 'Implementation details, design choices, and tradeoffs.',
  },
  {
    value: 'critic',
    label: 'Frontier Critic',
    description: 'Limitations, assumptions, open problems, and review-grade critique.',
  },
];

export interface CertaintyOption {
  value: Certainty;
  label: string;
  hint: string;
}

export const CERTAINTY_OPTIONS: readonly CertaintyOption[] = [
  { value: 'guess', label: 'Guess', hint: 'Not sure — calibrate for a low-confidence guess.' },
  {
    value: 'somewhat_sure',
    label: 'Somewhat sure',
    hint: 'Mostly confident, but could be missing a nuance.',
  },
  { value: 'certain', label: 'Certain', hint: 'Confident enough to teach it.' },
];

export function formatGoal(goal: string): string {
  return PAPER_GOAL_OPTIONS.find((option) => option.value === goal)?.label ?? goal;
}

export function formatDepthTier(tier: string): string {
  return DEPTH_TIER_OPTIONS.find((option) => option.value === tier)?.label ?? tier;
}

export type CalibrationStepKind =
  | 'goal'
  | 'anchor_domains'
  | 'probe'
  | 'counterfactual'
  | 'feynman';

export interface AnchorDomainSeed {
  domain: string;
  label: string;
  weight: number | null;
  source: string;
}

export interface SkippedConcept {
  conceptId: string;
  title: string;
  reason: string;
  stage: string | null;
  retrievability: number | null;
}

export interface MasteredSummary {
  skipped: SkippedConcept[];
  probed: SkippedConcept[];
  total: number | null;
  masteredCount: number | null;
  summary: string | null;
}

export interface QuickOverrideTier {
  id: DepthTier;
  label: string;
  description: string;
}

export interface CalibrationDagNode {
  conceptId: string;
  title: string;
  parents: string[];
  mastered: boolean;
  skipped: boolean;
  probed: boolean;
  raw: Record<string, unknown>;
}

export interface CalibrationStep {
  id: string;
  kind: CalibrationStepKind;
  index: number;
  maxSteps: number | null;
  estimatedTotal: number | null;
  title: string | null;
  prompt: string | null;
  anchorDomainSeeds: AnchorDomainSeed[];
  suggestedDomains: string[];
  conceptId: string | null;
  conceptTitle: string | null;
  conceptDescription: string | null;
  scenario: string | null;
  question: string | null;
  options: string[];
  counterfactual: boolean;
  hint: string | null;
  minLength: number | null;
}

export interface CalibrationStart {
  calibrationId: string;
  step: CalibrationStep | null;
  estimatedTotal: number;
  maxSteps: number;
  skippedConcepts: SkippedConcept[];
  masteredSummary: MasteredSummary | null;
  anchorDomainSeeds: AnchorDomainSeed[];
  quickOverrideTiers: QuickOverrideTier[];
  includeJournal: boolean;
  dag: CalibrationDagNode[];
}

export interface CalibrationVector {
  goal: PaperGoal;
  depthTier: DepthTier;
  anchorDomains: string[];
  dagMastery: Record<string, number>;
  skipConcepts: string[];
  ioedFlags: string[];
  misconceptions: string[];
  quickOverride: boolean;
  calibratedAt: string | null;
}

export type CalibrationAnswer =
  | { goal: string }
  | { domains: string[] }
  | { option_index: number; certainty: Certainty }
  | { text: string }
  | { skipped: true }
  | Record<string, unknown>;

export interface CalibrationAnswerResult {
  done: boolean;
  nextStep: CalibrationStep | null;
  vector: CalibrationVector | null;
  summary: string | null;
}

export interface PaperFigure {
  id: string;
  label: string;
  caption: string;
  imageUrl: string | null;
  page: number | null;
  analysis: Record<string, unknown> | string | null;
}

export interface PaperTable {
  id: string;
  label: string;
  caption: string;
  html: string;
  page: number | null;
}

export interface PaperEquation {
  id: string;
  label: string;
  rawLatex: string;
  context: string;
  page: number | null;
}

export interface ExplainerInfo {
  explainerId: string;
  createdAt: string | null;
  qaOk: boolean;
  sizeBytes: number;
  viewUrl: string | null;
  viewTokenUrl: string | null;
  downloadUrl: string | null;
  publicDownloadUrl: string | null;
  publicAvailable?: boolean;
  blueprintSource?: string | null;
  warnings?: string[];
}

export interface PaperMetadata {
  title: string;
  authors: string[];
  abstract: string;
  year: number | null;
  venue: string;
  doi: string | null;
  arxivId: string | null;
  categories: string[];
  raw: Record<string, unknown>;
}

export interface PaperStructural {
  description: string;
  mechanismSummary: string;
  mechanismTags: string[];
  domainTags: string[];
  stateVariables: string[];
  failureModes: string[];
  raw: Record<string, unknown>;
}

export interface PaperPrerequisite {
  conceptId: string;
  title: string;
  description: string;
  mastered: boolean;
  stage: string | null;
  retrievability: number | null;
  probe: Record<string, unknown> | null;
  raw: Record<string, unknown>;
}

export interface PaperCalibrationState {
  available: boolean;
  vector: CalibrationVector | null;
  includeJournal?: boolean;
}

export interface PaperQA {
  ok: boolean;
  errors: string[];
  warnings: string[];
  checks: unknown;
  generatedAt: string | null;
}

export interface PaperDetail {
  paper: PaperSummary;
  metadata: PaperMetadata;
  structural: PaperStructural;
  prerequisites: PaperPrerequisite[];
  figures: PaperFigure[];
  tables: PaperTable[];
  equations: PaperEquation[];
  calibration: PaperCalibrationState;
  explainers: ExplainerInfo[];
  latestExplainer: ExplainerInfo | null;
  qa: PaperQA | null;
  warnings?: string[];
  qualityTier?: string | null;
  sourceFormat?: string | null;
  lastFailedStage?: string | null;
}

export interface PaperCaps {
  maxPdfBytes: number;
  maxArtifactBytes: number;
  maxPages: number | null;
  raw: Record<string, unknown>;
}

export interface PapersConfig {
  provider: string;
  textModel: string;
  visionModel: string;
  configured: boolean;
  error: string | null;
  caps: PaperCaps;
}

export interface ExplainerViewToken {
  token: string;
  url: string;
  explainerId: string;
  paperId: string;
  sizeBytes: number;
  qaOk: boolean;
  expiresAt?: number | null;
  publicAvailable?: boolean;
}

export interface ExplainerDownload {
  blob: Blob;
  filename: string;
  contentType: string;
  sizeBytes: number;
}

export interface ExplainerDownloadToken {
  url: string;
  filename: string;
  sizeBytes: number;
  stripPersonal: boolean;
  qaOk: boolean;
  expiresAt?: number | null;
  publicAvailable?: boolean;
}

export interface CreateExplainerResult {
  explainerId: string;
  status: PaperStatus;
  taskId?: string | null;
  paperId?: string | null;
}

export interface PaperEventInput {
  explainerId?: string | null;
  eventType: string;
  payload?: Record<string, unknown>;
}

export interface PaperInsightInput {
  explainerId?: string | null;
  analogyId?: string | null;
  text: string;
  schemaTag?: string | null;
  sectionId?: string | null;
  saveToMemory?: boolean;
}

export interface PaperInsightResult {
  ok: boolean;
  savedToMemory: boolean;
  id?: string | null;
  schemaTag?: string | null;
}

export interface PaperInsightItem {
  id: string;
  text: string;
  schemaTag?: string | null;
  sectionId?: string | null;
  analogyId?: string | null;
  createdAt?: string | null;
  savedToMemory?: boolean;
}

export interface ExplainSelectionInput {
  text: string;
  term?: string | null;
  sectionId?: string | null;
  explainerId?: string | null;
  depthTier?: DepthTier | null;
}

export interface ExplainSelectionResult {
  title: string;
  explanation: string;
  source: string;
}

export interface PaperSearchHit {
  paperId: string;
  title: string;
  snippet: string;
  score: number;
}

/** Compact chat card emitted by a papers tool turn; never mounts an iframe. */
/** The chat wire card lives in the core contract; re-exported for module callers. */
export type { PaperExplainerCard } from '@/lib/core/types';

/** Artifact -> host messages accepted by the `papers.v1` bridge. */
export const ARTIFACT_MESSAGE_TYPES = [
  'READY',
  'EXPLAIN_SELECTION',
  'CONFUSION_SIGNAL',
  'QUIZ_ANSWER',
  'SAVE_INSIGHT',
  'MICRO_EXP_RESULT',
  'ANALOGY_FEEDBACK',
  'POE_ANSWER',
  'TIER_CHANGE',
  'SCROLL_SYNC',
  'SELECTION_CHANGED',
] as const;

export type ArtifactMessageType = (typeof ARTIFACT_MESSAGE_TYPES)[number];

export type HostMessageType =
  | 'INIT_STATE'
  | 'SET_ZOOM_TIER'
  | 'SET_THEME'
  | 'HIGHLIGHT_NODE'
  | 'INSIGHT_STATUS';

export interface ArtifactMessage {
  protocol: 'papers.v1';
  type: ArtifactMessageType;
  payload?: Record<string, unknown>;
}

export interface HostMessage<
  T extends HostMessageType = HostMessageType,
  P = Record<string, unknown>,
> {
  protocol: 'papers.v1';
  type: T;
  payload: P;
}

export type ArtifactValidationResult =
  | { ok: true; message: ArtifactMessage }
  | { ok: false; reason: string };

export const BRIDGE_PROTOCOL = 'papers.v1';
export const BRIDGE_MAX_BYTES = 64 * 1024;
export const BRIDGE_MAX_MESSAGES_PER_SEC = 30;
export const ARTIFACT_SIZE_WARN_BYTES = 12 * 1024 * 1024;
export const DEFAULT_MAX_PDF_BYTES = 25 * 1024 * 1024;
