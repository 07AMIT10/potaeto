"""Remote multimodal enrichment of the Paper IR (Layers 1 and 2).

All LLM/VLM calls go through :meth:`app.modules.papers.llm.PaperLLM.cached_json` with
disk caching under ``<paper>/cache/`` keyed by ``PROMPT_VERSIONS`` so retries
and re-compilations never pay twice. Per-item failures degrade into warnings
and deterministic fallbacks; authentication/configuration
:class:`PaperModelError` failures propagate loudly.

Prompts instruct the model to quote verbatim from the supplied paper text and
only state numbers that appear in the paper. Normalization/grounding of quotes
is finalized by :func:`app.modules.papers.ir.normalize_ir`.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
from collections.abc import Callable
from typing import Any

from app.modules.papers.equations import check_latex_balance, verify_ir_equations
from app.modules.papers.ir import numeric_tokens, strip_html
from app.modules.papers.llm import PaperLLM, PaperModelError
from app.modules.papers.settings import PROMPT_VERSIONS, PaperLimits
from app.modules.papers.storage import PaperPaths

_WS_RE = re.compile(r"\s+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\[])")
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")

VALID_RHETORICAL_TYPES = {
    "claim",
    "evidence",
    "hypothesis",
    "method",
    "assumption",
    "limitation",
    "ablation",
    "baseline",
    "open_question",
    "future_work",
    "caveat",
}
VALID_ROLES = {"variable", "constant", "operator", "index", "hyperparam"}
MECHANISM_TAG_CUES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("feedback_loop", ("feedback", "loop", "iterat", "recursive", "recurr")),
    ("amortized_bottleneck", ("bottleneck", "amortiz", "compress", "latent", "summary", "budget")),
    ("minimax_equilibrium", ("equilibrium", "minimax", "adversarial", "game", "saddle")),
    ("phase_transition", ("phase transition", "threshold", "critical", "regime", "emergent")),
    ("sparse_credit_assignment", ("credit assignment", "sparse reward", "attribution", "credit")),
    ("rate_distortion_tradeoff", ("rate-distortion", "tradeoff", "trade-off", "distortion", "fidelity")),
    ("annealing_schedule", ("anneal", "schedule", "temperature", "cooling", "curriculum")),
    ("credit_delay", ("delay", "delayed", "long horizon", "horizon")),
    ("symmetry_breaking", ("symmetry", "invarian", "equivar", "canonical")),
)

STOPWORDS = frozenset(
    {
        "about",
        "above",
        "after",
        "again",
        "against",
        "also",
        "analysis",
        "and",
        "approach",
        "are",
        "because",
        "been",
        "before",
        "being",
        "between",
        "both",
        "but",
        "can",
        "could",
        "data",
        "does",
        "each",
        "from",
        "have",
        "here",
        "into",
        "its",
        "method",
        "methods",
        "model",
        "models",
        "more",
        "most",
        "new",
        "not",
        "novel",
        "only",
        "other",
        "our",
        "over",
        "paper",
        "propose",
        "proposed",
        "results",
        "same",
        "show",
        "shows",
        "such",
        "study",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "under",
        "using",
        "very",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "with",
        "work",
        "would",
        "your",
        "figure",
        "table",
        "equation",
        "section",
        "appendix",
        "however",
        "therefore",
        "thus",
        "one",
        "two",
        "three",
        "use",
        "used",
        "using",
        "based",
    }
)

FATAL_MODEL_CODES = frozenset(
    {
        "provider_auth",
        "invalid_model",
        "provider_missing",
        "provider_invalid",
        "vision_unsupported",
    }
)

GROUNDING_SYSTEM = (
    "You are a careful scientific-paper extraction assistant for Potaeto. "
    "Return ONLY a valid JSON object matching the requested schema (no prose, "
    "no markdown fences). When a field asks for a quote, copy an EXACT verbatim "
    "substring from the provided paper text. Never invent numbers, citations, "
    "table entries, or findings: only state values that literally appear in the "
    "provided text/images. If evidence is missing or uncertain, use empty "
    "strings/lists or lower confidence instead of guessing. Be concise: obey "
    "every field length/count limit and prefer short, information-dense phrases "
    "over long paragraphs so the JSON finishes well within the token budget. "
    "Never use placeholder phrases like 'relevant component' or 'the thing'; "
    "use concrete generic nouns instead."
)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _text(value: Any) -> str:
    if isinstance(value, str):
        return _WS_RE.sub(" ", value).strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    out: list[str] = []
    for item in _as_list(value):
        if isinstance(item, dict):
            text = _text(
                item.get("text")
                or item.get("name")
                or item.get("label")
                or item.get("description")
                or item.get("note")
            )
        else:
            text = _text(item)
        if text and text not in out:
            out.append(text)
    return out


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number:  # NaN
        return default
    return max(0.0, min(1.0, number)) if 0.0 <= default <= 1.0 else number


def _context_snapshot(ir: dict[str, Any]) -> dict[str, Any]:
    """Best-effort normalized views of partial Layer-0 data."""
    data = ir if isinstance(ir, dict) else {}
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    blocks = [b for b in _as_list(data.get("blocks")) if isinstance(b, dict)]
    sections = [s for s in _as_list(data.get("sections")) if isinstance(s, dict)]
    figures = [f for f in _as_list(data.get("figures")) if isinstance(f, dict)]
    tables = [t for t in _as_list(data.get("tables")) if isinstance(t, dict)]
    equations = [e for e in _as_list(data.get("equations")) if isinstance(e, dict)]
    return {
        "metadata": metadata,
        "blocks": blocks,
        "sections": sections,
        "figures": figures,
        "tables": tables,
        "equations": equations,
    }


def _haystack_for_quotes(ir: dict[str, Any]) -> str:
    """Text corpus matching normalize_ir's quote grounding haystack."""
    snap = _context_snapshot(ir)
    meta = snap["metadata"]
    parts: list[str] = [
        _text(meta.get("title")),
        _text(meta.get("abstract")),
    ]
    parts.extend(_text(b.get("text")) for b in snap["blocks"])
    parts.extend(_text(f.get("caption")) for f in snap["figures"])
    for table in snap["tables"]:
        parts.append(_text(table.get("caption")))
        html = str(table.get("html") or "")
        if html:
            parts.append(strip_html(html))
        parts.extend(_str_list(table.get("footnotes")))
    for eq in snap["equations"]:
        parts.append(_text(eq.get("context")))
        parts.append(_text(eq.get("raw_latex")))
    parts.extend(_text(s.get("title")) for s in snap["sections"])
    return _WS_RE.sub(" ", " ".join(part for part in parts if part)).strip().lower()


def _layer0_number_corpus(ir: dict[str, Any]) -> set[str]:
    snap = _context_snapshot(ir)
    meta = snap["metadata"]
    texts: list[str] = [_text(meta.get("title")), _text(meta.get("abstract"))]
    texts.extend(_text(b.get("text")) for b in snap["blocks"])
    texts.extend(_text(s.get("title")) for s in snap["sections"])
    texts.extend(_text(f.get("caption")) for f in snap["figures"])
    for table in snap["tables"]:
        texts.append(_text(table.get("caption")))
        texts.append(_text(table.get("units")))
        texts.extend(_str_list(table.get("footnotes")))
        html = str(table.get("html") or "")
        if html:
            texts.append(strip_html(html))
    for eq in snap["equations"]:
        texts.append(_text(eq.get("raw_latex")))
        texts.append(_text(eq.get("context")))
    numbers: set[str] = set()
    for text in texts:
        numbers |= numeric_tokens(text)
    return numbers


_PRIORITY_SECTION_RE = re.compile(
    r"\b(abstract|introduction|overview|background|method|methods|methodology|"
    r"approach|architecture|model|formulation|experiments?|evaluation|results?|"
    r"analysis|ablation|limitations?|discussion|conclusions?|future work)\b",
    re.IGNORECASE,
)
_LOW_PRIORITY_SECTION_RE = re.compile(
    r"\b(references?|bibliography|acknowledg(?:e)?ments?|broader impact|ethics|appendix)\b",
    re.IGNORECASE,
)
_DEFAULT_CORPUS_LIMIT = 60_000
_GLOSSARY_CORPUS_LIMIT = 40_000


def _is_authoritative_native_table(table: dict[str, Any]) -> bool:
    source = _text(table.get("source")).lower()
    html = str(table.get("html") or "")
    if source not in {"html", "jats", "source+pdf"}:
        return False
    if "<table" not in html.lower():
        return False
    return len(re.findall(r"<t[dh]\b", html, re.IGNORECASE)) >= 4


def _paper_corpus(ir: dict[str, Any], limit: int = _DEFAULT_CORPUS_LIMIT) -> str:
    snap = _context_snapshot(ir)
    meta = snap["metadata"]
    header_lines: list[str] = []
    title = _text(meta.get("title"))
    if title:
        header_lines.append(f"TITLE: {title}")
    authors = _str_list(meta.get("authors"))
    if authors:
        header_lines.append("AUTHORS: " + ", ".join(authors[:12]))
    abstract = _text(meta.get("abstract"))
    if abstract:
        header_lines.append("ABSTRACT:\n" + abstract)
    header = "\n".join(header_lines)

    # Always reserve room for the FIGURES/TABLES/EQUATIONS index at the end.
    index_lines: list[str] = []
    if snap["figures"]:
        index_lines.append("\nFIGURES:")
        for fig in snap["figures"][:40]:
            index_lines.append(
                f"- {_text(fig.get('label'))} (page {fig.get('page', '?')}): "
                f"{_text(fig.get('caption'))[:240]}"
            )
    if snap["tables"]:
        index_lines.append("\nTABLES:")
        for tbl in snap["tables"][:40]:
            index_lines.append(
                f"- {_text(tbl.get('label'))} (page {tbl.get('page', '?')}): "
                f"{_text(tbl.get('caption'))[:240]}"
            )
            html = str(tbl.get("html") or "")
            if html:
                index_lines.append("  " + strip_html(html)[:400])
    if snap["equations"]:
        index_lines.append("\nEQUATIONS:")
        for eq in snap["equations"][:80]:
            index_lines.append(
                f"- {eq.get('id')} {_text(eq.get('label'))}: "
                f"{_text(eq.get('raw_latex'))} | context: {_text(eq.get('context'))[:160]}"
            )
    footer = "\n".join(index_lines)

    blocks_by_section: dict[str, list[dict[str, Any]]] = {}
    for block in snap["blocks"]:
        blocks_by_section.setdefault(str(block.get("section_id") or ""), []).append(block)
    seen_blocks: set[int] = set()
    section_chunks: list[tuple[int, str, str]] = []
    for section in snap["sections"]:
        sec_title = _text(section.get("title"))
        sec_blocks = blocks_by_section.get(str(section.get("id") or ""), [])
        if not sec_blocks:
            ids = set(str(x) for x in _as_list(section.get("blocks")))
            sec_blocks = [
                b
                for b in snap["blocks"]
                if str(b.get("id") or "") in ids and id(b) not in seen_blocks
            ]
        parts: list[str] = []
        if sec_title:
            parts.append(f"\n## {sec_title} (page {section.get('page', '?')})")
        for block in sec_blocks:
            seen_blocks.add(id(block))
            text = _text(block.get("text"))
            if text:
                parts.append(f"[p{block.get('page', '?')}] {text}")
        if parts:
            if _LOW_PRIORITY_SECTION_RE.search(sec_title):
                tier = 2
            elif _PRIORITY_SECTION_RE.search(sec_title):
                tier = 0
            else:
                tier = 1
            section_chunks.append((tier, sec_title, "\n".join(parts)))
    leftover: list[str] = []
    for block in snap["blocks"]:
        if id(block) in seen_blocks:
            continue
        text = _text(block.get("text"))
        if text:
            leftover.append(f"[p{block.get('page', '?')}] {text}")
    if leftover:
        section_chunks.append((1, "", "\n".join(leftover)))

    full_body = "\n".join(chunk for _t, _title, chunk in section_chunks)
    if not limit:
        return "\n".join(part for part in (header, full_body, footer) if part)

    reserved = len(header) + len(footer) + 4
    body_budget = max(0, limit - reserved)
    if len(full_body) <= body_budget:
        return "\n".join(part for part in (header, full_body, footer) if part)

    # Section-stratified sampling: guarantee priority sections (intro, method,
    # experiments/results, limitations, conclusion) each receive a slice.
    selected: list[str] = []
    if body_budget > 0 and section_chunks:
        primary_indices = [i for i, (tier, _ti, _c) in enumerate(section_chunks) if tier == 0]
        mid_indices = [i for i, (tier, _ti, _c) in enumerate(section_chunks) if tier == 1]
        active = primary_indices if primary_indices else list(range(len(section_chunks)))
        total_active_len = sum(len(section_chunks[i][2]) for i in active)
        alloc: dict[int, int] = {}
        min_slice = min(900, body_budget // max(1, len(active)))
        for idx in active:
            chunk_len = len(section_chunks[idx][2])
            if chunk_len <= min_slice:
                alloc[idx] = chunk_len
            else:
                prop = int(body_budget * (chunk_len / max(1, total_active_len)))
                alloc[idx] = min(chunk_len, max(min_slice, prop))
        # Rescale if minimum slices pushed sum slightly over budget.
        total_alloc = sum(alloc.values())
        if total_alloc > body_budget and total_alloc > 0:
            scale = body_budget / total_alloc
            alloc = {idx: max(120, int(val * scale)) for idx, val in alloc.items()}
            total_alloc = sum(alloc.values())
        remaining = max(0, body_budget - total_alloc)
        for idx in mid_indices:
            if remaining <= 200:
                break
            chunk_len = len(section_chunks[idx][2])
            take = min(chunk_len, remaining)
            alloc[idx] = take
            remaining -= take
        for idx, (_tier, _ti, chunk) in enumerate(section_chunks):
            cap = alloc.get(idx, 0)
            if cap <= 0:
                continue
            if len(chunk) <= cap:
                selected.append(chunk)
            else:
                head_len = max(80, int(cap * 0.7))
                tail_len = max(0, cap - head_len - 28)
                marker = "\n...[section excerpted]...\n"
                if tail_len >= 80:
                    selected.append(chunk[:head_len] + marker + chunk[-tail_len:])
                else:
                    selected.append(chunk[: max(80, cap - 24)] + "\n...[truncated]")
    body_text = "\n".join(selected)
    return "\n".join(part for part in (header, body_text, footer) if part)


def _resolve_image(
    paths: PaperPaths, paper_id: str, relpath: Any
) -> str | None:
    rel = str(relpath or "").strip()
    if not rel:
        return None
    try:
        candidate = paths.managed_path(f"{paper_id}/{rel}")
    except (ValueError, OSError):
        return None
    if candidate.exists() and candidate.is_file() and candidate.stat().st_size > 0:
        return str(candidate)
    return None


async def _cached_call(
    llm: PaperLLM,
    prompt: str,
    *,
    system: str,
    images: list[str] | None,
    paths: PaperPaths,
    paper_id: str,
    cache_tag: str,
    warnings: list[str],
    label: str,
    semaphore: asyncio.Semaphore | None = None,
    max_tokens: int | None = None,
) -> dict[str, Any] | None:
    kwargs: dict[str, Any] = {
        "system": system,
        "cache": paths,
        "paper_id": paper_id,
        "cache_tag": cache_tag,
    }
    if images:
        kwargs["images"] = images
    if max_tokens:
        kwargs["max_tokens"] = max_tokens
    try:
        if semaphore is not None:
            async with semaphore:
                result = await llm.cached_json(prompt, **kwargs)
        else:
            result = await llm.cached_json(prompt, **kwargs)
    except PaperModelError as exc:
        if exc.code in FATAL_MODEL_CODES:
            raise
        warnings.append(f"{label} degraded ({exc.code}): {exc.message[:160]}")
        return None
    except Exception as exc:  # noqa: BLE001 - per-item failures degrade
        warnings.append(
            f"{label} degraded ({type(exc).__name__}): {str(exc)[:160]}"
        )
        return None
    if isinstance(result, dict):
        return result
    if isinstance(result, list):
        return {"items": result}
    if result is None:
        return None
    return {"value": result}


# ── scanned page OCR ─────────────────────────────────────────────────


def _ocr_prompt(page: int, paper_title: str) -> str:
    return (
        f"Transcribe the visible content of scanned page {page} of the research "
        f"paper {paper_title!r}.\n"
        "Be faithful to the image: keep headings, paragraphs, captions, equation "
        "LaTeX, and tables. Ignore running headers/footers and page numbers.\n"
        "Return JSON only:\n"
        '{"blocks":[{"type":"heading|paragraph|caption|list","text":"..."}],'
        '"equations":[{"label":"(1)","latex":"...","context":"..."}],'
        '"tables":[{"label":"Table 1","caption":"...","html":"<table>...</table>",'
        '"units":"","footnotes":["..."]}],'
        '"figures":[{"label":"Figure 1","caption":"..."}],'
        '"warnings":["..."]}\n'
        "Convert math to LaTeX; preserve table significance stars/bold as HTML. "
        "Do not invent content that is not visible on the page."
    )


async def _ocr_scanned_pages(
    data: dict[str, Any],
    llm: PaperLLM,
    paths: PaperPaths,
    paper_id: str,
    limits: PaperLimits,
    warnings: list[str],
    semaphore: asyncio.Semaphore | None = None,
) -> None:
    pages = [p for p in _as_list(data.get("pages")) if isinstance(p, dict)]
    source = _as_dict(data.get("source"))
    scanned_set = set()
    for item in _as_list(source.get("scanned_pages")):
        try:
            scanned_set.add(int(item))
        except (TypeError, ValueError):
            pass
    title = _text(_as_dict(data.get("metadata")).get("title"))
    for page_dict in pages:
        try:
            page_no = int(page_dict.get("page") or 0)
        except (TypeError, ValueError):
            continue
        if not page_dict.get("scanned") and page_no not in scanned_set:
            continue
        rel = page_dict.get("page_relpath") or f"pages/page-{page_no:03d}.png"
        image_path = _resolve_image(paths, paper_id, rel)
        if not image_path:
            warnings.append(f"scanned page {page_no} image missing; OCR skipped")
            continue
        result = await _cached_call(
            llm,
            _ocr_prompt(page_no, title),
            system=GROUNDING_SYSTEM,
            images=[image_path],
            paths=paths,
            paper_id=paper_id,
            cache_tag=PROMPT_VERSIONS["page_ocr"],
            warnings=warnings,
            label=f"scanned page {page_no} OCR",
            semaphore=semaphore,
            max_tokens=4096,
        )
        if not result:
            continue
        sections = [s for s in _as_list(data.get("sections")) if isinstance(s, dict)]
        target_section = next(
            (s for s in sections if int(s.get("page") or 0) == page_no), None
        )
        if target_section is None:
            if sections:
                target_section = sections[-1]
            else:
                target_section = {
                    "id": "sec_scan",
                    "title": f"Scanned Page {page_no}",
                    "level": 1,
                    "page": page_no,
                    "blocks": [],
                }
                sections.append(target_section)
                data["sections"] = [s for s in _as_list(data.get("sections")) if isinstance(s, dict)] + [target_section]
        blocks = _as_list(data.get("blocks"))
        existing_block_ids = {str(b.get("id") or "") for b in blocks if isinstance(b, dict)}
        existing_ocr_texts = {
            (int(b.get("page") or 0), _text(b.get("text")))
            for b in blocks
            if isinstance(b, dict) and b.get("source") == "vlm_ocr"
        }
        added_blocks = 0
        for idx, raw_block in enumerate(_as_list(result.get("blocks"))):
            if added_blocks >= 250:
                break
            if isinstance(raw_block, str):
                text = _text(raw_block)
                block_type = "paragraph"
            elif isinstance(raw_block, dict):
                text = _text(
                    raw_block.get("text")
                    or raw_block.get("content")
                    or raw_block.get("markdown")
                )
                block_type = _text(raw_block.get("type")).lower() or "paragraph"
            else:
                continue
            if not text:
                continue
            if block_type not in ("heading", "paragraph", "caption", "list", "equation"):
                block_type = "paragraph"
            block_id = f"blk_ocr_p{page_no}_{idx + 1:03d}"
            if block_id in existing_block_ids or (page_no, text) in existing_ocr_texts:
                continue
            existing_block_ids.add(block_id)
            existing_ocr_texts.add((page_no, text))
            block = {
                "id": block_id,
                "type": block_type,
                "text": text,
                "page": page_no,
                "source": "vlm_ocr",
                "ocr": True,
                "section_id": target_section.get("id"),
            }
            blocks.append(block)
            added_blocks += 1
            if block_type == "heading":
                sections.append(
                    {
                        "id": f"sec_ocr_p{page_no}_{idx + 1:03d}",
                        "title": text[:120],
                        "level": 1,
                        "page": page_no,
                        "blocks": [block_id],
                    }
                )
                target_section = sections[-1]
                block["section_id"] = target_section["id"]
            else:
                target_section.setdefault("blocks", []).append(block_id)
        if added_blocks:
            data["blocks"] = blocks
            data["sections"] = sections

        equations = _as_list(data.get("equations"))
        existing_eq_ids = {str(e.get("id") or "") for e in equations if isinstance(e, dict)}
        for idx, raw_eq in enumerate(_as_list(result.get("equations"))):
            if not isinstance(raw_eq, dict):
                continue
            latex = _text(raw_eq.get("latex") or raw_eq.get("raw_latex"))
            if not latex:
                continue
            eq_id = f"eq_ocr_p{page_no}_{idx + 1:03d}"
            if eq_id in existing_eq_ids:
                continue
            existing_eq_ids.add(eq_id)
            label = _text(raw_eq.get("label")) or f"({len(equations) + 1})"
            equations.append(
                {
                    "id": eq_id,
                    "label": label if label.startswith("(") else f"({label})",
                    "display_number": label.strip("()"),
                    "page": page_no,
                    "bbox": [],
                    "raw_latex": latex,
                    "latex": latex,
                    "context": _text(raw_eq.get("context")),
                    "terms": _extract_terms(latex),
                    "crop_relpath": "",
                    "source_route": "vlm_ocr",
                    "verification": {},
                }
            )
        data["equations"] = equations

        tables = _as_list(data.get("tables"))
        existing_tbl_ids = {str(t.get("id") or "") for t in tables if isinstance(t, dict)}
        for idx, raw_tbl in enumerate(_as_list(result.get("tables"))):
            if not isinstance(raw_tbl, dict):
                continue
            html = str(raw_tbl.get("html") or "")
            caption = _text(raw_tbl.get("caption"))
            if not html and not caption:
                continue
            tbl_id = f"tbl_ocr_p{page_no}_{idx + 1:03d}"
            if tbl_id in existing_tbl_ids:
                continue
            existing_tbl_ids.add(tbl_id)
            tables.append(
                {
                    "id": tbl_id,
                    "label": _text(raw_tbl.get("label")) or f"Table {len(tables) + 1}",
                    "caption": caption,
                    "page": page_no,
                    "bbox": [],
                    "crop_relpath": "",
                    "html": html if "<table" in html.lower() else (f"<table><tr><td>{caption}</td></tr></table>" if caption else ""),
                    "units": _text(raw_tbl.get("units")),
                    "footnotes": _str_list(raw_tbl.get("footnotes")),
                    "analysis": {},
                    "source": "vlm_ocr",
                }
            )
        data["tables"] = tables

        figures = _as_list(data.get("figures"))
        existing_fig_ids = {str(f.get("id") or "") for f in figures if isinstance(f, dict)}
        for idx, raw_fig in enumerate(_as_list(result.get("figures"))):
            if not isinstance(raw_fig, dict):
                continue
            caption = _text(raw_fig.get("caption"))
            if not caption:
                continue
            fig_id = f"fig_ocr_p{page_no}_{idx + 1:03d}"
            if fig_id in existing_fig_ids:
                continue
            existing_fig_ids.add(fig_id)
            figures.append(
                {
                    "id": fig_id,
                    "label": _text(raw_fig.get("label")) or f"Figure {len(figures) + 1}",
                    "caption": caption,
                    "page": page_no,
                    "bbox": [],
                    "crop_relpath": "",
                    "panels": [],
                    "hotspots": [],
                    "analysis": {},
                    "source": "vlm_ocr",
                }
            )
        data["figures"] = figures
        for warning in _str_list(result.get("warnings")):
            warnings.append(f"page {page_no} OCR: {warning[:180]}")


def _extract_terms(raw: str) -> list[str]:
    terms: list[str] = []
    for token in _WORD_RE.findall(str(raw or "")):
        if len(token) == 1 and token.lower() not in ("x", "y", "z", "e", "n"):
            continue
        if token not in terms:
            terms.append(token)
    return terms[:24]


# ── figures: two-step visual analysis ────────────────────────────────


def _figure_observe_prompt(label: str, caption: str, page: Any) -> str:
    return (
        f"Step 1 visual audit of figure crop {label!r} (page {page}).\n"
        f"Caption supplied by the paper: {caption!r}\n"
        "Inspect the image carefully before any data extraction:\n"
        "- classify kind as plot, diagram, micrograph, chem_structure, table, or other;\n"
        "- for plots: read axis scales (linear/log), tick labels, units, legend/series "
        "identities, error bars/CI meaning, panel labels (a)/(b)/(c), and chart traps "
        "(log axis, dual axis, swapped legend, truncated axis);\n"
        "- for chemical structures set chem_structure=true and note stereochemistry/"
        "ring uncertainty;\n"
        "- never guess numbers or coordinates that are not visible.\n"
        'Return JSON only: {"kind":"plot|diagram|micrograph|chem_structure|table|other",'
        '"panels":[{"label":"(a)","description":"..."}],'
        '"axis":{"x_label":"","y_label":"","x_scale":"linear|log","y_scale":"linear|log",'
        '"x_ticks":[],"y_ticks":[],"units_x":"","units_y":""},'
        '"legend":["..."],"has_error_bars":false,"traps":["..."],'
        '"chem_structure":false,"low_confidence":"","confidence":0.0}'
    )


def _figure_extract_prompt(
    label: str,
    caption: str,
    observation: dict[str, Any],
    paper_title: str,
) -> str:
    obs_json = json.dumps(observation, ensure_ascii=False)[:3000]
    return (
        f"Step 2 structured extraction from figure crop {label!r} of {paper_title!r}.\n"
        f"Paper caption: {caption!r}\n"
        f"Step 1 observation JSON: {obs_json}\n"
        "Extract only what is visibly supported by the image and caption:\n"
        "- For plots/charts: structured series values (if readable), axis metadata, "
        "trend_summary, uncertainty_notes (error bars, sample size, log scale traps). "
        "Never invent exact data points; if values are approximate say so.\n"
        "- For diagrams: describe nodes/edges and causal flow.\n"
        "- Hotspots: 2-6 clickable regions with bbox_norm [x0,y0,x1,y1] in 0..1 "
        "relative to THIS crop and a short explanation grounded in the figure.\n"
        '- Return JSON only: {"plot_type":"...","axis":{...},'
        '"series":[{"name":"","x":[],"y":[],"units":"","error_bars":[]}],'
        '"trend_summary":"...","uncertainty_notes":"...",'
        '"nodes":[{"id":"","label":""}],"edges":[{"src":"","dst":"","label":""}],'
        '"hotspots":[{"label":"","explanation":"","bbox_norm":[0,0,1,1]}],'
        '"panels":[{"label":"(a)","description":"","analysis":{}}],'
        '"low_confidence":"","confidence":0.0}\n'
        "Keep trend_summary and uncertainty_notes concise and honest about readability."
    )


def _normalize_norm_bbox(value: Any) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) < 4:
        return []
    try:
        nums = [float(v) for v in list(value)[:4]]
    except (TypeError, ValueError):
        return []
    if any(n != n for n in nums):
        return []
    if max(nums) > 1.5 and max(nums) <= 100.0:
        nums = [n / 100.0 for n in nums]
    x0, y0, x1, y1 = nums
    x0, x1 = sorted((max(0.0, min(1.0, x0)), max(0.0, min(1.0, x1))))
    y0, y1 = sorted((max(0.0, min(1.0, y0)), max(0.0, min(1.0, y1))))
    if x1 - x0 < 0.002 or y1 - y0 < 0.002:
        return []
    return [round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4)]


async def _analyze_figures(
    data: dict[str, Any],
    llm: PaperLLM,
    paths: PaperPaths,
    paper_id: str,
    limits: PaperLimits,
    warnings: list[str],
    semaphore: asyncio.Semaphore | None = None,
) -> None:
    figures = [f for f in _as_list(data.get("figures")) if isinstance(f, dict)]
    if not figures:
        return
    cap = max(int(limits.max_llm_figures or 0), int(limits.max_figures or 0), 24)
    if len(figures) > cap:
        warnings.append(f"figure visual analysis capped at {cap} figures")
    targets = figures[:cap]
    title = _text(_as_dict(data.get("metadata")).get("title"))

    async def analyze_one(position: int, fig: dict[str, Any]) -> None:
        if fig.get("source") == "vlm_ocr":
            return
        label = _text(fig.get("label")) or _text(fig.get("id"))
        caption = _text(fig.get("caption"))
        crop_path = _resolve_image(paths, paper_id, fig.get("crop_relpath"))
        if not crop_path:
            return
        page = fig.get("page", "?")
        observation = await _cached_call(
            llm,
            _figure_observe_prompt(label, caption, page),
            system=GROUNDING_SYSTEM,
            images=[crop_path],
            paths=paths,
            paper_id=paper_id,
            cache_tag=PROMPT_VERSIONS["figure_plot"],
            warnings=warnings,
            label=f"figure {label} step-1",
            semaphore=semaphore,
            max_tokens=3072,
        )
        if observation is None:
            return
        kind = _text(observation.get("kind")).lower()
        if kind not in (
            "plot",
            "diagram",
            "micrograph",
            "chem_structure",
            "table",
            "other",
        ):
            kind = "other"
        is_chem = bool(observation.get("chem_structure")) or kind == "chem_structure"
        step2_tag = PROMPT_VERSIONS["figure_plot"]
        if kind == "table":
            step2_tag = PROMPT_VERSIONS["figure_table"]
        elif kind in ("diagram", "micrograph", "chem_structure"):
            step2_tag = PROMPT_VERSIONS["figure_diagram"]
        extracted = await _cached_call(
            llm,
            _figure_extract_prompt(label, caption, observation, title),
            system=GROUNDING_SYSTEM,
            images=[crop_path],
            paths=paths,
            paper_id=paper_id,
            cache_tag=step2_tag,
            warnings=warnings,
            label=f"figure {label} step-2",
            semaphore=semaphore,
            max_tokens=4096,
        )
        step = extracted if isinstance(extracted, dict) else {}
        analysis = _as_dict(fig.get("analysis"))
        analysis["plot_type"] = _text(
            step.get("plot_type") or kind
        ) or kind or "other"
        axis = _as_dict(step.get("axis")) or _as_dict(observation.get("axis"))
        analysis["axis"] = axis
        analysis["series"] = [
            s for s in _as_list(step.get("series")) if isinstance(s, dict)
        ][:20]
        analysis["trend_summary"] = _text(
            step.get("trend_summary")
            or step.get("summary")
            or step.get("description")
        )
        analysis["uncertainty_notes"] = _text(step.get("uncertainty_notes"))
        confidence = step.get("confidence", observation.get("confidence", 0.0))
        analysis["confidence"] = round(_to_float(confidence, 0.0), 3)
        if _as_list(observation.get("traps")):
            analysis["traps"] = _str_list(observation.get("traps"))
        if _as_list(observation.get("legend")):
            analysis["legend"] = _str_list(observation.get("legend"))
        if _as_list(step.get("nodes")):
            analysis["nodes"] = [
                n for n in _as_list(step.get("nodes")) if isinstance(n, dict)
            ][:40]
        if _as_list(step.get("edges")):
            analysis["edges"] = [
                e for e in _as_list(step.get("edges")) if isinstance(e, dict)
            ][:80]
        if is_chem:
            analysis["chem_structure"] = True
        low_conf = _text(step.get("low_confidence")) or _text(
            observation.get("low_confidence")
        )
        if is_chem and not low_conf:
            low_conf = "chem_structure"
        if low_conf:
            fig["low_confidence"] = low_conf
            analysis["low_confidence"] = low_conf

        hotspots: list[dict[str, Any]] = []
        fig_id = str(fig.get("id") or f"fig_{position}")
        for hs_index, hs in enumerate(_as_list(step.get("hotspots"))[:12]):
            if not isinstance(hs, dict):
                continue
            bbox_norm = _normalize_norm_bbox(hs.get("bbox_norm") or hs.get("bbox"))
            label_text = _text(hs.get("label") or hs.get("title"))
            explanation = _text(hs.get("explanation") or hs.get("description"))
            if not label_text and not explanation:
                continue
            hotspots.append(
                {
                    "id": f"{fig_id}_hs_{hs_index + 1}",
                    "label": label_text or f"Region {hs_index + 1}",
                    "explanation": explanation,
                    "bbox_norm": bbox_norm,
                }
            )
        fig["hotspots"] = hotspots

        existing_panels = [
            p for p in _as_list(fig.get("panels")) if isinstance(p, dict)
        ]
        llm_panels = [p for p in _as_list(step.get("panels")) if isinstance(p, dict)]
        if not llm_panels:
            llm_panels = [
                p
                for p in _as_list(observation.get("panels"))
                if isinstance(p, dict)
            ]
        if existing_panels:
            by_label = {}
            for p in llm_panels:
                key = _text(p.get("label")).lower().strip("() ")
                if key:
                    by_label[key] = p
            merged_panels = []
            for panel in existing_panels:
                panel_copy = dict(panel)
                key = _text(panel.get("label")).lower().strip("() ")
                match = by_label.get(key)
                if match is not None:
                    panel_analysis = _as_dict(panel_copy.get("analysis"))
                    panel_analysis["description"] = _text(
                        match.get("description") or match.get("analysis")
                    )
                    if isinstance(match.get("analysis"), dict):
                        panel_analysis.update(match["analysis"])
                    panel_copy["analysis"] = panel_analysis
                    panel_copy["description"] = _text(match.get("description"))
                merged_panels.append(panel_copy)
            fig["panels"] = merged_panels
        elif llm_panels:
            fig["panels"] = [
                {
                    "label": _text(p.get("label")) or f"({i + 1})",
                    "description": _text(p.get("description")),
                    "crop_relpath": "",
                    "bbox": [],
                    "analysis": _as_dict(p.get("analysis")),
                }
                for i, p in enumerate(llm_panels[:8])
            ]
        fig["analysis"] = analysis

    async def worker(position: int, fig: dict[str, Any]) -> None:
        try:
            await analyze_one(position, fig)
        except PaperModelError:
            raise
        except Exception as exc:  # noqa: BLE001 - one figure must not fail ingest
            label = _text(fig.get("label")) or _text(fig.get("id"))
            warnings.append(f"figure {label} degraded ({type(exc).__name__}): {str(exc)[:160]}")

    await asyncio.gather(*(worker(i, fig) for i, fig in enumerate(targets, 1)))


# ── tables: HTML preserving formatting/stars/footnotes ───────────────


def _table_prompt(table: dict[str, Any]) -> str:
    label = _text(table.get("label"))
    caption = _text(table.get("caption"))
    units = _text(table.get("units"))
    footnotes = _str_list(table.get("footnotes"))
    raw_html = str(table.get("html") or "")[:5000]
    return (
        f"Extract the table {label!r} from the supplied crop and metadata.\n"
        f"Caption: {caption!r}\nUnits: {units!r}\nFootnotes: {footnotes!r}\n"
        f"Existing raw HTML/text extraction (may be lossy): {raw_html!r}\n"
        "Return JSON only:\n"
        '{"html":"<table>...</table>","caption":"...","units":"...",'
        '"footnotes":["..."],"significance_notes":"...","analysis":{...}}\n'
        "Rules:\n"
        "1. Preserve every cell exactly as printed; never invent or drop numbers.\n"
        "2. Keep semantic formatting inside cells in HTML: <b>, <u>, <i>, <sup>, "
        "<sub>, colspan/rowspan, ±, parentheses, and significance stars (e.g. "
        "0.45*** or 0.45**). Do not detach stars from their value.\n"
        "3. Keep units separate in the units field and outside-grid notes in footnotes[]; "
        "explain star/p-value thresholds in significance_notes if shown.\n"
        "4. If the crop is unreadable for a cell, keep the existing text/value and "
        "flag uncertainty in analysis."
    )


def _footnote_text(item: Any) -> str:
    if isinstance(item, dict):
        marker = _text(item.get("marker") or item.get("symbol") or item.get("label"))
        text = _text(item.get("text") or item.get("note") or item.get("content"))
        if marker and text and not text.startswith(marker):
            return f"{marker} {text}"
        return text or marker
    return _text(item)


async def _analyze_tables(
    data: dict[str, Any],
    llm: PaperLLM,
    paths: PaperPaths,
    paper_id: str,
    limits: PaperLimits,
    warnings: list[str],
    semaphore: asyncio.Semaphore | None = None,
) -> None:
    tables = [t for t in _as_list(data.get("tables")) if isinstance(t, dict)]
    if not tables:
        return
    cap = max(int(limits.max_figures or 0), 24)
    if len(tables) > cap:
        warnings.append(f"table analysis capped at {cap} tables")
    targets = tables[:cap]

    async def analyze_one(table: dict[str, Any]) -> None:
        crop_path = _resolve_image(paths, paper_id, table.get("crop_relpath"))
        if not crop_path and not table.get("html") and not table.get("caption"):
            return
        native_authoritative = _is_authoritative_native_table(table)
        label = _text(table.get("label")) or _text(table.get("id"))
        result = await _cached_call(
            llm,
            _table_prompt(table),
            system=GROUNDING_SYSTEM,
            images=[crop_path] if crop_path else None,
            paths=paths,
            paper_id=paper_id,
            cache_tag=PROMPT_VERSIONS["figure_table"],
            warnings=warnings,
            label=f"table {label}",
            semaphore=semaphore,
            max_tokens=3072,
        )
        if not result:
            return
        html = str(result.get("html") or "")
        # Protect multi-cell native HTML/JATS tables from blind VLM HTML overwrite.
        if not native_authoritative:
            if "<table" in html.lower():
                table["html"] = html
            elif not table.get("html") and html.strip():
                table["html"] = (
                    "<table><tr><td>" + html.strip() + "</td></tr></table>"
                )
        if not _text(table.get("caption")):
            table["caption"] = _text(result.get("caption"))
        if not _text(table.get("units")):
            table["units"] = _text(result.get("units"))
        notes = _str_list(table.get("footnotes"))
        for item in _as_list(result.get("footnotes")):
            note_text = _footnote_text(item)
            if note_text and note_text not in notes:
                notes.append(note_text)
        table["footnotes"] = notes
        analysis = _as_dict(table.get("analysis"))
        structure = _as_dict(result.get("analysis"))
        analysis.update(structure)
        if native_authoritative:
            analysis["native_html_preserved"] = True
        significance = _text(result.get("significance_notes"))
        if significance:
            analysis["significance_notes"] = significance
        if _text(result.get("caption")) and not _text(table.get("caption")):
            analysis["caption_from_crop"] = _text(result.get("caption"))
        table["analysis"] = analysis

    async def worker(table: dict[str, Any]) -> None:
        try:
            await analyze_one(table)
        except PaperModelError:
            raise
        except Exception as exc:  # noqa: BLE001 - one table must not fail ingest
            label = _text(table.get("label")) or _text(table.get("id"))
            warnings.append(f"table {label} degraded ({type(exc).__name__}): {str(exc)[:160]}")

    await asyncio.gather(*(worker(table) for table in targets))


# ── equations: crop refinement + glossary + dependency DAG ───────────


def _equation_refine_prompt(eq: dict[str, Any]) -> str:
    label = _text(eq.get("label"))
    raw = _text(eq.get("raw_latex") or eq.get("latex"))
    context = _text(eq.get("context"))
    return (
        f"Refine the LaTeX transcription of display equation {label!r} from the "
        "supplied crop.\n"
        f"Existing transcription: {raw!r}\n"
        f"Surrounding paper context: {context[:400]!r}\n"
        "Return JSON only: "
        '{"latex":"<clean LaTeX without surrounding $ or equation number>",'
        '"confidence":0.0,"notes":"..."}\n'
        "Rules: preserve symbols/exponents/subscripts exactly as visible. Do not "
        "rederive or alter the equation's meaning; if the crop is unclear, return "
        "the existing transcription unchanged with lower confidence."
    )


def _equations_glossary_prompt(
    equations: list[dict[str, Any]], corpus: str
) -> str:
    eq_lines = []
    for eq in equations[:80]:
        if not isinstance(eq, dict):
            continue
        eq_lines.append(
            f"- id={eq.get('id')} label={_text(eq.get('label'))} "
            f"latex={_text(eq.get('raw_latex'))!r} "
            f"context={_text(eq.get('context'))[:140]!r}"
        )
    eq_text = "\n".join(eq_lines) or "(none)"
    return (
        "Build a whole-paper equation symbol glossary and equation "
        "dependency DAG from the paper below.\n"
        "Return JSON only:\n"
        '{"symbols":[{"symbol":"","name":"short label (2-5 words)",'
        '"meaning":"concise definition (<=120 chars)",'
        '"role":"variable|constant|operator|index|hyperparam",'
        '"dimension":"","unit":"","scope_section":"","first_defined_eq_id":"",'
        '"overloaded_with":[{"scope_section":"","meaning":""}]}],'
        '"equation_edges":[{"src":"eq_1","dst":"eq_2",'
        '"relation":"definition|substitution|derivation|approximation","note":""}],'
        '"equation_contexts":[{"eq_id":"eq_1","context":"..."}]}\n'
        "Concise budget: at most 24 symbols and 20 edges; keep name short (2-5 words, "
        "e.g. 'query matrix') and put the fuller definition in meaning (under 120 chars); "
        "keep the whole JSON under 2500 tokens.\n"
        "Rules:\n"
        "- Explain symbols using the paper's definitions only; if a symbol is reused "
        "with different meanings across sections, keep distinct entries with distinct "
        "scope_section and document reuse in overloaded_with.\n"
        "- equation_edges src/dst MUST be existing equation ids from the list below, "
        "never invented ids. Capture only clear definition, substitution, or derivation links.\n"
        f"Equations:\n{eq_text}\n\n"
        f"Paper text (abridged):\n{corpus}"
    )


async def _enrich_equations(
    data: dict[str, Any],
    llm: PaperLLM,
    paths: PaperPaths,
    paper_id: str,
    limits: PaperLimits,
    corpus: str,
    warnings: list[str],
    semaphore: asyncio.Semaphore | None = None,
) -> None:
    equations = [e for e in _as_list(data.get("equations")) if isinstance(e, dict)]
    if not equations:
        return
    refine_cap = max(int(limits.max_llm_figures or 0), 24)
    candidates: list[dict[str, Any]] = []
    for eq in equations:
        if not _resolve_image(paths, paper_id, eq.get("crop_relpath")):
            continue
        route = _text(eq.get("source_route")).lower()
        existing_latex = _text(eq.get("raw_latex") or eq.get("latex"))
        balanced, _issues = check_latex_balance(existing_latex)
        # Protect balanced source HTML/JATS/source+pdf equations from blind VLM overwrite.
        if route in {"source_html", "source_jats", "source+pdf"} and balanced:
            continue
        candidates.append(eq)
    candidates = candidates[:refine_cap]

    async def refine_one(eq: dict[str, Any]) -> None:
        crop_path = _resolve_image(paths, paper_id, eq.get("crop_relpath"))
        if not crop_path:
            return
        label = _text(eq.get("label")) or _text(eq.get("id"))
        result = await _cached_call(
            llm,
            _equation_refine_prompt(eq),
            system=GROUNDING_SYSTEM,
            images=[crop_path],
            paths=paths,
            paper_id=paper_id,
            cache_tag=PROMPT_VERSIONS["equations"],
            warnings=warnings,
            label=f"equation {label} refinement",
            semaphore=semaphore,
            max_tokens=1024,
        )
        if not result:
            return
        new_latex = _text(result.get("latex") or result.get("raw_latex"))
        new_latex = re.sub(r"^\s*(\$\$|\$|\\\[|\\\()\s*", "", new_latex)
        new_latex = re.sub(r"\s*(\$\$|\$|\\\]|\\\))\s*$", "", new_latex)
        new_latex = _text(new_latex)
        old_latex = _text(eq.get("raw_latex") or eq.get("latex"))
        if new_latex and new_latex != old_latex and len(new_latex) <= 900:
            new_balanced, new_issues = check_latex_balance(new_latex)
            old_balanced, old_issues = check_latex_balance(old_latex)
            if not new_balanced and (old_balanced or len(new_issues) >= len(old_issues)):
                warnings.append(
                    f"equation {label} VLM refinement skipped (unbalanced LaTeX)"
                )
                return
            eq["raw_latex"] = new_latex
            eq["latex"] = new_latex
            eq["terms"] = _extract_terms(new_latex)
            eq["refinement"] = {
                "original": old_latex,
                "confidence": round(_to_float(result.get("confidence"), 0.0), 3),
                "notes": _text(result.get("notes")),
            }

    await asyncio.gather(*(refine_one(eq) for eq in candidates))

    scope_equations = [e for e in _as_list(data.get("equations")) if isinstance(e, dict)]
    glossary_corpus = _paper_corpus(data, _GLOSSARY_CORPUS_LIMIT)
    result = await _cached_call(
        llm,
        _equations_glossary_prompt(scope_equations, glossary_corpus),
        system=GROUNDING_SYSTEM,
        images=None,
        paths=paths,
        paper_id=paper_id,
        cache_tag=PROMPT_VERSIONS["equations"],
        warnings=warnings,
        label="equation glossary",
        semaphore=semaphore,
        max_tokens=6144,
    )
    if not result:
        return
    data["symbols"] = _merge_symbols(
        [s for s in _as_list(data.get("symbols")) if isinstance(s, dict)],
        _as_list(result.get("symbols")),
    )
    eq_ids = {str(e.get("id") or "") for e in scope_equations if e.get("id")}
    edges = [
        e for e in _as_list(data.get("equation_edges")) if isinstance(e, dict)
    ]
    edge_keys = {
        (
            str(e.get("src") or ""),
            str(e.get("dst") or ""),
            str(e.get("relation") or "derives"),
        )
        for e in edges
    }
    for raw_edge in _as_list(result.get("equation_edges")):
        if not isinstance(raw_edge, dict):
            continue
        src = str(raw_edge.get("src") or raw_edge.get("from") or "")
        dst = str(raw_edge.get("dst") or raw_edge.get("to") or "")
        if not src or not dst or src == dst or src not in eq_ids or dst not in eq_ids:
            continue
        relation = _text(raw_edge.get("relation") or raw_edge.get("type")) or "derives"
        key = (src, dst, relation)
        if key in edge_keys:
            continue
        edge_keys.add(key)
        edges.append(
            {
                "src": src,
                "dst": dst,
                "relation": relation,
                "note": _text(raw_edge.get("note") or raw_edge.get("evidence")),
            }
        )
        if len(edges) >= 200:
            break
    data["equation_edges"] = edges
    eq_map = {str(e.get("id") or ""): e for e in scope_equations}
    for item in _as_list(result.get("equation_contexts")):
        if not isinstance(item, dict):
            continue
        eq_id = str(item.get("eq_id") or item.get("id") or "")
        context = _text(item.get("context"))
        if eq_id in eq_map and context and not _text(eq_map[eq_id].get("context")):
            eq_map[eq_id]["context"] = context


def _merge_symbols(
    existing: list[dict[str, Any]], raw_symbols: list[Any]
) -> list[dict[str, Any]]:
    merged = [dict(s) for s in existing if isinstance(s, dict)]
    seen = {
        (
            _text(s.get("symbol")),
            _text(s.get("scope_section")),
            _text(s.get("name")),
        )
        for s in merged
    }
    for raw in raw_symbols:
        if len(merged) >= 120:
            break
        if isinstance(raw, str):
            raw = {"symbol": raw}
        if not isinstance(raw, dict):
            continue
        symbol = _text(raw.get("symbol"))
        if not symbol:
            continue
        raw_name = _text(raw.get("name"))
        raw_meaning = _text(raw.get("meaning"))
        name = raw_name or raw_meaning[:60]
        meaning = raw_meaning or raw_name
        scope = _text(raw.get("scope_section") or raw.get("scope"))
        key = (symbol, scope, name)
        if key in seen:
            continue
        seen.add(key)
        role = _text(raw.get("role")).lower()
        if role not in VALID_ROLES:
            role = "variable"
        overloaded = []
        for item in _as_list(raw.get("overloaded_with")):
            if isinstance(item, dict):
                overloaded.append(
                    {
                        "scope_section": _text(item.get("scope_section") or item.get("scope")),
                        "meaning": _text(item.get("meaning") or item.get("name")),
                    }
                )
            elif _text(item):
                overloaded.append({"scope_section": "", "meaning": _text(item)})
        merged.append(
            {
                "symbol": symbol,
                "name": name,
                "meaning": meaning,
                "role": role,
                "dimension": _text(raw.get("dimension")),
                "unit": _text(raw.get("unit")),
                "scope_section": scope,
                "first_defined_eq_id": _text(raw.get("first_defined_eq_id")),
                "overloaded_with": overloaded[:8],
            }
        )
    return merged


# ── structural abstraction (SOLVENT, ladder, mechanism, prerequisites) ──


def _structural_prompt(corpus: str, paper_title: str) -> str:
    tag_list = ", ".join(tag for tag, _ in MECHANISM_TAG_CUES)
    return (
        f"Produce a Layer-2 structural abstraction (concise) of {paper_title!r}.\n"
        "Generalize the mechanism in domain-neutral functional language so it can "
        "be connected to other fields. Return JSON only with this exact schema:\n"
        "{\n"
        '  "solvent":{"background":"","purpose":"","mechanism":"","findings":""},\n'
        '  "abstract_ladder":{"eli12":"","first_principles":"","practitioner":"","critic":""},\n'
        '  "mechanism_summary":"2 sentences, TABOO-FREE causal mechanism (max 320 chars); use natural generic nouns (signals, vectors, scores, weights, states, resources) and never awkward placeholders like the relevant component",\n'
        f'  "mechanism_tags":["pick 1-4 from: {tag_list}"],\n'
        '  "causal_triples":[{"cause":"","effect":"","relation":"increases|decreases|enables|prevents|mediates|tradeoff","evidence":"grounded in paper"}],\n'
        '  "state_variables":["abstract state variables"],\n'
        '  "causal_dynamics":"how state variables evolve (max 220 chars)",\n'
        '  "failure_modes":["conditions where the mechanism breaks (2-4 short items)"],\n'
        '  "domain_tags":["paper domain tags"],\n'
        '  "taboo_terms_avoided":["jargon terms deliberately avoided in mechanism_summary"],\n'
        '  "prerequisites":[\n'
        '    {"name":"specific background concept needed for the core mechanism",'
        '"description":"1 sentence grounded in this paper (max 180 chars)",'
        '"difficulty":3,"importance":4,"depends_on":["other prerequisite name"],'
        '"probe":{"question":"diagnostic reasoning question, not label recall (max 120 chars)",'
        '"scenario":"concrete scenario/prediction tied to this paper (max 180 chars)",'
        '"options":["option A","option B","option C","option D"],'
        '"correct_index":0,"explanation":"why correct (max 160 chars)",'
        '"counterfactual":"one perturbation/what-if that breaks the mechanism (max 140 chars)"}}\n'
        "  ]\n"
        "}\n"
        "Concise budget — obey strictly so the JSON finishes in one response:\n"
        "- solvent fields <= 220 chars; abstract_ladder tiers <= 260 chars; "
        "mechanism_summary <= 320 chars.\n"
        "- causal_triples: 2-4; state_variables: 3-6; failure_modes: 2-4.\n"
        "- prerequisites: exactly 3-5 genuine background concepts (never single "
        "title words or generic study skills); each has a non-trivial probe with "
        "EXACTLY 4 plausible options, correct_index 0-3, scenario, explanation, "
        "counterfactual.\n"
        "- Total JSON MUST stay under ~2500 tokens; no long paragraphs or restating "
        "the paper. Use only facts/numbers present in the text below.\n"
        "- mechanism_summary must not use the taboo terms you list, and must read as fluent plain English. BANNED placeholder phrases (never write them anywhere): 'relevant component', 'the relevant component', 'the thing', 'stuff', 'something'. Name concrete generic quantities instead (vector, token, item, representation, signal, score, weight, state, resource).\n\n"
        f"PAPER TEXT:\n{corpus}"
    )


def _split_sentences(text: str) -> list[str]:
    clean = _WS_RE.sub(" ", str(text or "")).strip()
    if not clean:
        return []
    parts = _SENTENCE_SPLIT_RE.split(clean)
    return [part.strip() for part in parts if len(part.strip()) >= 12]


def _first_sentence(text: str) -> str:
    sentences = _split_sentences(text)
    if sentences:
        return sentences[0][:400]
    clean = _WS_RE.sub(" ", str(text or "")).strip()
    return clean[:400]


def _paper_sentences(data: dict[str, Any]) -> list[str]:
    snap = _context_snapshot(data)
    out: list[str] = []
    seen: set[str] = set()
    for source_text in [_text(snap["metadata"].get("abstract"))] + [
        _text(b.get("text")) for b in snap["blocks"]
    ]:
        for sentence in _split_sentences(source_text):
            key = sentence.lower()
            if key not in seen:
                seen.add(key)
                out.append(sentence)
            if len(out) >= 200:
                return out
    return out


def _find_sentence_for(data: dict[str, Any], name: str) -> str:
    clean_name = name.lower().strip()
    if not clean_name:
        return ""
    tokens = [t for t in _WORD_RE.findall(clean_name) if len(t) >= 3] or [clean_name]
    for sentence in _paper_sentences(data):
        lower = sentence.lower()
        if clean_name in lower or any(token in lower for token in tokens):
            return sentence[:320]
    meta = _as_dict(data.get("metadata"))
    abstract = _text(meta.get("abstract"))
    if abstract:
        return _first_sentence(abstract)[:320]
    title = _text(meta.get("title"))
    if title:
        return title[:240]
    blocks = [b for b in _as_list(data.get("blocks")) if isinstance(b, dict)]
    for block in blocks:
        text = _text(block.get("text"))
        if text:
            return _first_sentence(text)[:320]
    return name


GENERIC_SECTION_TITLES = frozenset(
    {
        "abstract",
        "introduction",
        "background",
        "related work",
        "preliminaries",
        "method",
        "methods",
        "methodology",
        "experiments",
        "experimental setup",
        "evaluation",
        "results",
        "discussion",
        "conclusion",
        "conclusions",
        "references",
        "acknowledgements",
        "acknowledgments",
        "appendix",
        "limitations",
        "future work",
        "training",
        "optimization",
        "implementation details",
    }
)


def _derive_fallback_concepts(
    data: dict[str, Any], existing_names: list[str], needed: int
) -> list[str]:
    snap = _context_snapshot(data)
    meta = snap["metadata"]
    title = _text(meta.get("title"))
    abstract = _text(meta.get("abstract"))
    section_titles = [_text(s.get("title")) for s in snap["sections"]]
    body_text = " ".join(_text(b.get("text")) for b in snap["blocks"][:80])

    existing_lower = {name.lower() for name in existing_names}
    candidates: list[str] = []
    seen: set[str] = set()

    def add(name: str) -> None:
        clean = _WS_RE.sub(" ", str(name or "")).strip(" :.-")
        if len(clean) < 4 or len(clean) > 64:
            return
        lower = clean.lower()
        if (
            lower in existing_lower
            or lower in seen
            or lower in STOPWORDS
            or lower in GENERIC_SECTION_TITLES
        ):
            return
        seen.add(lower)
        candidates.append(clean)

    # 1. Specific section/subsection titles first (strongest signal).
    for raw_title in section_titles:
        clean = re.sub(r"^\s*\d+(?:\.\d+)*\.?\s*", "", raw_title).strip(" :.-")
        lowered = clean.lower()
        if lowered in GENERIC_SECTION_TITLES or len(clean) > 60:
            continue
        if ":" in clean:
            clean = clean.replace(":", " ").strip()
        add(clean)

    # 2. Capitalized multiword phrases from abstract/body when sections are sparse.
    if len(candidates) < needed:
        for match in re.finditer(
            r"\b([A-Z][A-Za-z'-]{2,}(?: (?:of|for|and|in|the|with)? ?[A-Z][A-Za-z'-]{2,}){0,2})\b",
            abstract,
        ):
            phrase = match.group(1).strip()
            if phrase.lower() not in STOPWORDS:
                add(phrase)

    # 3. Equation symbols / terms (mathematical prerequisites).
    if len(candidates) < needed:
        for eq in snap["equations"][:20]:
            for term in _as_list(eq.get("terms")):
                term_text = _text(term)
                if len(term_text) >= 3:
                    add(term_text)

    # 4. Title phrases last (never split into meaningless single title words).
    if len(candidates) < needed:
        title_clean = re.sub(r"[:;,.!?]+", " ", title)
        words = [
            w
            for w in title_clean.split()
            if len(w) >= 4 and w.lower() not in STOPWORDS
        ]
        if 2 <= len(words) <= 8:
            add(" ".join(words[:6]))
        elif words:
            add(words[0])
        count_text = abstract if abstract else body_text[:18000]
        freq: dict[str, tuple[str, int]] = {}
        for word in re.findall(r"[A-Za-z][A-Za-z'-]{4,}", count_text):
            lower = word.lower()
            if lower in STOPWORDS:
                continue
            display, count = freq.get(lower, (word.capitalize(), 0))
            freq[lower] = (display, count + 1)
        for display, _count in sorted(freq.values(), key=lambda item: -item[1]):
            add(display)
            if len(candidates) >= needed:
                break

    # 5. Guaranteed fallback names if the paper text is too sparse.
    for generic in (
        "Core problem formulation",
        "Method assumptions",
        "Evaluation evidence",
        "Causal mechanism",
        "Scope conditions",
    ):
        add(generic)
    counter = 1
    while len(candidates) < needed:
        add(f"Prerequisite concept {counter}")
        counter += 1
    return candidates[:needed]


def _make_fallback_probe(
    data: dict[str, Any], name: str, description: str, *, ignore_name: bool = False
) -> dict[str, Any]:
    snippet = ("" if ignore_name else _find_sentence_for(data, name)) or description or name
    snippet = _WS_RE.sub(" ", snippet).strip()[:300] or name
    correct = (
        f"It is a prerequisite concept used by the paper's mechanism: {snippet[:170]}"
    )
    distractors = [
        f"It is only a stylistic notation choice with no bearing on the paper's claims about {name}.",
        f"It is an unrelated fact that the paper explicitly rejects and does not use in its mechanism.",
        f"It is a post-hoc label applied only for presentation and has no causal role in the paper.",
    ]
    # Deterministically rotate the correct answer position.
    index = sum(ord(ch) for ch in name) % 4
    options = list(distractors)
    options.insert(index, correct)
    options = [opt for opt in options if opt][:4]
    while len(options) < 4:
        options.append(f"It is a secondary detail unrelated to {name} and the paper's mechanism.")
    seen: set[str] = set()
    deduped: list[str] = []
    for opt in options:
        if opt not in seen:
            seen.add(opt)
            deduped.append(opt)
    while len(deduped) < 4:
        deduped.append(f"Distractor {len(deduped) + 1} regarding {name}.")
    correct_index = deduped.index(correct) if correct in deduped else index
    question = f"In the scenario above, what role does {name} play in the paper's mechanism?"
    scenario = f'The paper discusses {name} in this context: "{snippet}"'
    explanation = f'Grounded in the paper text: "{snippet}"'
    counterfactual = (
        f"If {name} were removed or fixed at a different value, the mechanism "
        f'described around "{snippet[:140]}" would no longer hold as stated.'
    )
    return {
        "question": question,
        "scenario": scenario,
        "options": deduped[:4],
        "correct_index": max(0, min(3, int(correct_index))),
        "explanation": explanation,
        "counterfactual": counterfactual,
        "source": "fallback",
    }


def _sanitize_probe(
    raw_probe: Any, data: dict[str, Any], name: str, description: str
) -> dict[str, Any]:
    fallback = _make_fallback_probe(data, name, description)
    probe = raw_probe if isinstance(raw_probe, dict) else {}
    question = _text(probe.get("question")) or fallback["question"]
    scenario = _text(probe.get("scenario") or probe.get("context")) or fallback["scenario"]
    explanation = _text(probe.get("explanation") or probe.get("rationale")) or fallback["explanation"]
    counterfactual = _text(probe.get("counterfactual") or probe.get("what_if")) or fallback["counterfactual"]
    raw_options = _as_list(probe.get("options"))
    raw_texts: list[str] = []
    for option in raw_options:
        if isinstance(option, dict):
            text = _text(option.get("text") or option.get("label") or option.get("content"))
        else:
            text = _text(option)
        raw_texts.append(text)
    try:
        raw_correct = int(probe.get("correct_index", probe.get("answer_index", 0)))
    except (TypeError, ValueError):
        raw_correct = 0
    correct_text = (
        raw_texts[raw_correct]
        if 0 <= raw_correct < len(raw_texts)
        else ""
    )
    options: list[str] = []
    for text in raw_texts:
        if text and text not in options:
            options.append(text)
    if len(options) >= 4:
        options = options[:4]
        if correct_text not in options:
            # Correct option was beyond the first four: swap it in at index 3.
            options = options[:3] + [correct_text or fallback["options"][0]]
        correct_index = options.index(correct_text) if correct_text in options else 0
    elif len(options) >= 2:
        if not correct_text or correct_text not in options:
            correct_text = options[0]
        for extra in fallback["options"]:
            if extra not in options and len(options) < 4:
                options.append(extra)
        while len(options) < 4:
            options.append(f"None of the above applies to {name} ({len(options)}).")
        options = options[:4]
        correct_index = options.index(correct_text)
    else:
        return fallback
    # Final uniqueness/shape guard.
    if len(options) != 4 or len(set(options)) != 4:
        return fallback
    correct_index = max(0, min(3, int(correct_index)))
    return {
        "question": question,
        "scenario": scenario,
        "options": options,
        "correct_index": correct_index,
        "explanation": explanation,
        "counterfactual": counterfactual,
    }


def _normalize_prerequisites(
    raw_prereqs: list[Any], data: dict[str, Any]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for raw in raw_prereqs:
        if len(out) >= 12:
            break
        if isinstance(raw, str):
            raw = {"name": raw}
        if not isinstance(raw, dict):
            continue
        name = _text(raw.get("name") or raw.get("concept") or raw.get("title"))
        if not name or name.lower() in seen_names:
            continue
        seen_names.add(name.lower())
        description = _text(
            raw.get("description") or raw.get("summary") or raw.get("definition")
        )
        if not description:
            description = (
                f"Prerequisite concept referenced while explaining {name} in the paper."
            )
        try:
            difficulty = int(round(float(raw.get("difficulty") or 3)))
        except (TypeError, ValueError):
            difficulty = 3
        try:
            importance = int(round(float(raw.get("importance") or 3)))
        except (TypeError, ValueError):
            importance = 3
        depends_on: list[str] = []
        for dep in _as_list(raw.get("depends_on")):
            if isinstance(dep, dict):
                dep_text = _text(dep.get("name") or dep.get("concept_id") or dep.get("id"))
            else:
                dep_text = _text(dep)
            if dep_text and dep_text not in depends_on:
                depends_on.append(dep_text)
        out.append(
            {
                "name": name,
                "description": description,
                "difficulty": max(1, min(5, difficulty)),
                "importance": max(1, min(5, importance)),
                "depends_on": depends_on[:8],
                "probe": _sanitize_probe(raw.get("probe"), data, name, description),
            }
        )
    if len(out) < 3:
        existing_names = [p["name"] for p in out]
        needed = 3 - len(out)
        fallback_names = _derive_fallback_concepts(data, existing_names, needed)
        for index, name in enumerate(fallback_names):
            if len(out) >= 3:
                break
            if name.lower() in seen_names:
                continue
            seen_names.add(name.lower())
            description = f"Background concept needed to follow the paper's discussion of {name}."
            probe = _make_fallback_probe(data, name, description)
            depends = [out[0]["name"]] if out else []
            out.append(
                {
                    "name": name,
                    "description": description,
                    "difficulty": 3,
                    "importance": 3 if index else 4,
                    "depends_on": depends,
                    "probe": probe,
                }
            )
    return out


def _fallback_solvent(data: dict[str, Any], sentences: list[str]) -> dict[str, str]:
    meta = _as_dict(data.get("metadata"))
    title = _text(meta.get("title"))
    abstract = _text(meta.get("abstract"))
    first = _first_sentence(abstract) if abstract else (sentences[0] if sentences else title)
    last = (
        _split_sentences(abstract)[-1]
        if len(_split_sentences(abstract)) > 1
        else first
    )
    middle = (
        _split_sentences(abstract)[1]
        if len(_split_sentences(abstract)) > 1
        else first
    )
    return {
        "background": first[:400],
        "purpose": (title or first)[:300],
        "mechanism": middle[:400],
        "findings": last[:400],
    }


def _fallback_mechanism_tags(data: dict[str, Any]) -> list[str]:
    snap = _context_snapshot(data)
    meta = snap["metadata"]
    text = " ".join(
        [
            _text(meta.get("title")),
            _text(meta.get("abstract")),
            " ".join(_text(b.get("text")) for b in snap["blocks"][:25]),
        ]
    ).lower()
    tags: list[str] = []
    for tag, cues in MECHANISM_TAG_CUES:
        if any(cue in text for cue in cues):
            tags.append(tag)
        if len(tags) >= 4:
            break
    if not tags:
        tags = ["rate_distortion_tradeoff"]
    return tags


def _normalize_causal_triples(raw_triples: Any) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for raw in _as_list(raw_triples):
        if isinstance(raw, (list, tuple)) and len(raw) >= 2:
            triple = {
                "cause": _text(raw[0]),
                "effect": _text(raw[1]),
                "relation": _text(raw[2]) if len(raw) > 2 else "leads_to",
                "evidence": "",
            }
        elif isinstance(raw, dict):
            triple = {
                "cause": _text(
                    raw.get("cause") or raw.get("from") or raw.get("src") or raw.get("source")
                ),
                "effect": _text(
                    raw.get("effect") or raw.get("to") or raw.get("dst") or raw.get("target")
                ),
                "relation": _text(raw.get("relation") or raw.get("type") or raw.get("label"))
                or "leads_to",
                "evidence": _text(raw.get("evidence") or raw.get("quote") or raw.get("note")),
            }
        else:
            continue
        if not triple["cause"] and not triple["effect"]:
            continue
        out.append(triple)
        if len(out) >= 24:
            break
    return out


def _normalize_structural(
    raw: dict[str, Any],
    data: dict[str, Any],
    sentences: list[str],
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    existing = _as_dict(data.get("structural"))
    base_solvent = _fallback_solvent(data, sentences)
    solvent_raw = _as_dict(raw.get("solvent"))
    solvent_from_llm = any(_text(solvent_raw.get(k)) for k in ("background", "purpose", "mechanism", "findings"))
    solvent = {
        key: _text(solvent_raw.get(key)) or base_solvent[key]
        for key in ("background", "purpose", "mechanism", "findings")
    }
    ladder_raw = _as_dict(raw.get("abstract_ladder"))
    ladder_fallback = _normalize_abstract_ladder(data, solvent)
    ladder = {
        tier: _text(ladder_raw.get(tier)) or ladder_fallback[tier]
        for tier in ("eli12", "first_principles", "practitioner", "critic")
    }
    mechanism_summary = _text(
        raw.get("mechanism_summary")
        or raw.get("mechanism")
        or raw.get("functional_summary")
    )
    triples = _normalize_causal_triples(raw.get("causal_triples"))
    if not triples and existing.get("causal_triples"):
        triples = _normalize_causal_triples(existing.get("causal_triples"))
    if not mechanism_summary:
        if triples:
            mechanism_summary = " ".join(
                f"{t['cause']} {t['relation'].replace('_', ' ')} {t['effect']}."
                for t in triples[:2]
                if t.get("cause") and t.get("effect")
            )
        if not mechanism_summary:
            mechanism_summary = (
                f"{solvent['purpose']} {solvent['mechanism']}".strip()
                or (sentences[0] if sentences else _text(_as_dict(data.get("metadata")).get("title")))
            )
    mechanism_tags = _str_list(raw.get("mechanism_tags"))
    if not mechanism_tags:
        mechanism_tags = _fallback_mechanism_tags(data)
    state_variables = _str_list(raw.get("state_variables"))
    if not state_variables:
        symbols = [
            _text(s.get("symbol"))
            for s in _as_list(data.get("symbols"))
            if isinstance(s, dict) and _text(s.get("symbol"))
        ]
        state_variables = symbols[:8] or [
            _text(p.get("name"))
            for p in _as_list(existing.get("prerequisites"))
            if isinstance(p, dict) and _text(p.get("name"))
        ][:6]
        if not state_variables:
            state_variables = _derive_fallback_concepts(data, [], 3)
    causal_dynamics = _text(raw.get("causal_dynamics") or raw.get("dynamics"))
    if not causal_dynamics:
        if triples:
            causal_dynamics = " -> ".join(
                f"{t['cause']} {t['relation']} {t['effect']}"
                for t in triples[:4]
                if t.get("cause") and t.get("effect")
            )
        else:
            causal_dynamics = mechanism_summary[:400]
    failure_modes = _str_list(raw.get("failure_modes"))
    if not failure_modes:
        cue = re.compile(
            r"\b(limit(?:ation)?s?|fail(?:s|ed|ure)?|fragile|caveat|weakness|"
            r"only when|does not|cannot|assum(?:e|es|ption)|however)\b",
            re.IGNORECASE,
        )
        for sentence in sentences:
            if cue.search(sentence):
                failure_modes.append(sentence[:260])
            if len(failure_modes) >= 4:
                break
        if not failure_modes and sentences:
            failure_modes = [
                f"The mechanism relies on the paper's stated setup; outside it the reported effect may not hold."
            ]
    domain_tags = _str_list(raw.get("domain_tags"))
    if not domain_tags:
        meta = _as_dict(data.get("metadata"))
        domain_tags = _str_list(meta.get("categories"))[:4]
        if not domain_tags:
            title = _text(meta.get("title"))
            words = [
                w.capitalize()
                for w in re.findall(r"[A-Za-z]{4,}", title)
                if w.lower() not in STOPWORDS
            ][:3]
            domain_tags = words or ["research"]
    taboo = _str_list(
        raw.get("taboo_terms_avoided")
        or existing.get("taboo_terms_avoided")
    )
    if taboo and mechanism_summary:
        for term in taboo:
            if len(term) >= 3 and re.search(
                rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])",
                mechanism_summary,
                flags=re.IGNORECASE,
            ):
                if warnings is not None:
                    warnings.append(
                        f"mechanism_summary contains taboo term {term!r}; prose left intact"
                    )
    raw_prereqs = _as_list(raw.get("prerequisites"))
    if not raw_prereqs and _as_list(existing.get("prerequisites")):
        raw_prereqs = _as_list(existing.get("prerequisites"))
    prerequisites = _normalize_prerequisites(raw_prereqs, data)
    structural = dict(existing)
    structural.update(
        {
            "solvent": solvent,
            "solvent_source": "llm" if solvent_from_llm else "fallback",
            "abstract_ladder": ladder,
            "mechanism_summary": mechanism_summary[:900],
            "mechanism_tags": mechanism_tags[:8],
            "causal_triples": triples[:24],
            "state_variables": state_variables[:16],
            "causal_dynamics": causal_dynamics[:800],
            "failure_modes": failure_modes[:8],
            "domain_tags": domain_tags[:10],
            "prerequisites": prerequisites,
            "taboo_terms_avoided": taboo[:20],
        }
    )
    return structural


def _normalize_abstract_ladder(
    data: dict[str, Any], solvent: dict[str, str]
) -> dict[str, str]:
    meta = _as_dict(data.get("metadata"))
    abstract = _text(meta.get("abstract"))
    sentences = _split_sentences(abstract)
    eli12 = (sentences[0] if sentences else solvent.get("background") or solvent.get("purpose") or "")[:320]
    first_principles = (
        f"{solvent.get('purpose', '')} It works by: {solvent.get('mechanism', '')}".strip()
    )[:480]
    practitioner = (
        f"Mechanism: {solvent.get('mechanism', '')} Findings: {solvent.get('findings', '')}"
    ).strip()[:480]
    critic = (
        (sentences[-1] if sentences else solvent.get("findings") or "")
        + " Critique the scope conditions and assumptions behind these reported findings."
    ).strip()[:480]
    return {
        "eli12": eli12 or "See the paper abstract for the high-level idea.",
        "first_principles": first_principles or eli12,
        "practitioner": practitioner or eli12,
        "critic": critic or eli12,
    }


async def _enrich_structural(
    data: dict[str, Any],
    llm: PaperLLM,
    paths: PaperPaths,
    paper_id: str,
    corpus: str,
    warnings: list[str],
    semaphore: asyncio.Semaphore | None = None,
) -> None:
    title = _text(_as_dict(data.get("metadata")).get("title"))
    sentences = _paper_sentences(data)
    raw = await _cached_call(
        llm,
        _structural_prompt(corpus, title),
        system=GROUNDING_SYSTEM,
        images=None,
        paths=paths,
        paper_id=paper_id,
        cache_tag=PROMPT_VERSIONS["structural"],
        warnings=warnings,
        label="structural abstraction",
        semaphore=semaphore,
        max_tokens=6144,
    )
    data["structural"] = _normalize_structural(
        raw if isinstance(raw, dict) else {}, data, sentences, warnings=warnings
    )


# ── Layer 1 rhetorical units + cited claims ──────────────────────────


def _rhetorical_prompt(corpus: str) -> str:
    allowed = "|".join(sorted(VALID_RHETORICAL_TYPES))
    return (
        "Extract Layer-1 rhetorical/discourse units and numeric cited claims from "
        "the research paper below. Return JSON only:\n"
        "{\n"
        '  "rhetorical_units":[{"type":"' + allowed + '",'
        '"text":"concise normalized statement (max 180 chars)",'
        '"quote":"EXACT verbatim substring from PAPER TEXT (8-35 words, no ellipses)",'
        '"scope_conditions":["specific regime, dataset, assumption or condition (1-2 items)"]}],\n'
        '  "cited_claims":[{"text":"claim with a number/comparison (max 160 chars)",'
        '"quote":"verbatim source sentence",'
        '"value":"numeric value/comparison as stated",'
        '"numbers":["..."],"source":"section/table/figure reference"}]\n'
        "}\n"
        "Concise budget: 8-12 rhetorical units (cover the important claim, evidence, "
        "hypothesis, method, assumption, limitation, ablation, baseline, caveat), "
        "3-6 cited_claims, each scope_conditions item <= 100 chars. Whole JSON under "
        "~2200 tokens.\n"
        "Rules:\n"
        "- The quote MUST be a literal verbatim substring of the PAPER TEXT below; "
        "if you cannot copy an exact quote, omit that unit. Never paraphrase inside quote.\n"
        "- Only state numbers that literally appear in the paper text below.\n"
        "- scope_conditions must be concrete (dataset/regime/assumption), not generic.\n\n"
        f"PAPER TEXT:\n{corpus}"
    )


def _fallback_rhetorical_units(data: dict[str, Any]) -> list[dict[str, Any]]:
    sentences = _paper_sentences(data)
    if not sentences:
        meta = _as_dict(data.get("metadata"))
        abstract = _text(meta.get("abstract"))
        if abstract:
            sentences = _split_sentences(abstract)
    title = _text(_as_dict(data.get("metadata")).get("title"))
    scope = (
        f"Within the paper's reported setting ({title[:80]})."
        if title
        else "Within the paper's reported experimental setting."
    )
    patterns = {
        "method": re.compile(r"\b(we (?:propose|present|introduce|use|train|develop)|method|approach|algorithm)\b", re.IGNORECASE),
        "evidence": re.compile(r"\b(\d+(?:\.\d+)?%|\d+\.\d+|improves?|outperforms?|achiev|results? show|accuracy)\b", re.IGNORECASE),
        "hypothesis": re.compile(r"\b(we hypothes|hypothes|conjectur|suggest that)\b", re.IGNORECASE),
        "limitation": re.compile(r"\b(limitation|fails?|cannot|only when|caveat)\b", re.IGNORECASE),
        "claim": re.compile(r"\b(we show|demonstrat|find|reveal|establish|argue)\b", re.IGNORECASE),
    }
    units: list[dict[str, Any]] = []
    used_types: set[str] = set()
    seen_quotes: set[str] = set()
    for sentence in sentences[:80]:
        if len(sentence) < 20 or len(sentence) > 700:
            continue
        quote = sentence.strip()
        if quote.lower() in seen_quotes:
            continue
        chosen = "claim"
        for kind in ("evidence", "method", "hypothesis", "limitation", "claim"):
            if kind in used_types and kind != "claim":
                continue
            if patterns[kind].search(sentence):
                chosen = kind
                break
        if chosen in used_types and len(units) >= 2:
            continue
        if len(units) >= 6:
            break
        seen_quotes.add(quote.lower())
        used_types.add(chosen)
        units.append(
            {
                "type": chosen,
                "text": quote[:280],
                "quote": quote,
                "scope_conditions": [scope],
            }
        )
    return units


def _grounded_quote(quote: str, haystack: str) -> bool:
    if not quote:
        return False
    needle = _WS_RE.sub(" ", quote).strip().lower()
    if len(needle) < 8:
        return needle in haystack
    if needle in haystack:
        return True
    needle_core = _WS_RE.sub(
        " ", re.sub(r"[^a-z0-9 ]+", " ", needle)
    ).strip()
    hay_core = _WS_RE.sub(" ", re.sub(r"[^a-z0-9 ]+", " ", haystack)).strip()
    return bool(needle_core) and needle_core in hay_core


def _collect_vlm_extracted_numbers(
    data: dict[str, Any], base_layer0_numbers: set[str]
) -> set[str]:
    """Collect numbers extracted by VLM from PDF-only tables and figure series,
    separately tagged from Layer-0 source numbers.
    """
    vlm_numbers: set[str] = set()
    for table in _as_list(data.get("tables")):
        if not isinstance(table, dict):
            continue
        if _is_authoritative_native_table(table):
            continue
        tbl_nums: set[str] = set()
        html = str(table.get("html") or "")
        if html:
            tbl_nums |= numeric_tokens(strip_html(html))
        if table.get("units"):
            tbl_nums |= numeric_tokens(_text(table.get("units")))
        for note in _as_list(table.get("footnotes")):
            tbl_nums |= numeric_tokens(note)
        extra = sorted(tbl_nums - base_layer0_numbers)
        if extra:
            table["vlm_numbers"] = extra[:200]
            vlm_numbers |= set(extra)
    for fig in _as_list(data.get("figures")):
        if not isinstance(fig, dict):
            continue
        fig_nums: set[str] = set()
        analysis = _as_dict(fig.get("analysis"))
        for series in _as_list(analysis.get("series")):
            if not isinstance(series, dict):
                continue
            for key in ("x", "y", "error_bars"):
                for val in _as_list(series.get(key)):
                    fig_nums |= numeric_tokens(val)
        extra = sorted(fig_nums - base_layer0_numbers)
        if extra:
            fig["vlm_numbers"] = extra[:200]
            vlm_numbers |= set(extra)
    return vlm_numbers


def _ground_cited_claims(
    data: dict[str, Any],
    layer0_numbers: set[str],
    haystack: str,
    *,
    vlm_numbers: set[str] | None = None,
) -> None:
    vlm_set = vlm_numbers or set()
    claims = [c for c in _as_list(data.get("cited_claims")) if isinstance(c, dict)]
    if not claims:
        # Derive grounded cited claims from rhetorical units containing numbers.
        generated: list[dict[str, Any]] = []
        for ru in _as_list(data.get("rhetorical_units")):
            if not isinstance(ru, dict):
                continue
            text = _text(ru.get("text"))
            quote = _text(ru.get("quote"))
            numbers = sorted(numeric_tokens(text + " " + quote))
            if len(numbers) >= 1 and text:
                generated.append(
                    {
                        "text": text[:300],
                        "quote": quote,
                        "value": ", ".join(numbers[:4]),
                        "numbers": numbers[:6],
                        "source": "rhetorical_unit",
                    }
                )
            if len(generated) >= 8:
                break
        claims = generated
    normalized: list[dict[str, Any]] = []
    seen_claims: set[tuple[str, str, str]] = set()
    for index, raw in enumerate(claims[:80]):
        if not isinstance(raw, dict):
            continue
        text = _text(raw.get("text") or raw.get("claim") or raw.get("statement"))
        quote = _text(raw.get("quote") or raw.get("evidence"))
        value = _text(raw.get("value") or raw.get("number") or raw.get("result"))
        claim_key = (text, quote, value)
        if claim_key in seen_claims:
            continue
        seen_claims.add(claim_key)
        numbers = _str_list(raw.get("numbers"))
        if not numbers:
            numbers = sorted(numeric_tokens(" ".join([value, text, quote])))
        else:
            extracted = set()
            for item in numbers:
                extracted |= numeric_tokens(item)
            numbers = sorted(extracted)
        if not text and not quote and not numbers:
            continue
        ungrounded: list[str] = []
        used_vlm = False
        for token in numbers:
            if token in layer0_numbers:
                continue
            if token in vlm_set:
                used_vlm = True
                continue
            try:
                numeric_value = float(token)
            except ValueError:
                ungrounded.append(token)
                continue
            if 1900 <= numeric_value <= 2100 and numeric_value == int(numeric_value):
                continue
            ungrounded.append(token)
        entry = {
            "id": str(raw.get("id") or f"cc_{index + 1:04d}"),
            "text": text[:400],
            "quote": quote,
            "value": value,
            "numbers": numbers[:12],
            "source": _text(raw.get("source") or raw.get("reference")),
            "numbers_grounded": not ungrounded,
            "number_source": (
                "ungrounded"
                if ungrounded
                else ("vlm_extracted" if used_vlm else "layer0")
            ),
            "ungrounded_numbers": ungrounded,
            "grounding_status": "grounded" if not ungrounded else "ungrounded",
        }
        if quote:
            entry["quote_grounded"] = _grounded_quote(quote, haystack)
        normalized.append(entry)
    data["cited_claims"] = normalized


async def _enrich_rhetorical(
    data: dict[str, Any],
    llm: PaperLLM,
    paths: PaperPaths,
    paper_id: str,
    corpus: str,
    warnings: list[str],
    semaphore: asyncio.Semaphore | None = None,
) -> None:
    raw = await _cached_call(
        llm,
        _rhetorical_prompt(corpus),
        system=GROUNDING_SYSTEM,
        images=None,
        paths=paths,
        paper_id=paper_id,
        cache_tag=PROMPT_VERSIONS["rhetorical"],
        warnings=warnings,
        label="rhetorical units",
        semaphore=semaphore,
        max_tokens=6144,
    )
    source_units = _as_list((raw or {}).get("rhetorical_units"))
    if isinstance((raw or {}).get("units"), list):
        source_units = source_units + _as_list((raw or {}).get("units"))
    haystack = _haystack_for_quotes(data)
    existing = [u for u in _as_list(data.get("rhetorical_units")) if isinstance(u, dict)]
    units: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    counter = 0
    for raw_unit in list(existing) + list(source_units):
        if not isinstance(raw_unit, dict):
            continue
        if counter >= 120:
            break
        unit_type = _text(raw_unit.get("type")).lower()
        if unit_type not in VALID_RHETORICAL_TYPES:
            unit_type = "claim"
        text = _text(
            raw_unit.get("text")
            or raw_unit.get("statement")
            or raw_unit.get("claim")
            or raw_unit.get("description")
        )
        quote = _text(
            raw_unit.get("quote")
            or raw_unit.get("evidence_quote")
            or raw_unit.get("verbatim_quote")
        )
        if not text and not quote:
            continue
        if not text:
            text = quote[:280]
        scope = _str_list(
            raw_unit.get("scope_conditions")
            or raw_unit.get("scope")
            or raw_unit.get("conditions")
        )
        if not scope:
            scope = [
                "Conditions stated in the paper's reported setup; verify applicability before transfer."
            ]
        key = (unit_type, quote.lower() if quote else text.lower())
        if key in seen:
            continue
        seen.add(key)
        counter += 1
        unit = {
            "id": str(raw_unit.get("id") or f"ru_{counter:04d}"),
            "type": unit_type,
            "text": text[:600],
            "quote": quote,
            "scope_conditions": scope[:6],
        }
        if quote:
            unit["quote_grounded"] = _grounded_quote(quote, haystack)
            unit["verification_status"] = (
                "grounded" if unit["quote_grounded"] else "ungrounded"
            )
        else:
            unit["quote_grounded"] = False
            unit["verification_status"] = "ungrounded"
        units.append(unit)
    if not units:
        for index, fallback in enumerate(_fallback_rhetorical_units(data)):
            unit = {
                "id": f"ru_{index + 1:04d}",
                "type": fallback["type"],
                "text": fallback["text"],
                "quote": fallback["quote"],
                "scope_conditions": fallback["scope_conditions"],
            }
            unit["quote_grounded"] = _grounded_quote(unit["quote"], haystack)
            unit["verification_status"] = (
                "grounded" if unit["quote_grounded"] else "ungrounded"
            )
            units.append(unit)
    data["rhetorical_units"] = units

    raw_claims = _as_list((raw or {}).get("cited_claims"))
    existing_claims = [
        c for c in _as_list(data.get("cited_claims")) if isinstance(c, dict)
    ]
    combined: list[dict[str, Any]] = []
    for raw_claim in list(existing_claims) + list(raw_claims):
        if isinstance(raw_claim, str):
            combined.append({"text": raw_claim})
        elif isinstance(raw_claim, dict):
            combined.append(raw_claim)
    data["cited_claims"] = combined


# ── public API ───────────────────────────────────────────────────────


_LLM_CONCURRENCY = 4


def _emit_progress(
    progress_cb: Callable[[float, str], None] | None,
    progress: float,
    message: str,
) -> None:
    if progress_cb is None:
        return
    try:
        progress_cb(max(0.0, min(1.0, float(progress))), str(message))
    except Exception:  # noqa: BLE001 - progress telemetry never fails ingest
        return


async def enrich_paper_ir(
    ir: dict[str, Any],
    llm: PaperLLM,
    paths: PaperPaths,
    *,
    paper_id: str,
    limits: PaperLimits | None = None,
    concurrency: int | None = None,
    progress_cb: Callable[[float, str], None] | None = None,
) -> dict[str, Any]:
    """Enrich a partial Layer-0 IR with Layers 1 and 2 (cached VLM/LLM)."""
    limits = limits or PaperLimits()
    data = copy.deepcopy(ir) if isinstance(ir, dict) else {}
    paper_id = str(paper_id or data.get("paper_id") or "")
    data["paper_id"] = paper_id

    # Ensure container shapes up front; partial/malformed inputs are tolerated.
    for key in (
        "blocks",
        "sections",
        "figures",
        "tables",
        "equations",
        "symbols",
        "equation_edges",
        "references",
        "rhetorical_units",
        "cited_claims",
        "pages",
    ):
        if not isinstance(data.get(key), list):
            data[key] = []
    for key in ("metadata", "source", "structural", "provenance"):
        if not isinstance(data.get(key), dict):
            data[key] = {}
    data["blocks"] = [b for b in data["blocks"] if isinstance(b, dict)]
    data["sections"] = [s for s in data["sections"] if isinstance(s, dict)]
    data["figures"] = [f for f in data["figures"] if isinstance(f, dict)]
    data["tables"] = [t for t in data["tables"] if isinstance(t, dict)]
    data["equations"] = [e for e in data["equations"] if isinstance(e, dict)]

    warnings: list[str] = []
    concurrency = max(1, min(8, int(concurrency or _LLM_CONCURRENCY)))
    semaphore = asyncio.Semaphore(concurrency)
    _emit_progress(progress_cb, 0.45, "Running scanned page OCR")
    await _ocr_scanned_pages(
        data, llm, paths, paper_id, limits, warnings, semaphore=semaphore
    )
    _emit_progress(progress_cb, 0.50, "Preparing section-stratified paper corpus")
    # Snapshot Layer-0 numbers and the text corpus after OCR so scanned-page
    # text participates in structural/rhetorical prompts and grounding.
    layer0_numbers = _layer0_number_corpus(data)
    corpus_limit = max(_DEFAULT_CORPUS_LIMIT, int(limits.max_text_chars_for_llm or 0))
    corpus = _paper_corpus(data, corpus_limit)

    completed_tasks = 0

    async def tracked(label: str, coro: Any) -> Any:
        nonlocal completed_tasks
        try:
            return await coro
        finally:
            completed_tasks += 1
            step_progress = 0.52 + (0.28 * completed_tasks / 5.0)
            _emit_progress(progress_cb, step_progress, label)

    # Figure/table visual passes, equation refinement+glossary, structural
    # abstraction and rhetorical extraction are independent: run them together
    # behind one shared concurrency semaphore so wall-clock time stays bounded
    # while the provider never sees an unbounded burst.
    await asyncio.gather(
        tracked(
            "Analyzed figures",
            _analyze_figures(
                data, llm, paths, paper_id, limits, warnings, semaphore=semaphore
            ),
        ),
        tracked(
            "Analyzed tables",
            _analyze_tables(
                data, llm, paths, paper_id, limits, warnings, semaphore=semaphore
            ),
        ),
        tracked(
            "Refined equations and symbol glossary",
            _enrich_equations(
                data, llm, paths, paper_id, limits, corpus, warnings, semaphore=semaphore
            ),
        ),
        tracked(
            "Extracted structural abstraction",
            _enrich_structural(
                data, llm, paths, paper_id, corpus, warnings, semaphore=semaphore
            ),
        ),
        tracked(
            "Extracted rhetorical units",
            _enrich_rhetorical(
                data, llm, paths, paper_id, corpus, warnings, semaphore=semaphore
            ),
        ),
    )

    _emit_progress(progress_cb, 0.82, "Grounding cited claims and verifying equations")
    vlm_numbers = _collect_vlm_extracted_numbers(data, layer0_numbers)
    if vlm_numbers:
        data["vlm_extracted_numbers"] = sorted(vlm_numbers)
    haystack = _haystack_for_quotes(data)
    _ground_cited_claims(data, layer0_numbers, haystack, vlm_numbers=vlm_numbers)

    report = verify_ir_equations(data)
    provenance = _as_dict(data.get("provenance"))
    provenance["model"] = str(getattr(llm, "model", "") or "")
    provenance["vision_model"] = str(getattr(llm, "vision_model", "") or "")
    provenance["prompt_hashes"] = {
        key: PROMPT_VERSIONS[key]
        for key in (
            "page_ocr",
            "figure_plot",
            "figure_diagram",
            "figure_table",
            "equations",
            "structural",
            "rhetorical",
        )
    }
    provenance["equation_report"] = report
    prov_warnings = _str_list(provenance.get("warnings"))
    for warning in warnings:
        if warning not in prov_warnings:
            prov_warnings.append(warning)
    provenance["warnings"] = prov_warnings
    data["provenance"] = provenance

    source = _as_dict(data.get("source"))
    source_warnings = _str_list(source.get("warnings"))
    for warning in warnings:
        if warning not in source_warnings:
            source_warnings.append(warning)
    source["warnings"] = source_warnings
    data["source"] = source
    _emit_progress(progress_cb, 0.84, "Enriched paper IR ready")
    return data


__all__ = ["enrich_paper_ir"]
