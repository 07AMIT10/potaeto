"""Potaeto core application factory (composition root).

The kernel builds the FastAPI app, opens the core database, mounts its own
routers, and then lets discovered feature modules contribute configuration,
middleware, routers, startup, and shutdown hooks. Nothing in this file names a
feature module: adding one is a new ``app.modules.<id>`` package only.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from functools import partial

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
from app.api.health import router as health_router
from app.api.jobs import router as jobs_router
from app.api.models import router as models_router
from app.api.monitor import router as monitor_router
from app.api.sync import router as sync_router
from app.api.tasks import router as tasks_router
from app.api.workflows import router as workflows_router
from app.config import Settings, get_settings
from app.db.connection import connect_db, run_migrations
from app.logging_setup import configure_logging
from app.model_selection import read_active_selection, select_providers
from app.module_system import ModuleAppContext, discover_modules, run_hook
from app.providers.registry import ProviderRegistry, build_provider, first_model_info
from app.scheduler.runner import JobRunner, Notify, Scheduler
from app.security.ratelimit import RateLimiter
from app.telegram.bot import TelegramBot
from app.telegram.client import TelegramClient
from app.telegram.notify import send_notification

logger = logging.getLogger(__name__)


def _configure_logging() -> None:
    """Configure application logging (shared with the voice worker)."""
    configure_logging()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the core app: open the database, mount routes, wire modules."""
    _configure_logging()
    settings = settings or get_settings()

    db = connect_db(settings.db_path)
    run_migrations(db)
    modules = discover_modules()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        started: list = []
        kernel_tasks: list[tuple[str, asyncio.Task]] = []
        try:
            # Kernel startup: resolve the active model, then build the task
            # engine whose registry includes every module's contributed tools.
            await _initialize_agent_state(app)
            app.state.task_engine = _build_task_engine(app)
            app.state.task_engine.recover_orphans()
            # Module startup follows dependency order (telemetry writer,
            # indexer, workers, bridges, job seeding) before background loops.
            # Mark a module started before invoking its hook so a partially
            # started module still gets its shutdown hook on failure/cancel.
            for module in modules:
                started.append(module)
                await run_hook(module.startup, app)
            if settings.telegram.enabled:
                bot_task = _start_telegram_bot(app)
                if bot_task is not None:
                    kernel_tasks.append(("telegram-bot", bot_task))
            if settings.scheduler_enabled:
                kernel_tasks.append(("job-runner", _start_job_runner(app)))
                # Recovered/queued tasks are claimed by the same background-
                # worker switch as cron: production runs it, one-off CLI/tests
                # do not.
                kernel_tasks.append(
                    (
                        "task-poller",
                        asyncio.create_task(
                            app.state.task_engine.run_poller(),
                            name="task-poller",
                        ),
                    )
                )
            yield
        finally:
            # Also runs when startup fails part-way. Every cleanup step is
            # independent so one failing hook cannot skip the rest or db.close.
            for name, task in reversed(kernel_tasks):
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.exception("shutdown: kernel task %s failed", name)
            for module in reversed(started):
                try:
                    await run_hook(module.shutdown, app)
                except (Exception, asyncio.CancelledError):
                    logger.exception("shutdown: module %s failed", module.id)
            try:
                await _close_telegram_bot(app)
            except Exception:
                logger.exception("shutdown: closing telegram bot failed")
            try:
                await _close_job_notifier(app)
            except Exception:
                logger.exception("shutdown: closing job notifier failed")
            try:
                db.close()
            except Exception:
                logger.exception("shutdown: closing database failed")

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

    app.state.db = db
    app.state.settings = settings
    app.state.started_at = time.monotonic()
    app.state.providers = ProviderRegistry.from_settings(settings)
    app.state.model = settings.model
    app.state.provider_candidates = []
    app.state.model_info = None
    app.state.turn_queue = TurnQueue()
    app.state.rate_limiter = RateLimiter()
    app.state.telegram_bot = None
    app.state.scheduler = Scheduler(db)
    app.state.job_runner = None
    # "Run now" must work even when the background poll is disabled, so the
    # router can build the same runner on demand.
    app.state.job_runner_factory = partial(_build_job_runner, app)
    app.state.job_notify_client = None
    app.state.swarm_coordinator = SwarmCoordinator()
    app.state.task_engine = TaskEngine(db, swarm_coordinator=app.state.swarm_coordinator)

    # Module configuration runs before routers mount: modules may attach state
    # (telemetry store, paper service, wearable vault) their routers read.
    module_ctx = ModuleAppContext(settings=settings, db=db)
    for module in modules:
        if module.configure is not None:
            module.configure(app, module_ctx)
        for middleware in module.asgi_middlewares:
            app.add_middleware(middleware)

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
            # Journal HEAD probes report per-segment size/hash in headers;
            # the web uploader must be able to read them cross-origin.
            "X-Stored-Bytes",
            "X-Sha256",
        ],
    )

    install_error_handlers(app)
    for router in (
        health_router,
        auth_router,
        admin_router,
        sync_router,
        jobs_router,
        models_router,
        chat_router,
        approvals_router,
        monitor_router,
        tasks_router,
        workflows_router,
    ):
        app.include_router(router)
    for module in modules:
        for router in module.resolved_routers():
            app.include_router(router)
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
            include_wearables=True,
            telemetry_db_path=telemetry_path,
            host_db_path=host_path,
            paper_service=getattr(state, "paper_service", None),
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
            paper_service=getattr(state, "paper_service", None),
            include_paper_jobs=True,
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
    ``provider=None``; LLM steps then record a clear error instead of pretending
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
            include_wearables_jobs=True,
            include_journal_jobs=True,
            telemetry_db_path=telemetry_path,
            host_db_path=host_path,
            awareness_timezone=state.settings.user_tz,
            paper_service=getattr(state, "paper_service", None),
            include_paper_jobs=True,
        ),
        provider=build_provider(choices) if choices else None,
        model=state.model or None,
        # The journal pipeline step re-resolves its dedicated model through
        # the registry instead of reusing the stored chat selection above.
        provider_registry=getattr(state, "providers", None),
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


app = create_app(get_settings())
