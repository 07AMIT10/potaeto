"""Potaeto core application factory."""

from __future__ import annotations

import asyncio
import logging
import shutil
import sqlite3
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.agent.factory import build_agent_loop, build_tool_registry, choices_from_state
from app.agent.loop import TurnQueue
from app.agent.runner import build_subagent_runner
from app.agent.swarm import SwarmCoordinator
from app.agent.tasks import TaskEngine
from app.api.admin import router as admin_router
from app.api.approvals import router as approvals_router
from app.api.auth import router as auth_router
from app.api.chat import router as chat_router
from app.api.errors import install_error_handlers
from app.api.executive import router as executive_router
from app.api.hardware import HistoryCache
from app.api.hardware import router as hardware_router
from app.api.health import router as health_router
from app.api.jobs import router as jobs_router
from app.api.library import router as library_router
from app.api.library_hls import router as library_hls_router
from app.api.library_imports import router as library_imports_router
from app.api.library_player import router as library_player_router
from app.api.memory import router as memory_router
from app.api.models import router as models_router
from app.api.monitor import router as monitor_router
from app.api.movement import router as movement_router
from app.api.notes import router as notes_router
from app.api.patterns import router as patterns_router
from app.api.polestar import router as polestar_router
from app.api.reading import router as reading_router
from app.api.robot import router as robot_router
from app.api.sync import router as sync_router
from app.api.tasks import router as tasks_router
from app.api.vision import router as vision_router
from app.api.voice import router as voice_router
from app.api.workflows import router as workflows_router
from app.config import Settings, get_settings
from app.db.connection import connect_db, run_migrations
from app.db.repositories.base import dump_json, fetch_one, load_json, transaction
from app.db.repositories.patterns import EpisodeRepo
from app.hardware.arduino import ArduinoBridge
from app.hardware.ble_bridge import BleBridge
from app.hardware.unified_bridge import UnifiedRobotBridge, set_unified_bridge
from app.library.runtime import run_ingest_worker, run_transcode_worker
from app.library.settings import library_settings
from app.logging_setup import configure_logging
from app.memory.indexer import MemoryIndexer
from app.model_selection import read_active_selection, select_providers
from app.patterns.jobs import disable_pattern_jobs, ensure_pattern_jobs
from app.providers.registry import ProviderRegistry, build_provider, first_model_info
from app.reading.settings import reading_settings
from app.scheduler.runner import JobRunner, Notify, Scheduler
from app.security.ratelimit import RateLimiter
from app.telegram.bot import TelegramBot
from app.telegram.client import TelegramClient
from app.telegram.notify import send_notification
from app.telemetry.config import resolve_telemetry_paths
from app.telemetry.connection import connect_telemetry_db
from app.telemetry.rollups import (
    catch_up_rollups,
    maintain_rollups,
    needs_catch_up,
    prune_telemetry,
)
from app.telemetry.schema import ensure_telemetry_schema
from app.telemetry.writer import TelemetryWriter

logger = logging.getLogger(__name__)

#: Cadence of the telemetry maintenance loop. Rollups only need to catch up on
#: closed buckets, while retention deletes batched rows and is heavier, so it
#: runs every fifteen minutes instead of every minute.
TELEMETRY_ROLLUP_INTERVAL_SEC = 60.0
TELEMETRY_PRUNE_INTERVAL_SEC = 15 * 60.0

#: Episodes are cheap to keep for a quarter, but "forever" is not a retention
#: policy. The maintenance loop prunes one day at a time so a restart cannot
#: forget the cadence, and the app DB ``settings`` row records the last pass.
EPISODE_RETENTION_DAYS = 90
EPISODE_PRUNE_KEY = "last_episode_prune_ms"
EPISODE_PRUNE_INTERVAL_MS = 24 * 60 * 60 * 1000

#: Prefix of the scratch directory used when the core database is in memory.
_SCRATCH_PREFIX = "potaeto-telemetry-"


def _is_memory_db(path: str | Path) -> bool:
    """Whether ``path`` names an in-memory SQLite database."""
    value = str(path)
    return value == ":memory:" or "mode=memory" in value


def _resolve_storage_paths(
    settings: Settings,
) -> tuple[Path, Path, Path | None]:
    """Resolve the telemetry and host stores for this app.

    Both default to the core database's directory. When the core itself is in
    memory there is no directory to default to, so the stores get a per-app
    scratch directory (returned so shutdown can remove it): tests and one-off
    ``:memory:`` runs must not drop ``telemetry.db`` into whatever directory the
    process was started from.
    """
    telemetry_missing = not settings.telemetry_db_path
    host_missing = not settings.host_db_path
    telemetry_path, host_path = resolve_telemetry_paths(
        settings.db_path,
        settings.telemetry_db_path or None,
        settings.host_db_path or None,
    )
    if not _is_memory_db(settings.db_path) or not (telemetry_missing or host_missing):
        return telemetry_path, host_path, None

    scratch = Path(tempfile.mkdtemp(prefix=_SCRATCH_PREFIX))
    if telemetry_missing:
        telemetry_path = scratch / telemetry_path.name
    if host_missing:
        host_path = scratch / host_path.name
    return telemetry_path, host_path, scratch


def _configure_logging() -> None:
    """Configure application logging (shared with the voice worker)."""
    configure_logging()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the core app: open the database, migrate, and mount routes."""
    _configure_logging()
    settings = settings or get_settings()

    db = connect_db(settings.db_path)
    run_migrations(db)

    telemetry_db_path, host_db_path, scratch_dir = _resolve_storage_paths(settings)
    # Opened once at startup: the writer thread and the maintenance loop both
    # use it, and a per-request handle would cost a connection per frame burst.
    telemetry_conn = connect_telemetry_db(telemetry_db_path)
    ensure_telemetry_schema(telemetry_conn)
    telemetry_writer = TelemetryWriter(telemetry_db_path)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # The writer thread starts only when the app actually serves requests:
        # creating the app (imports, CLI one-offs, route tests) must not spawn a
        # thread that nobody stops.
        telemetry_writer.start()
        # Maintenance is part of the telemetry sidecar, not cron: whenever a
        # durable telemetry store is in use it must keep rolling up and pruning
        # even when the scheduler is off. An in-memory core with no explicit
        # telemetry path only has a temporary scratch store, so tests and
        # one-off runs skip maintenance there.
        telemetry_active = not (
            _is_memory_db(settings.db_path) and not settings.telemetry_db_path
        )
        maintenance_task = None
        if telemetry_active:
            # Close any restart gap before the periodic last-two-buckets pass:
            # a rollup touches three tiers and may span days, so keep it off the
            # event loop. A failure is logged and periodic maintenance still
            # starts; telemetry must never keep the core from serving.
            try:
                await _run_in_thread(catch_up_rollups, telemetry_conn)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("telemetry maintenance: startup catch-up failed")
            maintenance_task = asyncio.create_task(
                _telemetry_maintenance_loop(telemetry_conn, app_db=db),
                name="telemetry-maintenance",
            )
        await _initialize_agent_state(app)
        app.state.task_engine = _build_task_engine(app)
        app.state.task_engine.recover_orphans()
        index_task = _start_memory_indexer(app)
        bot_task = None
        if settings.telegram.enabled:
            bot_task = _start_telegram_bot(app)
        if settings.awareness_enabled and settings.scheduler_enabled:
            try:
                created = ensure_pattern_jobs(
                    app.state.db, timezone=settings.user_tz
                )
                if created:
                    logger.info(
                        "patterns: seeded %s scheduled job(s)", len(created)
                    )
            except Exception:
                # Never keep the app from serving because job seeding failed;
                # the operator sees the traceback and can retry on next boot.
                logger.exception("patterns: scheduled job seeding failed")
        elif not settings.awareness_enabled:
            # The kill switch also removes the pattern tools from the registry;
            # leave the seeded jobs enabled and they fail every five minutes
            # with "tool not found". Disable only those two jobs, keeping runs.
            try:
                disabled = disable_pattern_jobs(app.state.db)
                if disabled:
                    logger.info(
                        "patterns: disabled %s scheduled job(s)", len(disabled)
                    )
            except Exception:
                logger.exception("patterns: scheduled job disabling failed")
        runner_task = _start_job_runner(app) if settings.scheduler_enabled else None
        # Recovered/queued tasks are claimed by the same background-worker
        # switch as cron: production runs it, one-off CLI/tests do not.
        task_poller = (
            asyncio.create_task(
                app.state.task_engine.run_poller(), name="task-poller"
            )
            if settings.scheduler_enabled
            else None
        )
        robot_bridge, robot_task = _start_robot_bridge(app)
        library_cfg = library_settings()
        library_tasks: list[asyncio.Task] = []
        if (
            library_cfg.enabled
            and library_cfg.worker_enabled
            and settings.scheduler_enabled
        ):
            library_tasks = [
                asyncio.create_task(
                    run_ingest_worker(app.state.db, settings=library_cfg),
                    name="library-ingest",
                ),
                asyncio.create_task(
                    run_transcode_worker(app.state.db, settings=library_cfg),
                    name="library-transcode",
                ),
            ]
        try:
            yield
        finally:
            for library_task in library_tasks:
                library_task.cancel()
                with suppress(asyncio.CancelledError):
                    await library_task
            if task_poller is not None:
                task_poller.cancel()
                with suppress(asyncio.CancelledError):
                    await task_poller
            if robot_task is not None:
                robot_task.cancel()
                with suppress(asyncio.CancelledError):
                    await robot_task
            if robot_bridge is not None:
                await robot_bridge.disconnect()
            if runner_task is not None:
                runner_task.cancel()
                with suppress(asyncio.CancelledError):
                    await runner_task
            if bot_task is not None:
                bot_task.cancel()
                with suppress(asyncio.CancelledError):
                    await bot_task
            if index_task is not None:
                # The indexer runs in a thread; wait for it (bounded) instead of
                # cancelling and closing the shared connection underneath it.
                with suppress(asyncio.TimeoutError, asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(index_task), timeout=30)
            await _close_telegram_bot(app)
            await _close_job_notifier(app)
            if maintenance_task is not None:
                maintenance_task.cancel()
                with suppress(asyncio.CancelledError):
                    await maintenance_task
            # Every producer (bridges in particular) is disconnected by now, so
            # nothing new is queued; stop() drains what is left before its
            # connection closes. The join can take a flush interval, hence the
            # worker thread rather than blocking the loop during shutdown.
            await asyncio.to_thread(telemetry_writer.stop)
            telemetry_conn.close()
            if scratch_dir is not None:
                # The in-memory core disappears with the process, so its
                # scratch stores have no value after shutdown.
                shutil.rmtree(scratch_dir, ignore_errors=True)
            db.close()

    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
        lifespan=lifespan,
        # Release 1 authenticates every endpoint except pairing/health; the
        # public schema and interactive docs would bypass that promise.
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    # The PWA is same-origin in production (Caddy proxies /v1/*); in development
    # it runs on localhost:3000 against the core on localhost:8000, so the dev
    # origin needs CORS with credentials (the HttpOnly auth cookie).
    #
    # Custom response headers are only readable from a cross-origin WebView when
    # they are listed here; without it the voice stream's engine/rate metadata
    # arrives but stays invisible to JavaScript.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_origin_regex=r"^https?://.*|^tauri://.*",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            # History reads report which store answered; the web client shows
            # the fallback source, so it must be readable cross-origin.
            "X-Telemetry-Source",
            "X-TTS-Engine",
            "X-TTS-Cache",
            "X-TTS-Words",
            "X-TTS-Model-Loaded",
            "X-TTS-Wire",
            "X-Audio-Rate",
            "X-Audio-Channels",
            "X-Audio-Format",
        ],
    )
    app.state.db = db
    app.state.settings = settings
    app.state.telemetry_db_path = telemetry_db_path
    app.state.host_db_path = host_db_path
    app.state.telemetry_conn = telemetry_conn
    app.state.telemetry_writer = telemetry_writer
    app.state.started_at = time.monotonic()
    app.state.providers = ProviderRegistry.from_settings(settings)
    app.state.model = settings.model
    app.state.provider_candidates = []
    app.state.model_info = None
    app.state.turn_queue = TurnQueue()
    app.state.rate_limiter = RateLimiter()
    app.state.telegram_bot = None
    app.state.scheduler = Scheduler(db)
    app.state.telemetry_history_cache = HistoryCache()
    app.state.job_runner = None
    # "Run now" must work even when the background poll is disabled, so the
    # router can build the same runner on demand.
    app.state.job_runner_factory = partial(_build_job_runner, app)
    app.state.job_notify_client = None
    app.state.swarm_coordinator = SwarmCoordinator()
    app.state.task_engine = TaskEngine(db, swarm_coordinator=app.state.swarm_coordinator)

    install_error_handlers(app)
    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(admin_router)
    app.include_router(sync_router)
    app.include_router(jobs_router)
    app.include_router(models_router)
    app.include_router(memory_router)
    app.include_router(notes_router)
    app.include_router(movement_router)
    app.include_router(polestar_router)
    app.include_router(chat_router)
    app.include_router(voice_router)
    app.include_router(vision_router)
    app.include_router(approvals_router)
    app.include_router(hardware_router)
    app.include_router(robot_router)
    app.include_router(monitor_router)
    app.include_router(patterns_router)
    app.include_router(workflows_router)
    app.include_router(executive_router)
    app.include_router(tasks_router)
    if library_settings().enabled:
        app.include_router(library_router)
        app.include_router(library_hls_router)
        app.include_router(library_imports_router)
        app.include_router(library_player_router)
    if reading_settings().enabled:
        app.include_router(reading_router)
    return app


async def _initialize_agent_state(app: FastAPI) -> None:
    """Resolve the active model against provider catalogs before serving.

    A stored picker selection wins over ``POTAETO_MODEL`` so the UI choice
    survives a restart. A model missing from the preferred provider's catalog
    logs a warning and the next provider is tried; a slow catalog lookup times
    out rather than delaying startup indefinitely.
    """
    state = app.state
    stored = read_active_selection(state.db)
    model = (stored[0] if stored else "") or state.settings.model
    provider = (stored[1] if stored else "") or state.settings.provider
    if not model:
        if getattr(state.providers, "names", list)():
            logger.warning(
                "no POTAETO_MODEL configured; chat requests will fail until a "
                "model is set or picked"
            )
        return
    choices = await select_providers(state.providers, model, provider)
    state.model = model
    state.provider_candidates = choices
    state.model_info = first_model_info(choices)
    if not choices:
        logger.warning("model %r resolved to no provider", model)


def _start_memory_indexer(app: FastAPI) -> asyncio.Task | None:
    """Index ``POTAETO_MEMORY_DIR`` in the background when the tree exists."""
    configured = app.state.settings.memory_dir
    if not configured:
        return None
    root = Path(configured).expanduser()
    if not root.exists():
        logger.warning("memory dir %s does not exist; skipping index", root)
        return None

    async def index_once() -> None:
        try:
            changed = await asyncio.to_thread(
                MemoryIndexer(app.state.db).reindex, root
            )
            logger.info("memory index: %s node(s) updated from %s", changed, root)
        except Exception:
            logger.exception("memory index failed for %s", root)

    return asyncio.create_task(index_once(), name="memory-indexer")


def _start_telegram_bot(app: FastAPI) -> asyncio.Task | None:
    """Start long polling as an optional background task, when configured."""
    state = app.state
    choices = choices_from_state(state)
    if not choices:
        logger.warning("telegram: no provider configured; bot not started")
        return None

    telemetry_path, host_path = _awareness_tool_paths(app)
    bot = TelegramBot(
        TelegramClient(state.settings.telegram.bot_token),
        state.db,
        build_agent_loop(
            state.db,
            choices,
            state.model,
            queue=state.turn_queue,
            max_tokens=state.settings.max_output_tokens,
            settings=state.settings,
            task_engine=getattr(state, "task_engine", None),
            # Telegram is an interactive chat surface, like the app chat turn.
            include_movement=True,
            telemetry_db_path=telemetry_path,
            host_db_path=host_path,
        ),
        set(state.settings.telegram.allowed_chat_ids),
    )
    state.telegram_bot = bot
    logger.info("telegram: bot started")
    return asyncio.create_task(bot.run_forever(), name="telegram-bot")


def _awareness_tool_paths(app: FastAPI) -> tuple[str | None, str | None]:
    """Expose the telemetry stores to the tools only when awareness is on."""
    if not app.state.settings.awareness_enabled:
        return None, None
    return app.state.telemetry_db_path, app.state.host_db_path


def _build_task_engine(app: FastAPI) -> TaskEngine:
    """Build the shared task engine with the live provider and tool registry.

    Goal tasks need the active provider/model; DAG subagent nodes reuse the same
    real runner through the swarm coordinator. When no provider is configured,
    both paths fail loudly instead of simulating work.
    """
    state = app.state
    choices = choices_from_state(state)
    provider = build_provider(choices) if choices else None
    subagent_runner = (
        build_subagent_runner(
            state.db,
            provider=provider,
            model=state.model,
            settings=state.settings,
        )
        if provider is not None
        else None
    )
    state.swarm_runner = subagent_runner
    state.swarm_coordinator.runner = subagent_runner
    telemetry_path, host_path = _awareness_tool_paths(app)
    return TaskEngine(
        state.db,
        swarm_coordinator=state.swarm_coordinator,
        registry=build_tool_registry(
            state.db,
            memory_scope=state.settings.memory_scope,
            telemetry_db_path=telemetry_path,
            host_db_path=host_path,
            awareness_timezone=state.settings.user_tz,
        ),
        provider=provider,
        model=state.model,
        settings=state.settings,
        subagent_runner=subagent_runner,
        notifier=_telegram_notify(app),
    )


def _build_job_runner(app: FastAPI) -> JobRunner:
    """Build the runner shared by the background loop and "run now".

    The runner gets the same tools as a chat turn and the active provider chain,
    so scheduled `tool` and `llm` steps execute for real instead of failing on an
    empty registry. It also gets the active model, so an `llm` step that does not
    hard-code one runs on the user's selection. A missing provider leaves
    `provider=None`; LLM steps then record a clear error instead of pretending
    they ran.
    """
    state = app.state
    choices = choices_from_state(state)
    telemetry_path, host_path = _awareness_tool_paths(app)
    return JobRunner(
        state.scheduler,
        _telegram_notify(app),
        registry=build_tool_registry(
            state.db,
            memory_scope=state.settings.memory_scope,
            telemetry_db_path=telemetry_path,
            host_db_path=host_path,
            awareness_timezone=state.settings.user_tz,
        ),
        provider=build_provider(choices) if choices else None,
        model=state.model or None,
    )


def _start_job_runner(app: FastAPI) -> asyncio.Task:
    """Start the durable job runner as an optional background task."""
    runner = app.state.job_runner or _build_job_runner(app)
    app.state.job_runner = runner
    logger.info("scheduler: job runner started")
    return asyncio.create_task(runner.run_forever(), name="job-runner")


def _telegram_notify(app: FastAPI) -> Notify | None:
    """Send notifications to the allowlisted Telegram chats, when configured."""
    if getattr(app.state, "notify_ready", False):
        return app.state.notify_fn
    telegram = app.state.settings.telegram
    notify: Notify | None = None
    if telegram.enabled:
        client = TelegramClient(telegram.bot_token)
        app.state.job_notify_client = client
        chat_ids = tuple(telegram.allowed_chat_ids)

        async def send(text: str) -> None:
            # Chunk at Telegram's UTF-16 limit and keep one bad chat from
            # suppressing delivery to the remaining chats.
            await send_notification(client.send_message, chat_ids, text)

        notify = send
    app.state.notify_fn = notify
    app.state.notify_ready = True
    return notify


async def _close_job_notifier(app: FastAPI) -> None:
    client = getattr(app.state, "job_notify_client", None)
    if client is None:
        return
    aclose = getattr(client, "aclose", None)
    if callable(aclose):
        await aclose()
        return
    close = getattr(client, "close", None)
    if callable(close):
        close()


async def _close_telegram_bot(app: FastAPI) -> None:
    bot = getattr(app.state, "telegram_bot", None)
    client = getattr(bot, "client", None)
    aclose = getattr(client, "aclose", None)
    if callable(aclose):
        await aclose()
        return
    close = getattr(client, "close", None)
    if callable(close):
        close()


def _last_episode_prune_ms(db: sqlite3.Connection) -> int:
    """Read the persisted daily-prune watermark, treating garbage as never run."""
    row = fetch_one(
        db, "SELECT value_json FROM settings WHERE key = ?", (EPISODE_PRUNE_KEY,)
    )
    if row is None:
        return 0
    value = load_json(row["value_json"])
    try:
        return int(value)
    except (TypeError, ValueError):
        logger.warning(
            "episodes: invalid %s watermark %r; pruning now",
            EPISODE_PRUNE_KEY,
            value,
        )
        return 0


def _record_episode_prune_ms(db: sqlite3.Connection, now_ms: int) -> None:
    """Persist the last successful daily-prune instant in ``settings``."""
    with transaction(db):
        db.execute(
            """
            INSERT INTO settings (key, value_json) VALUES (?, ?)
            ON CONFLICT (key) DO UPDATE SET value_json = excluded.value_json
            """,
            (EPISODE_PRUNE_KEY, dump_json(int(now_ms))),
        )


def prune_old_episodes(
    db: sqlite3.Connection,
    *,
    now_ms: int | None = None,
    retention_days: int = EPISODE_RETENTION_DAYS,
) -> int:
    """Delete episodes older than the retention window at most once a day.

    The cadence is persisted in the app DB rather than held only in memory, so a
    restart every few minutes cannot trigger a prune on every boot. Returns the
    number of rows deleted (zero when the daily branch is not due).
    """
    if retention_days < 0:
        raise ValueError("retention_days must not be negative")
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    last = _last_episode_prune_ms(db)
    if 0 <= now - last < EPISODE_PRUNE_INTERVAL_MS:
        return 0

    cutoff = datetime.fromtimestamp(
        (now - retention_days * EPISODE_PRUNE_INTERVAL_MS) / 1000, tz=UTC
    ).replace(microsecond=0).isoformat()
    deleted = EpisodeRepo(db).prune_before(cutoff)
    _record_episode_prune_ms(db, now)
    if deleted:
        logger.info("episodes: pruned %s row(s) older than %s", deleted, cutoff)
    return deleted


async def _run_in_thread(func, *args):
    """Run blocking telemetry work and wait for it before honouring cancel.

    ``asyncio.to_thread`` cancels the awaiting task immediately while the
    worker keeps using the shared SQLite connection. During lifespan shutdown
    that lets the connection close under a live query (observed as a native
    crash), so cancellation is deferred until the worker returns.
    """
    future = asyncio.ensure_future(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        with suppress(Exception):
            await asyncio.shield(future)
        raise


async def _telemetry_maintenance_loop(
    conn: sqlite3.Connection,
    *,
    app_db: sqlite3.Connection | None = None,
    rollup_interval_s: float = TELEMETRY_ROLLUP_INTERVAL_SEC,
    prune_interval_s: float = TELEMETRY_PRUNE_INTERVAL_SEC,
) -> None:
    """Keep the telemetry rollups fresh, old frames pruned, and old episodes gone.

    Every tick rebuilds the last closed buckets; every ``prune_interval_s`` the
    default retention windows are applied as well. When ``app_db`` is supplied,
    the daily episode-retention branch runs here too, guarded by a persisted
    watermark. All of this runs in a worker thread: a rollup touches three tiers
    and a prune deletes in commits, either of which would stall the event loop.
    Failures are logged, never raised: telemetry is a monitoring sidecar, and a
    locked or corrupt store must not take the core down with it.
    """
    last_prune = time.monotonic()
    while True:
        try:
            await _run_in_thread(maintain_rollups, conn)
            # A suspend/resume or a stalled tick can skip more closed buckets
            # than the steady-state pass rebuilds. Catch up the gap here too,
            # but only when the watermark (or a missing recent tail) says one
            # exists; a current store must not be rebuilt every tick.
            if await _run_in_thread(needs_catch_up, conn):
                await _run_in_thread(catch_up_rollups, conn)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("telemetry maintenance: rollup/catch-up failed")
        if app_db is not None:
            try:
                await _run_in_thread(prune_old_episodes, app_db)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("telemetry maintenance: episode prune failed")
        if time.monotonic() - last_prune >= prune_interval_s:
            try:
                await _run_in_thread(prune_telemetry, conn)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("telemetry maintenance: prune failed")
            last_prune = time.monotonic()
        await asyncio.sleep(rollup_interval_s)


def _start_robot_bridge(app: FastAPI) -> tuple[UnifiedRobotBridge, asyncio.Task]:
    """Initialize the Unified Robot bridge (USB + BLE) and run its reconnect loop.

    Both transports receive the same telemetry writer: firmware frames arrive
    on whichever link is up, and the writer's dedupe window is what keeps a
    frame seen on both from being stored twice.
    """
    writer = app.state.telemetry_writer
    usb_bridge = ArduinoBridge(db=app.state.db, telemetry_writer=writer)
    ble_bridge = BleBridge(db=app.state.db, telemetry_writer=writer)
    app.state.arduino_bridge = usb_bridge
    unified_bridge = UnifiedRobotBridge(
        usb_bridge=usb_bridge, ble_bridge=ble_bridge, db=app.state.db
    )
    set_unified_bridge(unified_bridge)
    app.state.unified_robot_bridge = unified_bridge
    task = asyncio.create_task(unified_bridge.run_reconnect_loop(), name="robot-reconnect")
    return unified_bridge, task


app = create_app(get_settings())
