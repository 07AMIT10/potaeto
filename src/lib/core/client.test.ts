import { afterEach, describe, expect, it, vi } from 'vitest';
import { CoreClient } from './client';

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
    });
  });

  it('lists tasks with a status filter and limit', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse([]));
    vi.stubGlobal('fetch', fetchMock);
    const client = new CoreClient({ baseUrl: 'http://core' });
    await client.listTasks('running', 20);
    expect(fetchMock.mock.calls[0][0]).toBe('http://core/v1/tasks?status=running&limit=20');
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
