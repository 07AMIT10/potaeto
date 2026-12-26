"""Cross-domain structural analogies with mandatory disanalogy cards.

Candidates come from ``graph.analogy_candidates`` (Cross-Domain Distance Gate:
high structural similarity + anchor-domain familiarity - surface overlap),
are elaborated by the LLM when available, verified with a YARN-style
correspondence/breakdown check, and persisted as private analogy nodes. If
the LLM returns invalid content, deterministic graph cards are emitted.
Provider/auth errors propagate loudly.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from app.modules.papers.ir import normalize_ws, slugify
from app.modules.papers.llm import PaperModelError
from app.modules.papers.personal_context import canonicalize_domain
from app.modules.papers.settings import PROMPT_VERSIONS

_ANALOGY_KEYS = (
    "analogy_id",
    "title",
    "source_domain",
    "target_domain",
    "structural_mapping",
    "disanalogies",
    "formal_escape_hatch",
    "schema_label",
    "schema_summary",
    "transfer_prompt",
    "confidence",
    "source",
    "verifier",
)


def _label_for_domain(domain: str) -> str:
    return str(domain or "general").replace("_", " ").replace("-", " ").strip().title()


def verify_analogy(analogy: Any) -> dict[str, bool]:
    """YARN-style structural verifier: correspondence + breakdown checks."""
    if not isinstance(analogy, dict):
        return {"correspondence_ok": False, "breakdown_ok": False}
    title = str(analogy.get("title") or "").strip()
    source_domain = str(analogy.get("source_domain") or "").strip()
    target_domain = str(analogy.get("target_domain") or "").strip()
    mapping = analogy.get("structural_mapping")
    correspondence_ok = bool(title and source_domain and target_domain)
    if correspondence_ok:
        if not isinstance(mapping, list) or not mapping:
            correspondence_ok = False
        else:
            for row in mapping:
                if not isinstance(row, dict):
                    correspondence_ok = False
                    break
                for key in ("source_role", "paper_mechanism", "shared_invariant"):
                    if not str(row.get(key) or "").strip():
                        correspondence_ok = False
                        break
                if not correspondence_ok:
                    break
    disanalogies = analogy.get("disanalogies")
    hatch = str(analogy.get("formal_escape_hatch") or "").strip()
    breakdown_ok = False
    if isinstance(disanalogies, list) and len(disanalogies) >= 2:
        breakdown_ok = all(str(item or "").strip() for item in disanalogies[0:2])
    if not hatch:
        breakdown_ok = False
    return {"correspondence_ok": bool(correspondence_ok), "breakdown_ok": bool(breakdown_ok)}


def _anchor_domains(
    personal_context: dict[str, Any] | None,
    calibration: dict[str, Any] | None = None,
) -> list[str]:
    out: list[str] = []
    sources: list[Any] = []
    calibration_anchors = (
        [a for a in (calibration or {}).get("anchor_domains") or [] if str(a).strip()]
        if calibration
        else []
    )
    if calibration_anchors:
        # Explicit user-chosen anchors are authoritative; personal-context
        # seeds are only used when the user did not name any anchor domain.
        sources.extend(calibration_anchors)
    elif personal_context:
        for item in personal_context.get("anchor_domains") or []:
            if isinstance(item, dict):
                sources.append(item.get("domain"))
            else:
                sources.append(item)
    for item in sources:
        domain = str(item or "").strip().lower().replace(" ", "_")
        if domain and domain not in out:
            out.append(domain)
    return out


def _normalize_mapping(raw: Any) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return rows
    for item in raw[:8]:
        if not isinstance(item, dict):
            continue
        source_role = normalize_ws(
            item.get("source_role")
            or item.get("anchor_role")
            or item.get("source")
            or item.get("role")
            or ""
        )
        paper_mechanism = normalize_ws(
            item.get("paper_mechanism")
            or item.get("target_role")
            or item.get("mechanism")
            or item.get("target")
            or ""
        )
        shared_invariant = normalize_ws(
            item.get("shared_invariant")
            or item.get("invariant")
            or item.get("shared")
            or ""
        )
        if not source_role and not paper_mechanism and not shared_invariant:
            continue
        rows.append(
            {
                "source_role": source_role,
                "paper_mechanism": paper_mechanism,
                "shared_invariant": shared_invariant,
            }
        )
    return rows


def _normalize_string_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, dict):
            text = normalize_ws(
                item.get("text") or item.get("description") or item.get("condition") or ""
            )
        else:
            text = normalize_ws(item)
        if text and text not in out:
            out.append(text)
    return out


def _extract_cards(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if not isinstance(raw, dict):
        return []
    for key in ("analogies", "items", "cards", "analogy_cards", "results"):
        value = raw.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            return [value]
    if any(key in raw for key in ("structural_mapping", "analogy_id", "title")):
        return [raw]
    return []


def _analogy_id_for(
    raw_id: Any, *, paper_id: str, title: str, source_domain: str, target_domain: str
) -> str:
    text = str(raw_id or "").strip()
    if text:
        if text.startswith("analogy:"):
            return text[:120]
        return f"analogy:{slugify(text, max_len=80)}"
    digest = hashlib.sha1(
        f"{paper_id}|{slugify(title)}|{source_domain}|{target_domain}".encode("utf-8")
    ).hexdigest()[:12]
    return f"analogy:{digest}"


def _default_disanalogy_fill(card: dict[str, Any]) -> None:
    disanalogies = _normalize_string_list(card.get("disanalogies"))
    if len(disanalogies) < 2:
        defaults = [
            "The anchor domain has different governing constraints and time scales than the paper's setting.",
            "Shared structural roles do not make domain-specific constants or units transferable.",
        ]
        for item in defaults:
            if len(disanalogies) >= 2:
                break
            if item not in disanalogies:
                disanalogies.append(item)
    card["disanalogies"] = disanalogies
    hatch = normalize_ws(card.get("formal_escape_hatch") or "")
    if not hatch:
        hatch = (
            "Formal escape hatch: check the exact equations, units, and scope conditions "
            "before transferring the anchor domain's result; the mapping stops where those "
            "constraints diverge."
        )
    card["formal_escape_hatch"] = hatch


def _normalize_llm_card(
    raw: dict[str, Any],
    *,
    paper_id: str,
    ir: dict[str, Any],
    anchors: list[str],
    candidates: list[dict[str, Any]],
) -> dict[str, Any] | None:
    structural = ir.get("structural") or {}
    meta = ir.get("metadata") or {}
    paper_domains = [str(d) for d in (structural.get("domain_tags") or []) if str(d).strip()]
    default_source = anchors[0] if anchors else (
        candidates[0].get("domain_tags", ["general"])[0]
        if candidates and candidates[0].get("domain_tags")
        else "general"
    )
    title = normalize_ws(raw.get("title") or raw.get("name") or raw.get("schema_label") or "")
    source_domain = normalize_ws(raw.get("source_domain") or raw.get("anchor_domain") or default_source)
    target_domain = normalize_ws(
        raw.get("target_domain") or raw.get("paper_domain") or (paper_domains[0] if paper_domains else "this_paper")
    )
    if not title:
        return None
    mapping = _normalize_mapping(
        raw.get("structural_mapping")
        or raw.get("mapping")
        or raw.get("correspondences")
        or []
    )
    if not mapping:
        return None
    schema_label = normalize_ws(
        raw.get("schema_label") or raw.get("schema") or raw.get("mechanism_tag") or ""
    ) or slugify(title, max_len=48)
    schema_summary = normalize_ws(
        raw.get("schema_summary")
        or raw.get("summary")
        or " ".join(row["shared_invariant"] for row in mapping if row["shared_invariant"])
    )
    transfer_prompt = normalize_ws(
        raw.get("transfer_prompt")
        or raw.get("transfer_question")
        or (
            f"Where does {schema_label.replace('_', ' ')} show up in {_label_for_domain(source_domain)}, "
            "and what trick from there could fix this paper's weakness?"
        )
    )
    disanalogies = _normalize_string_list(
        raw.get("disanalogies")
        or raw.get("breakdown_conditions")
        or raw.get("breakdowns")
        or raw.get("where_this_breaks")
        or []
    )
    hatch = normalize_ws(
        raw.get("formal_escape_hatch")
        or raw.get("escape_hatch")
        or raw.get("formal_escape")
        or raw.get("formal_check")
        or ""
    )
    try:
        confidence = float(raw.get("confidence") if raw.get("confidence") is not None else 0.7)
    except (TypeError, ValueError):
        confidence = 0.7
    confidence = max(0.0, min(1.0, confidence))
    card: dict[str, Any] = {
        "analogy_id": _analogy_id_for(
            raw.get("analogy_id") or raw.get("id"),
            paper_id=paper_id,
            title=title,
            source_domain=source_domain,
            target_domain=target_domain,
        ),
        "title": title,
        "source_domain": source_domain,
        "target_domain": target_domain,
        "structural_mapping": mapping,
        "disanalogies": disanalogies,
        "formal_escape_hatch": hatch,
        "schema_label": schema_label,
        "schema_summary": schema_summary,
        "transfer_prompt": transfer_prompt,
        "confidence": round(confidence, 3),
        "source": "llm",
    }
    verifier = verify_analogy(card)
    if not verifier["correspondence_ok"]:
        return None
    if not verifier["breakdown_ok"]:
        _default_disanalogy_fill(card)
        verifier = verify_analogy(card)
    if not verifier["breakdown_ok"]:
        return None
    card["verifier"] = verifier
    return card


def _fallback_card(
    *,
    idx: int,
    tag: str,
    paper_id: str,
    ir: dict[str, Any],
    anchors: list[str],
    candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    structural = ir.get("structural") or {}
    meta = ir.get("metadata") or {}
    paper_title = normalize_ws(meta.get("title") or "this paper")
    paper_domains = [str(d) for d in (structural.get("domain_tags") or []) if str(d).strip()]
    candidate_domains: list[str] = []
    for cand in candidates:
        for d in cand.get("domain_tags") or []:
            text = str(d).strip()
            if text and text not in candidate_domains:
                candidate_domains.append(text)
    pool = anchors or candidate_domains or ["general"]
    source_domain = pool[idx % len(pool)]
    target_domain = paper_domains[idx % len(paper_domains)] if paper_domains else "this_paper"
    tag_text = tag.replace("_", " ").strip()
    candidate_title = ""
    if candidates:
        candidate_title = str(candidates[idx % len(candidates)].get("title") or "").strip()
    mechanism_summary = normalize_ws(
        structural.get("mechanism_summary")
        or (structural.get("solvent") or {}).get("mechanism")
        or paper_title
    )
    failure_modes = [
        str(f).strip() for f in (structural.get("failure_modes") or []) if str(f).strip()
    ]
    mapping = [
        {
            "source_role": f"Organizing invariant in {_label_for_domain(source_domain)}",
            "paper_mechanism": tag_text or mechanism_summary[:120],
            "shared_invariant": (
                f"Both systems depend on {tag_text or 'a shared structural constraint'} "
                "to connect local actions to a global outcome."
            ),
        },
        {
            "source_role": "Boundary / stability condition",
            "paper_mechanism": (failure_modes[0] if failure_modes else mechanism_summary[:120]),
            "shared_invariant": (
                "The mapping holds only while the same structural constraints and "
                "scope conditions remain satisfied."
            ),
        },
    ]
    if candidate_title:
        mapping.append(
            {
                "source_role": f"Related prior paper: {candidate_title[:80]}",
                "paper_mechanism": tag_text or "shared mechanism",
                "shared_invariant": "The structural fingerprint aligns across fields even though surface topics differ.",
            }
        )
    disanalogies = [
        (
            f"{_label_for_domain(source_domain)} and {_label_for_domain(target_domain)} use "
            "different governing equations, units, and time scales."
        ),
        (
            "Surface vocabulary and domain-specific caveats do not transfer; only the abstract "
            f"role of {tag_text or 'the mechanism'} maps across."
        ),
    ]
    if failure_modes:
        disanalogies.append(
            f"In {paper_title[:60]}, this mechanism fails under: {failure_modes[0]}."
        )
    hatch = (
        f"Formal escape hatch: verify the exact equations, assumptions, and scope conditions "
        f"of {paper_title[:80]} before importing any quantitative result from "
        f"{_label_for_domain(source_domain)}; the analogy stops where those constraints diverge."
    )
    title = f"{tag_text.title() if tag_text else 'Structural mapping'} ↔ {_label_for_domain(source_domain)}"
    schema_label = tag or "structural_mapping"
    schema_summary = (
        f"{tag_text.title() if tag_text else 'Shared structure'} maps onto "
        f"{_label_for_domain(source_domain)} through a shared causal invariant."
    )
    card = {
        "analogy_id": _analogy_id_for(
            None,
            paper_id=paper_id,
            title=title,
            source_domain=source_domain,
            target_domain=target_domain,
        ),
        "title": title,
        "source_domain": source_domain,
        "target_domain": target_domain,
        "structural_mapping": mapping,
        "disanalogies": disanalogies[:3],
        "formal_escape_hatch": hatch,
        "schema_label": schema_label,
        "schema_summary": schema_summary,
        "transfer_prompt": (
            f"Where does {schema_label.replace('_', ' ')} show up in "
            f"{_label_for_domain(source_domain)}, and what trick from there could fix "
            f"the weakness of {paper_title[:80]}?"
        ),
        "confidence": 0.55,
        "source": "graph",
    }
    card["verifier"] = verify_analogy(card)
    return card


def _fallback_cards(
    *,
    paper_id: str,
    ir: dict[str, Any],
    anchors: list[str],
    candidates: list[dict[str, Any]],
    max_analogies: int,
) -> list[dict[str, Any]]:
    structural = ir.get("structural") or {}
    tags = [str(t).strip() for t in (structural.get("mechanism_tags") or []) if str(t).strip()]
    if not tags:
        tags = [str(d).strip() for d in (structural.get("domain_tags") or []) if str(d).strip()]
    if not tags:
        tags = ["structural_mapping"]
    cards: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx in range(max(1, max_analogies)):
        tag = tags[idx % len(tags)]
        card = _fallback_card(
            idx=idx,
            tag=tag,
            paper_id=paper_id,
            ir=ir,
            anchors=anchors,
            candidates=candidates,
        )
        if card["analogy_id"] in seen_ids:
            continue
        seen_ids.add(card["analogy_id"])
        cards.append(card)
        if len(cards) >= max_analogies and len(seen_ids) >= max_analogies:
            break
    return cards


def _build_prompt(
    ir: dict[str, Any],
    calibration: dict[str, Any] | None,
    personal_context: dict[str, Any] | None,
    anchors: list[str],
    candidates: list[dict[str, Any]],
    max_analogies: int,
) -> str:
    meta = ir.get("metadata") or {}
    structural = ir.get("structural") or {}
    context = personal_context or {}
    prompt_payload = {
        "paper": {
            "title": meta.get("title", ""),
            "mechanism_summary": structural.get("mechanism_summary", ""),
            "mechanism_tags": structural.get("mechanism_tags", []),
            "causal_triples": structural.get("causal_triples", [])[:8],
            "state_variables": structural.get("state_variables", [])[:12],
            "failure_modes": structural.get("failure_modes", [])[:8],
            "domain_tags": structural.get("domain_tags", []),
            "solvent": structural.get("solvent", {}),
        },
        "goal": (calibration or {}).get("goal", "overview"),
        "depth_tier": (calibration or {}).get("depth_tier", "first_principles"),
        "anchor_domains": anchors,
        "familiar_concepts": (context.get("familiar_concepts") or [])[:15],
        "interests": (context.get("interests") or [])[:10],
        "candidates": [
            {
                "title": c.get("title"),
                "summary": (c.get("summary") or "")[:200],
                "domain_tags": c.get("domain_tags") or [],
                "structural_sim": c.get("structural_sim"),
            }
            for c in candidates[:5]
        ],
        "max_analogies": max_analogies,
    }
    return (
        "Generate cross-domain structural analogies for this research paper.\n"
        "Each analogy MUST be a genuine structure-mapping (not a superficial word match) "
        "and MUST include: title, source_domain, target_domain, structural_mapping "
        "(list of {source_role, paper_mechanism, shared_invariant}), at least 2 concrete "
        "disanalogies, formal_escape_hatch (the exact math/constraint where the analogy "
        "breaks), schema_label, schema_summary, transfer_prompt, confidence (0-1).\n"
        + (
            "Anchor rule: when anchor_domains is non-empty, source_domain MUST be one "
            "of those anchor domains (never the paper's own domain), and each analogy "
            "should use a different anchor domain when possible: "
            + ", ".join(anchors)
            + ". "
            if anchors
            else ""
        )
        + "Keep every description concise (<=180 chars; mapping 2-3 rows; 2-3 "
        "disanalogies; total JSON under ~2200 tokens).\n"
        "Return ONLY JSON: {\"analogies\": [...]}.\n"
        + json.dumps(prompt_payload, ensure_ascii=False, default=str)
    )


async def _call_llm(
    llm: Any,
    prompt: str,
    *,
    cache: Any,
    paper_id: str,
) -> Any:
    if llm is None:
        return {}
    has_cached = callable(getattr(llm, "cached_json", None))
    if cache is not None and has_cached:
        tag = PROMPT_VERSIONS.get("analogies", "v2")
        try:
            return await llm.cached_json(
                prompt,
                cache=cache,
                paper_id=paper_id,
                cache_tag=tag,
                cache_extra={"kind": "analogies", "paper_id": paper_id},
            )
        except TypeError:
            return await llm.cached_json(
                prompt,
                cache=cache,
                paper_id=paper_id,
                cache_tag=tag,
            )
    complete = getattr(llm, "complete_json", None)
    if not callable(complete):
        raise TypeError("llm must expose complete_json or cached_json")
    return await complete(prompt)


def _persist_card(
    graph: Any,
    card: dict[str, Any],
    *,
    user_id: str,
    paper_id: str,
    candidates: list[dict[str, Any]],
    idx: int,
) -> None:
    if graph is None:
        return
    analogy_id = card["analogy_id"]
    mapping = card.get("structural_mapping") or []
    structural_text = " ".join(
        [
            str(card.get("schema_label") or ""),
            str(card.get("schema_summary") or ""),
            *(str(row.get("shared_invariant") or "") for row in mapping if isinstance(row, dict)),
        ]
    )
    surface_text = f"{card.get('title', '')}. {card.get('transfer_prompt', '')}"
    candidate_node_id: str | None = None
    if candidates:
        candidate = candidates[idx % len(candidates)]
        cid = candidate.get("node_id")
        if cid:
            candidate_node_id = str(cid)
    persisted_payload = dict(card)
    if candidate_node_id:
        persisted_payload["source_node_id"] = candidate_node_id
    graph.upsert_node(
        analogy_id,
        user_id=user_id,
        paper_id=paper_id,
        node_type="analogy",
        layer="personal",
        title=str(card.get("title") or analogy_id),
        content=str(card.get("schema_summary") or card.get("transfer_prompt") or ""),
        json_payload=persisted_payload,
        visibility="private_user",
        confidence=float(card.get("confidence") or 0.5),
    )
    try:
        graph.index_vectors(analogy_id, surface_text, structural_text)
    except Exception:  # noqa: BLE001 - indexing must not lose the card
        pass
    paper_node = f"paper:{paper_id}"
    try:
        if graph.get_node(paper_node):
            graph.add_edge(
                analogy_id,
                paper_node,
                "ANALOGOUS_TO",
                user_id=user_id,
                weight=float(card.get("confidence") or 0.5),
                prov={
                    "analogy_id": analogy_id,
                    "source": card.get("source"),
                    "schema_label": card.get("schema_label"),
                    "source_node_id": candidate_node_id,
                },
            )
        if candidate_node_id and graph.get_node(candidate_node_id):
            candidate = candidates[idx % len(candidates)]
            graph.add_edge(
                analogy_id,
                candidate_node_id,
                "ANALOGOUS_TO",
                user_id=user_id,
                weight=float(candidate.get("score") or 0.5),
                prov={"analogy_id": analogy_id, "candidate": True, "source_node_id": candidate_node_id},
            )
    except Exception:  # noqa: BLE001 - edge best effort
        pass


async def generate_analogies(
    ir: dict[str, Any],
    calibration: dict[str, Any] | None,
    personal_context: dict[str, Any] | None,
    llm: Any,
    graph: Any,
    *,
    user_id: str,
    paper_id: str,
    cache: Any = None,
    max_analogies: int = 3,
) -> list[dict[str, Any]]:
    data = ir or {}
    if "structural" not in data:
        from app.modules.papers.ir import normalize_ir

        data = normalize_ir(data)
    try:
        max_cards = max(1, min(int(max_analogies), 8))
    except (TypeError, ValueError):
        max_cards = 3
    anchors = _anchor_domains(personal_context, calibration)
    if not anchors:
        # Quick-override / fresh-profile path: guarantee genuinely cross-domain
        # analogies by choosing neutral domains outside the paper's own field.
        structural = (data.get("structural") or {}) if isinstance(data, dict) else {}
        paper_domains = {
            str(t).strip().lower()
            for t in (structural.get("domain_tags") or [])
            if str(t).strip()
        }
        own_domain_hints = ("machine_learning", "natural_language_processing", "computer_vision", "deep_learning")
        if any(any(hint in tag for hint in own_domain_hints) for tag in paper_domains):
            paper_domains.add("machine_learning")
        defaults = [
            "control_theory",
            "distributed_systems",
            "optimization",
            "mathematics",
            "signal_processing",
            "biology",
            "economics",
        ]
        anchors = [d for d in defaults if d not in paper_domains][:2] or defaults[:2]
    candidates: list[dict[str, Any]] = []
    if graph is not None:
        try:
            candidates = graph.analogy_candidates(
                user_id=user_id,
                paper_id=paper_id,
                anchor_domains=anchors,
                limit=5,
            )
        except Exception:  # noqa: BLE001
            candidates = []

    raw: Any = {}
    if llm is not None:
        prompt = _build_prompt(data, calibration, personal_context, anchors, candidates, max_cards)
        try:
            raw = await _call_llm(llm, prompt, cache=cache, paper_id=paper_id)
        except PaperModelError as exc:
            if exc.code in ("invalid_json", "invalid_response", "invalid_content"):
                raw = {}
            else:
                raise
        except (ValueError, TypeError):
            raw = {}

    cards: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    anchor_set = {canonicalize_domain(a) for a in anchors if canonicalize_domain(a)}
    for raw_card in _extract_cards(raw):
        card = _normalize_llm_card(
            raw_card,
            paper_id=paper_id,
            ir=data,
            anchors=anchors,
            candidates=candidates,
        )
        if not card:
            continue
        card_domain = canonicalize_domain(str(card.get("source_domain") or ""))
        if anchor_set and card_domain not in anchor_set:
            # Preserve the card's real source_domain instead of rewriting in place.
            card["matched_anchor"] = False
        if card["analogy_id"] in seen_ids:
            continue
        seen_ids.add(card["analogy_id"])
        cards.append(card)
        if len(cards) >= max_cards:
            break

    # Guarantee coverage of each requested anchor domain (one card per anchor)
    # by filling gaps from the deterministic fallback cards; never ship generic
    # same-field "analogies" when the user named cross-domain anchors.
    tags = [
        str(t).strip()
        for t in ((data.get("structural") or {}).get("mechanism_tags") or [])
        if str(t).strip()
    ] or ["structural_mapping"]
    if anchors:
        for anchor in anchors:
            if len(cards) >= max_cards:
                break
            canon_anchor = canonicalize_domain(anchor)
            if any(
                canonicalize_domain(str(card.get("source_domain") or "")) == canon_anchor
                for card in cards
            ):
                continue
            fallback = _fallback_card(
                idx=anchors.index(anchor),
                tag=tags[anchors.index(anchor) % len(tags)],
                paper_id=paper_id,
                ir=data,
                anchors=anchors,
                candidates=candidates,
            )
            if fallback["analogy_id"] in seen_ids:
                continue
            seen_ids.add(fallback["analogy_id"])
            cards.append(fallback)

    if not cards:
        cards = _fallback_cards(
            paper_id=paper_id,
            ir=data,
            anchors=anchors,
            candidates=candidates,
            max_analogies=max_cards,
        )
        for card in cards:
            seen_ids.add(card["analogy_id"])

    # Ensure every card has verifier keys and exact contract fields only.
    clean_cards: list[dict[str, Any]] = []
    for idx, card in enumerate(cards):
        card = dict(card)
        verifier = verify_analogy(card)
        card["verifier"] = {
            "correspondence_ok": bool(verifier["correspondence_ok"]),
            "breakdown_ok": bool(verifier["breakdown_ok"]),
        }
        for key in ("analogy_id", "title", "source_domain", "target_domain", "schema_label"):
            card[key] = str(card.get(key) or "")
        clean_cards.append(card)
        _persist_card(
            graph,
            card,
            user_id=user_id,
            paper_id=paper_id,
            candidates=candidates,
            idx=idx,
        )
    return clean_cards


def record_analogy_feedback(
    graph: Any,
    *,
    user_id: str,
    paper_id: str,
    explainer_id: str | None = None,
    analogy_id: str,
    verdict: str,
    schema_label: str = "",
    schema_summary: str = "",
    source_domain: str = "",
    source_node_id: str | None = None,
) -> dict[str, Any]:
    clean_verdict = str(verdict or "").strip().lower()
    if clean_verdict not in ("clicked", "flopped"):
        raise ValueError("verdict must be 'clicked' or 'flopped'")
    normalized_id = (
        str(analogy_id)
        if str(analogy_id).startswith("analogy:")
        else f"analogy:{slugify(analogy_id, max_len=80)}"
    )
    if clean_verdict == "clicked" and (not schema_label or not schema_summary or not source_node_id):
        node = None
        try:
            node = graph.get_node(normalized_id) or graph.get_node(str(analogy_id))
        except Exception:  # noqa: BLE001
            node = None
        payload = (node or {}).get("json_payload") or {}
        if isinstance(payload, dict):
            schema_label = schema_label or str(payload.get("schema_label") or "")
            schema_summary = schema_summary or str(payload.get("schema_summary") or "")
            source_domain = source_domain or str(payload.get("source_domain") or "")
            if not source_node_id:
                candidate_node = payload.get("source_node_id") or payload.get("candidate_node_id")
                if candidate_node:
                    source_node_id = str(candidate_node)
        if not schema_label and node:
            schema_label = str(node.get("title") or "")
        if not schema_label:
            schema_label = normalized_id.split(":", 1)[-1]
    return graph.record_analogy_feedback(
        user_id=user_id,
        paper_id=paper_id,
        explainer_id=explainer_id,
        analogy_id=normalized_id,
        verdict=clean_verdict,
        schema_label=schema_label or "",
        schema_summary=schema_summary or "",
        source_domain=source_domain or "",
        source_node_id=source_node_id,
    )


__all__ = [
    "generate_analogies",
    "record_analogy_feedback",
    "verify_analogy",
]
