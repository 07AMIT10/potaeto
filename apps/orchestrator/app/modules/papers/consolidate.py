"""Sleep-time consolidation over ``papers.db`` telemetry and insights.

Never mutates ``potaeto.db`` except :func:`save_insight` when the caller
explicitly passes ``save_to_memory=True`` (which routes through
:class:`app.modules.memory.service.MemoryService` with ``user_confirmed=True`` and
``source="paper_explainer"``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from app.modules.papers import analogies as analogies_mod
from app.modules.papers import ir as ir_helpers
from app.modules.papers import mastery as mastery_mod
from app.modules.papers.llm import PaperModelError

logger = logging.getLogger(__name__)

_ALLOWED_RELATIONS = frozenset({"SUPERSEDES", "CONTRADICTS", "NARROWS_SCOPE_OF"})
_CLAIM_TYPES = frozenset({"claim", "hypothesis", "finding", "conclusion"})
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _now_iso(now: Any = None) -> str:
    if isinstance(now, str) and now.strip():
        return now.strip()
    if isinstance(now, datetime):
        dt = now if now.tzinfo else now.replace(tzinfo=UTC)
    else:
        dt = datetime.now(UTC)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _payload_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except (TypeError, ValueError):
            pass
    return {}


def _payload_correct(payload: dict[str, Any]) -> bool | None:
    for key in ("correct", "is_correct", "passed", "success"):
        if key in payload and payload.get(key) is not None:
            value = payload[key]
            if isinstance(value, str):
                return value.strip().lower() in ("true", "1", "yes", "correct")
            return bool(value)
    selected = None
    for key in ("selected_index", "option_index", "selected", "answer", "value"):
        if key in payload and payload.get(key) is not None:
            selected = payload[key]
            break
    if "correct_index" in payload:
        try:
            return int(selected) == int(payload["correct_index"])
        except (TypeError, ValueError):
            return None
    if "correct_answer" in payload and selected is not None:
        return str(selected).strip() == str(payload["correct_answer"]).strip()
    if "correct_option_id" in payload and selected is not None:
        return str(selected).strip() == str(payload["correct_option_id"]).strip()
    score = payload.get("score")
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        return float(score) >= 0.5
    return None


def _payload_confidence(payload: dict[str, Any]) -> str:
    raw = (
        payload.get("certainty")
        if payload.get("certainty") is not None
        else payload.get("confidence")
    )
    if raw is None:
        raw = payload.get("sureness", "somewhat_sure")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        value = float(raw)
        if value >= 0.85:
            return "certain"
        if value >= 0.5:
            return "somewhat_sure"
        return "guess"
    return mastery_mod.normalize_confidence(raw)


def _concept_id_for(payload: dict[str, Any], paper_id: str, kind: str) -> str:
    raw = (
        payload.get("concept_id")
        or payload.get("conceptId")
        or payload.get("concept")
        or payload.get("concept_name")
    )
    text = str(raw or "").strip()
    if text:
        if text.startswith("concept:"):
            return ir_helpers.concept_id(text)
        return ir_helpers.concept_id(text)
    hint = (
        payload.get("question_id")
        or payload.get("poe_id")
        or payload.get("quiz_id")
        or payload.get("question")
        or paper_id
    )
    return f"concept:{kind}-{ir_helpers.slugify(hint, max_len=48)}"


def _index_personal(graph: Any, node_id: str, text: str) -> None:
    try:
        if text.strip():
            graph.index_vectors(node_id, text, text)
    except Exception:  # noqa: BLE001
        pass


def _link_personal(
    graph: Any,
    *,
    node_id: str,
    user_id: str,
    paper_id: str,
    rel_type: str = "MENTIONS",
    target_node_id: str | None = None,
) -> str | None:
    target = None
    try:
        if target_node_id and graph.get_node(target_node_id):
            target = target_node_id
        elif graph.get_node(f"paper:{paper_id}"):
            target = f"paper:{paper_id}"
    except Exception:  # noqa: BLE001
        target = None
    if not target:
        return None
    try:
        return graph.add_edge(
            node_id,
            target,
            rel_type,
            user_id=user_id,
            prov={"paper_id": paper_id, "layer": "personal"},
        )
    except Exception:  # noqa: BLE001
        return None


def _handle_quiz_or_poe(
    graph: Any,
    event: dict[str, Any],
    payload: dict[str, Any],
    kind: str,
    now_iso: str,
) -> bool:
    user_id = event["user_id"]
    paper_id = event["paper_id"]
    concept_id = _concept_id_for(payload, paper_id, kind)
    correct = _payload_correct(payload)
    if correct is None:
        return False
    confidence = _payload_confidence(payload)
    mastery_mod.update_mastery(
        graph,
        user_id,
        concept_id,
        correct=bool(correct),
        confidence=confidence,
        kind="quiz" if kind == "quiz" else "poe",
        now=now_iso,
    )
    if not correct and confidence == "certain":
        text = (
            payload.get("misconception")
            or payload.get("selected_text")
            or payload.get("question")
            or payload.get("poe_id")
            or f"Wrong {kind} answer with high confidence"
        )
        correction = (
            payload.get("explanation")
            or payload.get("correction")
            or payload.get("correct_answer")
            or ""
        )
        mastery_mod.record_misconception(
            graph,
            user_id=user_id,
            paper_id=paper_id,
            concept_id=concept_id,
            text=str(text),
            correction=str(correction),
            now=now_iso,
        )
    return True


def process_pending_telemetry(
    graph: Any,
    app_db: Any = None,
    llm: Any = None,
    user_id: str | None = None,
    *,
    now: Any = None,
) -> dict[str, int]:
    """Process unprocessed artifact telemetry into ``papers.db`` only."""
    now_iso = _now_iso(now)
    counts: dict[str, int] = {
        "processed": 0,
        "quiz": 0,
        "poe": 0,
        "analogy": 0,
        "confusion": 0,
        "explain_selection": 0,
        "micro_experiment": 0,
        "insight": 0,
        "ignored": 0,
        "failed": 0,
        "skipped_other_user": 0,
    }
    try:
        events = graph.pending_events(limit=100, user_id=user_id)
    except TypeError:
        events = graph.pending_events(limit=100)
    for event in events:
        event_user = str(event.get("user_id") or "")
        if user_id is not None and event_user != user_id:
            counts["skipped_other_user"] += 1
            continue
        event_id = str(event.get("event_id") or "")
        paper_id = str(event.get("paper_id") or "")
        event_type = str(event.get("event_type") or "").strip().upper()
        payload = _payload_dict(event.get("payload"))
        handled = False
        try:
            if event_type == "QUIZ_ANSWER":
                handled = _handle_quiz_or_poe(graph, event, payload, "quiz", now_iso)
                if handled:
                    counts["quiz"] += 1
            elif event_type == "POE_ANSWER":
                handled = _handle_quiz_or_poe(graph, event, payload, "poe", now_iso)
                if handled:
                    counts["poe"] += 1
            elif event_type == "ANALOGY_FEEDBACK":
                verdict = str(
                    payload.get("verdict")
                    or payload.get("feedback")
                    or payload.get("result")
                    or payload.get("action")
                    or ""
                ).strip().lower()
                if verdict in ("clicked", "flopped"):
                    analogy_id = str(
                        payload.get("analogy_id")
                        or payload.get("analogyId")
                        or payload.get("id")
                        or f"analogy:{event_id}"
                    )
                    explainer_id = event.get("explainer_id") or payload.get("explainer_id")
                    analogies_mod.record_analogy_feedback(
                        graph,
                        user_id=event_user,
                        paper_id=paper_id,
                        explainer_id=str(explainer_id) if explainer_id else None,
                        analogy_id=analogy_id,
                        verdict=verdict,
                        schema_label=str(payload.get("schema_label") or ""),
                        schema_summary=str(payload.get("schema_summary") or ""),
                        source_domain=str(payload.get("source_domain") or ""),
                        source_node_id=payload.get("source_node_id"),
                    )
                    counts["analogy"] += 1
                    handled = True
            elif event_type == "CONFUSION_SIGNAL":
                node_id = f"confusion:{paper_id}:{event_id}"
                text = (
                    payload.get("text")
                    or payload.get("selection")
                    or payload.get("term")
                    or payload.get("question")
                    or payload.get("label")
                    or payload.get("node_id")
                    or payload.get("message")
                    or json.dumps(payload, ensure_ascii=False, default=str)
                )
                text = str(text).strip() or "Confusion signal"
                graph.upsert_node(
                    node_id,
                    user_id=event_user,
                    paper_id=paper_id,
                    node_type="confusion",
                    layer="personal",
                    title="Confusion signal",
                    content=text[:2000],
                    json_payload={
                        "event_id": event_id,
                        "explainer_id": event.get("explainer_id"),
                        "payload": payload,
                        "created_at": now_iso,
                    },
                    visibility="private_user",
                )
                _index_personal(graph, node_id, text)
                _link_personal(
                    graph,
                    node_id=node_id,
                    user_id=event_user,
                    paper_id=paper_id,
                    rel_type="CONFUSION_ABOUT",
                    target_node_id=payload.get("node_id") or payload.get("target_node_id"),
                )
                counts["confusion"] += 1
                handled = True
            elif event_type == "EXPLAIN_SELECTION":
                node_id = f"selection:{paper_id}:{event_id}"
                text = (
                    payload.get("text")
                    or payload.get("selection")
                    or payload.get("term")
                    or payload.get("label")
                    or payload.get("node_id")
                    or json.dumps(payload, ensure_ascii=False, default=str)
                )
                text = str(text).strip() or "Explain selection"
                graph.upsert_node(
                    node_id,
                    user_id=event_user,
                    paper_id=paper_id,
                    node_type="explain_selection",
                    layer="personal",
                    title="Explain selection",
                    content=text[:2000],
                    json_payload={
                        "event_id": event_id,
                        "explainer_id": event.get("explainer_id"),
                        "payload": payload,
                        "created_at": now_iso,
                    },
                    visibility="private_user",
                )
                _index_personal(graph, node_id, text)
                _link_personal(
                    graph,
                    node_id=node_id,
                    user_id=event_user,
                    paper_id=paper_id,
                    rel_type="SELECTED_FROM",
                    target_node_id=payload.get("node_id") or payload.get("target_node_id"),
                )
                counts["explain_selection"] += 1
                handled = True
            elif event_type == "MICRO_EXP_RESULT":
                node_id = f"micro_experiment:{paper_id}:{event_id}"
                text = (
                    payload.get("text")
                    or payload.get("observation")
                    or payload.get("result")
                    or payload.get("description")
                    or json.dumps(payload, ensure_ascii=False, default=str)
                )
                text = str(text).strip() or "Micro-experiment result"
                graph.upsert_node(
                    node_id,
                    user_id=event_user,
                    paper_id=paper_id,
                    node_type="micro_experiment",
                    layer="personal",
                    title=str(payload.get("experiment_id") or "Micro-experiment result"),
                    content=text[:2000],
                    json_payload={
                        "event_id": event_id,
                        "explainer_id": event.get("explainer_id"),
                        "payload": payload,
                        "created_at": now_iso,
                    },
                    visibility="private_user",
                )
                _index_personal(graph, node_id, text)
                _link_personal(
                    graph,
                    node_id=node_id,
                    user_id=event_user,
                    paper_id=paper_id,
                    rel_type="DERIVED_FROM",
                    target_node_id=payload.get("node_id"),
                )
                counts["micro_experiment"] += 1
                handled = True
            elif event_type == "SAVE_INSIGHT":
                text = str(
                    payload.get("text")
                    or payload.get("insight")
                    or payload.get("content")
                    or ""
                ).strip()
                if text:
                    save_insight(
                        None,
                        graph,
                        user_id=event_user,
                        paper_id=paper_id,
                        explainer_id=event.get("explainer_id")
                        or payload.get("explainer_id")
                        or payload.get("explainerId"),
                        analogy_id=payload.get("analogy_id")
                        or payload.get("analogyId"),
                        schema_tag=payload.get("schema_tag")
                        or payload.get("schemaTag")
                        or payload.get("schema_label"),
                        section_id=payload.get("section_id")
                        or payload.get("sectionId"),
                        text=text,
                        save_to_memory=False,
                        title=str(payload.get("title") or ""),
                    )
                    counts["insight"] += 1
                    handled = True
            else:
                handled = False
            if not handled:
                counts["ignored"] += 1
            graph.mark_event_processed(event_id, now=now_iso)
            counts["processed"] += 1
        except Exception as exc:  # noqa: BLE001 - malformed events never block the batch
            logger.warning("papers consolidation: event %s failed: %s", event_id, exc)
            counts["failed"] += 1
            record_failure = getattr(graph, "record_event_failure", None)
            if callable(record_failure):
                try:
                    record_failure(event_id, str(exc), now=now_iso)
                except Exception:  # noqa: BLE001
                    logger.debug("papers consolidation: could not record failure for %s", event_id)
    return counts


def save_insight(
    app_db: Any,
    graph: Any,
    *,
    user_id: str,
    paper_id: str,
    explainer_id: str | None = None,
    analogy_id: str | None = None,
    schema_tag: str | None = None,
    section_id: str | None = None,
    text: str,
    save_to_memory: bool = False,
    title: str = "",
) -> dict[str, Any]:
    """Always persist a Layer-3 personal insight; optionally save to memory."""
    clean_text = str(text or "").strip()
    if not clean_text:
        raise ValueError("insight text must not be empty")
    explicit_title = str(title or "").strip()
    clean_title = explicit_title or clean_text[:60]
    digest = hashlib.sha1(
        f"{user_id}|{paper_id}|{clean_text}".encode("utf-8")
    ).hexdigest()[:16]
    node_id = f"insight:{digest}"
    existing_payload: dict[str, Any] = {}
    try:
        existing_node = graph.get_node(node_id)
    except Exception:  # noqa: BLE001 - minimal graph doubles
        existing_node = None
    if isinstance(existing_node, dict):
        existing_payload = _payload_dict(existing_node.get("json_payload"))
    # Merge with any previously saved payload so a later telemetry event
    # cannot wipe schema/section/explainer/analogy metadata captured by a
    # direct save (and vice versa).
    merged_payload = dict(existing_payload)
    merged_payload.update(
        {
            "insight_id": node_id,
            "paper_id": paper_id,
            "text": clean_text,
        }
    )
    for key, value in (
        ("explainer_id", explainer_id),
        ("analogy_id", analogy_id),
        ("schema_tag", schema_tag),
        ("section_id", section_id),
    ):
        clean_value = str(value or "").strip()
        if clean_value:
            merged_payload[key] = clean_value
        else:
            merged_payload.setdefault(key, None)
    if explicit_title:
        merged_payload["title"] = explicit_title
    else:
        merged_payload.setdefault("title", clean_title)
    final_title = str(merged_payload.get("title") or clean_title).strip() or clean_title
    effective_explainer_id = (
        str(merged_payload.get("explainer_id") or "").strip() or None
    )
    effective_analogy_id = str(merged_payload.get("analogy_id") or "").strip() or None
    node = graph.upsert_node(
        node_id,
        user_id=user_id,
        paper_id=paper_id,
        node_type="insight",
        layer="personal",
        title=final_title,
        content=clean_text,
        json_payload=merged_payload,
        visibility="private_user",
    )
    _index_personal(graph, node_id, clean_text)
    _link_personal(
        graph,
        node_id=node_id,
        user_id=user_id,
        paper_id=paper_id,
        rel_type="DERIVED_FROM",
        target_node_id=(
            effective_analogy_id
            if effective_analogy_id and graph.get_node(effective_analogy_id)
            else None
        ),
    )
    memory_id: str | None = None
    if save_to_memory:
        if app_db is None:
            raise ValueError("app_db is required when save_to_memory=True")
        from app.modules.memory import MemoryService

        source_ref = f"paper:{paper_id}"
        if effective_explainer_id:
            source_ref += f":explainer:{effective_explainer_id}"
        if effective_analogy_id:
            source_ref += f":analogy:{effective_analogy_id}"
        service = MemoryService(app_db)
        memory = service.add(
            user_id=user_id,
            kind="insight",
            content=clean_text,
            source="paper_explainer",
            source_ref=source_ref,
            confidence=0.9,
            user_confirmed=True,
            scope="global",
        )
        memory_id = str(getattr(memory, "id", memory))
    return {
        "ok": True,
        "node_id": node_id,
        "insight_id": node_id,
        "paper_id": paper_id,
        "user_id": user_id,
        "title": final_title,
        "text": clean_text,
        "explainer_id": effective_explainer_id,
        "analogy_id": effective_analogy_id,
        "schema_tag": str(merged_payload.get("schema_tag") or "").strip(),
        "section_id": str(merged_payload.get("section_id") or "").strip(),
        "saved_to_memory": bool(save_to_memory),
        "memory_id": memory_id,
        "node": node,
    }


def _scope_list(node: dict[str, Any]) -> list[str]:
    payload = node.get("json_payload") or {}
    if not isinstance(payload, dict):
        return []
    raw = payload.get("scope_conditions") or payload.get("scope") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        text = re.sub(r"\s+", " ", str(item or "").strip().lower())
        if text:
            out.append(text)
    return out


def _scopes_compatible(
    scope_a: list[str], scope_b: list[str], relation: str
) -> bool:
    if relation == "NARROWS_SCOPE_OF":
        return True
    if not scope_a or not scope_b:
        return True
    normalized_a = {re.sub(r"[^a-z0-9 ]", " ", s).strip() for s in scope_a}
    normalized_b = {re.sub(r"[^a-z0-9 ]", " ", s).strip() for s in scope_b}
    normalized_a.discard("")
    normalized_b.discard("")
    if not normalized_a or not normalized_b:
        return True
    for a in normalized_a:
        for b in normalized_b:
            if a == b or a in b or b in a:
                return True
    return False


def _extract_contradictions(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    if not isinstance(raw, dict):
        return []
    for key in ("contradictions", "relations", "edges", "items", "results"):
        value = raw.get(key)
        if isinstance(value, list):
            return [x for x in value if isinstance(x, dict)]
        if isinstance(value, dict):
            return [value]
    if any(k in raw for k in ("relation", "rel_type", "source_claim_id")):
        return [raw]
    return []


def _resolve_maybe_awaitable(value: Any) -> Any:
    import asyncio
    import inspect

    if not inspect.isawaitable(value):
        return value
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(value)
    # Never spawn a worker thread with asyncio.run() inside a running event loop;
    # loop-bound HTTP clients / locks break across loops.
    close = getattr(value, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001
            pass
    raise RuntimeError(
        "detect_contradictions() cannot await an async LLM inside a running event loop; "
        "await detect_contradictions_async() instead."
    )


def _prepare_contradiction_request(
    graph: Any,
    ir: dict[str, Any],
    *,
    user_id: str,
    paper_id: str,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]] | None:
    data = ir or {}
    if "structural" not in data:
        data = ir_helpers.normalize_ir(data)
    structural = data.get("structural") or {}
    try:
        current_nodes = graph.list_nodes(
            user_id=user_id, paper_id=paper_id, layer="rhetorical", limit=1000
        )
    except Exception:  # noqa: BLE001
        return None
    current_claims = [
        n for n in current_nodes if str(n.get("node_type") or "") in _CLAIM_TYPES
    ]
    if not current_claims:
        return None
    try:
        all_nodes = graph.list_nodes(user_id=user_id, layer="rhetorical", limit=5000)
    except Exception:  # noqa: BLE001
        all_nodes = []
    other_claims = [
        n
        for n in all_nodes
        if n.get("paper_id")
        and n.get("paper_id") != paper_id
        and str(n.get("node_type") or "") in _CLAIM_TYPES
    ]
    if not other_claims:
        return None

    def norm_tag(value: Any) -> str:
        return re.sub(r"[\s-]+", "_", str(value or "").strip().lower())

    current_tags: set[str] = set()
    for key in ("domain_tags", "mechanism_tags"):
        for item in structural.get(key) or []:
            if norm_tag(item):
                current_tags.add(norm_tag(item))
    for prereq in structural.get("prerequisites") or []:
        if isinstance(prereq, dict) and prereq.get("concept_id"):
            current_tags.add(str(prereq["concept_id"]).lower())
    paper_tags: dict[str, set[str]] = {}
    try:
        for pnode in graph.list_nodes(user_id=user_id, node_type="paper", limit=2000):
            pid = str(pnode.get("paper_id") or "")
            payload = pnode.get("json_payload") or {}
            tags: set[str] = set()
            if isinstance(payload, dict):
                for key in ("domain_tags", "mechanism_tags"):
                    for item in payload.get(key) or []:
                        if norm_tag(item):
                            tags.add(norm_tag(item))
            paper_tags[pid] = tags
    except Exception:  # noqa: BLE001
        paper_tags = {}
    try:
        mentions: dict[str, set[str]] = {}
        for edge in graph.active_edges(user_id=user_id, rel_type="MENTIONS"):
            src, dst = str(edge.get("src_id") or ""), str(edge.get("dst_id") or "")
            if src.startswith("paper:"):
                mentions.setdefault(src.split(":", 1)[1], set()).add(dst.lower())
        for pid in list(paper_tags):
            current_tags_for_paper = mentions.get(pid)
            if current_tags_for_paper:
                paper_tags[pid] = paper_tags.get(pid, set()) | current_tags_for_paper
        current_m = mentions.get(paper_id, set())
        if current_m:
            current_tags |= current_m
    except Exception:  # noqa: BLE001
        pass
    if not current_tags:
        current_tokens = set()
        for n in current_claims:
            current_tokens.update(_TOKEN_RE.findall(str(n.get("content") or "").lower()))
        current_tokens = {t for t in current_tokens if len(t) >= 5}
    else:
        current_tokens = set()

    related_claims: list[dict[str, Any]] = []
    for node in other_claims:
        other_pid = str(node.get("paper_id") or "")
        related = bool(paper_tags.get(other_pid, set()) & current_tags) if current_tags else False
        if not related and current_tokens:
            other_tokens = set(
                _TOKEN_RE.findall(str(node.get("content") or "").lower())
            )
            related = bool(other_tokens & current_tokens)
        if not related:
            continue
        related_claims.append(node)
    if not related_claims:
        return None
    related_claims = related_claims[:12]

    prompt_payload = {
        "current_paper": paper_id,
        "current_claims": [
            {
                "id": n["node_id"],
                "text": str(n.get("content") or "")[:800],
                "scope_conditions": _scope_list(n),
            }
            for n in current_claims[:12]
        ],
        "related_claims": [
            {
                "id": n["node_id"],
                "paper_id": n.get("paper_id"),
                "text": str(n.get("content") or "")[:800],
                "scope_conditions": _scope_list(n),
            }
            for n in related_claims
        ],
    }
    prompt = (
        "Compare the current paper's claims with related prior-paper claims. Identify ONLY "
        "substantive relations where scope conditions are compatible: relation is one of "
        "SUPERSEDES (current claim replaces the prior claim), CONTRADICTS (mutually exclusive "
        "under the same scope), or NARROWS_SCOPE_OF (current claim narrows the prior claim's "
        "scope). If the claims merely apply to different regimes/scope conditions, omit them. "
        "Return JSON: {\"contradictions\": [{\"source_claim_id\", \"target_claim_id\", "
        "\"relation\", \"reason\", \"scope_compatible\": true, \"confidence\": 0.0-1.0}]}.\n"
        + json.dumps(prompt_payload, ensure_ascii=False, default=str)
    )
    return prompt, current_claims, related_claims


def _invoke_contradictions_llm(
    llm: Any, prompt: str, *, cache: Any, node_cache_paper: str, paper_id: str
) -> Any:
    has_cached = callable(getattr(llm, "cached_json", None))
    if cache is not None and has_cached:
        try:
            return llm.cached_json(
                prompt,
                cache=cache,
                paper_id=node_cache_paper,
                cache_tag="contradictions_v1",
                cache_extra={"paper_id": paper_id},
            )
        except TypeError:
            return llm.cached_json(
                prompt,
                cache=cache,
                paper_id=node_cache_paper,
                cache_tag="contradictions_v1",
            )
    return llm.complete_json(prompt)


def _apply_contradictions_response(
    graph: Any,
    raw: Any,
    *,
    user_id: str,
    paper_id: str,
    current_claims: list[dict[str, Any]],
    related_claims: list[dict[str, Any]],
    now_iso: str,
) -> list[dict[str, Any]]:
    current_ids = {n["node_id"] for n in current_claims}
    related_ids = {n["node_id"] for n in related_claims}
    results: list[dict[str, Any]] = []
    node_by_id = {n["node_id"]: n for n in current_claims + related_claims}
    for item in _extract_contradictions(raw):
        src = str(
            item.get("source_claim_id")
            or item.get("src_id")
            or item.get("source")
            or item.get("new_claim_id")
            or ""
        )
        dst = str(
            item.get("target_claim_id")
            or item.get("dst_id")
            or item.get("target")
            or item.get("old_claim_id")
            or ""
        )
        relation = str(item.get("relation") or item.get("rel_type") or "").strip().upper()
        if relation not in _ALLOWED_RELATIONS:
            continue
        if src not in current_ids or dst not in related_ids:
            continue
        if item.get("scope_compatible") is False:
            continue
        src_node, dst_node = node_by_id.get(src), node_by_id.get(dst)
        if not src_node or not dst_node:
            continue
        if not _scopes_compatible(_scope_list(src_node), _scope_list(dst_node), relation):
            continue
        try:
            existing = graph.active_edges(
                user_id=user_id, src_id=src, dst_id=dst, rel_type=relation
            )
        except Exception:  # noqa: BLE001
            existing = []
        if existing:
            continue
        try:
            confidence = float(item.get("confidence") if item.get("confidence") is not None else 0.7)
        except (TypeError, ValueError):
            confidence = 0.7
        confidence = max(0.0, min(1.0, confidence))
        reason = str(item.get("reason") or item.get("explanation") or "").strip()
        expired_ids: list[str] = []
        if relation == "SUPERSEDES":
            try:
                for edge in graph.active_edges(
                    user_id=user_id, dst_id=dst, rel_type="SUPERSEDES"
                ):
                    if edge.get("src_id") != src:
                        if graph.expire_edge(edge["edge_id"], expired_at=now_iso):
                            expired_ids.append(edge["edge_id"])
            except Exception:  # noqa: BLE001
                pass
        prov = {
            "agent": "consolidate.detect_contradictions",
            "paper_id": paper_id,
            "reason": reason,
            "confidence": confidence,
            "scope_conditions": {
                "source": _scope_list(src_node),
                "target": _scope_list(dst_node),
            },
        }
        edge_id = graph.add_edge(
            src,
            dst,
            relation,
            user_id=user_id,
            weight=confidence,
            confidence=confidence,
            valid_at=now_iso,
            prov=prov,
        )
        results.append(
            {
                "src_id": src,
                "dst_id": dst,
                "rel_type": relation,
                "relation": relation,
                "reason": reason,
                "confidence": confidence,
                "scope_compatible": True,
                "edge_id": edge_id,
                "valid_at": now_iso,
                "expired_edge_ids": expired_ids,
            }
        )
    return results


async def detect_contradictions_async(
    graph: Any,
    ir: dict[str, Any],
    llm: Any,
    *,
    user_id: str,
    paper_id: str,
    cache: Any = None,
    cache_paper_id: str | None = None,
    paper_id_for_cache: str | None = None,
) -> list[dict[str, Any]]:
    """Async cross-paper claim contradiction detector safe inside running loops."""
    import inspect

    if llm is None:
        return []
    prepared = _prepare_contradiction_request(
        graph, ir, user_id=user_id, paper_id=paper_id
    )
    if prepared is None:
        return []
    prompt, current_claims, related_claims = prepared
    node_cache_paper = cache_paper_id or paper_id_for_cache or paper_id
    now_iso = _now_iso()
    try:
        raw = _invoke_contradictions_llm(
            llm,
            prompt,
            cache=cache,
            node_cache_paper=node_cache_paper,
            paper_id=paper_id,
        )
        if inspect.isawaitable(raw):
            raw = await raw
    except PaperModelError as exc:
        if exc.code in ("invalid_json", "invalid_response", "invalid_content"):
            return []
        raise
    except (ValueError, TypeError):
        return []
    except (RuntimeError, TimeoutError) as exc:
        logger.debug("papers contradictions: llm call failed: %s", exc)
        return []
    return _apply_contradictions_response(
        graph,
        raw,
        user_id=user_id,
        paper_id=paper_id,
        current_claims=current_claims,
        related_claims=related_claims,
        now_iso=now_iso,
    )


def detect_contradictions(
    graph: Any,
    ir: dict[str, Any],
    llm: Any,
    *,
    user_id: str,
    paper_id: str,
    cache: Any = None,
    cache_paper_id: str | None = None,
    paper_id_for_cache: str | None = None,
) -> list[dict[str, Any]]:
    """Detect cross-paper claim contradictions/supersession with scope checks."""
    if llm is None:
        return []
    prepared = _prepare_contradiction_request(
        graph, ir, user_id=user_id, paper_id=paper_id
    )
    if prepared is None:
        return []
    prompt, current_claims, related_claims = prepared
    node_cache_paper = cache_paper_id or paper_id_for_cache or paper_id
    now_iso = _now_iso()
    try:
        raw = _invoke_contradictions_llm(
            llm,
            prompt,
            cache=cache,
            node_cache_paper=node_cache_paper,
            paper_id=paper_id,
        )
        raw = _resolve_maybe_awaitable(raw)
    except PaperModelError as exc:
        if exc.code in ("invalid_json", "invalid_response", "invalid_content"):
            return []
        raise
    except (ValueError, TypeError):
        return []
    except TimeoutError as exc:
        logger.debug("papers contradictions: llm call failed: %s", exc)
        return []
    return _apply_contradictions_response(
        graph,
        raw,
        user_id=user_id,
        paper_id=paper_id,
        current_claims=current_claims,
        related_claims=related_claims,
        now_iso=now_iso,
    )


__all__ = [
    "detect_contradictions",
    "detect_contradictions_async",
    "process_pending_telemetry",
    "save_insight",
]
