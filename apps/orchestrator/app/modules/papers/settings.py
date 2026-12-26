"""Fixed pipeline constants and caps for the research paper feature.

Per-operator settings (pinned models, directory, caps) live on
:class:`app.config.Settings`; the shared stage names, statuses and parsing
limits live here so ingestion, API, frontend contracts and tests never drift.
"""

from __future__ import annotations

from dataclasses import dataclass

#: Default pinned provider/model slugs (also mirrored in app/config.py defaults).
DEFAULT_PROVIDER = "opencode_go"
DEFAULT_MODEL = "deepseek-v4.1-flash"
DEFAULT_VISION_MODEL = "deepseek-v4.1-flash"

PAPER_STATUSES = (
    "queued",
    "acquiring",
    "parsing",
    "analyzing",
    "needs_calibration",
    "compiling",
    "ready",
    "failed",
)
ACTIVE_STATUSES = frozenset(
    {"queued", "acquiring", "parsing", "analyzing", "compiling"}
)
READY_STATUSES = frozenset({"needs_calibration", "ready"})

DEPTH_TIERS = ("eli12", "first_principles", "practitioner", "critic")
GOALS = ("overview", "first_principles", "reimplement", "critique", "cross_pollinate")

GOAL_DEPTH_TIERS = {
    "overview": "eli12",
    "first_principles": "first_principles",
    "reimplement": "practitioner",
    "critique": "critic",
    "cross_pollinate": "first_principles",
}

MASTERY_STAGES = (
    "unknown",
    "intuition",
    "working",
    "can_derive",
    "can_apply",
    "critique",
)
STAGE_ORDER = {name: index for index, name in enumerate(MASTERY_STAGES)}

#: Iframe sandbox used by the viewer host (never add allow-same-origin).
IFRAME_SANDBOX = "allow-scripts allow-forms"

#: Strict CSP for the single-file explainer artifact.
ARTIFACT_CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data: blob:; font-src data:; connect-src 'none'; frame-src 'none'; "
    "form-action 'none'"
)

#: Artifact size warning threshold (mobile WebView OOM guard).
ARTIFACT_SIZE_WARN_BYTES = 12 * 1024 * 1024
#: Hard refusal for the fast QA gate.
ARTIFACT_SIZE_MAX_BYTES = 15 * 1024 * 1024

#: Telemetry / postMessage protocol identifier.
BRIDGE_PROTOCOL = "papers.v1"
EVENT_TYPES = frozenset(
    {
        "EXPLAIN_SELECTION",
        "CONFUSION_SIGNAL",
        "QUIZ_ANSWER",
        "SAVE_INSIGHT",
        "MICRO_EXP_RESULT",
        "ANALOGY_FEEDBACK",
        "POE_ANSWER",
        "TIER_CHANGE",
    }
)
ANALOGY_VERDICTS = frozenset({"clicked", "flopped"})
BRIDGE_MAX_BYTES = 64 * 1024
BRIDGE_MAX_MESSAGES_PER_SEC = 30


@dataclass(frozen=True)
class PaperLimits:
    """Hard bounds for parsing, persisted in the IR provenance."""

    max_pdf_bytes: int = 25 * 1024 * 1024
    max_pages: int = 500
    max_chunks: int = 2000
    timeout_sec: float = 120.0
    figure_dpi: int = 260
    page_dpi: int = 200
    max_figures: int = 16
    max_llm_figures: int = 16
    max_text_chars_for_llm: int = 18000


#: Prompt versions are hashed into cache keys so a prompt change invalidates.
PROMPT_VERSIONS = {
    "figure_plot": "v2",
    "figure_diagram": "v2",
    "figure_table": "v2",
    "page_ocr": "v2",
    "structural": "v2",
    "rhetorical": "v2",
    "equations": "v2",
    "blueprint": "v2",
    "analogies": "v2",
    "repair": "v2",
}


class PaperSettings:
    """Class-level alias for callers that prefer ``PaperSettings.X``."""

    STATUSES = PAPER_STATUSES
    ACTIVE_STATUSES = ACTIVE_STATUSES
    DEPTH_TIERS = DEPTH_TIERS
    GOALS = GOALS
    GOAL_DEPTH_TIERS = GOAL_DEPTH_TIERS
    MASTERY_STAGES = MASTERY_STAGES
    ARTIFACT_CSP = ARTIFACT_CSP
    IFRAME_SANDBOX = IFRAME_SANDBOX
    ARTIFACT_SIZE_WARN_BYTES = ARTIFACT_SIZE_WARN_BYTES
    ARTIFACT_SIZE_MAX_BYTES = ARTIFACT_SIZE_MAX_BYTES
    BRIDGE_PROTOCOL = BRIDGE_PROTOCOL
    EVENT_TYPES = EVENT_TYPES


__all__ = [
    "ACTIVE_STATUSES",
    "ANALOGY_VERDICTS",
    "ARTIFACT_CSP",
    "ARTIFACT_SIZE_MAX_BYTES",
    "ARTIFACT_SIZE_WARN_BYTES",
    "BRIDGE_MAX_BYTES",
    "BRIDGE_MAX_MESSAGES_PER_SEC",
    "BRIDGE_PROTOCOL",
    "DEFAULT_MODEL",
    "DEFAULT_PROVIDER",
    "DEFAULT_VISION_MODEL",
    "DEPTH_TIERS",
    "EVENT_TYPES",
    "GOALS",
    "GOAL_DEPTH_TIERS",
    "IFRAME_SANDBOX",
    "MASTERY_STAGES",
    "PAPER_STATUSES",
    "PROMPT_VERSIONS",
    "READY_STATUSES",
    "STAGE_ORDER",
    "PaperLimits",
    "PaperSettings",
]
