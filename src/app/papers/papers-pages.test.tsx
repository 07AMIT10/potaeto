import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  CalibrationAnswerResult,
  CalibrationStart,
  CalibrationVector,
  ExplainerInfo,
  PaperDetail,
  PaperSummary,
} from '@/modules/papers/lib/types';

const mocks = vi.hoisted(() => ({
  query: '',
  replace: vi.fn(),
  listPapers: vi.fn(),
  addPaper: vi.fn(),
  uploadPdf: vi.fn(),
  getConfig: vi.fn(),
  getDetail: vi.fn(),
  startCalibration: vi.fn(),
  answerCalibration: vi.fn(),
  quickOverride: vi.fn(),
  createExplainer: vi.fn(),
  listExplainers: vi.fn(),
  getViewToken: vi.fn(),
  getDownloadToken: vi.fn(),
  downloadExplainer: vi.fn(),
  sendEvent: vi.fn(),
  listInsights: vi.fn(),
  saveInsight: vi.fn(),
  explainSelection: vi.fn(),
  retryIngest: vi.fn(),
  searchPapers: vi.fn(),
}));

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(mocks.query),
  useRouter: () => ({ push: vi.fn(), replace: mocks.replace, back: vi.fn(), refresh: vi.fn() }),
  usePathname: () => '/papers/view',
}));

vi.mock('@/modules/papers/lib/api', () => ({
  PapersApi: class MockPapersApi {
    listPapers = mocks.listPapers;
    addPaper = mocks.addPaper;
    uploadPdf = mocks.uploadPdf;
    getConfig = mocks.getConfig;
    getDetail = mocks.getDetail;
    startCalibration = mocks.startCalibration;
    answerCalibration = mocks.answerCalibration;
    quickOverride = mocks.quickOverride;
    createExplainer = mocks.createExplainer;
    listExplainers = mocks.listExplainers;
    getViewToken = mocks.getViewToken;
    getDownloadToken = mocks.getDownloadToken;
    downloadExplainer = mocks.downloadExplainer;
    sendEvent = mocks.sendEvent;
    listInsights = mocks.listInsights;
    saveInsight = mocks.saveInsight;
    explainSelection = mocks.explainSelection;
    retryIngest = mocks.retryIngest;
    searchPapers = mocks.searchPapers;
  },
}));

function makeSummary(overrides: Partial<PaperSummary> = {}): PaperSummary {
  return {
    id: 'p1',
    title: 'Attention Is All You Need',
    authors: ['A. Author', 'B. Author'],
    status: 'ready',
    stage: 'ready',
    progress: 100,
    message: '',
    error: null,
    sourceKind: 'arxiv',
    sourceRef: '1706.03762',
    createdAt: '2026-01-02T00:00:00Z',
    updatedAt: '2026-01-02T00:00:00Z',
    explainerId: 'exp1',
    explainerReady: true,
    ...overrides,
  };
}

function makeVector(overrides: Partial<CalibrationVector> = {}): CalibrationVector {
  return {
    goal: 'first_principles',
    depthTier: 'practitioner',
    anchorDomains: ['control_theory'],
    dagMastery: { kl: 0.4 },
    skipConcepts: ['softmax'],
    ioedFlags: [],
    misconceptions: [],
    quickOverride: false,
    calibratedAt: '2026-01-02T01:00:00Z',
    ...overrides,
  };
}

function makeExplainer(overrides: Partial<ExplainerInfo> = {}): ExplainerInfo {
  return {
    explainerId: 'exp1',
    createdAt: '2026-01-02T02:00:00Z',
    qaOk: true,
    sizeBytes: 2048,
    viewUrl: '/v1/papers/p1/explainers/exp1/view-token',
    viewTokenUrl: '/v1/papers/p1/explainers/exp1/view-token',
    downloadUrl: '/v1/papers/p1/explainers/exp1/download',
    publicDownloadUrl: '/v1/papers/p1/explainers/exp1/download?strip_personal=true',
    ...overrides,
  };
}

function makeDetail(overrides: Partial<PaperDetail> = {}): PaperDetail {
  const paper = overrides.paper ?? makeSummary();
  return {
    paper,
    metadata: {
      title: paper.title,
      authors: paper.authors,
      abstract: 'The Transformer architecture replaces recurrence with attention.',
      year: 2017,
      venue: 'NeurIPS',
      doi: null,
      arxivId: '1706.03762',
      categories: ['cs.CL'],
      raw: {},
      ...(overrides.metadata ?? {}),
    },
    structural: {
      description: 'Uses KL regularization in a variational bound.',
      mechanismSummary: 'Self-attention mixes tokens by learned similarity.',
      mechanismTags: ['attention'],
      domainTags: ['ml'],
      stateVariables: [],
      failureModes: [],
      raw: {},
      ...(overrides.structural ?? {}),
    },
    prerequisites: overrides.prerequisites ?? [
      {
        conceptId: 'kl',
        title: 'KL divergence',
        description: 'A directed divergence between distributions.',
        mastered: true,
        stage: 'working',
        retrievability: 0.92,
        probe: null,
        raw: {},
      },
      {
        conceptId: 'attention',
        title: 'Attention',
        description: 'Weighted mixing of values.',
        mastered: false,
        stage: null,
        retrievability: null,
        probe: null,
        raw: {},
      },
    ],
    figures: [],
    tables: [],
    equations: [],
    calibration: overrides.calibration ?? { available: true, vector: makeVector() },
    explainers: overrides.explainers ?? [makeExplainer()],
    latestExplainer:
      overrides.latestExplainer !== undefined ? overrides.latestExplainer : makeExplainer(),
    qa: null,
    ...overrides,
  };
}

function needsCalibrationDetail(): PaperDetail {
  return makeDetail({
    paper: makeSummary({
      status: 'needs_calibration',
      progress: 100,
      explainerId: null,
      explainerReady: false,
    }),
    calibration: { available: false, vector: null },
    explainers: [],
    latestExplainer: null,
  });
}

const originalCreateObjectURL = URL.createObjectURL;
const originalRevokeObjectURL = URL.revokeObjectURL;
const originalAnchorClick = HTMLAnchorElement.prototype.click;

function stubDownloadApis() {
  Object.defineProperty(URL, 'createObjectURL', {
    configurable: true,
    writable: true,
    value: vi.fn(() => 'blob:mock'),
  });
  Object.defineProperty(URL, 'revokeObjectURL', {
    configurable: true,
    writable: true,
    value: vi.fn(),
  });
  HTMLAnchorElement.prototype.click = vi.fn();
}

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  mocks.query = '';
  mocks.listPapers.mockResolvedValue([]);
  mocks.getConfig.mockResolvedValue({
    provider: 'opencode_go',
    textModel: 'deepseek-v4.1-flash',
    visionModel: 'deepseek-v4.1-flash',
    configured: true,
    error: null,
    caps: { maxPdfBytes: 25 * 1024 * 1024, maxArtifactBytes: 12 * 1024 * 1024, maxPages: 500, raw: {} },
  });
  mocks.getViewToken.mockResolvedValue({
    token: 'tok',
    url: 'https://core.example/v1/papers/media/tok',
    explainerId: 'exp1',
    paperId: 'p1',
    sizeBytes: 2048,
    qaOk: true,
  });
  mocks.downloadExplainer.mockResolvedValue({
    blob: new Blob(['<html>artifact</html>'], { type: 'text/html' }),
    filename: 'paper-p1-exp1.html',
    contentType: 'text/html',
    sizeBytes: 20,
  });
  mocks.sendEvent.mockResolvedValue(undefined);
  mocks.listInsights.mockResolvedValue([]);
  mocks.saveInsight.mockResolvedValue({ ok: true, savedToMemory: false });
  mocks.explainSelection.mockResolvedValue({
    title: 'KL divergence',
    explanation: 'Measures how one distribution diverges from another.',
    source: 'glossary',
  });
  mocks.searchPapers.mockResolvedValue([]);
  mocks.createExplainer.mockResolvedValue({ explainerId: 'exp-new', status: 'compiling' });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  if (originalCreateObjectURL) {
    URL.createObjectURL = originalCreateObjectURL;
  } else {
    delete (URL as unknown as { createObjectURL?: unknown }).createObjectURL;
  }
  if (originalRevokeObjectURL) {
    URL.revokeObjectURL = originalRevokeObjectURL;
  } else {
    delete (URL as unknown as { revokeObjectURL?: unknown }).revokeObjectURL;
  }
  HTMLAnchorElement.prototype.click = originalAnchorClick;
});

describe('papers list page', () => {
  it('renders hero, empty state, and a dismissible provider status pill', async () => {
    const { default: PapersPage } = await import('./page');
    render(<PapersPage />);

    expect(screen.getByRole('heading', { name: 'Research Papers' })).toBeInTheDocument();
    expect(
      screen.getByText('Turn a paper into an adaptive interactive explainer'),
    ).toBeInTheDocument();
    expect(await screen.findByTestId('papers-empty-state')).toHaveTextContent('No papers yet');
    expect(
      await screen.findByText(/Paper model ready · opencode_go · deepseek-v4.1-flash/),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Dismiss provider status/i }));
    expect(screen.queryByTestId('papers-provider-pill')).not.toBeInTheDocument();
  });

  it('submits a paper identifier, shows the new card, and surfaces add errors', async () => {
    const created = makeSummary({
      id: 'p10',
      title: 'Attention Is All You Need',
      status: 'queued',
      stage: 'queued',
      progress: 0,
      message: 'Queued for ingest',
      explainerId: null,
      explainerReady: false,
    });
    mocks.addPaper.mockResolvedValueOnce(created);
    mocks.addPaper.mockRejectedValueOnce(new Error('Pinned model invalid'));
    const { default: PapersPage } = await import('./page');
    render(<PapersPage />);
    await screen.findByTestId('papers-empty-state');

    const input = screen.getByLabelText(/arXiv ID, DOI, or paper URL/i);
    fireEvent.change(input, { target: { value: '1706.03762' } });
    fireEvent.click(screen.getByRole('button', { name: /^Add paper$/i }));

    await waitFor(() => expect(mocks.addPaper).toHaveBeenCalledWith('1706.03762'));
    expect(await screen.findByText('Attention Is All You Need')).toBeInTheDocument();
    expect(screen.getByTestId('paper-status-badge')).toHaveTextContent('Queued');

    fireEvent.change(input, { target: { value: 'bad-id' } });
    fireEvent.click(screen.getByRole('button', { name: /^Add paper$/i }));
    expect(await screen.findByText(/Pinned model invalid/)).toBeInTheDocument();
  });

  it('links papers to the viewer based on status and retries failed papers', async () => {
    const needsCal = makeSummary({
      id: 'p1',
      title: 'Needs calibration paper',
      status: 'needs_calibration',
      explainerId: null,
      explainerReady: false,
      progress: 100,
    });
    const ready = makeSummary({
      id: 'p2',
      title: 'Ready paper',
      status: 'ready',
      explainerId: 'exp2',
      explainerReady: true,
    });
    const failed = makeSummary({
      id: 'p3',
      title: 'Failed paper',
      status: 'failed',
      error: 'PDF download failed',
      explainerId: null,
      explainerReady: false,
    });
    mocks.listPapers.mockResolvedValue([needsCal, ready, failed]);
    mocks.retryIngest.mockResolvedValue(
      makeSummary({
        id: 'p3',
        title: 'Failed paper',
        status: 'queued',
        error: null,
        explainerId: null,
        explainerReady: false,
        progress: 0,
      }),
    );
    const { default: PapersPage } = await import('./page');
    render(<PapersPage />);

    expect(await screen.findByText('Needs calibration paper')).toBeInTheDocument();
    const calibrateLink = screen.getByRole('link', {
      name: /Calibrate & Explain: Needs calibration paper/i,
    });
    expect(calibrateLink).toHaveAttribute('href', '/papers/view?id=p1');
    const openLink = screen.getByRole('link', { name: /Open explainer: Ready paper/i });
    expect(openLink).toHaveAttribute('href', '/papers/view?id=p2');
    expect(screen.getByText('PDF download failed')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Retry processing Failed paper/i }));
    await waitFor(() => expect(mocks.retryIngest).toHaveBeenCalledWith('p3'));
    await waitFor(() =>
      expect(screen.getAllByTestId('paper-status-badge')[2]).toHaveTextContent('Queued'),
    );
  });

  it('validates and uploads a chosen PDF', async () => {
    const uploaded = makeSummary({
      id: 'p-upload',
      title: 'Local PDF paper',
      status: 'queued',
      sourceKind: 'pdf',
      sourceRef: 'local.pdf',
      explainerId: null,
      explainerReady: false,
    });
    mocks.uploadPdf.mockResolvedValue(uploaded);
    const { default: PapersPage } = await import('./page');
    render(<PapersPage />);
    await screen.findByTestId('papers-empty-state');

    const fileInput = screen.getByLabelText('Upload PDF') as HTMLInputElement;
    const file = new File(['%PDF-1.4 x'], 'local.pdf', { type: 'application/pdf' });
    fireEvent.change(fileInput, { target: { files: [file] } });
    expect(screen.getByText(/Selected: local\.pdf/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /^Upload paper$/i }));
    await waitFor(() => expect(mocks.uploadPdf).toHaveBeenCalledWith(file));
    expect(await screen.findByText('Local PDF paper')).toBeInTheDocument();
  });
});

describe('papers view page', () => {
  it('shows the empty state when no id query param is present', async () => {
    mocks.query = '';
    const { default: ViewPage } = await import('./view/page');
    render(<ViewPage />);

    expect(await screen.findByTestId('no-paper-selected')).toHaveTextContent(
      'No paper selected',
    );
    expect(mocks.getDetail).not.toHaveBeenCalled();
  });

  it('introduces calibration with prerequisites and the opt-in journal toggle', async () => {
    mocks.query = 'id=p1';
    mocks.getDetail.mockResolvedValue(needsCalibrationDetail());
    mocks.startCalibration.mockResolvedValue({
      calibrationId: 'cal1',
      step: {
        id: 'goal-1',
        kind: 'goal',
        index: 0,
        maxSteps: 5,
        estimatedTotal: 4,
        title: null,
        prompt: null,
        anchorDomainSeeds: [],
        suggestedDomains: [],
        conceptId: null,
        conceptTitle: null,
        conceptDescription: null,
        scenario: null,
        question: null,
        options: [],
        counterfactual: false,
        hint: null,
        minLength: null,
      },
      estimatedTotal: 4,
      maxSteps: 5,
      skippedConcepts: [],
      masteredSummary: null,
      anchorDomainSeeds: [],
      quickOverrideTiers: [],
      includeJournal: false,
      dag: [],
    } satisfies CalibrationStart);
    const { default: ViewPage } = await import('./view/page');
    render(<ViewPage />);

    expect(
      await screen.findByRole('heading', { name: /Calibrate before we build your explainer/i }),
    ).toBeInTheDocument();
    expect(screen.getByText('Uses KL regularization in a variational bound.')).toBeInTheDocument();
    const prereqs = screen.getByTestId('prerequisites-summary');
    expect(prereqs).toHaveTextContent('KL divergence');
    expect(prereqs).toHaveTextContent('mastered');
    expect(prereqs).toHaveTextContent('Attention');

    const journalToggle = screen.getByRole('checkbox', {
      name: /Include Self Journal for private analogies/i,
    });
    expect(journalToggle).not.toBeChecked();
    expect(
      screen.getByText(/excluded from public layers and downloads/i),
    ).toBeInTheDocument();

    fireEvent.click(journalToggle);
    expect(journalToggle).toBeChecked();

    fireEvent.click(screen.getByRole('button', { name: /^Start calibration$/i }));
    await waitFor(() => expect(mocks.startCalibration).toHaveBeenCalledWith('p1', true));
    expect(await screen.findByTestId('calibration-wizard')).toBeInTheDocument();
    expect(screen.getByText('What do you want from this paper?')).toBeInTheDocument();
  });

  it('runs the intro quick override, then compiles with includeJournal=false', async () => {
    mocks.query = 'id=p1';
    const compilingDetail = makeDetail({
      paper: makeSummary({
        status: 'compiling',
        stage: 'compiling',
        progress: 10,
        message: 'Drafting explanation',
        explainerId: null,
        explainerReady: false,
      }),
      calibration: { available: true, vector: makeVector({ quickOverride: true }) },
      explainers: [],
      latestExplainer: null,
    });
    mocks.getDetail
      .mockResolvedValueOnce(needsCalibrationDetail())
      .mockResolvedValue(compilingDetail);
    mocks.quickOverride.mockResolvedValue({
      done: true,
      nextStep: null,
      vector: makeVector({ depthTier: 'practitioner', quickOverride: true }),
      summary: 'Quick override applied.',
    } satisfies CalibrationAnswerResult);
    const { default: ViewPage } = await import('./view/page');
    render(<ViewPage />);

    expect(
      await screen.findByRole('heading', { name: /Calibrate before we build your explainer/i }),
    ).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole('button', { name: /Quick override: pick depth tier directly/i }),
    );
    expect(screen.getByTestId('quick-override-panel')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('radio', { name: /Practitioner/i }));
    fireEvent.click(screen.getByRole('button', { name: /Use this depth tier/i }));

    await waitFor(() =>
      expect(mocks.quickOverride).toHaveBeenCalledWith('p1', 'practitioner'),
    );
    await waitFor(() =>
      expect(mocks.createExplainer).toHaveBeenCalledWith('p1', undefined, false),
    );
    expect(await screen.findByTestId('compiling-progress')).toHaveTextContent(
      'Calibration complete — building your explainer…',
    );
    expect(screen.getByTestId('compiling-progress')).toHaveTextContent('Quick override applied.');
    expect(screen.getByTestId('compiling-progress')).toHaveTextContent('Running QA gate');
  });

  it('renders a sandboxed iframe, validates postMessage telemetry, saves insights, and downloads with strip_personal', async () => {
    stubDownloadApis();
    mocks.query = 'id=p1';
    mocks.getDetail.mockResolvedValue(makeDetail());
    mocks.saveInsight.mockResolvedValueOnce({ ok: true, savedToMemory: true });
    const { default: ViewPage } = await import('./view/page');
    render(<ViewPage />);

    const iframe = (await screen.findByTestId('explainer-iframe')) as HTMLIFrameElement;
    expect(iframe.getAttribute('sandbox')).toBe('allow-scripts allow-forms');
    expect(iframe.getAttribute('sandbox')).not.toContain('allow-same-origin');
    expect(iframe.getAttribute('referrerpolicy')).toBe('no-referrer');
    expect(iframe.getAttribute('src')).toBe('https://core.example/v1/papers/media/tok');
    expect(iframe.getAttribute('title')).toBe('Interactive explainer for Attention Is All You Need');
    expect(mocks.getViewToken).toHaveBeenCalledWith('p1', 'exp1', false);
    expect(screen.getByTestId('viewer-tier-badge')).toHaveTextContent('Practitioner');
    // Panel defaults closed on both mobile and desktop.
    expect(screen.queryByTestId('explainer-side-panel')).not.toBeInTheDocument();

    const frameWindow = { postMessage: vi.fn() } as unknown as Window & {
      postMessage: ReturnType<typeof vi.fn>;
    };
    Object.defineProperty(iframe, 'contentWindow', {
      configurable: true,
      value: frameWindow,
    });
    fireEvent.load(iframe);
    expect(frameWindow.postMessage).toHaveBeenCalledWith(
      expect.objectContaining({
        protocol: 'papers.v1',
        type: 'INIT_STATE',
        payload: expect.objectContaining({
          theme: expect.any(String),
          depthTier: 'practitioner',
          embedded: true,
        }),
      }),
      '*',
    );

    const dispatch = (data: unknown, source: MessageEventSource) => {
      act(() => {
        window.dispatchEvent(new MessageEvent('message', { data, source }));
      });
    };
    const frameSource = frameWindow as unknown as MessageEventSource;

    // Wrong source is ignored.
    dispatch({ protocol: 'papers.v1', type: 'CONFUSION_SIGNAL', payload: {} }, {} as MessageEventSource);
    expect(mocks.sendEvent).not.toHaveBeenCalled();

    // Wrong protocol and oversized messages are ignored.
    dispatch({ protocol: 'evil.v1', type: 'QUIZ_ANSWER', payload: {} }, frameSource);
    dispatch(
      {
        protocol: 'papers.v1',
        type: 'SAVE_INSIGHT',
        payload: { text: 'x'.repeat(70 * 1024) },
      },
      frameSource,
    );
    expect(mocks.sendEvent).not.toHaveBeenCalled();

    // TIER_CHANGE updates the host tier badge.
    dispatch(
      { protocol: 'papers.v1', type: 'TIER_CHANGE', payload: { depthTier: 'critic' } },
      frameSource,
    );
    expect(screen.getByTestId('viewer-tier-badge')).toHaveTextContent('Frontier Critic');

    // Accepted QUIZ_ANSWER sends telemetry and shows acknowledgement.
    dispatch(
      {
        protocol: 'papers.v1',
        type: 'QUIZ_ANSWER',
        payload: { question_id: 'q1', correct: true },
      },
      frameSource,
    );
    await waitFor(() =>
      expect(mocks.sendEvent).toHaveBeenCalledWith('p1', {
        explainerId: 'exp1',
        eventType: 'QUIZ_ANSWER',
        payload: { question_id: 'q1', correct: true },
      }),
    );
    expect(await screen.findByText(/Answer recorded — correct/i)).toBeInTheDocument();

    // EXPLAIN_SELECTION auto-opens panel, calls explainSelection API, and shows source badge.
    dispatch(
      {
        protocol: 'papers.v1',
        type: 'EXPLAIN_SELECTION',
        payload: {
          term: 'KL divergence',
          explanation: 'Artifact snippet.',
        },
      },
      frameSource,
    );
    expect(await screen.findByTestId('selected-explanation')).toHaveTextContent('KL divergence');
    await waitFor(() =>
      expect(mocks.explainSelection).toHaveBeenCalledWith(
        'p1',
        expect.objectContaining({
          text: 'Artifact snippet.',
          term: 'KL divergence',
          explainerId: 'exp1',
          depthTier: 'critic',
        }),
      ),
    );
    expect(screen.getByTestId('selected-explanation')).toHaveTextContent(
      'Measures how one distribution diverges from another.',
    );
    expect(screen.getByTestId('selection-source-badge')).toHaveTextContent('glossary');
    await waitFor(() =>
      expect(mocks.sendEvent).toHaveBeenCalledWith('p1', {
        explainerId: 'exp1',
        eventType: 'EXPLAIN_SELECTION',
        payload: expect.objectContaining({ term: 'KL divergence' }),
      }),
    );

    // Artifact selections that fail explainSelection fall back to payload text.
    mocks.explainSelection.mockRejectedValueOnce(new Error('offline'));
    dispatch(
      {
        protocol: 'papers.v1',
        type: 'EXPLAIN_SELECTION',
        payload: {
          section_id: 'mechanism',
          title: 'Selected passage',
          selected_text: 'Queries and keys are packed into matrices.',
        },
      },
      frameSource,
    );
    expect(await screen.findByTestId('selected-explanation')).toHaveTextContent(
      'Selected passage',
    );
    await waitFor(() =>
      expect(screen.getByTestId('selected-explanation')).toHaveTextContent(
        'Queries and keys are packed into matrices.',
      ),
    );

    // CONFUSION_SIGNAL shows the revisit confirmation.
    dispatch(
      { protocol: 'papers.v1', type: 'CONFUSION_SIGNAL', payload: { concept: 'KL' } },
      frameSource,
    );
    expect(await screen.findByText("Recorded — we'll revisit this.")).toBeInTheDocument();

    // SAVE_INSIGHT switches to Insights tab, forwards schema_tag, and sends INSIGHT_STATUS.
    dispatch(
      {
        protocol: 'papers.v1',
        type: 'SAVE_INSIGHT',
        payload: {
          text: 'Mode-seeking vs mode-covering matters.',
          schema_tag: 'mechanism',
        },
      },
      frameSource,
    );
    const draft = await screen.findByTestId('insight-draft');
    expect(draft).toBeInTheDocument();
    const insightText = screen.getByLabelText('Insight text') as HTMLTextAreaElement;
    expect(insightText.value).toBe('Mode-seeking vs mode-covering matters.');
    const memoryCheckbox = screen.getByRole('checkbox', { name: /Also save to memory/i });
    expect(memoryCheckbox).not.toBeChecked();
    fireEvent.click(memoryCheckbox);
    expect(memoryCheckbox).toBeChecked();
    fireEvent.click(screen.getByRole('button', { name: /Save & add to memory/i }));
    await waitFor(() =>
      expect(mocks.saveInsight).toHaveBeenCalledWith(
        'p1',
        expect.objectContaining({
          explainerId: 'exp1',
          text: 'Mode-seeking vs mode-covering matters.',
          schemaTag: 'mechanism',
          saveToMemory: true,
        }),
      ),
    );
    expect(await screen.findByTestId('saved-insight')).toHaveTextContent(
      'Saved and added to memory',
    );
    expect(frameWindow.postMessage).toHaveBeenCalledWith(
      expect.objectContaining({
        protocol: 'papers.v1',
        type: 'INSIGHT_STATUS',
        payload: expect.objectContaining({
          ok: true,
          status: 'saved',
          text: 'Mode-seeking vs mode-covering matters.',
        }),
      }),
      '*',
    );
    // Direct save must not re-emit the incoming SAVE_INSIGHT artifact event.
    expect(mocks.sendEvent).not.toHaveBeenCalledWith(
      'p1',
      expect.objectContaining({ eventType: 'SAVE_INSIGHT' }),
    );

    // More menu houses QA badge, strip-personal checkbox, and Download HTML.
    fireEvent.click(screen.getByRole('button', { name: /More actions/i }));
    expect(screen.getByTestId('viewer-more-menu')).toBeInTheDocument();
    expect(screen.getByText('QA passed')).toBeInTheDocument();
    const stripCheckbox = screen.getByRole('checkbox', {
      name: /Strip personal references on download/i,
    });
    expect(stripCheckbox).not.toBeChecked();
    fireEvent.click(screen.getByRole('button', { name: /Download HTML/i }));
    await waitFor(() =>
      expect(mocks.downloadExplainer).toHaveBeenCalledWith('p1', 'exp1', false),
    );
    fireEvent.click(stripCheckbox);
    expect(stripCheckbox).toBeChecked();
    fireEvent.click(screen.getByRole('button', { name: /Download HTML/i }));
    await waitFor(() =>
      expect(mocks.downloadExplainer).toHaveBeenCalledWith('p1', 'exp1', true),
    );
  });

  it('does not loop insight loading after a failure and retries via Refresh', async () => {
    mocks.query = 'id=p1';
    mocks.getDetail.mockResolvedValue(makeDetail());
    mocks.listInsights
      .mockReset()
      .mockRejectedValueOnce(new Error('Insights offline'))
      .mockResolvedValueOnce([
        { id: 'ins-1', text: 'Insight saved after retry', schemaTag: 'mechanism' },
      ]);
    const { default: ViewPage } = await import('./view/page');
    render(<ViewPage />);

    await screen.findByTestId('explainer-iframe');
    fireEvent.click(screen.getByRole('button', { name: /Show panel/i }));
    fireEvent.click(screen.getByRole('tab', { name: /Insights/i }));

    expect(await screen.findByText('Insights offline')).toBeInTheDocument();
    // Let pending effects settle; the failed auto-load must not refetch in a loop.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(mocks.listInsights).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Insights offline')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /^Refresh$/i }));
    await waitFor(() => expect(mocks.listInsights).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('Insight saved after retry')).toBeInTheDocument();
    expect(screen.queryByText('Insights offline')).not.toBeInTheDocument();
  });

  it('offers a Generate explainer button when a ready paper has calibration but no artifact', async () => {
    mocks.query = 'id=p1';
    mocks.getDetail.mockResolvedValue(
      makeDetail({
        paper: makeSummary({ status: 'ready', explainerId: null, explainerReady: false }),
        explainers: [],
        latestExplainer: null,
      }),
    );
    const { default: ViewPage } = await import('./view/page');
    render(<ViewPage />);

    const button = await screen.findByRole('button', { name: /Generate explainer/i });
    fireEvent.click(button);
    await waitFor(() =>
      expect(mocks.createExplainer).toHaveBeenCalledWith('p1', undefined, false),
    );
  });

  it('supports search and clickable active cards with quality/warning badges on /papers', async () => {
    mocks.listPapers.mockResolvedValue([
      makeSummary({
        id: 'p-active',
        title: 'Long Active Paper Title',
        status: 'analyzing',
        progress: 45,
        qualityTier: 'partial',
        warnings: ['Missing figure'],
        explainerId: null,
        explainerReady: false,
      }),
    ]);
    mocks.searchPapers.mockResolvedValue([
      {
        paperId: 'p-active',
        title: 'Long Active Paper Title',
        snippet: 'Matched abstract snippet',
        score: 0.9,
      },
    ]);
    const { default: PapersPage } = await import('./page');
    render(<PapersPage />);

    const activeCard = await screen.findByRole('link', {
      name: /View progress: Long Active Paper Title/i,
    });
    expect(activeCard).toHaveAttribute('href', '/papers/view?id=p-active');
    expect(screen.getByText('partial')).toBeInTheDocument();
    expect(screen.getByText('1 warning')).toBeInTheDocument();

    const searchInput = screen.getByLabelText('Search papers');
    fireEvent.change(searchInput, { target: { value: 'abstract' } });
    await waitFor(() => expect(mocks.searchPapers).toHaveBeenCalledWith('abstract', 12));
    expect(await screen.findByText('Matched abstract snippet')).toBeInTheDocument();
  });

  it('supports focus mode, disables strip_personal when publicAvailable is false, sends SET_THEME, and shows fallback warning', async () => {
    let mediaChangeHandler: ((event: { matches: boolean }) => void) | null = null;
    const origMatchMedia = window.matchMedia;
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: query.includes('dark') ? false : false,
      media: query,
      addEventListener: (_event: string, cb: (event: { matches: boolean }) => void) => {
        if (query.includes('dark')) mediaChangeHandler = cb;
      },
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      onchange: null,
      dispatchEvent: vi.fn(),
    }));
    try {
      mocks.query = 'id=p1';
      mocks.getDetail.mockResolvedValue(
        makeDetail({
          explainers: [
            makeExplainer({
              publicAvailable: false,
              blueprintSource: 'deterministic_fallback',
            }),
          ],
          latestExplainer: makeExplainer({
            publicAvailable: false,
            blueprintSource: 'deterministic_fallback',
          }),
        }),
      );
      mocks.getViewToken.mockResolvedValue({
        token: 'tok',
        url: 'https://core.example/v1/papers/media/tok',
        explainerId: 'exp1',
        paperId: 'p1',
        sizeBytes: 2048,
        qaOk: true,
        publicAvailable: false,
      });

      const { default: ViewPage } = await import('./view/page');
      render(<ViewPage />);

      const iframe = (await screen.findByTestId('explainer-iframe')) as HTMLIFrameElement;
      const frameWindow = { postMessage: vi.fn() } as unknown as Window & {
        postMessage: ReturnType<typeof vi.fn>;
      };
      Object.defineProperty(iframe, 'contentWindow', {
        configurable: true,
        value: frameWindow,
      });

      // Fallback warning button appears in header.
      expect(screen.getByText('Fallback')).toBeInTheDocument();

      // OS theme change sends SET_THEME and never clobbers depthTier via INIT_STATE.
      expect(mediaChangeHandler).not.toBeNull();
      act(() => {
        mediaChangeHandler?.({ matches: true });
      });
      expect(frameWindow.postMessage).toHaveBeenCalledWith(
        { protocol: 'papers.v1', type: 'SET_THEME', payload: { theme: 'dark' } },
        '*',
      );
      expect(frameWindow.postMessage).not.toHaveBeenCalledWith(
        expect.objectContaining({ type: 'INIT_STATE' }),
        '*',
      );

      // More menu disables strip_personal when publicAvailable is false.
      fireEvent.click(screen.getByRole('button', { name: /More actions/i }));
      const stripCheckbox = screen.getByRole('checkbox', {
        name: /Strip personal references on download/i,
      });
      expect(stripCheckbox).toBeDisabled();
      expect(screen.getByText(/Public copy is unavailable/i)).toBeInTheDocument();

      // Focus mode hides the host bar and exposes Exit focus button.
      fireEvent.click(screen.getByRole('menuitem', { name: /Focus mode/i }));
      expect(screen.queryByRole('button', { name: /More actions/i })).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: /Exit focus mode/i }));
      expect(screen.getByRole('button', { name: /More actions/i })).toBeInTheDocument();
    } finally {
      window.matchMedia = origMatchMedia;
    }
  });

  it('shows session-expired recovery banner if READY does not arrive after iframe load', async () => {
    vi.useFakeTimers();
    try {
      mocks.query = 'id=p1';
      mocks.getDetail.mockResolvedValue(makeDetail());
      const { default: ViewPage } = await import('./view/page');
      render(<ViewPage />);

      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      const iframe = screen.getByTestId('explainer-iframe');
      fireEvent.load(iframe);

      act(() => {
        vi.advanceTimersByTime(8100);
      });
      expect(screen.getByTestId('session-expired-banner')).toHaveTextContent(
        'Session expired — Reload view',
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it('does not show session-expired banner when READY arrives before iframe load', async () => {
    vi.useFakeTimers();
    try {
      mocks.query = 'id=p1';
      mocks.getDetail.mockResolvedValue(makeDetail());
      const { default: ViewPage } = await import('./view/page');
      render(<ViewPage />);

      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      const iframe = screen.getByTestId('explainer-iframe') as HTMLIFrameElement;
      const frameWindow = { postMessage: vi.fn() } as unknown as Window & {
        postMessage: ReturnType<typeof vi.fn>;
      };
      Object.defineProperty(iframe, 'contentWindow', {
        configurable: true,
        value: frameWindow,
      });

      // Artifact posts READY on DOMContentLoaded, which can beat iframe onLoad.
      act(() => {
        window.dispatchEvent(
          new MessageEvent('message', {
            data: { protocol: 'papers.v1', type: 'READY', payload: {} },
            source: frameWindow as unknown as MessageEventSource,
          }),
        );
      });
      fireEvent.load(iframe);

      act(() => {
        vi.advanceTimersByTime(8100);
      });
      expect(screen.queryByTestId('session-expired-banner')).not.toBeInTheDocument();
      expect(frameWindow.postMessage).toHaveBeenCalledWith(
        expect.objectContaining({ protocol: 'papers.v1', type: 'INIT_STATE' }),
        '*',
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows only error (never success) when blob download trigger fails', async () => {
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      writable: true,
      value: vi.fn(() => {
        throw new Error('blocked');
      }),
    });
    mocks.query = 'id=p1';
    mocks.getDetail.mockResolvedValue(makeDetail());
    const { default: ViewPage } = await import('./view/page');
    render(<ViewPage />);

    await screen.findByTestId('explainer-iframe');
    fireEvent.click(screen.getByRole('button', { name: /More actions/i }));
    fireEvent.click(screen.getByRole('button', { name: /Download HTML/i }));

    expect(
      await screen.findByText(/Your browser blocked the download trigger/i),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Downloaded paper-p1-exp1\.html/i)).not.toBeInTheDocument();
  });

  it('retries ingest (not compile) when a calibrated paper failed in the graph stage', async () => {
    mocks.query = 'id=p1';
    mocks.getDetail.mockResolvedValue(
      makeDetail({
        paper: makeSummary({
          status: 'failed',
          error: 'Graph indexing failed',
          lastFailedStage: 'graph',
          explainerId: null,
          explainerReady: false,
        }),
        lastFailedStage: 'graph',
        calibration: { available: true, vector: makeVector(), includeJournal: true },
        explainers: [],
        latestExplainer: null,
      }),
    );
    mocks.retryIngest.mockResolvedValue(
      makeSummary({
        id: 'p1',
        status: 'queued',
        stage: 'queued',
        error: null,
        lastFailedStage: null,
        explainerId: null,
        explainerReady: false,
        progress: 0,
      }),
    );
    const { default: ViewPage } = await import('./view/page');
    render(<ViewPage />);

    const retryBtn = await screen.findByRole('button', { name: /^Retry$/i });
    fireEvent.click(retryBtn);
    await waitFor(() => expect(mocks.retryIngest).toHaveBeenCalledWith('p1'));
    expect(mocks.createExplainer).not.toHaveBeenCalled();
  });

  it('retries compile (not ingest) after refresh when calibration vector or lastFailedStage indicates compile failure', async () => {
    mocks.query = 'id=p1';
    mocks.getDetail.mockResolvedValue(
      makeDetail({
        paper: makeSummary({
          status: 'failed',
          error: 'Compile timed out',
          lastFailedStage: 'compiling',
          explainerId: null,
          explainerReady: false,
        }),
        lastFailedStage: 'compiling',
        calibration: { available: true, vector: makeVector(), includeJournal: true },
        explainers: [],
        latestExplainer: null,
      }),
    );
    const { default: ViewPage } = await import('./view/page');
    render(<ViewPage />);

    const retryBtn = await screen.findByRole('button', { name: /^Retry$/i });
    fireEvent.click(retryBtn);
    await waitFor(() =>
      expect(mocks.createExplainer).toHaveBeenCalledWith('p1', undefined, true),
    );
    expect(mocks.retryIngest).not.toHaveBeenCalled();
  });

  it('uses alertdialog for regenerate confirmation and strips old ?explainer= param when new explainer is ready', async () => {
    mocks.query = 'id=p1&explainer=exp1';
    mocks.getDetail
      .mockResolvedValueOnce(makeDetail())
      .mockResolvedValueOnce(
        makeDetail({
          paper: makeSummary({ status: 'ready', explainerId: 'exp-new', explainerReady: true }),
          explainers: [makeExplainer({ explainerId: 'exp-new' }), makeExplainer({ explainerId: 'exp1' })],
          latestExplainer: makeExplainer({ explainerId: 'exp-new' }),
        }),
      );
    mocks.createExplainer.mockResolvedValue({ explainerId: 'exp-new', status: 'compiling' });
    const { default: ViewPage } = await import('./view/page');
    render(<ViewPage />);

    await screen.findByTestId('explainer-iframe');
    fireEvent.click(screen.getByRole('button', { name: /More actions/i }));
    fireEvent.click(screen.getByRole('menuitem', { name: /Regenerate/i }));

    expect(screen.getByRole('alertdialog')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Confirm regenerate/i }));

    await waitFor(() => expect(mocks.createExplainer).toHaveBeenCalledWith('p1', undefined, false));
    await waitFor(() => expect(mocks.replace).toHaveBeenCalledWith('/papers/view?id=p1'));
  });
});
