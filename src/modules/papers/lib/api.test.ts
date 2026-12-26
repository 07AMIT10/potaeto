import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  PapersApi,
  PapersApiError,
  messageFromPapersErrorBody,
  normalizeCalibrationStart,
  normalizePaperDetail,
  parseContentDispositionFilename,
} from './api';

const BASE = 'https://core.example';

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json', ...headers },
  });
}

function mockFetch() {
  return vi.fn<typeof fetch>();
}

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
});

describe('PapersApi requests', () => {
  it('lists papers with credentials, JSON headers, and device bearer token', async () => {
    localStorage.setItem('potaeto_device_token', 'dev-token-1');
    const fetchMock = mockFetch().mockResolvedValue(
      jsonResponse({
        papers: [
          {
            id: 'p1',
            title: 'Attention Is All You Need',
            authors: ['A. Author', 'B. Author'],
            status: 'analyzing',
            stage: 'analyzing',
            progress: 0.42,
            message: 'Reading figures',
            source_kind: 'arxiv',
            source_ref: '1706.03762',
            created_at: '2026-01-02T03:04:05Z',
            updated_at: '2026-01-02T03:05:06Z',
            explainer_id: null,
            explainer_ready: false,
          },
        ],
      }),
    );
    vi.stubGlobal('fetch', fetchMock);
    const api = new PapersApi(BASE);
    const papers = await api.listPapers();

    expect(fetchMock).toHaveBeenCalledWith(
      `${BASE}/v1/papers`,
      expect.objectContaining({
        credentials: 'include',
        headers: expect.objectContaining({
          'Content-Type': 'application/json',
          Authorization: 'Bearer dev-token-1',
        }),
      }),
    );
    expect(papers).toHaveLength(1);
    expect(papers[0]).toMatchObject({
      id: 'p1',
      title: 'Attention Is All You Need',
      authors: ['A. Author', 'B. Author'],
      status: 'analyzing',
      progress: 42,
      error: null,
      sourceKind: 'arxiv',
      sourceRef: '1706.03762',
      createdAt: '2026-01-02T03:04:05Z',
      updatedAt: '2026-01-02T03:05:06Z',
      explainerId: null,
      explainerReady: false,
    });
  });

  it('adds a paper via POST /v1/papers with the input body', async () => {
    const fetchMock = mockFetch().mockResolvedValue(
      jsonResponse(
        {
          id: 'p2',
          title: 'ResNet',
          authors: ['K. He'],
          status: 'queued',
          stage: 'queued',
          progress: 0,
          source_kind: 'arxiv',
          source_ref: '1512.03385',
          explainer_ready: false,
        },
        201,
      ),
    );
    vi.stubGlobal('fetch', fetchMock);
    const api = new PapersApi(BASE);
    const created = await api.addPaper('  1512.03385  ');

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`${BASE}/v1/papers`);
    expect(init?.method).toBe('POST');
    expect(JSON.parse(String(init?.body))).toEqual({ input: '1512.03385' });
    expect(created.id).toBe('p2');
    expect(created.status).toBe('queued');
  });

  it('uploads a PDF as multipart without manually setting Content-Type', async () => {
    const fetchMock = mockFetch().mockResolvedValue(
      jsonResponse(
        {
          id: 'p3',
          title: 'Uploaded paper',
          authors: [],
          status: 'queued',
          source_kind: 'pdf',
          source_ref: 'paper.pdf',
          explainer_ready: false,
        },
        201,
      ),
    );
    vi.stubGlobal('fetch', fetchMock);
    const api = new PapersApi(BASE);
    const file = new File(['%PDF-1.4 test'], 'paper.pdf', { type: 'application/pdf' });
    const created = await api.uploadPdf(file, 'My title');

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`${BASE}/v1/papers/upload`);
    expect(init?.method).toBe('POST');
    expect(init?.credentials).toBe('include');
    const headers = (init?.headers ?? {}) as Record<string, string>;
    expect(headers['Content-Type']).toBeUndefined();
    expect(init?.body).toBeInstanceOf(FormData);
    const form = init?.body as FormData;
    expect((form.get('file') as File).name).toBe('paper.pdf');
    expect(form.get('title')).toBe('My title');
    expect(created.id).toBe('p3');
    expect(created.sourceKind).toBe('pdf');
  });

  it('extracts FastAPI detail and nested error messages', async () => {
    const api = new PapersApi(BASE);
    vi.stubGlobal(
      'fetch',
      mockFetch()
        .mockResolvedValueOnce(jsonResponse({ detail: 'Pinned model invalid' }, 502))
        .mockResolvedValueOnce(jsonResponse({ error: { message: 'Quota exceeded' } }, 429))
        .mockResolvedValueOnce(
          jsonResponse({ detail: [{ loc: ['body', 'input'], msg: 'field required' }] }, 422),
        )
        .mockResolvedValueOnce(jsonResponse({ detail: 'Pinned model invalid' }, 502)),
    );

    await expect(api.addPaper('bad')).rejects.toMatchObject({
      name: 'PapersApiError',
      message: 'Pinned model invalid',
      status: 502,
    });
    await expect(api.listPapers()).rejects.toMatchObject({
      message: 'Quota exceeded',
      status: 429,
    });
    await expect(api.getConfig()).rejects.toMatchObject({
      message: 'body.input: field required',
      status: 422,
    });
    await expect(api.addPaper('bad')).rejects.toBeInstanceOf(PapersApiError);
    expect(messageFromPapersErrorBody({ error: { message: 'Nope' } })).toBe('Nope');
  });

  it('normalizes paper detail, calibration vector, explainers, and anonymous latest fallback', async () => {
    const fetchMock = mockFetch().mockResolvedValue(
      jsonResponse({
        paper: {
          id: 'p1',
          title: 'Paper',
          authors: 'A. Author; B. Author',
          status: 'needs_calibration',
          progress: 100,
          source_kind: 'arxiv',
          source_ref: '1706.03762',
          explainer_ready: false,
        },
        metadata: {
          title: 'Paper full title',
          authors: [{ name: 'A. Author' }, { name: 'B. Author' }],
          abstract: 'An abstract.',
          year: '2017',
          venue: 'NeurIPS',
          doi: '10.1000/x',
          arxiv_id: '1706.03762',
          categories: ['cs.CL'],
        },
        structural: {
          description: 'A transformer architecture.',
          mechanism_summary: 'Self-attention replaces recurrence.',
          mechanism_tags: ['attention'],
          domain_tags: ['ml'],
        },
        prerequisites: [
          { concept_id: 'softmax', title: 'Softmax', mastered: true, stage: 'working' },
          { concept_id: 'attention', title: 'Attention', mastered: false },
        ],
        figures: [
          {
            id: 'fig1',
            label: 'Figure 1',
            caption: 'Architecture',
            image_url: '/v1/papers/media/fig1',
            page: 2,
            analysis: { kind: 'diagram' },
          },
        ],
        tables: [{ id: 't1', label: 'Table 1', caption: 'Results', html: '<table></table>', page: 7 }],
        equations: [{ id: 'e1', label: '(1)', raw_latex: 'QK^T', context: 'attention', page: 3 }],
        calibration: {
          available: true,
          vector: {
            goal: 'first_principles',
            depth_tier: 'practitioner',
            anchor_domains: ['control_theory'],
            dag_mastery: { softmax: 0.92, attention: 0.4 },
            skip_concepts: ['softmax'],
            ioed_flags: ['attention'],
            misconceptions: [{ text: 'confused Q and K' }],
            quick_override: false,
            calibrated_at: '2026-01-02T00:00:00Z',
          },
        },
        explainers: [
          {
            explainer_id: 'exp1',
            created_at: '2026-01-03T00:00:00Z',
            qa_ok: true,
            size_bytes: 12345,
            view_url: '/v1/papers/media/tok1',
            download_url: '/v1/papers/p1/explainers/exp1/download',
            public_download_url: '/v1/papers/p1/explainers/exp1/download?strip_personal=true',
          },
        ],
        latest_explainer: 'exp1',
        qa_report: { ok: true, errors: [], warnings: ['No figures'], generated_at: '2026-01-03' },
      }),
    );
    vi.stubGlobal('fetch', fetchMock);
    const api = new PapersApi(BASE);
    const detail = await api.getDetail('p1');

    expect(detail.paper.id).toBe('p1');
    expect(detail.paper.authors).toEqual(['A. Author', 'B. Author']);
    expect(detail.metadata.year).toBe(2017);
    expect(detail.metadata.arxivId).toBe('1706.03762');
    expect(detail.structural.mechanismSummary).toBe('Self-attention replaces recurrence.');
    expect(detail.prerequisites.map((p) => [p.conceptId, p.mastered])).toEqual([
      ['softmax', true],
      ['attention', false],
    ]);
    expect(detail.figures[0]).toMatchObject({
      id: 'fig1',
      imageUrl: '/v1/papers/media/fig1',
      page: 2,
    });
    expect(detail.equations[0].rawLatex).toBe('QK^T');
    expect(detail.calibration.available).toBe(true);
    expect(detail.calibration.vector).toMatchObject({
      goal: 'first_principles',
      depthTier: 'practitioner',
      anchorDomains: ['control_theory'],
      dagMastery: { softmax: 0.92, attention: 0.4 },
      skipConcepts: ['softmax'],
      ioedFlags: ['attention'],
      misconceptions: ['confused Q and K'],
      quickOverride: false,
    });
    expect(detail.explainers[0]).toMatchObject({
      explainerId: 'exp1',
      qaOk: true,
      sizeBytes: 12345,
      viewTokenUrl: '/v1/papers/media/tok1',
    });
    expect(detail.latestExplainer?.explainerId).toBe('exp1');
    expect(detail.qa?.ok).toBe(true);
    expect(detail.qa?.warnings).toEqual(['No figures']);

    // Pure normalizer tolerates missing fields and falls back latest explainer.
    const minimal = normalizePaperDetail({
      paper: { id: 'p9', status: 'ready' },
      explainers: [{ explainer_id: 'exp9', qa_ok: true, size_bytes: 1 }],
    });
    expect(minimal.latestExplainer?.explainerId).toBe('exp9');
    expect(minimal.figures).toEqual([]);
    expect(minimal.structural.description).toBe('');
  });

  it('starts calibration and normalizes wizard payload fields', async () => {
    const fetchMock = mockFetch().mockResolvedValue(
      jsonResponse({
        calibration_id: 'cal1',
        step: {
          step_id: 'step-1',
          kind: 'anchor_domains',
          index: 1,
          estimated_total: 4,
          max_steps: 5,
          suggested_domains: [
            { domain: 'control_theory', label: 'Control theory', source: 'memories', weight: 0.8 },
          ],
          anchor_domain_seeds: ['control_theory'],
        },
        estimated_total: 4,
        max_steps: 5,
        skipped_concepts: ['kl'],
        mastered_summary: {
          count: 1,
          concepts: [
            {
              concept_id: 'kl',
              name: 'KL divergence',
              stage: 'working',
              retrievability: 0.91,
            },
          ],
          skipped_concepts: ['kl'],
        },
        anchor_domain_seeds: ['control_theory'],
        suggested_domains: [
          { domain: 'control_theory', label: 'Control theory', source: 'memories', weight: 0.8 },
        ],
        quick_override_tiers: ['eli12', 'first_principles', 'practitioner', 'critic'],
        include_journal: true,
        dag: [{ concept_id: 'kl', title: 'KL', parents: ['entropy'], mastered: true }],
      }),
    );
    vi.stubGlobal('fetch', fetchMock);
    const api = new PapersApi(BASE);
    const start = await api.startCalibration('p1', true);

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`${BASE}/v1/papers/p1/calibration/start`);
    expect(init?.method).toBe('POST');
    expect(JSON.parse(String(init?.body))).toEqual({ include_journal: true });

    expect(start.calibrationId).toBe('cal1');
    expect(start.step).toMatchObject({
      id: 'step-1',
      kind: 'anchor_domains',
      index: 1,
      estimatedTotal: 4,
      maxSteps: 5,
    });
    expect(start.step?.anchorDomainSeeds[0]).toMatchObject({
      domain: 'control_theory',
      label: 'Control theory',
      source: 'memories',
    });
    expect(start.skippedConcepts[0]).toMatchObject({
      conceptId: 'kl',
      title: 'KL divergence',
      stage: 'working',
      retrievability: 0.91,
    });
    expect(start.skippedConcepts[0].reason).toMatch(/Mastered/i);
    expect(start.masteredSummary?.masteredCount).toBe(1);
    expect(start.masteredSummary?.skipped[0]).toMatchObject({
      conceptId: 'kl',
      title: 'KL divergence',
      stage: 'working',
      retrievability: 0.91,
    });
    expect(start.quickOverrideTiers.map((t) => t.id)).toEqual([
      'eli12',
      'first_principles',
      'practitioner',
      'critic',
    ]);
    expect(start.includeJournal).toBe(true);
    expect(start.dag[0]).toMatchObject({ conceptId: 'kl', parents: ['entropy'], mastered: true });

    // Probe step normalization: 4 options, counterfactual flag, index preserved.
    const probeStart = normalizeCalibrationStart({
      calibration_id: 'cal2',
      step: {
        step_id: 's3',
        kind: 'counterfactual',
        index: 2,
        concept_id: 'kl',
        concept_title: 'KL divergence',
        scenario: 'What breaks if tau -> 0?',
        options: [{ text: 'A' }, 'B', { label: 'C' }, 'D'],
      },
      estimated_total: 5,
      max_steps: 5,
    });
    expect(probeStart.step).toMatchObject({
      id: 's3',
      kind: 'counterfactual',
      index: 2,
      conceptId: 'kl',
      conceptTitle: 'KL divergence',
      options: ['A', 'B', 'C', 'D'],
      counterfactual: true,
    });
  });

  it('submits calibration answers and applies quick override body fields', async () => {
    const fetchMock = mockFetch()
      .mockResolvedValueOnce(
        jsonResponse({
          done: false,
          next_step: {
            step_id: 's2',
            kind: 'probe',
            index: 1,
            concept_id: 'kl',
            scenario: 'Scenario',
            options: ['a', 'b', 'c', 'd'],
          },
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          done: true,
          vector: {
            goal: 'critique',
            depth_tier: 'critic',
            anchor_domains: ['control_theory'],
            skip_concepts: [],
            ioed_flags: [],
            misconceptions: [],
            quick_override: true,
          },
          summary: 'Quick override applied',
        }),
      );
    vi.stubGlobal('fetch', fetchMock);
    const api = new PapersApi(BASE);
    const answerResult = await api.answerCalibration('p1', 'cal1', 's1', {
      goal: 'critique',
    });
    expect(fetchMock.mock.calls[0][0]).toBe(`${BASE}/v1/papers/p1/calibration/answer`);
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({
      calibration_id: 'cal1',
      step_id: 's1',
      answer: { goal: 'critique' },
    });
    expect(answerResult.done).toBe(false);
    expect(answerResult.nextStep).toMatchObject({
      id: 's2',
      kind: 'probe',
      options: ['a', 'b', 'c', 'd'],
    });

    const override = await api.quickOverride('p1', 'critic', 'critique', ['control_theory']);
    expect(fetchMock.mock.calls[1][0]).toBe(`${BASE}/v1/papers/p1/calibration/override`);
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toEqual({
      depth_tier: 'critic',
      goal: 'critique',
      anchor_domains: ['control_theory'],
    });
    expect(override.done).toBe(true);
    expect(override.vector?.depthTier).toBe('critic');
    expect(override.vector?.quickOverride).toBe(true);
    expect(override.summary).toBe('Quick override applied');
  });

  it('creates explainers, mints view tokens, and sends events/insights with wire names', async () => {
    const fetchMock = mockFetch()
      .mockResolvedValueOnce(jsonResponse({ explainer_id: 'exp2', status: 'compiling' }))
      .mockResolvedValueOnce(
        jsonResponse({
          token: 'signed-token',
          url: '/v1/papers/media/signed-token',
          explainer_id: 'exp2',
          paper_id: 'p1',
          size_bytes: 4096,
          qa_ok: true,
        }),
      )
      .mockResolvedValueOnce(jsonResponse({ ok: true }))
      .mockResolvedValueOnce(jsonResponse({ ok: true, saved_to_memory: true }));
    vi.stubGlobal('fetch', fetchMock);
    const api = new PapersApi(BASE);

    const created = await api.createExplainer('p1', 'cal1', true);
    expect(fetchMock.mock.calls[0][0]).toBe(`${BASE}/v1/papers/p1/explainers`);
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({
      calibration_id: 'cal1',
      include_journal: true,
    });
    expect(created).toEqual({ explainerId: 'exp2', status: 'compiling' });

    const token = await api.getViewToken('p1', 'exp2', false);
    expect(fetchMock.mock.calls[1][0]).toBe(
      `${BASE}/v1/papers/p1/explainers/exp2/view-token`,
    );
    expect(token).toMatchObject({
      token: 'signed-token',
      url: `${BASE}/v1/papers/media/signed-token`,
      explainerId: 'exp2',
      paperId: 'p1',
      sizeBytes: 4096,
      qaOk: true,
    });

    await api.sendEvent('p1', {
      explainerId: 'exp2',
      eventType: 'QUIZ_ANSWER',
      payload: { correct: true },
    });
    expect(fetchMock.mock.calls[2][0]).toBe(`${BASE}/v1/papers/p1/events`);
    expect(JSON.parse(String(fetchMock.mock.calls[2][1]?.body))).toEqual({
      explainer_id: 'exp2',
      event_type: 'QUIZ_ANSWER',
      payload: { correct: true },
    });

    const insight = await api.saveInsight('p1', {
      explainerId: 'exp2',
      analogyId: 'an1',
      text: 'My insight',
      saveToMemory: true,
    });
    expect(fetchMock.mock.calls[3][0]).toBe(`${BASE}/v1/papers/p1/insights`);
    expect(JSON.parse(String(fetchMock.mock.calls[3][1]?.body))).toEqual({
      explainer_id: 'exp2',
      analogy_id: 'an1',
      text: 'My insight',
      save_to_memory: true,
    });
    expect(insight).toEqual({ ok: true, savedToMemory: true });
  });

  it('downloads the explainer blob with strip_personal query and parses filename', async () => {
    const fetchMock = mockFetch().mockResolvedValue(
      new Response('<html>artifact</html>', {
        status: 200,
        headers: {
          'content-type': 'text/html; charset=utf-8',
          'content-disposition':
            "attachment; filename=\"fallback.html\"; filename*=UTF-8''paper%20public.html",
        },
      }),
    );
    vi.stubGlobal('fetch', fetchMock);
    const api = new PapersApi(BASE);
    const download = await api.downloadExplainer('p1', 'exp1', true);

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(
      `${BASE}/v1/papers/p1/explainers/exp1/download?strip_personal=true`,
    );
    expect(init?.credentials).toBe('include');
    expect(download.filename).toBe('paper public.html');
    expect(download.contentType).toBe('text/html; charset=utf-8');
    expect(download.sizeBytes).toBeGreaterThan(0);
    expect(await download.blob.text()).toBe('<html>artifact</html>');

    const normalApi = new PapersApi(BASE);
    vi.stubGlobal(
      'fetch',
      mockFetch().mockResolvedValue(
        new Response('<html>personal</html>', { status: 200 }),
      ),
    );
    const personal = await normalApi.downloadExplainer('p1', 'exp1', false);
    expect(fetch).toHaveBeenCalledWith(
      `${BASE}/v1/papers/p1/explainers/exp1/download?strip_personal=false`,
      expect.anything(),
    );
    expect(personal.filename).toBe('paper-p1-exp1.html');
    expect(parseContentDispositionFilename('attachment; filename="x.html"')).toBe('x.html');
    expect(parseContentDispositionFilename(null)).toBeNull();
  });

  it('mints a native download token URL for external-browser attachment saves', async () => {
    const fetchMock = mockFetch().mockResolvedValueOnce(
      jsonResponse({
        url: '/v1/papers/media/dl-token',
        filename: 'paper-explainer.html',
        size_bytes: 1234,
        strip_personal: true,
        qa_ok: true,
      }),
    );
    vi.stubGlobal('fetch', fetchMock);
    const api = new PapersApi(BASE);
    const token = await api.getDownloadToken('p1', 'exp1', true);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`${BASE}/v1/papers/p1/explainers/exp1/download-token?strip_personal=true`);
    expect(init?.credentials).toBe('include');
    expect(token.url).toBe(`${BASE}/v1/papers/media/dl-token`);
    expect(token.filename).toBe('paper-explainer.html');
    expect(token.sizeBytes).toBe(1234);
    expect(token.stripPersonal).toBe(true);
    expect(token.qaOk).toBe(true);
  });

  it('normalizes config caps and retries ingest', async () => {
    const fetchMock = mockFetch()
      .mockResolvedValueOnce(
        jsonResponse({
          provider: 'opencode_go',
          text_model: 'deepseek-v4.1-flash',
          vision_model: 'deepseek-v4.1-flash',
          configured: true,
          caps: { max_pdf_bytes: 1048576, max_pages: 50, max_artifact_bytes: 2048 },
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({ paper: { id: 'p1', status: 'queued', progress: 0 } }),
      );
    vi.stubGlobal('fetch', fetchMock);
    const api = new PapersApi(BASE);

    const config = await api.getConfig();
    expect(config).toMatchObject({
      provider: 'opencode_go',
      textModel: 'deepseek-v4.1-flash',
      visionModel: 'deepseek-v4.1-flash',
      configured: true,
      error: null,
    });
    expect(config.caps.maxPdfBytes).toBe(1048576);
    expect(config.caps.maxPages).toBe(50);

    const retried = await api.retryIngest('p1');
    expect(fetchMock.mock.calls[1][0]).toBe(`${BASE}/v1/papers/p1/ingest/retry`);
    expect(fetchMock.mock.calls[1][1]?.method).toBe('POST');
    expect(retried?.status).toBe('queued');
  });

  it('preserves optional metadata, expiry, public availability, and fallback fields', async () => {
    const fetchMock = mockFetch()
      .mockResolvedValueOnce(
        jsonResponse({
          paper: {
            id: 'p1',
            status: 'failed',
            warnings: ['Sparse table extraction'],
            quality_tier: 'partial',
            source_format: 'pdf',
            last_failed_stage: 'compiling',
          },
          calibration: {
            available: true,
            include_journal: true,
            vector: { goal: 'overview', depth_tier: 'eli12' },
          },
          explainers: [
            {
              explainer_id: 'exp1',
              qa_ok: true,
              size_bytes: 512,
              public_available: false,
              blueprint_source: 'deterministic_fallback',
              warnings: ['Fallback blueprint used'],
            },
          ],
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          token: 'vt',
          url: '/v1/papers/media/vt',
          explainer_id: 'exp1',
          paper_id: 'p1',
          size_bytes: 512,
          qa_ok: true,
          expires_at: 1900000123,
          public_available: false,
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          url: '/v1/papers/media/dt',
          filename: 'paper.html',
          size_bytes: 512,
          strip_personal: false,
          qa_ok: true,
          expires_at: 1900000456,
          public_available: false,
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          status: 'compiling',
          paper_id: 'p1',
          task_id: 'task-99',
          explainer_id: 'exp9',
        }),
      );
    vi.stubGlobal('fetch', fetchMock);
    const api = new PapersApi(BASE);

    const detail = await api.getDetail('p1');
    expect(detail.warnings).toEqual(['Sparse table extraction']);
    expect(detail.qualityTier).toBe('partial');
    expect(detail.sourceFormat).toBe('pdf');
    expect(detail.lastFailedStage).toBe('compiling');
    expect(detail.calibration.includeJournal).toBe(true);
    expect(detail.explainers[0]).toMatchObject({
      publicAvailable: false,
      blueprintSource: 'deterministic_fallback',
      warnings: ['Fallback blueprint used'],
    });

    const viewToken = await api.getViewToken('p1', 'exp1', false);
    expect(viewToken.expiresAt).toBe(1900000123);
    expect(viewToken.publicAvailable).toBe(false);

    const downloadToken = await api.getDownloadToken('p1', 'exp1', false);
    expect(downloadToken.expiresAt).toBe(1900000456);
    expect(downloadToken.publicAvailable).toBe(false);

    const created = await api.createExplainer('p1');
    expect(created).toEqual({
      explainerId: 'exp9',
      status: 'compiling',
      taskId: 'task-99',
      paperId: 'p1',
    });
  });

  it('lists insights, forwards schema_tag, explains selections, and suffixes public blob filenames', async () => {
    const fetchMock = mockFetch()
      .mockResolvedValueOnce(
        jsonResponse({
          insights: [
            {
              id: 'ins-1',
              text: 'Key symmetry insight',
              schema_tag: 'mechanism',
              created_at: '2026-02-01T00:00:00Z',
            },
          ],
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({ ok: true, saved_to_memory: false, id: 'ins-2', schema_tag: 'tradeoff' }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          title: 'Scaled dot-product',
          explanation: 'Dividing by sqrt(d_k) keeps softmax gradients healthy.',
          source: 'glossary',
        }),
      )
      .mockResolvedValueOnce(
        new Response('<html>public</html>', {
          status: 200,
          headers: { 'content-disposition': 'attachment; filename="attention.html"' },
        }),
      );
    vi.stubGlobal('fetch', fetchMock);
    const api = new PapersApi(BASE);

    const items = await api.listInsights('p1');
    expect(fetchMock.mock.calls[0][0]).toBe(`${BASE}/v1/papers/p1/insights`);
    expect(items).toEqual([
      {
        id: 'ins-1',
        text: 'Key symmetry insight',
        schemaTag: 'mechanism',
        createdAt: '2026-02-01T00:00:00Z',
      },
    ]);

    const saved = await api.saveInsight('p1', {
      explainerId: 'exp1',
      text: 'Tradeoff insight',
      schemaTag: 'tradeoff',
      sectionId: 'sec-2',
      saveToMemory: false,
    });
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toEqual({
      text: 'Tradeoff insight',
      save_to_memory: false,
      explainer_id: 'exp1',
      schema_tag: 'tradeoff',
      section_id: 'sec-2',
    });
    expect(saved).toEqual({
      ok: true,
      savedToMemory: false,
      id: 'ins-2',
      schemaTag: 'tradeoff',
    });

    const explained = await api.explainSelection('p1', {
      text: 'scaled dot-product',
      term: 'Attention',
      sectionId: 'sec-1',
      explainerId: 'exp1',
      depthTier: 'practitioner',
    });
    expect(fetchMock.mock.calls[2][0]).toBe(`${BASE}/v1/papers/p1/explain-selection`);
    expect(JSON.parse(String(fetchMock.mock.calls[2][1]?.body))).toEqual({
      text: 'scaled dot-product',
      term: 'Attention',
      section_id: 'sec-1',
      explainer_id: 'exp1',
      depth_tier: 'practitioner',
    });
    expect(explained).toEqual({
      title: 'Scaled dot-product',
      explanation: 'Dividing by sqrt(d_k) keeps softmax gradients healthy.',
      source: 'glossary',
    });

    const downloaded = await api.downloadExplainer('p1', 'exp1', true);
    expect(downloaded.filename).toBe('attention-public.html');
  });
});
