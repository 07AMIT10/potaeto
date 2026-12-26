from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

load_dotenv()

DEFAULT_DB_PATH = "data/potaeto.db"


def _valid_timezone(name: str | None) -> str | None:
    """Return ``name`` when it is an IANA zone, else ``None``."""
    candidate = (name or "").strip()
    if not candidate:
        return None
    try:
        ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    return candidate


def _system_timezone() -> str:
    """Best-effort IANA name for the host's local zone.

    ``TZ`` wins, then ``/etc/timezone``, then the ``/etc/localtime`` symlink.
    A container with none of these gets UTC rather than a fixed-offset tzinfo
    that cannot be stored as a ZoneInfo name.
    """
    candidates = [os.environ.get("TZ")]
    try:
        candidates.append(Path("/etc/timezone").read_text().strip())
    except OSError:
        pass
    try:
        target = Path("/etc/localtime").resolve()
        parts = target.parts
        if "zoneinfo" in parts:
            index = parts.index("zoneinfo")
            candidates.append("/".join(parts[index + 1 :]))
    except (OSError, ValueError):
        pass
    for candidate in candidates:
        validated = _valid_timezone(candidate)
        if validated:
            return validated
    return "UTC"


@dataclass(frozen=True)
class OpenCodeSettings:
    """OpenCode Go provider settings."""

    api_key: str = ""
    base_url: str = ""
    session_id: str = ""


@dataclass(frozen=True)
class OpenRouterSettings:
    """OpenRouter provider settings."""

    api_key: str = ""
    base_url: str = ""
    http_referer: str = ""
    app_title: str = "Potaeto"


@dataclass(frozen=True)
class TelegramSettings:
    """Optional Telegram remote control.

    The bot is fail-closed: it starts only when both a token and at least one
    allowed chat id are configured. Every other chat is ignored without a reply.
    """

    bot_token: str = ""
    allowed_chat_ids: list[int] = field(default_factory=list)

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.allowed_chat_ids)


@dataclass(frozen=True)
class Settings:
    """Runtime settings for the core API."""

    db_path: str | Path = DEFAULT_DB_PATH
    #: Sensor-frame and rollup store. Empty resolves to ``telemetry.db`` next to
    #: the core database; the writer and the history readers share the path.
    telemetry_db_path: str | Path = ""
    #: Host-metrics store, resolved the same way as ``telemetry_db_path``.
    host_db_path: str | Path = ""
    #: Which history reader the API prefers: ``new`` (rollups) or ``legacy``
    #: (``serial_events``). Kept here so one settings object describes a run.
    telemetry_source: str = "new"
    version: str = "0.1.0"
    app_name: str = "Potaeto Core"
    model: str = ""
    #: Preferred provider name (``opencode_go``, ``openrouter``). Empty means
    #: registration order, with the provider that actually lists ``model``
    #: promoted first.
    provider: str = ""
    #: Cap on tokens the provider may generate per call. Required in practice:
    #: OpenRouter treats a missing ``max_tokens`` as the model maximum and
    #: rejects the request when the account cannot cover it.
    max_output_tokens: int = 4096
    #: Vision-capable model used by ``POST /v1/vision/analyze``. Defaults to a
    #: free OpenRouter multimodal model; empty falls back to that default.
    vision_model: str = ""
    #: Test-only: return the canned mock when no vision provider answers.
    #: Never enable in production.
    vision_mock: bool = False
    #: Memory scope used for retrieval. A project scope (``project:potaeto``)
    #: widens retrieval to that project plus global; ``global`` means global only.
    memory_scope: str = "project:potaeto"
    #: Upper bound on the assembled-context token budget, regardless of how
    #: large the selected model's catalog window is.
    context_ceiling_tokens: int = 32000
    #: Lower bound so a small context window still leaves room to answer.
    context_floor_tokens: int = 4000
    #: Canonical markdown memory tree. Empty disables the startup indexer; the
    #: CLI (``python -m app.cli index-memory``) still works on demand.
    memory_dir: str = ""
    #: ``Secure`` on the device cookie. Defaults on for production; local dev
    #: over plain HTTP opts out with ``POTAETO_COOKIE_SECURE=0``.
    cookie_secure: bool = True
    #: Voice endpoint auth mode: ``warn`` logs and allows, ``enforce`` rejects.
    #: Any value other than ``warn`` is treated as ``enforce``.
    voice_auth: str = "warn"
    #: Upper bound on an uploaded transcription clip, checked before STT work.
    voice_max_upload_bytes: int = 16 * 1024 * 1024
    cors_origins: list[str] = field(
        default_factory=lambda: [
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:8080",
            "http://127.0.0.1:8080",
            "http://tauri.localhost",
            "https://tauri.localhost",
            "tauri://localhost",
        ]
    )
    #: Run the background job runner. Off by default so tests and one-off CLI
    #: commands never start a worker by accident.
    scheduler_enabled: bool = False
    #: Insights awareness: the prompt summary, chat tools, proactive notes, and
    #: the two scheduled detector jobs. Off by default; the feature reads the
    #: telemetry sidecars and must be opted into.
    awareness_enabled: bool = False
    #: IANA zone used for "today", quiet hours, and local pattern times.
    user_tz: str = field(default_factory=_system_timezone)
    #: Cap on proactive notes per local day.
    awareness_max_notes_per_day: int = 3
    #: ``HH:MM-HH:MM`` local quiet window; equal endpoints disable it.
    awareness_quiet_hours: str = "22:00-08:00"
    #: Register the offline provider used by ``scripts/smoke.sh``. This is a
    #: test-only switch and must stay unset in production.
    smoke_provider: bool = False
    #: Per-caller request budgets, both over a 60-second window.
    rate_limit_pair_per_min: int = 10
    rate_limit_chat_per_min: int = 30
    #: Movement budgets over the same window. Import parses untrusted XML and
    #: runs the pipeline; complete/recompute replay safely, so a modest cap
    #: never hurts an honest client that retries.
    rate_limit_movement_import_per_min: int = 6
    rate_limit_movement_complete_per_min: int = 10
    rate_limit_movement_recompute_per_min: int = 10
    #: Wearables analysis budgets over the same window, mirroring movement:
    #: analyze/complete recompute DSP (expensive), analysis GET is a cache read
    #: on the happy path but may trigger a sync first-view compute.
    rate_limit_wearables_analyze_per_min: int = 10
    rate_limit_wearables_complete_per_min: int = 10
    rate_limit_wearables_analysis_per_min: int = 30
    #: Seed the nightly wearables daily-rollup job. Mirrors the patterns
    #: precedent (a dedicated feature flag, off by default, plus the scheduler
    #: switch): the job only exists when explicitly opted in.
    wearables_daily_enabled: bool = False
    #: Body awareness line in the prompt ("Body (last night): ..."). Off by
    #: default, mirroring ``awareness_enabled``: the line reads the latest
    #: wearables daily rollup and must be opted into explicitly.
    wearables_awareness_enabled: bool = False
    #: Path to standalone Lens MCP sidecar binary (or empty for auto-detect).
    lens_mcp_path: str = ""
    #: Directory for immutable compressed wearable chunks; empty resolves next to
    #: ``db_path`` under ``wearables/``.
    wearables_dir: str | Path = ""
    wearables_max_compressed_bytes: int = 8 * 1024 * 1024
    wearables_max_uncompressed_bytes: int = 64 * 1024 * 1024
    #: Journal media tree name under the db_path directory; the journal root
    #: resolves to ``<db_dir>/journal_dir_name``.
    journal_dir_name: str = "journal"
    #: Public origin used in reminder links (empty disables laptop links).
    journal_public_url: str = ""
    #: Dedicated journal Google account OAuth (YouTube offload). Empty until
    #: the operator completes the documented setup; secrets stay in env.
    journal_yt_client_id: str = ""
    journal_yt_client_secret: str = ""
    journal_yt_refresh_token: str = ""
    #: Free-tier offsite backup destination (S3-compatible). Empty until the
    #: operator configures it; the backup key file holds the bundle key.
    journal_backup_bucket: str = ""
    journal_backup_endpoint_url: str = ""
    journal_backup_region: str = ""
    journal_backup_access_key_id: str = ""
    journal_backup_secret_access_key: str = ""
    journal_backup_key_file: str = ""
    #: Dedicated model/provider for journal summaries and live bubbles. The
    #: stored chat selection is not reused here: it may name a model the
    #: journal provider does not list (the deploy-gate failure), so journal
    #: calls always resolve through the provider registry for this pair.
    journal_model: str = "muse-ember-1.1"
    journal_provider: str = "opencode_go"
    #: Research paper pipeline: dedicated pinned provider/model roles, never
    #: the chat UI selection. Both default to the multimodal DeepSeek V4.1
    #: Flash 1214 slug served by opencode_go.
    paper_provider: str = "opencode_go"
    paper_model: str = "deepseek-v4.1-flash"
    paper_vision_model: str = "deepseek-v4.1-flash"
    #: Paper storage tree: explicit path wins, else <db_dir>/<papers_dir_name>.
    papers_dir: str = ""
    papers_dir_name: str = "papers"
    paper_ticket_secret: str = ""
    paper_max_pdf_bytes: int = 25 * 1024 * 1024
    paper_max_pages: int = 500
    paper_max_chunks: int = 2000
    paper_llm_timeout_sec: float = 60.0
    paper_max_figures: int = 16
    #: Paper model roles generate long structured JSON; this cap is separate
    #: from the chat ``max_output_tokens`` cap. Reasoning is disabled by
    #: default ("none") because reasoning tokens count against max_tokens and
    #: can starve the JSON content on long prompts; operators may opt into
    #: low/high/max via POTAETO_PAPER_REASONING_EFFORT.
    paper_max_output_tokens: int = 8192
    paper_reasoning_effort: str = "none"
    paper_llm_concurrency: int = 4
    opencode: OpenCodeSettings = field(default_factory=OpenCodeSettings)
    openrouter: OpenRouterSettings = field(default_factory=OpenRouterSettings)
    telegram: TelegramSettings = field(default_factory=TelegramSettings)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Load core settings from the environment."""
    return Settings(
        db_path=_env_str("POTAETO_DB_PATH", default=DEFAULT_DB_PATH),
        telemetry_db_path=_env_str("POTAETO_TELEMETRY_DB_PATH"),
        host_db_path=_env_str("POTAETO_HOST_DB_PATH"),
        telemetry_source=_env_str("POTAETO_TELEMETRY_SOURCE", default="new").lower(),
        model=_env_str("POTAETO_MODEL"),
        provider=_env_str("POTAETO_PROVIDER"),
        max_output_tokens=_env_positive_int("POTAETO_MAX_OUTPUT_TOKENS", 4096),
        vision_model=_env_str("POTAETO_VISION_MODEL"),
        vision_mock=_env_bool("POTAETO_VISION_MOCK"),
        memory_scope=_env_str("POTAETO_MEMORY_SCOPE", default="project:potaeto"),
        context_ceiling_tokens=_env_positive_int("POTAETO_CONTEXT_CEILING", 32000),
        context_floor_tokens=_env_positive_int("POTAETO_CONTEXT_FLOOR", 4000),
        memory_dir=_env_str("POTAETO_MEMORY_DIR"),
        cookie_secure=_env_bool("POTAETO_COOKIE_SECURE", default=True),
        voice_auth=_env_str("POTAETO_VOICE_AUTH", default="warn").lower(),
        voice_max_upload_bytes=_env_positive_int(
            "POTAETO_VOICE_MAX_UPLOAD_BYTES", 16 * 1024 * 1024
        ),
        cors_origins=_env_list(
            "POTAETO_CORS_ORIGINS",
            [
                "http://localhost:3000",
                "http://127.0.0.1:3000",
                "http://localhost:8080",
                "http://127.0.0.1:8080",
                "http://tauri.localhost",
                "https://tauri.localhost",
                "tauri://localhost",
            ],
        ),
        scheduler_enabled=_env_bool("POTAETO_SCHEDULER_ENABLED"),
        awareness_enabled=_env_bool("POTAETO_AWARENESS_ENABLED"),
        user_tz=_valid_timezone(_env_str("POTAETO_USER_TZ")) or _system_timezone(),
        awareness_max_notes_per_day=_env_int("POTAETO_AWARENESS_MAX_NOTES_PER_DAY", 3),
        awareness_quiet_hours=_env_str(
            "POTAETO_AWARENESS_QUIET_HOURS", default="22:00-08:00"
        ),
        smoke_provider=_env_bool("POTAETO_SMOKE_PROVIDER"),
        rate_limit_pair_per_min=_env_int("RATE_LIMIT_PAIR_PER_MIN", 10),
        rate_limit_chat_per_min=_env_int("RATE_LIMIT_CHAT_PER_MIN", 30),
        rate_limit_movement_import_per_min=_env_int(
            "RATE_LIMIT_MOVEMENT_IMPORT_PER_MIN", 6
        ),
        rate_limit_movement_complete_per_min=_env_int(
            "RATE_LIMIT_MOVEMENT_COMPLETE_PER_MIN", 10
        ),
        rate_limit_movement_recompute_per_min=_env_int(
            "RATE_LIMIT_MOVEMENT_RECOMPUTE_PER_MIN", 10
        ),
        rate_limit_wearables_analyze_per_min=_env_int(
            "RATE_LIMIT_WEARABLES_ANALYZE_PER_MIN", 10
        ),
        rate_limit_wearables_complete_per_min=_env_int(
            "RATE_LIMIT_WEARABLES_COMPLETE_PER_MIN", 10
        ),
        rate_limit_wearables_analysis_per_min=_env_int(
            "RATE_LIMIT_WEARABLES_ANALYSIS_PER_MIN", 30
        ),
        wearables_daily_enabled=_env_bool("POTAETO_WEARABLES_DAILY_ENABLED"),
        wearables_awareness_enabled=_env_bool("POTAETO_WEARABLES_AWARENESS_ENABLED"),
        lens_mcp_path=_env_str("LENS_MCP_PATH", default=""),
        wearables_dir=_env_str("POTAETO_WEARABLES_DIR", default=""),
        wearables_max_compressed_bytes=_env_positive_int(
            "POTAETO_WEARABLES_MAX_COMPRESSED_BYTES", 8 * 1024 * 1024
        ),
        wearables_max_uncompressed_bytes=_env_positive_int(
            "POTAETO_WEARABLES_MAX_UNCOMPRESSED_BYTES", 64 * 1024 * 1024
        ),
        journal_dir_name=_env_str("POTAETO_JOURNAL_DIR_NAME", default="journal"),
        journal_public_url=_env_str("POTAETO_JOURNAL_PUBLIC_URL"),
        journal_yt_client_id=_env_str("POTAETO_JOURNAL_YT_CLIENT_ID"),
        journal_yt_client_secret=_env_str("POTAETO_JOURNAL_YT_CLIENT_SECRET"),
        journal_yt_refresh_token=_env_str("POTAETO_JOURNAL_YT_REFRESH_TOKEN"),
        journal_backup_bucket=_env_str("POTAETO_JOURNAL_BACKUP_BUCKET"),
        journal_backup_endpoint_url=_env_str("POTAETO_JOURNAL_BACKUP_ENDPOINT_URL"),
        journal_backup_region=_env_str("POTAETO_JOURNAL_BACKUP_REGION"),
        journal_backup_access_key_id=_env_str("POTAETO_JOURNAL_BACKUP_ACCESS_KEY_ID"),
        journal_backup_secret_access_key=_env_str(
            "POTAETO_JOURNAL_BACKUP_SECRET_ACCESS_KEY"
        ),
        journal_backup_key_file=_env_str("POTAETO_JOURNAL_BACKUP_KEY_FILE"),
        journal_model=_env_str(
            "POTAETO_JOURNAL_MODEL", default="muse-ember-1.1"
        ),
        journal_provider=_env_str(
            "POTAETO_JOURNAL_PROVIDER", default="opencode_go"
        ),
        paper_provider=_env_str("POTAETO_PAPER_PROVIDER", default="opencode_go"),
        paper_model=_env_str("POTAETO_PAPER_MODEL", default="deepseek-v4.1-flash"),
        paper_vision_model=_env_str(
            "POTAETO_PAPER_VISION_MODEL", default="deepseek-v4.1-flash"
        ),
        papers_dir=_env_str("POTAETO_PAPERS_DIR"),
        papers_dir_name=_env_str("POTAETO_PAPERS_DIR_NAME", default="papers"),
        paper_ticket_secret=_env_str(
            "POTAETO_PAPER_TICKET_SECRET", "POTAETO_MEDIA_TICKET_SECRET"
        ),
        paper_max_pdf_bytes=_env_positive_int(
            "POTAETO_PAPER_MAX_PDF_BYTES", 25 * 1024 * 1024
        ),
        paper_max_pages=_env_positive_int("POTAETO_PAPER_MAX_PAGES", 500),
        paper_max_chunks=_env_positive_int("POTAETO_PAPER_MAX_CHUNKS", 2000),
        paper_llm_timeout_sec=_env_float("POTAETO_PAPER_LLM_TIMEOUT_SEC", 60.0),
        paper_max_figures=_env_positive_int("POTAETO_PAPER_MAX_FIGURES", 16),
        paper_max_output_tokens=_env_positive_int(
            "POTAETO_PAPER_MAX_OUTPUT_TOKENS", 8192
        ),
        paper_reasoning_effort=_env_str(
            "POTAETO_PAPER_REASONING_EFFORT", default="none"
        ),
        paper_llm_concurrency=_env_positive_int("POTAETO_PAPER_LLM_CONCURRENCY", 4),
        opencode=OpenCodeSettings(
            api_key=_env_str("OPENCODE_API_KEY", "OPENCODE_GO_API_KEY"),
            base_url=_env_str("OPENCODE_BASE_URL"),
            session_id=_env_str("OPENCODE_SESSION_ID"),
        ),
        openrouter=OpenRouterSettings(
            api_key=_env_str("OPENROUTER_API_KEY"),
            base_url=_env_str("OPENROUTER_BASE_URL"),
            http_referer=_env_str("OPENROUTER_HTTP_REFERER"),
            app_title=_env_str("OPENROUTER_APP_TITLE", default="Potaeto"),
        ),
        telegram=TelegramSettings(
            bot_token=_env_str("TELEGRAM_BOT_TOKEN"),
            allowed_chat_ids=_env_int_list("TELEGRAM_ALLOWED_CHAT_IDS"),
        ),
    )


def _env_str(key: str, *fallback_keys: str, default: str = "") -> str:
    for k in (key, *fallback_keys):
        v = os.environ.get(k, "").strip()
        if v:
            return v
    return default


def _env_int(key: str, default: int) -> int:
    v = os.environ.get(key, "").strip()
    if not v:
        return default
    try:
        return int(v)
    except ValueError:
        return default


def _env_positive_int(key: str, default: int) -> int:
    """Read an int from env, falling back to ``default`` unless it is positive."""
    value = _env_int(key, default)
    return value if value > 0 else default


def _env_float(key: str, default: float) -> float:
    v = os.environ.get(key, "").strip()
    if not v:
        return default
    try:
        return float(v)
    except ValueError:
        return default


def _env_bool(key: str, default: bool = False) -> bool:
    """Read a truthy env flag (``1``, ``true``, ``yes``, ``on``)."""
    v = os.environ.get(key, "").strip().lower()
    if not v:
        return default
    return v in {"1", "true", "yes", "on"}


def _env_list(key: str, default: list[str] | None = None) -> list[str]:
    """Comma-separated list from env var."""
    v = os.environ.get(key, "").strip()
    if not v:
        return default or []
    return [item.strip() for item in v.split(",") if item.strip()]


def _env_int_list(key: str) -> list[int]:
    """Comma-separated integer list; invalid entries are dropped."""
    values: list[int] = []
    for item in _env_list(key):
        try:
            values.append(int(item))
        except ValueError:
            continue
    return values


@dataclass
class SupabaseSettings:
    url: str
    anon_key: str
    service_role_key: str = ""


@dataclass
class GeminiSettings:
    api_key: str = ""


@dataclass
class HealthSettings:
    """Tunable thresholds for the smart routing health tracker."""

    rolling_window_size: int = 30
    rate_limit_base_backoff: float = 15.0
    rate_limit_max_backoff: float = 300.0
    error_base_backoff: float = 3.0
    error_max_backoff: float = 30.0
    healthy_threshold: float = 0.90
    degraded_threshold: float = 0.50
    degraded_penalty: int = 50
    unhealthy_penalty: int = 200
    error_message_max_len: int = 500


@dataclass
class RoutingSettings:
    """Provider and model routing configuration."""

    enabled_providers: list[str] = field(
        default_factory=lambda: [
            "gemini",
            "groq",
            "cerebras",
            "sambanova",
            "openrouter",
            "huggingface",
        ]
    )
    default_priority: int = 100
    default_task_type: str = "skill_text"
    default_postprocess_kind: str = "trim"
    models_config_cache_ttl_sec: int = 60


@dataclass
class AppSettings:
    supabase: SupabaseSettings
    gemini: GeminiSettings
    health: HealthSettings
    routing: RoutingSettings


@lru_cache(maxsize=1)
def get_app_settings() -> AppSettings:
    """Legacy Supabase-era settings, kept until the provider rewrite lands."""
    supabase_url = _env_str("SUPABASE_URL", "NEXT_PUBLIC_SUPABASE_URL")
    # Prefer service role key so orchestrator can read models_config (RLS is admin-only)
    service_role_key = _env_str("SUPABASE_SERVICE_ROLE_KEY")
    anon_key = _env_str("SUPABASE_ANON_KEY", "NEXT_PUBLIC_SUPABASE_ANON_KEY")
    supabase_key = service_role_key or anon_key
    if not supabase_url or not supabase_key:
        raise RuntimeError(
            "Supabase URL and key (SUPABASE_SERVICE_ROLE_KEY or SUPABASE_ANON_KEY) not configured for orchestrator"
        )

    gemini_key = _env_str("GOOGLE_GEMINI_API_KEY", "GEMINI_API_KEY")

    health = HealthSettings(
        rolling_window_size=_env_int("HEALTH_ROLLING_WINDOW_SIZE", 30),
        rate_limit_base_backoff=_env_float("HEALTH_RATE_LIMIT_BASE_BACKOFF", 15.0),
        rate_limit_max_backoff=_env_float("HEALTH_RATE_LIMIT_MAX_BACKOFF", 300.0),
        error_base_backoff=_env_float("HEALTH_ERROR_BASE_BACKOFF", 3.0),
        error_max_backoff=_env_float("HEALTH_ERROR_MAX_BACKOFF", 30.0),
        healthy_threshold=_env_float("HEALTH_HEALTHY_THRESHOLD", 0.90),
        degraded_threshold=_env_float("HEALTH_DEGRADED_THRESHOLD", 0.50),
        degraded_penalty=_env_int("HEALTH_DEGRADED_PENALTY", 50),
        unhealthy_penalty=_env_int("HEALTH_UNHEALTHY_PENALTY", 200),
        error_message_max_len=_env_int("HEALTH_ERROR_MESSAGE_MAX_LEN", 500),
    )

    routing = RoutingSettings(
        enabled_providers=_env_list(
            "ENABLED_PROVIDERS",
            ["gemini", "groq", "cerebras", "sambanova", "openrouter", "huggingface"],
        ),
        default_priority=_env_int("MODEL_DEFAULT_PRIORITY", 100),
        default_task_type=_env_str("DEFAULT_TASK_TYPE", default="skill_text"),
        default_postprocess_kind=_env_str("DEFAULT_POSTPROCESS_KIND", default="trim"),
        models_config_cache_ttl_sec=_env_int("MODELS_CONFIG_CACHE_TTL_SEC", 60),
    )

    return AppSettings(
        supabase=SupabaseSettings(
            url=supabase_url, anon_key=anon_key, service_role_key=service_role_key
        ),
        gemini=GeminiSettings(api_key=gemini_key),
        health=health,
        routing=routing,
    )
