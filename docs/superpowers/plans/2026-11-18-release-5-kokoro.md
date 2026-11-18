# Kokoro TTS Latency — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Cut Kokoro time-to-first-audio for long replies by measuring first, capping synthesis units, pre-warming, and wiring the existing streaming PCM + gapless playback path into chat.

**Architecture:** Keep the current WAV endpoint as a fallback. Instrument both paths, cap sentence chunks, pre-warm the engine, prioritize the first chunk, then route chat auto-speak through the existing `POST /v1/voice/stream/tts` + `GaplessAudioPlayer`. Add cancellation and cache headers.

**Tech Stack:** FastAPI, Kokoro/Piper/SuperTonic, NumPy, pytest; Next.js, TypeScript, WebAudio, Vitest.

**Spec:** `docs/superpowers/specs/2026-11-18-release-5-mobile-recovery-design.md`

## Global Constraints

- Verify the real engine on the host before tuning; do not optimize a fallback.
- Every optimization is measured before/after; record p50/p95 and TTFA.
- Keep the WAV endpoint working as a fallback for clients that cannot stream.
- Do not change the voice persona or default speed without a measured A/B.
- No blocking I/O in async routes; synthesis stays in the executor.
- TDD for pure logic; benchmarks for latency.

## Review Focus

- Long single sentence with no punctuation: capped and streamed, never one huge unit.
- Twenty-sentence reply: first audio starts before all later sentences finish.
- Barge-in: stale synthesis does not delay the next turn’s first sentence.
- Cold restart: first request is warm, not a multi-second model load.
- Weak mobile network: first audio arrives before the full WAV downloads.
- Engine fallback: the UI says which engine produced the audio.

---

### Task 1: Engine report and TTFA instrumentation

**Files:**
- Modify: `apps/orchestrator/app/voice/kokoro_tts.py:227-246,278-356`
- Modify: `apps/orchestrator/app/api/voice.py:161-195`
- Create: `scripts/benchmark_tts.py`
- Test: `apps/orchestrator/tests/test_kokoro_tts.py`
- Test: `apps/orchestrator/tests/test_streaming_voice.py`

**Interfaces:**
- Startup log: `tts engine=<name> kokoro_available=<bool> model=<path> voices=<path> load_ms=<float>`.
- Response headers on `/v1/voice/synthesize`:
  - `Server-Timing: synth;dur=<ms>`
  - `X-TTS-Engine: kokoro|piper|supertonic|fallback`
  - `X-TTS-Cache: hit|miss`
  - `X-TTS-Words: <int>`
  - `X-TTS-Model-Loaded: 0|1`
- `scripts/benchmark_tts.py` measures 3/8/15/30/60 words, cold/warm, and concurrency 1/2/3/5; prints JSON.

- [ ] **Step 1: Write the failing test**

```python
def test_synthesize_reports_engine_and_cache(client):
    response = client.post("/v1/voice/synthesize", json={"text": "Hello", "voice": "af_bella"})
    assert response.headers["X-TTS-Engine"] in {"kokoro", "piper", "supertonic", "fallback"}
    assert "Server-Timing" in response.headers
```

- [ ] **Step 2: Run to verify it fails**
- [ ] **Step 3: Implement headers/logging and the benchmark script**

Use `perf_counter` around synthesis/cache lookup. Do not log text or voice content beyond length. The benchmark script should call the engine directly (not the HTTP server) so it can run on the host without auth.

- [ ] **Step 4: Run to verify it passes, then run the benchmark on the host**

Run: `cd apps/orchestrator && uv run --extra dev pytest tests/test_kokoro_tts.py tests/test_streaming_voice.py -q`

Run on the host: `python3 scripts/benchmark_tts.py --words 3,8,15,30,60 --repeats 5`.

Expected: JSON with TTFA p50/p95 and engine identity. **Do not proceed to tuning until this confirms Kokoro is active.**

- [ ] **Step 5: Commit**

```bash
git add apps/orchestrator/app/voice/kokoro_tts.py apps/orchestrator/app/api/voice.py scripts/benchmark_tts.py apps/orchestrator/tests/test_kokoro_tts.py apps/orchestrator/tests/test_streaming_voice.py
git commit -m "feat(voice): report engine and measure TTS latency"
```

---

### Task 2: Cap synthesis units

**Files:**
- Modify: `apps/orchestrator/app/voice/parallel_tts.py:21-146,306-352` (`MAX_SYNTH_WORDS = 18`)
- Modify: `src/lib/voice/speech.ts:71-218` (`MAX_SYNTH_WORDS = 18`)
- Test: `apps/orchestrator/tests/test_parallel_tts.py`
- Test: `src/lib/voice/speech.test.ts`

**Interfaces:**
- Both splitters enforce a maximum of 18 words per synthesis unit, splitting at the best comma/word boundary even when a sentence period exists later.
- Short fragments (< 3 words) merge into the previous unit when it stays under the cap.

- [ ] **Step 1: Write the failing tests**

```python
def test_long_sentence_is_capped():
    splitter = ClausePrioritySentenceSplitter()
    text = "This is a deliberately long sentence " * 12 + "."
    units = splitter.push(text) + splitter.flush()
    assert max(len(u.split()) for u in units) <= 18
```

```ts
it('caps a long sentence at 18 words', () => {
  const splitter = new ClientSentenceSplitter();
  const units = splitter.push('word '.repeat(40) + '.');
  expect(Math.max(...units.map((u) => u.split(/\s+/).length))).toBeLessThanOrEqual(18);
});
```

- [ ] **Step 2: Run to verify they fail**
- [ ] **Step 3: Implement the cap**

Use the existing boundary logic; after clause 0, if the buffer exceeds 18 words, split at the last comma within the window, else at the last word boundary before the cap. Preserve punctuation.

- [ ] **Step 4: Run to verify they pass**
- [ ] **Step 5: Commit**

```bash
git commit -am "feat(voice): cap synthesis units to reduce TTFA"
```

---

### Task 3: Pre-warm and return PCM directly

**Files:**
- Modify: `apps/orchestrator/app/voice/server.py:1-34`
- Modify: `apps/orchestrator/app/api/voice.py:161-195`
- Modify: `apps/orchestrator/app/voice/kokoro_tts.py:278-356`
- Test: `apps/orchestrator/tests/test_kokoro_tts.py`

**Interfaces:**
- FastAPI lifespan calls `get_kokoro_tts()` (or the configured engine) and synthesizes a 1-word warm-up in a thread; failures log a warning but do not block startup.
- `synthesize` returns `Response(content=wav_bytes, media_type="audio/wav")` with the same headers and cache-control/ETag from the cache key.

- [ ] **Step 1: Write the failing test**

```python
def test_synthesize_does_not_read_the_wav_back(monkeypatch, client):
    calls = []
    monkeypatch.setattr("app.api.voice.FileResponse", lambda *a, **k: calls.append("file"))
    response = client.post("/v1/voice/synthesize", json={"text": "Hello"})
    assert response.status_code == 200
    assert calls == []
```

- [ ] **Step 2: Run to verify it fails**
- [ ] **Step 3: Implement**

Add `wav_bytes(pcm, sample_rate)` to `kokoro_tts.py` or a shared helper. `synthesize` returns the bytes; keep the cached file for the cache key. Add `Cache-Control: public, max-age=86400` and `ETag` for cache hits.

- [ ] **Step 4: Run to verify it passes**
- [ ] **Step 5: Commit**

```bash
git commit -am "feat(voice): prewarm the engine and return PCM without disk reread"
```

---

### Task 4: Chat uses streaming PCM + gapless playback

**Files:**
- Modify: `src/lib/voice/speech.ts:271-448`
- Create: `src/lib/voice/streaming-speech.ts` (wire `StreamingTtsClient` + `GaplessAudioPlayer`)
- Modify: `src/lib/voice/streaming-voice.ts` (reuse)
- Modify: `src/app/(app)/chat/[entityId]/ChatUI.tsx:459-529`
- Test: `src/lib/voice/streaming-speech.test.ts`
- Test: `src/lib/voice/speech.test.ts`

**Interfaces:**
- `StreamingSpeechPlayer.startStream(): void`, `push(token: string): void`, `flush(): Promise<void>`, `stop(): void`.
- It calls `POST /v1/voice/stream/tts` with `{text, voice, speed}` and consumes `audio/pcm`; feeds `GaplessAudioPlayer`.
- On a non-2xx or unsupported browser, fall back to `SpeechPlayer` (WAV).
- Limit in-flight sentence requests to 2; always prioritize the next-to-play.

- [ ] **Step 1: Write the failing test**

```ts
it('starts playback before the stream ends', async () => {
  // mock fetch returning a ReadableStream with two PCM chunks and a delayed close
  // assert player.start() is called after the first chunk, before close
});
```

- [ ] **Step 2: Run to verify it fails**
- [ ] **Step 3: Implement the streaming player and wire ChatUI**

Use the existing `StreamingTtsClient` if it matches; otherwise a small fetch reader. Schedule PCM chunks with `GaplessAudioPlayer`. Keep `SpeechPlayer` as the fallback. Ensure `stop()` aborts the fetch and purges audio.

- [ ] **Step 4: Run to verify it passes**
- [ ] **Step 5: Commit**

```bash
git commit -am "feat(voice): stream Kokoro PCM with gapless playback"
```

---

### Task 5: First-chunk priority and cancellation

**Files:**
- Modify: `apps/orchestrator/app/voice/parallel_tts.py:306-352`
- Modify: `apps/orchestrator/app/api/voice.py:382-408`
- Test: `apps/orchestrator/tests/test_parallel_tts.py`
- Test: `apps/orchestrator/tests/test_streaming_voice.py`

**Interfaces:**
- `stream_text_chunks` submits the first sentence, yields its PCM, then submits/yields the rest. Later sentences may still run concurrently, but the first is never queued behind them.
- The streaming route accepts `X-Request-Id` and checks `request.is_disconnected()` before/after each sentence; on disconnect it cancels pending futures.

- [ ] **Step 1: Write the failing tests**

```python
async def test_first_chunk_yields_before_later_sentences(manager, slow_engine):
    # first sentence fast, second slow; assert the first chunk arrives before second finishes
    ...
```

```python
def test_disconnect_cancels_pending(client):
    # simulate disconnect; assert cancelled count > 0
```

- [ ] **Step 2: Run to verify they fail**
- [ ] **Step 3: Implement first-chunk scheduling and cancellation**
- [ ] **Step 4: Run to verify they pass**
- [ ] **Step 5: Commit**

```bash
git commit -am "feat(voice): prioritize the first chunk and cancel stale work"
```

---

### Task 6: Optional wire compression and ONNX tuning

**Files:**
- Modify: `apps/orchestrator/app/api/voice.py` (content negotiation)
- Modify: `apps/orchestrator/app/voice/kokoro_tts.py:227-246`
- Test: `apps/orchestrator/tests/test_kokoro_tts.py`

**Interfaces:**
- If `Accept: audio/ogg` (or `audio/opus`) and `ffmpeg` is available, encode the PCM/WAV to Opus; otherwise return WAV.
- `SessionOptions` sets `intra_op_num_threads` (2–4), `inter_op_num_threads=1`, and `ORT_DISABLE_SPINNING=1`.

- [ ] **Step 1: Write a test for WAV fallback when ffmpeg is absent.**
- [ ] **Step 2: Implement the optional encode path and measure.**
- [ ] **Step 3: If the benchmark shows no improvement, revert the ONNX tuning and keep the measurement.**
- [ ] **Step 4: Commit the measured change only.**

```bash
git commit -am "perf(voice): compress TTS wire format when supported"
```

---

### Task 7: Regression and measured phone verification

- [ ] Run `cd apps/orchestrator && uv run --extra dev pytest -q` → all pass.
- [ ] Run `npx vitest run` → all pass.
- [ ] Run `npm run build && node scripts/check-static-export.mjs && bash scripts/smoke.sh`.
- [ ] On the phone: 5 s, 20 s, and 60 s replies; record first-audio time before/after; verify barge-in and fallback.
- [ ] Run `scripts/benchmark_tts.py` on the host before/after; save the JSON under `docs/benchmarks/` (no PII).
- [ ] Commit any test-only fixes.

## Self-Review

- **Spec coverage:** Task 1 measures; Task 2 caps units; Tasks 3–4 prewarm/stream; Task 5 prioritizes/cancels; Task 6 is optional and measured; Task 7 verifies.
- **Type consistency:** `StreamingSpeechPlayer`, `MAX_SYNTH_WORDS`, and the response headers are introduced once.
- **Review Focus:** Each risk has a test or a benchmark/phone check.
