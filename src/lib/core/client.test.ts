import { afterEach, describe, expect, it, vi } from 'vitest';
import { CoreClient } from './client';
import type { TaskDetail, TaskSummary } from './types';

function sseResponse(body: string): Response {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(body));
      controller.close();
    },
  });
  return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('CoreClient', () => {
  it('parses SSE frames into AgentEvents', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        sseResponse('event: token\ndata: {"text":"hi"}\n\nevent: done\ndata: {"message_id":"m1"}\n\n')
      )
    );
    const client = new CoreClient({ baseUrl: 'http://core' });
    const events = [];
    for await (const event of client.chatStream({
      conversationId: 'c1',
      message: 'hello',
      clientMessageId: 'ulid1',
    })) {
      events.push(event);
    }
    expect(events).toEqual([
      { type: 'token', data: { text: 'hi' } },
      { type: 'done', data: { message_id: 'm1' } },
    ]);
  });

  it('treats an empty base URL as same-origin', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ id: 'e_potaeto' }));
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: '' });
    await client.getPrimaryAgent();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe('/v1/agent');
  });

  it('posts the chat stream with credentials and a snake_case body', async () => {
    const fetchMock = vi.fn().mockResolvedValue(sseResponse('event: done\ndata: {}\n\n'));
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core/' });
    for await (const _event of client.chatStream({
      conversationId: 'c1',
      message: 'hello',
      clientMessageId: 'ulid1',
    })) {
      // drain
    }
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://core/v1/chat/stream');
    expect(init.credentials).toBe('include');
    expect(JSON.parse(init.body as string)).toEqual({
      conversation_id: 'c1',
      message: 'hello',
      client_message_id: 'ulid1',
      voice_mode: false,
    });
  });

  it('sends voice_mode when the UI is speaking the reply', async () => {
    const fetchMock = vi.fn().mockResolvedValue(sseResponse('event: done\ndata: {}\n\n'));
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core/' });
    for await (const _event of client.chatStream({
      conversationId: 'c1',
      message: 'hello',
      voiceMode: true,
    })) {
      // drain
    }
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string).voice_mode).toBe(true);
  });

  it('uploads a vision image as multipart with bearer auth and no JSON content type', async () => {
    localStorage.setItem('potaeto_device_token', 'device-token');
    const result = {
      ok: true,
      description: 'A red mug on a wooden desk',
      telemetry: null,
      provider: 'openrouter',
      model: 'test/vision',
      dimensions: {
        original_width: 8000,
        original_height: 6000,
        processed_width: 1024,
        processed_height: 768,
      },
    };
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(result));
    vi.stubGlobal('fetch', fetchMock);

    const client = new CoreClient({ baseUrl: 'http://core' });
    const file = new File([new Uint8Array([0xff, 0xd8, 0xff])], 'desk.jpg', {
      type: 'image/jpeg',
    });
    const analyzed = await client.analyzeVisionFile(file, {
      prompt: 'What is on the desk?',
      includeTelemetry: false,
      maxDimension: 1024,
    });

    expect(analyzed.description).toBe('A red mug on a wooden desk');

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('http://core/v1/vision/analyze');
    expect(init.method).toBe('POST');
    expect(init.credentials).toBe('include');

    const headers = init.headers as Record<string, string>;
    expect(headers.Authorization).toBe('Bearer device-token');
    expect(
      Object.keys(headers).map((name) => name.toLowerCase()),
    ).not.toContain('content-type');

    const form = init.body as FormData;
    const uploaded = form.get('file') as File;
    expect(uploaded).toBeInstanceOf(File);
    expect(uploaded.name).toBe('desk.jpg');
    expect(uploaded.type).toBe('image/jpeg');
    expect(uploaded.size).toBe(file.size);
    expect(form.get('prompt')).toBe('What is on the desk?');
    expect(form.get('include_telemetry')).toBe('false');
    expect(form.get('max_dimension')).toBe('1024');
  });

  it('defaults include_telemetry for a vision upload and omits optional fields', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(jsonResponse({ ok: true, description: 'ok' }));
    vi.stubGlobal('fetch', fetchMock);

    const client = new CoreClient({ baseUrl: '' });
    const file = new File(['bytes'], 'photo.png', { type: 'image/png' });
    await client.analyzeVisionFile(file);

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect((init.headers as Record<string, string>).Authorization).toBeUndefined();
    const form = init.body as FormData;
    expect(form.get('include_telemetry')).toBe('true');
    expect(form.get('prompt')).toBeNull();
    expect(form.get('max_dimension')).toBeNull();
  });

  it('surfaces the server detail for a rejected vision upload', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse({ detail: 'Image exceeds the 40000000 pixel limit' }, 400),
      ),
    );

    const client = new CoreClient({ baseUrl: 'http://core' });
    const file = new File(['bytes'], 'huge.jpg', { type: 'image/jpeg' });

    await expect(client.analyzeVisionFile(file)).rejects.toThrow(
      /Image exceeds the 40000000 pixel limit/,
    );
  });

  it('lists tasks with a status filter and limit', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse([]));
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });
    await client.listTasks('running', 20);
    expect(fetchMock.mock.calls[0][0]).toBe('http://core/v1/tasks?status=running&limit=20');
  });

  it('defaults the task history to every status', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse([]));
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });
    await client.listTasks();
    expect(fetchMock.mock.calls[0][0]).toBe('http://core/v1/tasks?status=all');
  });

  it('creates a goal task with a snake_case body', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(
        jsonResponse({ id: 't1', title: 'Health report', status: 'queued', goal: 'check health' })
      );
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });

    const created: TaskSummary = await client.createTask({
      goal: 'check health',
      profile: 'ops',
      title: 'Health report',
    });

    expect(fetchMock.mock.calls[0][0]).toBe('http://core/v1/tasks');
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body as string)).toEqual({
      goal: 'check health',
      profile: 'ops',
      title: 'Health report',
    });
    expect(created.goal).toBe('check health');
  });

  it('normalizes task detail steps, artifacts, usage, and result', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({
        id: 't1',
        title: 'Health report',
        status: 'completed',
        goal: 'check health',
        profile: 'ops',
        result: 'All good',
        usage_json: '{"turns":2}',
        steps: [{ id: 's1', task_id: 't1', node_id: 'agent', status: 'completed' }],
        artifacts: [
          {
            id: 'a1',
            task_id: 't1',
            name: 'report.md',
            mime_type: 'text/markdown',
            size_bytes: 12,
          },
        ],
      })
    );
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });

    const detail: TaskDetail = await client.getTask('t1');

    expect(fetchMock.mock.calls[0][0]).toBe('http://core/v1/tasks/t1');
    expect(detail.result).toBe('All good');
    expect(detail.usage).toEqual({ turns: 2 });
    expect(detail.steps).toHaveLength(1);
    expect(detail.artifacts[0].name).toBe('report.md');
    expect(detail.artifact_count).toBe(1);
  });

  it('lists task artifacts from either array or wrapped responses', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        jsonResponse([
          { id: 'a1', task_id: 't1', name: 'report.md', mime_type: 'text/markdown', size_bytes: 3 },
        ])
      )
      .mockResolvedValueOnce(
        jsonResponse({
          artifacts: [
            { id: 'a2', task_id: 't1', name: 'notes.md', mime_type: 'text/markdown', size_bytes: 4 },
          ],
        })
      );
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });

    expect(await client.getTaskArtifacts('t1')).toHaveLength(1);
    expect(fetchMock.mock.calls[0][0]).toBe('http://core/v1/tasks/t1/artifacts');
    expect((await client.getTaskArtifacts('t1'))[0].name).toBe('notes.md');
  });

  it('builds an encoded artifact URL and reads raw markdown content', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response('# Report\n\nAll good.', {
        status: 200,
        headers: { 'Content-Type': 'text/markdown' },
      })
    );
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });

    expect(client.artifactUrl('t 1', 'a/1')).toBe(
      'http://core/v1/tasks/t%201/artifacts/a%2F1'
    );

    const artifact = await client.getTaskArtifact('t1', 'a1');
    expect(fetchMock.mock.calls[0][0]).toBe('http://core/v1/tasks/t1/artifacts/a1');
    expect(artifact.content).toBe('# Report\n\nAll good.');
    expect(artifact.mimeType).toBe('text/markdown');
  });

  it('authenticates approval and artifact requests with the device bearer', async () => {
    localStorage.setItem('potaeto_device_token', 'device-token');
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse([]))
      .mockResolvedValueOnce(
        jsonResponse({
          id: 'appr_1',
          tool_name: 'run_command',
          arguments: { command: 'pwd' },
          status: 'rejected',
        })
      )
      .mockResolvedValueOnce(
        new Response('# Report', {
          status: 200,
          headers: { 'Content-Type': 'text/markdown' },
        })
      );
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });

    await client.getPendingApprovals();
    await client.resolveApproval('appr_1', 'rejected');
    const artifact = await client.getTaskArtifact('t1', 'a1');

    for (const [url, init] of fetchMock.mock.calls as Array<[string, RequestInit]>) {
      expect(url.startsWith('http://core/v1/')).toBe(true);
      expect(init.credentials).toBe('include');
      expect((init.headers as Record<string, string>).Authorization).toBe(
        'Bearer device-token'
      );
    }
    expect(JSON.parse((fetchMock.mock.calls[1][1] as RequestInit).body as string)).toEqual({
      decision: 'rejected',
    });
    expect(artifact.content).toBe('# Report');
  });

  it('does not invent a bearer when the device is not paired', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse([]));
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });

    await client.getPendingApprovals();

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect((init.headers as Record<string, string>).Authorization).toBeUndefined();
    expect(init.credentials).toBe('include');
  });

  it('cancels a queued or running task', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(jsonResponse({ id: 't1', status: 'cancelled', success: true }));
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });

    expect(await client.cancelTask('t1')).toEqual({
      id: 't1',
      status: 'cancelled',
      success: true,
    });
    expect(fetchMock.mock.calls[0][0]).toBe('http://core/v1/tasks/t1/cancel');
    expect((fetchMock.mock.calls[0][1] as RequestInit).method).toBe('POST');
  });

  it('lists, creates, and executes visual DAG workflows', async () => {
    const fetchMock = vi.fn().mockImplementation((url: string) =>
      jsonResponse(url.endsWith('/execute') ? { id: 't1', title: 'Execute', status: 'queued' } : url.endsWith('dag') && url.includes('?') ? [] : [])
    );
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });

    await client.listDagWorkflows();
    expect(fetchMock.mock.calls[0][0]).toBe('http://core/v1/workflows/dag');

    await client.createDagWorkflow({
      name: 'Starter DAG',
      description: 'test',
      nodes: [],
      edges: [],
    });
    expect(fetchMock.mock.calls[1][0]).toBe('http://core/v1/workflows/dag');
    expect((fetchMock.mock.calls[1][1] as RequestInit).method).toBe('POST');

    await client.executeDagWorkflow('wf1');
    expect(fetchMock.mock.calls[2][0]).toBe('http://core/v1/workflows/dag/wf1/execute');
    expect((fetchMock.mock.calls[2][1] as RequestInit).method).toBe('POST');
  });

  it('subscribes to a task event stream and unsubscribes', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      sseResponse(
        'event: step_progress\ndata: {"type":"step_progress","task_id":"t1","step_key":"Start","data":{}}\n\n'
      )
    );
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });

    const events: unknown[] = [];
    const unsubscribe = client.subscribeTask('t1', (event) => events.push(event));
    await vi.waitFor(() => expect(events).toHaveLength(1));
    expect(fetchMock.mock.calls[0][0]).toBe('http://core/v1/tasks/t1/stream');
    unsubscribe();
  });

  it('maps the nested swarm status wire shape', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse({
          host_concurrency: { active_subagents: 1, max_concurrency: 2, available_slots: 1 },
          active_instances: [{ subagent_id: 'sub_1', role: 'sub_coder', status: 'running', task_id: 't1' }],
        })
      )
    );
    const client = new CoreClient({ baseUrl: 'http://core' });
    const status = await client.getSwarmStatus();
    expect(status).toEqual({
      max_concurrency: 2,
      active_slots: 1,
      available_slots: 1,
      subagents: [{ role: 'sub_coder', status: 'running', task_id: 't1' }],
    });
  });

  it('maps the sync wire shape to camelCase', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse({
          changes: [
            {
              seq: 3,
              entity_type: 'message',
              entity_id: 'm1',
              operation: 'insert',
              payload: { content: 'hi' },
              server_created_at: '2026-01-01T00:00:00Z',
            },
          ],
          next_seq: 3,
          has_more: false,
        })
      )
    );
    const client = new CoreClient({ baseUrl: 'http://core' });
    const res = await client.sync(0);
    expect(res).toEqual({
      changes: [
        {
          seq: 3,
          entityType: 'message',
          entityId: 'm1',
          operation: 'insert',
          payload: { content: 'hi' },
          serverCreatedAt: '2026-01-01T00:00:00Z',
        },
      ],
      nextSeq: 3,
      hasMore: false,
    });
  });

  it('maps push operations and results across the wire', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({
        results: [{ idempotency_key: 'k1', status: 'applied', rev: 1, seq: 7, error: null }],
      })
    );
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });
    const results = await client.push([
      { idempotencyKey: 'k1', entityType: 'message', entityId: 'm1', baseRev: 0, payload: { content: 'hi' } },
    ]);
    expect(results).toEqual([{ idempotencyKey: 'k1', status: 'applied', rev: 1, seq: 7, error: null }]);
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      operations: [
        {
          idempotency_key: 'k1',
          entity_type: 'message',
          entity_id: 'm1',
          base_rev: 0,
          payload: { content: 'hi' },
        },
      ],
    });
  });

  it('requests a refreshed catalog and maps freshness', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({
        models: [
          { provider: 'p', id: 'm', name: 'M', released_at: '2026-10-01', featured: true },
        ],
        active_model: 'm',
        active_provider: 'p',
        fetched_at: '2026-11-18T00:00:00Z',
        stale: false,
      })
    );
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });
    const catalog = await client.listModels(true);
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining('?refresh=true'),
      expect.anything()
    );
    expect(catalog.models[0].releasedAt).toBe('2026-10-01');
    expect(catalog.models[0].featured).toBe(true);
    expect(catalog.fetchedAt).toBe('2026-11-18T00:00:00Z');
    expect(catalog.stale).toBe(false);
  });

  it('maps jobs and run history', async () => {
    const fetchMock = vi.fn().mockImplementation((url: string) => {
      if (url.endsWith('/runs?limit=10&offset=0')) {
        return jsonResponse({
          runs: [
            {
              id: 'jr1',
              job_id: 'j1',
              status: 'error',
              started_at: '2026-01-01 00:00:00',
              finished_at: '2026-01-01 00:00:01',
              output: '{"ok":false}',
              error: 'boom',
            },
          ],
        });
      }
      return jsonResponse({
        jobs: [
          {
            id: 'j1',
            name: 'j',
            schedule: '0 8 * * *',
            timezone: 'UTC',
            workflow: { steps: [] },
            enabled: true,
            last_run: null,
            next_run: null,
            attempt_count: 0,
            created_at: 'now',
            last_run_status: 'error',
            last_run_error: 'boom',
          },
        ],
      });
    });
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });

    const jobs = await client.listJobs();
    expect(fetchMock.mock.calls[0][0]).toBe('http://core/v1/jobs');
    expect(jobs[0]).toMatchObject({
      id: 'j1',
      nextRun: null,
      lastRun: null,
      attemptCount: 0,
      lastRunStatus: 'error',
      lastRunError: 'boom',
    });

    const runs = await client.getJobRuns('j1', 10, 0);
    expect(fetchMock.mock.calls[1][0]).toBe('http://core/v1/jobs/j1/runs?limit=10&offset=0');
    expect(runs[0]).toEqual({
      id: 'jr1',
      jobId: 'j1',
      status: 'error',
      startedAt: '2026-01-01 00:00:00',
      finishedAt: '2026-01-01 00:00:01',
      output: '{"ok":false}',
      error: 'boom',
    });
  });

  it('creates, updates, runs, previews, and deletes jobs', async () => {
    const wireJob = {
      id: 'j1',
      name: 'j',
      schedule: '0 8 * * *',
      timezone: 'UTC',
      workflow: { steps: [] },
      enabled: true,
      last_run: null,
      next_run: '2026-01-02 08:00:00',
      attempt_count: 0,
      created_at: 'now',
    };
    const fetchMock = vi
      .fn()
      .mockImplementation((url: string, init?: RequestInit) => {
        if (url.endsWith('/preview')) {
          return jsonResponse({ next_runs: ['a', 'b', 'c'] });
        }
        if (init?.method === 'DELETE') {
          return new Response(null, { status: 204 });
        }
        return jsonResponse(wireJob);
      });
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });

    const created = await client.createJob({
      name: 'j',
      schedule: '0 8 * * *',
      timezone: 'UTC',
      workflow: { steps: [] },
      enabled: false,
    });
    expect(created.nextRun).toBe('2026-01-02 08:00:00');
    expect(fetchMock.mock.calls[0][0]).toBe('http://core/v1/jobs');
    expect((fetchMock.mock.calls[0][1] as RequestInit).method).toBe('POST');
    expect(JSON.parse((fetchMock.mock.calls[0][1] as RequestInit).body as string)).toEqual({
      name: 'j',
      schedule: '0 8 * * *',
      timezone: 'UTC',
      workflow: { steps: [] },
      enabled: false,
    });

    await client.updateJob('j1', { enabled: false });
    expect(fetchMock.mock.calls[1][0]).toBe('http://core/v1/jobs/j1');
    expect((fetchMock.mock.calls[1][1] as RequestInit).method).toBe('PATCH');
    expect(JSON.parse((fetchMock.mock.calls[1][1] as RequestInit).body as string)).toEqual({
      enabled: false,
    });

    await client.runJob('j1');
    expect(fetchMock.mock.calls[2][0]).toBe('http://core/v1/jobs/j1/run');
    expect((fetchMock.mock.calls[2][1] as RequestInit).method).toBe('POST');

    const nextRuns = await client.previewSchedule('0 8 * * *', 'UTC');
    expect(nextRuns).toEqual(['a', 'b', 'c']);
    expect(fetchMock.mock.calls[3][0]).toBe('http://core/v1/jobs/preview');
    expect(JSON.parse((fetchMock.mock.calls[3][1] as RequestInit).body as string)).toEqual({
      schedule: '0 8 * * *',
      timezone: 'UTC',
    });

    await expect(client.deleteJob('j1')).resolves.toBeUndefined();
    expect(fetchMock.mock.calls[4][0]).toBe('http://core/v1/jobs/j1');
    expect((fetchMock.mock.calls[4][1] as RequestInit).method).toBe('DELETE');
  });

  it('uses the server 422 detail as the error message', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(jsonResponse({ detail: 'invalid cron expression' }, 422)),
    );
    const client = new CoreClient({ baseUrl: 'http://core' });
    await expect(
      client.createJob({ name: 'j', schedule: 'nope', timezone: 'UTC', workflow: {} }),
    ).rejects.toThrow('invalid cron expression');
  });

  it('surfaces non-2xx responses as a typed error', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({}, 401)));
    const client = new CoreClient({ baseUrl: 'http://core' });
    await expect(client.getPrimaryAgent()).rejects.toMatchObject({ status: 401 });
  });

  it('fetches memories and maps snake_case wire shape', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse({
          memories: [
            {
              id: 'mem_1',
              user_id: 'u1',
              entity_id: 'e1',
              kind: 'fact',
              content: 'User prefers Neovim',
              source: 'user',
              source_ref: null,
              confidence: 0.9,
              sensitivity: 'normal',
              scope: 'project:Anveshak',
              status: 'active',
              valid_from: null,
              valid_to: null,
              supersedes: null,
              user_confirmed: true,
              created_at: '2026-11-13T00:00:00Z',
              updated_at: '2026-11-13T00:00:00Z',
            },
          ],
        })
      )
    );
    const client = new CoreClient({ baseUrl: 'http://core' });
    const mems = await client.getMemories('active');
    expect(mems).toHaveLength(1);
    expect(mems[0].content).toBe('User prefers Neovim');
    expect(mems[0].userId).toBe('u1');
    expect(mems[0].userConfirmed).toBe(true);
  });

  it('posts retract, supersede, and confirm memory calls', async () => {
    const fetchMock = vi.fn().mockImplementation(() => jsonResponse({ status: 'ok' }));
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });

    await client.retractMemory('mem_1');
    expect(fetchMock.mock.calls[0][0]).toBe('http://core/v1/memory/mem_1/retract');

    await client.supersedeMemory('mem_1', 'New content');
    expect(fetchMock.mock.calls[1][0]).toBe('http://core/v1/memory/mem_1/supersede');
    expect(JSON.parse((fetchMock.mock.calls[1][1] as RequestInit).body as string)).toEqual({
      content: 'New content',
    });

    await client.confirmMemory('mem_1');
    expect(fetchMock.mock.calls[2][0]).toBe('http://core/v1/memory/mem_1/confirm');
  });
});
