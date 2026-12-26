# Potaeto – Project Context

**Last updated:** 2026-11-26 — **Movement** archive is live end-to-end: tap capture plus auto-detect (beta) on Android, GPX/TCX import, the `/v1/movement` API, read-only agent tools, the `/movement` UI, and a self-hosted map. PR #7 is **merged into `main`** (`04397f1`); production is still on schema 18, so migration `0019` applies on the next core restart/deploy. Auto-detect stays beta until the 60-minute on-device spike runs.

**Design docs:** **docs/archive/legacy-mvp/research-and-design.md** — skills pipeline, streaming, proactive messaging, admin, UI roadmap. **docs/design/expression-system.md** — expression architecture (parser, fusion, templates). Keep docs/archive/legacy-mvp/context.md in sync when making structural or feature changes so other agents can navigate.

## What is Potaeto

Potaeto is a user-friendly, multiplatform MVP app where users:
1. Log in (magic link or OAuth via Supabase).
2. Describe **WHO and WHAT** they want to build (character/persona) via **text or voice**.
3. Interact via **chatbot** (streaming) or **script-based avatar** (script + TTS + simple avatar).
4. Generate **image** and **text** (MVP); video and music planned later.
5. **Export/share** via entity profile links and direct content links. Public entity pages (`/e/[id]`) include a **no-login preview chat** so visitors can try a character before signing up or creating their own.
6. Receive **proactive messages** from their entities (entity reaches out when idle).
7. **In-chat expressions:** Assistant replies can use `*action*` segments; the UI styles them and drives a small **expression avatar** (template-based: potato, cat, …) next to bubbles.

## Tech Stack

- **Frontend:** Next.js 14 (App Router), React, Tailwind CSS, TypeScript. Runs as a PWA. Custom design system with `card`, `btn-primary`, `btn-secondary`, `btn-ghost`, `input-field` utility classes. Warm potato-themed palette.
- **Backend / BaaS:** Supabase (Auth, Postgres, Storage, RLS, pgvector).
- **Orchestrator:** Python FastAPI in `apps/orchestrator`; routes by `models_config` (Gemini, Groq, Hugging Face); logs to `model_usage_logs`. Endpoints: `POST /v1/chat`, `POST /v1/chat/stream`, `POST /v1/summarize`, `POST /v1/skills/{id}/invoke`, `POST /v1/parse-entity`, `POST /v1/proactive`. **Skills:** `app/skills/service.py` (SkillsService) loads `skills.pipeline_config` from DB and runs steps (llm, postprocess); prompt templates in `app/skills/prompts.py`. Migration `20260301000015_skills_pipeline_config_seed.sql` seeds songwriter with pipeline_config.
- **AI:** Google Gemini API (text, image, TTS) + optional Groq + Hugging Face-backed models, all abstracted behind the orchestrator for most flows. Default text model for direct Gemini usage: `gemini-2.5-flash`. Override with env: `GEMINI_MODEL`, `GEMINI_SUMMARY_MODEL`, `GEMINI_IMAGE_MODEL`, `GEMINI_TTS_MODEL`. Optional: user-provided Gemini API key in profile.
- **Smart Router:** `ProviderHealthTracker` in orchestrator tracks per-(provider, model_key) health with rolling success rate, exponential cooldown on 429s, and health-penalty-based re-ranking. See "Smart Routing Algorithm" section below.
- **Voice input:** `react-speech-recognition` (Web Speech API) for "describe WHO/WHAT" by voice.

## Repo Structure

High level:

```
apps/
  web/                     # (planned) Next.js PWA (currently at repo root src/)
  orchestrator/            # Python FastAPI model router & skills orchestrator

supabase/
  migrations/              # SQL migrations for all tables
  config.toml
```

Frontend (current layout under `src/`):

```
src/
  app/
    (auth)/login/          # Login (magic link + OAuth)
    (app)/                 # Authenticated app
      onboarding/          # First-time: describe WHO/WHAT
      create/              # Edit entity, add avatar
      chat/[entityId]/     # Chat with entity (streaming + proactive message labels)
      avatar/[entityId]/   # Script-based avatar + TTS
      library/             # Generated content + image/text gen
      share/               # Share links (public toggles, copy links)
    e/[id]/                # Public entity profile + “try them” preview chat (requires is_public)
    api/
      auth/                # Supabase auth callback
      ai/
        parse-entity/      # POST: text/voice → WHO/WHAT JSON (delegates to orchestrator /v1/parse-entity)
        chat/              # POST: streaming chat (orchestrator /v1/chat/stream); client calls finalize after stream
        chat/finalize/     # POST: persist assistant message + run summary (called by client after stream ends)
        script/            # POST: generate script
        tts/               # POST: text → speech
        generate/
          image/           # POST: image generation
          text/            # POST: text generation
      skills/
        songwriter/invoke/ # POST: invoke songwriter skill (orchestrator /v1/skills/{id}/invoke, pipeline_config or legacy)
      entities/[entityId]/ # GET/PATCH: entity CRUD (PATCH merges `avatar_template` into `attributes`)
      entities/[entityId]/skill-outputs/ # GET: recent skill_outputs for entity (for Skills history UI)
      public/entities/[entityId]/chat/  # POST: streaming preview chat for public entities (service client + turn limit)
      conversations/[entityId]/messages/  # GET: load persisted chat history (includes meta for proactive labels)
      proactive/trigger/   # POST: trigger proactive messages for idle conversations (admin-protected)
      admin/
        models/            # GET: aggregated usage stats; PATCH: update model config (admin-protected)
    admin/                 # Admin dashboard (metrics, models, skills, memory/logs)
  components/
    SkillsSection.tsx     # Skills block: collapsible, songwriter card + recent outputs list + detail modal
    SongwriterSkillCard   # Invoke songwriter; optional onSuccess callback
    VoiceInput.tsx        # Voice input component using Web Speech API
    AvatarFace.tsx        # Dispatches expression to template (potato | cat)
    MessageContent.tsx    # Renders chat text; *action* spans styled for assistant
    PublicTryChat.tsx     # Client preview chat for /e/[id] (localStorage + public API)
    avatar/
      PotatoRig.tsx       # SVG face from shared FaceRigParams
      CatRig.tsx          # Second template; same rig API
    PotatoFace.tsx        # Thin wrapper: AvatarFace template=potato (compat)
  lib/
    supabase/              # client, server, middleware
    gemini.ts              # env-driven model config helpers
    chat-memory.ts         # maybeUpdateSummary (used by chat + finalize routes)
    avatar/template.ts     # AvatarTemplateId, parseAvatarTemplate(attributes)
    expressions/           # Parser, lexicon, useExpression, FaceRigParams + getRigForExpression
    publicTryStorage.ts    # localStorage preview threads: potaeto_public_try_chat_{entityId}
  types/
```

## Data Model

- **profiles**: id (→ auth.users), username, avatar_url, gemini_api_key_encrypted, is_public.
- **entities**: id, user_id, name, slug, characteristics (JSONB), appearance (JSONB), persona (JSONB), skills (JSONB), attributes (JSONB — e.g. `{ "avatar_template": "potato" | "cat" }` for chat expression avatar), avatar_asset_url, is_public.
- **content**: id, user_id, entity_id, type (image|video|audio|text), storage_path, public_url, metadata (JSONB).
- **conversations**: id, user_id, entity_id, title, created_at, updated_at (one per user×entity for now).
- **messages**: id, conversation_id, user_id, role (`user`/`assistant`/`system`), content, meta (JSONB — includes `{ proactive: true }` for entity-initiated messages), created_at.
- **conversation_summaries**: conversation_id (PK), user_id, entity_id, summary, last_message_id, updated_at.
- **memories**: id, user_id, entity_id, kind (`summary`/`fact`/`preference`/`event`), content, embedding (vector), weight, created_at.
- **models_config**: id, provider, model_key, display_name, task_type, priority, enabled, temperature, top_p, max_output_tokens, cost fields, rate_limit_rpm, group, extra.
- **model_usage_logs**: id, created_at, task_type, provider, model_key, success, latency_ms, error_message, metadata (JSONB).
- **skills**: id (`songwriter`, `painter`, ...), name, description, icon, category, pipeline_config (JSONB).
- **entity_skills**: (entity_id, skill_id) PK, config (JSONB), enabled.
- **skill_outputs**: id, user_id, entity_id, skill_id, content_type, storage_path/public_url or text_content, metadata, created_at.
- **movement_sessions** (`0018_movement.sql`): id (`act_…`), user_id, kind (`walk`/`run`/`other`), source (`auto`/`tap`/`manual`/`import`), status (`pending`/`recorded`/`candidate`/`dismissed`), started_at/ended_at (UTC ISO), tz_offset_min, derived duration/moving/distance/ascent/descent/speed/pace/steps/cadence, point_count, confidence, place_id, route_label, note, pipeline_ver, raw_sha256/raw_format (imports), device_id.
- **movement_samples**: (session_id, seq) PK, t_ms, elapsed_ns, lat_e7/lon_e7, ele_m, accuracy_m, speed_mps, hr, cadence_spm. Raw record; never rewritten.
- **movement_events**: (session_id, seq) PK, t_ms, kind (`start`/`pause`/`resume`/`stop`/`gps_gap`/`auto_start`/`auto_end`), payload_json.
- **movement_laps**: (session_id, idx) PK, derived splits; rebuilt on recompute.
- **movement_places**: id (`plc_…`), user_id, name, lat_e7/lon_e7, radius_m (default 150), kind (`place`/`home`/`park`/`trail`/`other`).
- **0019_movement_audit.sql**: composite index `idx_audit_events_kind_actor_subject` on `audit_events(kind, actor, subject)`. The movement delete route probes that triple to make a replay idempotent; without the index every miss scanned the whole audit table.

Movement rows cascade: samples, events, and laps are deleted with the session; `place_id` is `ON DELETE SET NULL`. Imported originals live at `<db parent>/movement/raw/<sha256>.<ext>` (mode 0600, git-ignored, backed up by `scripts/backup.sh`), outside the git tree.

Timezones and local-day windows are shared, not duplicated: `app/movement/analytics.py` is the single owner of zone resolution, active-day windows, summaries, and record queries for both the HTTP API and the agent tools. Everything compares real `ZoneInfo` local days (DST-safe), never fixed offsets; `ACTIVE_DAY_MOVING_S = 300` and trend history is bounded to 104 weeks.

Storage buckets: `avatars`, `content` (public URLs for shareable content).

## Movement

Private walks/runs: the phone captures a track, the core derives metrics and keeps the raw record, and the owner can review it at `/movement` or ask the agent about it. Design: `modules/movement/docs/movement-design.md`; capture/map ops: `modules/movement/docs/capture.md`, `modules/movement/docs/map.md`.

### Backend

- **Migrations:** `0018_movement.sql` (additive; five tables listed under Data Model) and `0019_movement_audit.sql` (audit delete index). IDs use `act_` / `plc_`; `mv` was already taken by media variants.
- **Pipeline:** `app/movement/pipeline.py` — pinned constants in `app/movement/settings.py` (`PIPELINE_VERSION = "1"`): 21 s centred smoothing, 12 m/s implied-speed gate, 30 s gap break, 30 m accuracy cutoff, 0.5/1.0 m/s moving hysteresis, 10 m elevation hysteresis, 1 km splits, walk/run classification, auto discard/candidate rules, explicit-intent (`tap`/`manual`/`import`) recording rules. Recompute from raw reproduces the same derived values.
- **Storage:** `app/db/repositories/movement.py` (`SessionRepo`, `PlaceRepo`). `lat_e7`/`lon_e7` integers; SI units everywhere; points insert idempotently by `(session_id, seq)`; hard delete removes samples/events/laps and the content-addressed raw file.
- **Routes:** `app/api/movement.py`, prefix `/v1/movement`, **every route** behind `require_device` device-bearer auth and `ctx.user_id` (never a body-supplied user id). 20 route operations:
  - capture: `POST /sessions`, `POST /sessions/{id}/points`, `POST /sessions/{id}/events`, `POST /sessions/{id}/complete`
  - CRUD: `GET /sessions`, `GET|PATCH|DELETE /sessions/{id}`, `POST /sessions/{id}/recompute`
  - analytics: `GET /summary` (`period=week|month|year|all`, optional `from`/`to`/`tz`), `GET /trend`, `GET /records`
  - data export: `GET /sessions/{id}/route.geojson`, `GET /sessions/{id}/samples`, `GET /sessions/{id}/export.gpx`
  - places: `GET|POST /places`, `PATCH|DELETE /places/{id}`
  - import: `POST /import` (multipart GPX/TCX, ≤ 5 MB; content-addressed `raw_sha256` dedupe and overlap precedence `tap/manual > import > auto`)
- **Limits and hardening:** per-device token buckets on the CPU-heavy routes — import 6/min, complete 10/min, recompute 10/min, point ingest 60/min. DTD/ENTITY-bearing GPX/TCX is rejected before parsing (entity-expansion defence); one points chunk ≤ 1000; one events batch ≤ 1000 with a ≤ 4 KB serialized payload; sample `t_ms` is bounded at the wire so a bad row cannot crash `export.gpx` (legacy rows are clamped on export); place deletes are replay-safe — missing and foreign ids both return 204, and the audit row makes a replay idempotent without leaking existence.
- **Archive search and paging:** `GET /sessions` accepts `q` (matches note, route label, and place name) plus `limit`/`offset`; the UI appends offset pages with “Load more” instead of silently capping at 100.
- **Status semantics:** only `recorded` rows count in totals. `candidate` is the “Unsure” list and is reported as `candidate_count`; `pending` rows are invisible; `dismissed` stays queryable and restorable but never counts. Delete is hard; dismiss is a status change.
- **Zone precedence:** `tz` query → `POTAETO_MOVEMENT_TZ` → server zone. Active day = a local date with `moving_s >= 300`. The windowing itself lives only in `app/movement/analytics.py`, shared by the API and agent tools.

### Agent tools and the silent archive

- `app/tools/movement.py` — 8 read-only `MovementTools`: `movement_list`, `movement_get`, `movement_summary`, `movement_compare`, `movement_trend`, `movement_records`, `movement_places`, `movement_route`. Outputs are compact (list cap 20, note cap 400 chars, splits cap 20); a route is a card reference, never coordinates; errors are returned as `{ok: false}`.
- **Live-verified:** `movement_summary` returns aggregate session metrics for the owner's archive; a recent walk renders as a route card in chat. Keep real values out of docs.
- **Silent-archive rule:** movement data reaches a reply only when the owner asks and the agent calls a movement tool. `build_tool_registry(include_movement=False)` is the fail-closed default; only interactive chat turns pass `True`, so scheduled/proactive/background work never gets movement tools. `app/agent/prompts.py` appends `MOVEMENT_INSTRUCTION` only when the sentinel `movement_route` tool is registered. The system prompt never carries a walk, distance, or route, and the agent never mentions movement unprompted.
- Successful `movement_route` results carry `result.cards` (`type: "movement_route"`, five display keys); `app/agent/loop.py` persists them durably on the assistant message only when `ok: true`, and the chat UI renders a tappable route card. The card shows moving time beside elapsed time and never prints the raw href as visible text.

### UI (`/movement`)

- List: `src/app/movement/page.tsx` + `MovementShell.tsx` — debounced search over note/route label/place, kind/status filters, summary and week strip, offset paging with “Load more”, plus the **Unsure** inbox (keep/dismiss) and a **Dismissed** view with restore.
- Detail: `src/app/movement/session/page.tsx` + `SessionDetail.tsx` (`?id=`) — stats, splits, MapLibre map with the route line, and a chart whose cursor follows touch. Pace is explicitly labeled **Moving pace**, with moving time and elapsed shown as separate stats.
- Places are user-named only (no geocoder, no address lookup): an unnamed session falls back to **“Unnamed place”** with a **“Name this place”** CTA. All text/select inputs use the `input-field` utility.
- Client/types: `src/lib/movement/api.ts` (typed `CoreClient` wrapper; every request uses the core base URL and the paired-device cookie/bearer), `types.ts`, `format.ts` (unit-tested km rollover/zero/em-dash cases).
- Chat cards: `MovementRouteCard.tsx`, rendered from the assistant message `cards` field in `src/app/(app)/chat/[entityId]/ChatUI.tsx`.

### Capture model (Android)

- **Tap:** user starts/stops a walk; explicit intent keeps a session ≥ 60 s even if it is short.
- **Auto (beta):** when armed, one foreground service (`WalkRecorderService`, manifest type `health|location`) listens for significant motion, then batched step counter + step detector. Candidate (30 s) → confirm (60 s) → automatic session (`source=auto`); 120 s stationary or > 3 m/s without steps ends it; 180 s classification keeps outdoor routes, keeps indoor steps without GPS, and ends vehicle false positives.
- **Foreground service types:** `health` while armed; upgraded to `health|location` only when recording starts. Without background location it records steps and asks for the permission instead of failing silently; boot/time-change receivers re-arm; a 15-minute watchdog survives idle; tap and auto cannot double-record.
- **WebView/upload reliability:** the MapLibre worker is pinned as a same-origin asset (`/maplibre/maplibre-gl-worker.js`), not a blob/third-party worker, so the CSP and offline shell stay intact. A blank WebView after relaunch is recovered natively from `onResume` (`RendererRecovery`) — verified twice on-device.
- **Uploader:** keeps an ack watermark across retries; local samples are deleted only after `complete` is acknowledged, so an interrupted upload can resume without data loss.
- **On-device spike: PENDING for the 60-minute run.** A short walk upload was verified on hardware (exact counts/distance kept private); battery, recall, and long-idle relaunch numbers still need the full spike. Procedure: `modules/movement/docs/capture.md` and `scripts/movement-spike.sh` (`idle|walk|reboot`); auto-detection has had only a 5-minute smoke so far.
- Capture UI/native bridge: `src/lib/native/movement.ts` and the `CaptureSetup` panel drive tap start/stop and auto arm/disarm; the Kotlin plugin/service lives under `src-tauri/gen/android/.../com/potaeto/movement/`.

### Map and operations

- Regional Protomaps PMTiles extract (zoom 0–15 by default) plus `deploy/map/style.json`, served by Caddy from `/opt/potaeto/maps` — tiles by range request, style/glyphs/sprites same-origin under `/map/*`. No third-party tile, font, or sprite host (privacy rule in `modules/movement/docs/map.md`).
- Caddy has two `/map` handlers before the SPA catch-all: `/map/*.pmtiles` (range, immutable cache, `application/vnd.pmtiles`) and `/map/*` (style/glyphs/sprites), both stripping the `/map` prefix.
- **Basemap access policy:** map tiles at `/map/*` may be exposed through the operator's tunnel/access policy so the PWA can load tiles, while every `/v1/movement` route remains device-token-protected. Keep concrete tunnel/access configuration private; Caddy still refuses to serve outside the configured roots.

### Deployment and verification

- **Production is on schema 18.** PR #7 is merged into `main` (`04397f1`) and adds migration `0019_movement_audit.sql`; it is additive and applies automatically on the next core restart/deploy (no data rewrite).
- **PR #7 (`pr/movement-review`) is merged**; #6 was closed as superseded.
- **Verified before merge:** backend 1394 passed / 1 skipped (1383 before the review fixes; skip is the pre-existing env-dependent Sherpa model absence); web 953 tests across 102 files (938 before); `tsc --noEmit`, production build (19/19 static pages), and static export clean; PII scan clean; migrations 0001–0019 apply from zero. On-device: one walk uploaded (814 points / 882 s elapsed / 699 s moving / 832.6 m), map renders, blank-WebView recovery confirmed twice; auto-detect only a 5-minute smoke.
- **Pending:** the 60-minute auto-detect spike (recall, start latency, battery); the 5 existing walks show “Unnamed place” until named or backfilled; the web MapLibre worker asset sits behind Access, which is fine after login.

### Configuration (Movement)

- `POTAETO_MOVEMENT_TZ` — fallback IANA zone for summaries/trends when no `tz` query is sent (default: server zone).
- `POTAETO_MOVEMENT_RAW_DIR` — imported-original directory (default `<db parent>/movement/raw`); must stay outside the git tree and is archived by `scripts/backup.sh`.
- `NEXT_PUBLIC_MOVEMENT_MAP_STYLE` — same-origin MapLibre style URL (default `/map/style.json`, served by Caddy from `/opt/potaeto/maps`). Never a third-party tile/font/sprite host.
- `POTAETO_MOVEMENT_TILE_STYLE` (optional, core-side identifier; default `movement`); `MOVEMENT_MAP_BBOX` is extract-time only and belongs solely in the git-ignored `.env.map`.

## Proactive Messaging

- **Data model:** Minimal — uses existing `conversations`, `messages`, `memories`, `conversation_summaries`. Proactive messages are assistant messages with `meta.proactive = true`.
- **Orchestrator:** `POST /v1/proactive` with `task_type: proactive_message`. Generates a short, in-character message from the entity based on persona, summary, and recent facts.
- **Trigger:** `POST /api/proactive/trigger` (protected by ADMIN_SECRET). Finds conversations idle for 24h+, avoids re-sending within the same period, generates messages via orchestrator, and inserts them with `meta.proactive = true`.
- **Scheduling:** Can be called by Supabase pg_cron + Edge Function, Cloudflare Cron Worker, or manual admin trigger. Same contract.
- **ChatUI:** Proactive messages display with a subtle "{entity} reached out" label above the message bubble.

## Smart Routing Algorithm

The orchestrator's `ModelRouter` uses a `ProviderHealthTracker` (`app/router/health.py`) for intelligent provider selection:

**How it works:**
1. Load enabled models for the task_type from DB, sorted by base priority.
2. Split into AVAILABLE (not cooling down) and COOLING_DOWN lists.
3. Sort AVAILABLE by effective_priority = base_priority + health_penalty:
   - 0 penalty if success_rate >= 90% (healthy)
   - +50 if 50-90% (degraded)
   - +200 if < 50% (unhealthy)
   This means a priority-1 model with terrible health (effective 201) is tried AFTER a healthy priority-10 model.
4. Try AVAILABLE models in effective order. On success, done.
5. If all AVAILABLE fail, try COOLING_DOWN as last resort (nearest-to-recovery first).

**Cooldown on errors:**
- **429 / rate-limit**: Exponential backoff starting at 15s, doubling each consecutive 429 (15 → 30 → 60 → 120 → 300s max). The model is SKIPPED for new requests during cooldown, so traffic flows to other providers instead of extending the rate-limit window.
- **Other errors (500, network)**: Shorter backoff (3s → 6s → 12s → ... → 30s max).
- **On success**: Consecutive error counters reset, model returns to normal.

**Health tracking:**
- Per-(provider, model_key) — different models on the same provider tracked independently.
- Rolling window of last 30 outcomes for success rate calculation.
- Thread-safe, in-memory (resets on orchestrator restart — intentional, avoids stale state).

**Admin visibility:**
- `GET /v1/health` on orchestrator returns live health snapshots.
- `/admin/models` shows live health table (auto-refreshes every 10s): success rate, cooldown status, consecutive rate limits, health penalty.

## Design System (UI/UX)

- **Palette:** Warm potato-themed (`potato-50` to `potato-950`). CSS variables: `--foreground`, `--background`, `--card`, `--card-border`, `--muted`, `--accent`.
- **Components:** `card` (rounded-2xl border shadow), `btn-primary` (potato-500 bg), `btn-secondary` (bordered), `btn-ghost` (transparent hover), `input-field` (rounded-xl with focus ring), `label`, `section-title`, `page-title`.
- **Animations:** `animate-fade-in` (opacity + translateY), `animate-slide-up` (larger translateY), `typing-dot` (bouncing dots for loading). **Expression / avatar motion** (Tailwind `theme.extend`): `animate-potato-bounce`, `animate-potato-wiggle`, `animate-potato-tilt`, `animate-potato-sparkle`, `animate-potato-sweat`, `animate-potato-appear`.
- **Patterns:** Every page uses consistent card wrappers, loading states, error messages. Chat uses proper streaming cursor (blinking bar during stream, bouncing dots while waiting). Assistant messages use **AvatarFace** + **MessageContent** (`*action*` spans italic/muted).
- **Responsive:** All pages stack vertically on mobile with touch-friendly button sizes.
- **Scrollbar:** Custom thin scrollbar (`scrollbar-thin` class).

## Configuration

All tunable values are centralized:
- **Next.js:** `src/lib/config.ts` — all limits, URLs, thresholds as env-driven constants. Includes **`PUBLIC_TRY_MAX_USER_MESSAGES`** (default 6) for anonymous preview chat on `/e/[id]`.
- **Orchestrator:** `apps/orchestrator/app/config.py` — `HealthSettings`, `RoutingSettings`, `SupabaseSettings`, `GeminiSettings`, all env-driven with sensible defaults.
- **`.env.example`:** Documents every available env var with defaults.
- **No hardcoded magic numbers** in API routes or components — everything imports from config.

## Deployment

- **Frontend (Next.js):** Deploy to Vercel (or any Node.js host). Set env vars from `.env.example`. **`SUPABASE_SERVICE_ROLE_KEY`** is required for routes that bypass RLS for safe server-side reads (e.g. **`POST /api/public/entities/[entityId]/chat`** verifies `is_public` before streaming).
- **Orchestrator (FastAPI):** Deploy to Render using `docs/archive/legacy-mvp/render.yaml` blueprint. Dockerfile at `apps/orchestrator/Dockerfile`.
  - Health check: `GET /v1/health` (used by Render for liveness).
  - Single worker (`--workers 1`) for free tier memory constraints.
  - `--timeout-keep-alive 65` to survive Render's 60s proxy timeout.
  - Startup warm-up: pre-loads models_config cache for common task types.
  - Cache invalidation: `POST /v1/cache/invalidate` (called automatically after admin model config changes).

## Free-Tier Optimizations

- **models_config cache:** TTL-based in-memory cache (`MODELS_CONFIG_CACHE_TTL_SEC`, default 60s) avoids hitting Supabase on every request. Admin changes trigger `POST /v1/cache/invalidate`.
- **skills config cache:** Skill pipeline_config cached in-memory (120s TTL).
- **Shared Supabase client:** SkillsService reuses the router's client instead of creating a new one per request.
- **Startup warm-up:** On boot, pre-loads models_config for chat_primary, summarize, skill_text to reduce first-request latency after Render cold start.
- **Config-driven providers:** Only providers listed in `ENABLED_PROVIDERS` are initialized, saving memory and startup time.
- **Single uvicorn worker:** Fits in Render free tier's 512MB RAM.

## Conventions

- **Scalability:** Server-side Gemini only; Supabase RLS for multi-tenant isolation; stateless API routes so you can scale horizontally.
- **Secrets:** `GOOGLE_GEMINI_API_KEY` and `SUPABASE_SERVICE_ROLE_KEY` only in env; never in client. User Gemini key stored encrypted in profile, used only server-side when present.
- **docs/archive/legacy-mvp/context.md:** Single source of context for other IDEs/agents; update after each significant iteration.

## Current MVP Scope

- **In:** Login, one WHO/WHAT creation (text + voice), chatbot with streaming + optional TTS, script-based avatar (script + TTS + static avatar), image + text generation, entity profile and content share links, **public entity page with limited preview chat** (`/e/[id]`), **in-chat expression avatars** (template from `attributes`), proactive messaging, skills pipeline (songwriter), admin dashboard.
- **Later:** Video (Veo), music (Lyria), user profile page, multiple entities, full video export, advanced skills (multi-step pipelines with HTTP steps).

## How to Run

1. Copy `.env.example` to `.env.local` and set Supabase + Gemini keys.
2. Run Supabase migrations: use **Supabase MCP** (if enabled), **Supabase CLI** (`supabase link` then `supabase db push`), or **Dashboard** SQL editor — run files in `supabase/migrations/` in order.
3. `npm install` then `npm run dev` (Next.js web).
4. (When ready) In `apps/orchestrator`, install Python deps (`pip install -e .`) and run `uvicorn app.main:app --reload` to start the orchestrator API.
5. (Optional) Set up a cron to call `POST /api/proactive/trigger` with `X-Admin-Secret` header for proactive messaging.

## Admin

- Admin overview at `/admin` (protected via `ADMIN_SECRET` header): users, entities, content, conversations, messages, skill outputs, **plus model usage health card** (total API calls, recent error rate, success %, top provider).
- `/admin/models`: **Full model management dashboard** with:
  - **Usage summary cards**: total API calls, total errors, success rate, active providers.
  - **Per-provider breakdown**: calls, errors, success rate, avg latency, usage share bar per provider.
  - **Per-task breakdown**: calls and errors per task type (chat_primary, summarize, skill_text, etc.) with share percentages.
  - **Configured models table** with **inline editing**: toggle enabled/disabled (switch), edit priority/temperature/max_output_tokens. All-time per-model stats (calls, errors, avg ms).
  - **API**: `PATCH /api/admin/models` to update model config. `GET /api/admin/models` returns aggregated usage stats.
- `/admin/skills`: read-only view of `skills` catalog + `entity_skills` usage + pipeline_config status.
- `/admin/memory`: read-only view of recent `conversation_summaries`, `memories`, and `model_usage_logs`.
- **Implemented:** `src/app/admin/layout.tsx` provides shared layout: auth check (ADMIN_SECRET), sticky header with nav icons (Overview, Models, Skills, Memory & Logs).

## Conventions for maintainability

- **Structure:** Orchestrator in `apps/orchestrator`; Next.js in `src/`; Supabase migrations in `supabase/migrations`. Group by domain (e.g. skills, chat, admin).
- **Restructuring:** Prefer incremental refactors; extract shared types, admin layout, or `lib/` helpers as needed. Document in docs/archive/legacy-mvp/context.md.
- **Proactive messaging:** Minimal data model (no new tables); use `messages.meta.proactive` to mark proactive messages. Scheduler: call `POST /api/proactive/trigger` via Supabase pg_cron + Edge Function **or** Cloudflare Cron + Worker (see docs/archive/legacy-mvp/research-and-design.md).
- **Dynamic route naming:** All routes under `/api/entities/` use `[entityId]` consistently (not `[id]`).

## Recent Changes (this iteration)

### 2026-11-26 — Movement review close-out

- Added `0019_movement_audit.sql` (composite audit index for delete-replay probes) and extracted shared `app/movement/analytics.py` (one timezone/local-day implementation for API + agent tools).
- Hardened `/v1/movement`: per-device rate limits on import/complete/recompute, DTD rejection, event/payload and point caps, bounded sample timestamps, replay-safe place deletes.
- Archive gained debounced search and offset paging; the detail page labels moving vs elapsed pace, syncs the chart cursor with touch, and offers “Name this place” (places remain user-named only).
- Android: MapLibre worker pinned as a same-origin asset, blank-WebView relaunch fixed via native `onResume` recovery, uploader ack watermark, local data deleted only after `complete` is acked.
- Ops: regional PMTiles + Caddy `/map` handlers, documented temporary Access bypass on `/map/*` with delete-the-policy rollback; PR #7 merged (#6 superseded); 60-minute auto-detect spike still pending.

### 2026-04-05 — Expressions, public try-chat, avatar templates

1. **Chat expression system:** Parses `*action*` spans (`src/lib/expressions/parser.ts`); keyword lexicon + speech heuristics (`lexicon.ts`); `useExpression` fuses action/text/history with smoothing/decay; **`FaceRigParams`** + **`getRigForExpression`** (`rig.ts`) feed template renderers.
2. **Template library:** **`AvatarFace`** switches **`PotatoRig`** / **`CatRig`** from the same rig. **`PotatoFace`** remains a potato-only wrapper. Chat page passes **`avatarTemplate`** from **`parseAvatarTemplate(entity.attributes)`**.
3. **Create / API:** Create form **“Chat expression avatar”** select; **`POST /api/entities`** sets `attributes.avatar_template`; **`PATCH`** merges `avatar_template` into existing `attributes` without wiping other keys.
4. **Public “try them”:** **`POST /api/public/entities/[entityId]/chat`** — service client loads **`is_public`** entity, builds system prompt from traits, streams via orchestrator; server-enforced turn cap. **`PublicTryChat`** on **`/e/[id]`** with **`publicTryStorage`**; traits in collapsible **About**; CTAs to onboarding/login.
5. **Design note:** `docs/design/expression-system.md` documents the expression pipeline.

---

1. **Build fixes:** Resolved dynamic route slug conflict (`[id]` vs `[entityId]` under `/api/entities/`), TypeScript type assertion syntax errors in script/text/image gen routes, missing `@types/react-speech-recognition`, implicit `any` in cookie params, manifest `purpose` type, and SDK `systemInstruction` parameter.
2. **UI/UX overhaul:** Complete redesign of all pages with custom design system (CSS utility classes), animations, proper streaming indicators, responsive layout, consistent card/button components.
3. **Proactive messaging:** New orchestrator endpoint (`POST /v1/proactive`), new `proactive_message` task type, trigger API (`POST /api/proactive/trigger`) with idle detection, and ChatUI proactive message labels.
4. **VoiceInput fix:** Prevents duplicate/repeated transcript sends using ref tracking.
5. **Admin dashboard:** Enhanced with conversation count, message count, skill output count, pipeline_config status indicators, and memory kind badges.
6. **Admin models page rewrite:** Full model management dashboard with per-provider usage breakdown, per-task breakdown, all-time stats, inline editing (toggle enabled, change priority/temperature/max_output_tokens), and admin PATCH API.
7. **Admin overview:** Added model usage health card showing total API calls, recent error rate, success rate, and top provider.
8. **Smart routing algorithm:** `ProviderHealthTracker` in orchestrator with per-model health tracking, exponential cooldown on 429s, health-penalty re-ranking, and fallback-to-cooling-down logic. Live health visible in admin panel with auto-refresh.
9. **Orchestrator health endpoint:** `GET /v1/health` returns live provider health snapshots. Proxied via `GET /api/admin/health` for admin panel.
10. **Config centralization:** `src/lib/config.ts` for Next.js, `apps/orchestrator/app/config.py` for orchestrator. All hardcoded limits, URLs, thresholds extracted to env-driven config. 50+ values now configurable via env vars.
11. **Render deployment:** Dockerfile, docs/archive/legacy-mvp/render.yaml blueprint, .dockerignore, health check endpoint, startup warm-up.
12. **Free-tier optimizations:** models_config TTL cache, skills config cache, shared Supabase client, startup warm-up, config-driven provider lazy loading, cache invalidation on admin changes.
