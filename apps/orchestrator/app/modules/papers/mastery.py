"""Concept mastery: 6-stage FSM plus FSRS DSR memory decay.

Pure helpers are testable standalone; :func:`update_mastery` and
:func:`record_misconception` persist to ``papers.db`` through
:class:`app.modules.papers.graph.PapersGraph`. Unknown concepts are created lazily
where an edge needs an endpoint, and never crash.
"""

from __future__ import annotations

import hashlib
import math
import sqlite3
from datetime import UTC, datetime
from typing import Any, NamedTuple

from app.modules.papers.ir import normalize_ws, slugify, utc_now
from app.modules.papers.settings import MASTERY_STAGES, STAGE_ORDER

DECAY = -0.5
FACTOR = 19.0 / 81.0

STAGES = MASTERY_STAGES
_WORKING_INDEX = STAGE_ORDER.get("working", 2)


class FSRSUpdate(NamedTuple):
    stability: float
    difficulty: float


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(str(value).strip(), fmt)
                break
            except ValueError:
                continue
        else:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _now_dt(now: Any) -> datetime:
    dt = _parse_dt(now)
    return dt or datetime.now(UTC)


def normalize_confidence(confidence: Any) -> str:
    text = str(confidence or "").strip().lower().replace("-", "_").replace(" ", "_")
    if text in ("certain", "sure", "high", "very_sure"):
        return "certain"
    if text in ("guess", "guessing", "low", "unsure"):
        return "guess"
    if text in ("somewhat_sure", "somewhat", "medium", "moderate", "unsure_somewhat"):
        return "somewhat_sure"
    return "somewhat_sure"


def retrievability(stability: float, elapsed_days: float) -> float:
    """FSRS power-law forgetting curve R = (1 + FACTOR * t / S) ** DECAY."""
    try:
        s = float(stability)
        t = float(elapsed_days)
    except (TypeError, ValueError):
        return 0.0
    if s <= 0.0:
        return 0.0
    if t < 0.0:
        t = 0.0
    if s == 0.0:
        return 0.0
    return (1.0 + FACTOR * t / s) ** DECAY


def _rating_to_label(rating: Any) -> str:
    if isinstance(rating, (int, float)):
        mapping = {1: "again", 2: "hard", 3: "good", 4: "easy"}
        return mapping.get(int(rating), "good")
    text = str(rating or "").strip().lower()
    aliases = {
        "wrong": "again",
        "fail": "again",
        "failed": "again",
        "incorrect": "again",
        "again": "again",
        "guess": "hard",
        "hard": "hard",
        "somewhat_sure": "good",
        "good": "good",
        "certain": "easy",
        "easy": "easy",
    }
    return aliases.get(text, "good")


def update_fsrs(
    stability: float,
    difficulty: float,
    rating: Any,
    *,
    elapsed_days: float = 0.0,
) -> FSRSUpdate:
    """Update FSRS stability/difficulty for one review rating."""
    try:
        s = max(0.0, float(stability or 0.0))
    except (TypeError, ValueError):
        s = 0.0
    try:
        d = max(1.0, min(10.0, float(difficulty if difficulty is not None else 5.0)))
    except (TypeError, ValueError):
        d = 5.0
    r = _rating_to_label(rating)
    elapsed = max(0.0, float(elapsed_days or 0.0))
    if r == "again":
        s_new = max(0.4, s * 0.4) if s > 0 else 0.4
        d_new = min(10.0, d + 1.0)
    elif r == "hard":
        s_new = max(1.0, s * 1.2 + 0.3) if s > 0 else 1.0
        d_new = min(10.0, d + 0.3)
    elif r == "good":
        base = s if s > 0 else 0.0
        s_new = max(1.5, base * 1.7 + 1.0) if base > 0 else 2.0
        d_new = max(1.0, d - 0.2)
    else:  # easy
        base = s if s > 0 else 0.0
        s_new = max(2.0, base * 2.5 + 2.0) if base > 0 else 4.0
        d_new = max(1.0, d - 0.5)
    # A successful review after a long delay earns a little extra stability.
    if r in ("good", "easy") and elapsed > 0 and s > 0:
        prev_r = retrievability(s, elapsed)
        s_new *= 1.0 + 0.25 * max(0.0, 1.0 - prev_r)
    return FSRSUpdate(round(s_new, 4), round(min(10.0, max(1.0, d_new)), 4))


def is_mastered(record: dict[str, Any] | None, now: Any = None) -> bool:
    """Mastered = stage >= working AND FSRS retrievability >= 0.85."""
    if not record:
        return False
    stage = str(record.get("stage") or "unknown")
    if STAGE_ORDER.get(stage, 0) < _WORKING_INDEX:
        return False
    try:
        stability = float(record.get("fsrs_stability") or 0.0)
    except (TypeError, ValueError):
        return False
    if stability <= 0.0:
        return False
    last = record.get("last_evidence_at") or record.get("updated_at")
    last_dt = _parse_dt(last)
    now_dt = _now_dt(now)
    if last_dt is None:
        elapsed_days = 0.0
    else:
        elapsed_days = max(0.0, (now_dt - last_dt).total_seconds() / 86400.0)
    return retrievability(stability, elapsed_days) >= 0.85


def _as_graph(graph: Any) -> Any:
    if isinstance(graph, sqlite3.Connection):
        from app.modules.papers.graph import PapersGraph

        return PapersGraph(graph)
    return graph


_MC_KINDS = frozenset({"probe", "quiz", "poe", "mc", "counterfactual"})


def _difficulty_rating(concept_difficulty: Any, graph: Any, concept_id: str) -> float:
    raw = concept_difficulty
    if raw is None:
        try:
            node = graph.get_node(concept_id)
            payload = (node or {}).get("json_payload") or {}
            if isinstance(payload, dict):
                raw = payload.get("difficulty")
        except Exception:  # noqa: BLE001 - minimal graph doubles
            raw = None
    try:
        diff = float(raw) if raw is not None else 3.0
    except (TypeError, ValueError):
        diff = 3.0
    diff = max(1.0, min(5.0, diff))
    # Map concept difficulty 1..5 to Elo opponent rating 800..1200 (default 1000).
    return 1000.0 + (diff - 3.0) * 100.0


def update_mastery(
    graph: Any,
    user_id: str,
    concept_id: str,
    *,
    correct: bool,
    confidence: str = "somewhat_sure",
    kind: str = "probe",
    concept_difficulty: int | float | None = None,
    now: Any = None,
) -> dict[str, Any]:
    """Apply one evidence event to the concept's FSM + FSRS state."""
    g = _as_graph(graph)
    confidence = normalize_confidence(confidence)
    correct = bool(correct)
    now_dt = _now_dt(now)
    now_iso = now_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    existing = None
    try:
        existing = g.get_mastery_record(user_id, concept_id)
    except Exception:  # noqa: BLE001 - tolerance for minimal fake graph doubles
        existing = None
    stage = str((existing or {}).get("stage") or "unknown")
    if stage not in STAGE_ORDER:
        stage = "unknown"
    try:
        elo = float((existing or {}).get("elo_rating") or 1000.0)
    except (TypeError, ValueError):
        elo = 1000.0
    try:
        difficulty = float((existing or {}).get("fsrs_difficulty") or 5.0)
    except (TypeError, ValueError):
        difficulty = 5.0
    try:
        stability = float((existing or {}).get("fsrs_stability") or 0.0)
    except (TypeError, ValueError):
        stability = 0.0
    last_evidence = (existing or {}).get("last_evidence_at")
    last_dt = _parse_dt(last_evidence)
    elapsed_days = (
        max(0.0, (now_dt - last_dt).total_seconds() / 86400.0) if last_dt else 0.0
    )

    if correct and confidence == "certain":
        rating, stage_delta, outcome = "easy", 2, 1.0
    elif correct and confidence == "somewhat_sure":
        rating, stage_delta, outcome = "good", 1, 0.85
    elif correct:
        rating, stage_delta, outcome = "hard", 0, 0.6
    elif confidence == "certain":
        rating, stage_delta, outcome = "again", -2, 0.0
    elif confidence == "somewhat_sure":
        rating, stage_delta, outcome = "again", -1, 0.1
    else:
        rating, stage_delta, outcome = "hard", -1, 0.25

    # Prevent a single multiple-choice question from jumping unknown -> working.
    if (
        correct
        and stage == "unknown"
        and str(kind or "").strip().lower() in _MC_KINDS
        and stage_delta > 1
    ):
        stage_delta = 1

    fsrs = update_fsrs(stability, difficulty, rating, elapsed_days=elapsed_days)
    new_stage_index = max(
        0, min(len(MASTERY_STAGES) - 1, STAGE_ORDER.get(stage, 0) + stage_delta)
    )
    new_stage = MASTERY_STAGES[new_stage_index]
    opponent_rating = _difficulty_rating(concept_difficulty, g, concept_id)
    expected = 1.0 / (1.0 + 10.0 ** ((opponent_rating - elo) / 400.0))
    elo = max(0.0, min(3000.0, elo + 24.0 * (outcome - expected)))
    fields: dict[str, Any] = {
        "stage": new_stage,
        "elo_rating": round(elo, 2),
        "fsrs_difficulty": fsrs.difficulty,
        "fsrs_stability": fsrs.stability,
        "last_evidence_at": now_iso,
        "updated_at": now_iso,
    }
    record = g.upsert_mastery(user_id, concept_id, **fields)
    if isinstance(record, dict):
        record = dict(record)
        record["confidence"] = confidence
        record["correct"] = correct
        record["kind"] = kind
    return record


def apply_evidence_to_graph(
    graph: Any,
    user_id: str,
    concept_id: str,
    *,
    correct: bool,
    confidence: str = "somewhat_sure",
    kind: str = "probe",
    concept_difficulty: int | float | None = None,
    now: Any = None,
) -> dict[str, Any]:
    """Contract alias for :func:`update_mastery`."""
    return update_mastery(
        graph,
        user_id,
        concept_id,
        correct=correct,
        confidence=confidence,
        kind=kind,
        concept_difficulty=concept_difficulty,
        now=now,
    )


def record_misconception(
    graph: Any,
    *,
    user_id: str,
    paper_id: str | None,
    concept_id: str,
    text: str,
    correction: str = "",
    now: Any = None,
) -> dict[str, Any]:
    """Create/update a personal misconception node linked to its concept."""
    g = _as_graph(graph)
    clean_text = normalize_ws(text) or "Unspecified misconception"
    clean_correction = normalize_ws(correction)
    now_dt = _now_dt(now)
    now_iso = now_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    digest = hashlib.sha1(
        f"{user_id}|{paper_id or ''}|{concept_id}|{clean_text}".encode("utf-8")
    ).hexdigest()[:10]
    node_id = f"misconception:{slugify(paper_id or user_id, max_len=24)}:{digest}"
    content = clean_text
    if clean_correction:
        content = f"{clean_text} — Correction: {clean_correction}"
    # Ensure the concept endpoint exists so the edge FK is satisfiable.
    try:
        if g.get_node(concept_id) is None:
            name = concept_id.split(":", 1)[-1].replace("-", " ").strip() or concept_id
            g.upsert_node(
                concept_id,
                user_id=user_id,
                paper_id=None,
                node_type="concept",
                layer="personal",
                title=name,
                content=name,
                json_payload={"concept_id": concept_id, "name": name},
                visibility="private_user",
            )
    except Exception:  # noqa: BLE001 - minimal graph doubles
        pass
    node = g.upsert_node(
        node_id,
        user_id=user_id,
        paper_id=paper_id,
        node_type="misconception",
        layer="personal",
        title=clean_text[:100],
        content=content,
        json_payload={
            "concept_id": concept_id,
            "text": clean_text,
            "correction": clean_correction,
            "paper_id": paper_id,
            "created_at": now_iso,
        },
        visibility="private_user",
    )
    edge_id = g.add_edge(
        node_id,
        concept_id,
        "MISCONCEPTION_OF",
        user_id=user_id,
        confidence=1.0,
        prov={"concept_id": concept_id, "paper_id": paper_id},
    )
    # Best-effort accumulate the note on the mastery row without touching decay.
    try:
        existing = g.get_mastery_record(user_id, concept_id)
        if existing:
            notes = str(existing.get("misconception_notes") or "").strip()
            entry = clean_text if not clean_correction else f"{clean_text} | fix: {clean_correction}"
            if entry not in notes:
                notes = f"{notes}\n{entry}".strip() if notes else entry
                g.upsert_mastery(
                    user_id,
                    concept_id,
                    misconception_notes=notes,
                    updated_at=existing.get("updated_at") or now_iso,
                )
    except Exception:  # noqa: BLE001 - note accumulation is best effort
        pass
    return {
        "node_id": node_id,
        "edge_id": edge_id,
        "concept_id": concept_id,
        "paper_id": paper_id,
        "user_id": user_id,
        "text": clean_text,
        "correction": clean_correction,
        "created_at": now_iso,
        "node": node,
    }


__all__ = [
    "DECAY",
    "FACTOR",
    "FSRSUpdate",
    "STAGES",
    "apply_evidence_to_graph",
    "is_mastered",
    "normalize_confidence",
    "record_misconception",
    "retrievability",
    "update_fsrs",
    "update_mastery",
]
