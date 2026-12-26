"""Canonical 4-layer Paper IR helpers, normalization and grounding checks.

Layer 0 (raw facts: blocks, figures, tables, equations, references) and
Layer 1 (rhetorical units) are immutable per source hash + parser version.
Layer 2 (structural abstractions: SOLVENT, abstraction ladder, taboo-free
mechanism fingerprint, prerequisite concept DAG) is recomputable. Layer 3
(personal overlay) is append-only and never stored inside the public IR.
"""

from __future__ import annotations

import copy
import hashlib
import math
import re
import secrets
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

SCHEMA_VERSION = 1
MAX_BLOCKS = 2000

_NUM_RE = re.compile(
    r"(?<![A-Za-z0-9_:])[-+]?\d[\d,]*(?:\.\d+)?(?:[eE][-+]?\d+)?%?(?![A-Za-z0-9_])"
)
_WORD_RE = re.compile(r"[^a-z0-9]+")
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def new_id(prefix: str, length: int = 12) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    return f"{prefix}_{stamp}_{secrets.token_hex(max(2, length // 2))[:length]}"


def normalize_ws(text: Any) -> str:
    return _WS_RE.sub(" ", str(text or "")).strip()


def strip_html(text: Any) -> str:
    return normalize_ws(_TAG_RE.sub(" ", str(text or "")))


def slugify(text: Any, *, max_len: int = 64) -> str:
    cleaned = _WORD_RE.sub("-", str(text or "").lower()).strip("-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("-")
    return cleaned or "item"


def concept_id(label: Any) -> str:
    raw = str(label or "").strip()
    if raw.startswith("concept:"):
        return "concept:" + slugify(raw.split(":", 1)[1])
    return f"concept:{slugify(raw)}"


def paper_node_id(paper_id: str) -> str:
    return f"paper:{paper_id}"


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _str_list(value: Any) -> list[str]:
    out: list[str] = []
    for item in _as_list(value):
        text = normalize_ws(item)
        if text and text not in out:
            out.append(text)
    return out


def empty_ir(paper_id: str, user_id: str = "") -> dict[str, Any]:
    """Return a fully-shaped empty IR skeleton."""
    return {
        "schema_version": SCHEMA_VERSION,
        "paper_id": paper_id,
        "user_id": user_id,
        "metadata": {
            "title": "",
            "authors": [],
            "abstract": "",
            "year": "",
            "venue": "",
            "doi": "",
            "arxiv_id": "",
            "pdf_sha256": "",
            "source_kind": "",
            "source_ref": "",
            "language": "en",
            "categories": [],
        },
        "source": {
            "kind": "",
            "parser": "",
            "page_count": 0,
            "scanned_pages": [],
            "quality_tier": "born_digital",
            "warnings": [],
        },
        "pages": [],
        "sections": [],
        "blocks": [],
        "figures": [],
        "tables": [],
        "equations": [],
        "symbols": [],
        "equation_edges": [],
        "references": [],
        "rhetorical_units": [],
        "cited_claims": [],
        "structural": {
            "solvent": {
                "background": "",
                "purpose": "",
                "mechanism": "",
                "findings": "",
            },
            "abstract_ladder": {
                "eli12": "",
                "first_principles": "",
                "practitioner": "",
                "critic": "",
            },
            "mechanism_summary": "",
            "mechanism_tags": [],
            "causal_triples": [],
            "state_variables": [],
            "causal_dynamics": "",
            "failure_modes": [],
            "domain_tags": [],
            "prerequisites": [],
            "taboo_terms_avoided": [],
        },
        "provenance": {
            "parser_version": "papers-v1",
            "created_at": utc_now(),
            "model": "",
            "vision_model": "",
            "prompt_hashes": {},
            "warnings": [],
        },
    }


def _grounded(quote: str, haystack: str) -> bool:
    if not quote:
        return False
    needle = normalize_ws(quote).lower()
    if len(needle) < 8:
        return needle in haystack
    if needle in haystack:
        return True
    # Tolerate ellipsis / punctuation trim around a long verbatim quote.
    needle_core = re.sub(r"[^a-z0-9 ]+", " ", needle)
    needle_core = normalize_ws(needle_core)
    hay_core = re.sub(r"[^a-z0-9 ]+", " ", haystack)
    hay_core = normalize_ws(hay_core)
    return bool(needle_core) and needle_core in hay_core


_PLACEHOLDER_REPLACEMENTS = (
    (re.compile(r"\bthe\s+the\b", re.IGNORECASE), "the"),
    (re.compile(r"\ba\s+a\b", re.IGNORECASE), "a"),
    (re.compile(r"\ba\s+the\b", re.IGNORECASE), "the"),
    (
        re.compile(
            r"\brelevant\s+component\w*\s+"
            r"(?!(?:and|or|but|if|that|which|who|when|where|while|"
            r"is|are|was|were|be|been|has|have|had|can|could|may|might|"
            r"will|would|shall|should|to|of|in|for|with|on|at|by|from|as|"
            r"into|onto|over|under)\b)(?=[A-Za-z])",
            re.IGNORECASE,
        ),
        "",
    ),
)


def clean_placeholder_wording(value: Any) -> str:
    """Clean duplicate articles and modifier-only filler phrases without garbling nouns."""
    text = normalize_ws(value)
    if not text:
        return ""
    for _ in range(3):
        before = text
        for pattern, replacement in _PLACEHOLDER_REPLACEMENTS:
            text = pattern.sub(replacement, text)
        text = re.sub(r"\s+", " ", text).strip()
        if text == before:
            break
    return text


_LATEX_NOISE_TERMS = frozenset(
    {
        "mathrm", "mathbf", "mathit", "mathcal", "mathbb", "operatorname",
        "frac", "dfrac", "tfrac", "sqrt", "text", "textrm", "textit", "textbf",
        "displaystyle", "textstyle", "scriptstyle", "left", "right", "big",
        "Big", "bigg", "Bigg", "begin", "end", "sum", "prod", "int", "quad",
        "qquad", "cdot", "times", "leq", "geq", "neq", "approx", "sim", "to",
        "rightarrow", "leftarrow", "in", "notin", "subset", "subseteq", "cup",
        "cap", "forall", "exists", "partial", "nabla", "infty", "ldots", "dots",
        "cdots", "hat", "bar", "tilde", "vec", "overline", "underline", "over",
        "underscore", "limits", "nolimits", "label", "tag", "nonumber",
        "where", "and", "for", "the", "with", "from", "that", "this", "are", "is",
        "if", "then", "else", "otherwise", "such", "when", "each", "all",
        "softmax", "attention", "multihead", "concat", "ffn", "sin", "cos",
        "tan", "cot", "sec", "csc", "log", "ln", "exp", "min", "max", "arg",
        "argmax", "argmin", "relu", "gelu", "tanh", "sigmoid", "model", "d",
        "head", "norm", "layer",
    }
)
_CMD_WORD_RE = re.compile(
    r"(?<![_^])\\(?:mathrm|operatorname|text|textrm|textbf|textit|mbox)\s*\{([^{}]*)\}"
)
_SUBSUP_TEXT_RE = re.compile(
    r"([_^]\s*\{?\s*)\\(?:mathrm|operatorname|text|textrm|textbf|textit|mbox)\s*\{([^{}]*)\}"
)
_BRACE_SUBSUP_RE = re.compile(r"([_^])\{([A-Za-z0-9_]+)\}")
_SUB_BEFORE_SUP_RE = re.compile(r"([A-Za-z]+)_([A-Za-z0-9]+)\^([A-Za-z0-9]+)")


def _normalize_symbol_token(raw: str) -> str:
    """Canonicalize a math symbol so ``W^{Q}_{i}`` and ``W_i^Q`` match."""
    token = str(raw or "").strip().strip(".,;:()[]")
    token = token.replace("\\_", "_")
    for _ in range(3):
        updated = _SUBSUP_TEXT_RE.sub(r"\1\2", token)
        updated = re.sub(
            r"\\(?:mathrm|operatorname|text|textrm|textbf|textit|mathbf|mathit|mathcal|mathbb)\s*\{([^{}]*)\}",
            r"\1",
            updated,
        )
        if updated == token:
            break
        token = updated
    token = re.sub(r"\s+", "", token)
    token = _BRACE_SUBSUP_RE.sub(r"\1\2", token)
    token = _SUB_BEFORE_SUP_RE.sub(r"\1^\3_\2", token)
    return token


_GREEK_COMMANDS = frozenset(
    {
        "alpha", "beta", "gamma", "delta", "epsilon", "varepsilon", "zeta",
        "eta", "theta", "vartheta", "iota", "kappa", "lambda", "mu", "nu",
        "xi", "pi", "rho", "sigma", "tau", "upsilon", "phi", "varphi", "chi",
        "psi", "omega", "Gamma", "Delta", "Theta", "Lambda", "Xi", "Pi",
        "Sigma", "Phi", "Psi", "Omega",
    }
)


def _strip_command_words_for_terms(raw_latex: str) -> str:
    """Remove command-word wrappers (e.g. ``\\mathrm{softmax}``) while keeping
    subscripted text (``d_{\\text{model}}``), structured symbols (``\\mathrm{head_{i}}``),
    and Greek math variables (``\\alpha``, ``\\beta``).
    """
    text = str(raw_latex or "").replace("\\_", "_")
    # First unwrap \text/\mathrm inside subscripts or superscripts: d_{\text{model}} -> d_{model}.
    for _ in range(4):
        updated = _SUBSUP_TEXT_RE.sub(r"\1\2", text)
        if updated == text:
            break
        text = updated

    def _replace_cmd(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if "_" in inner or "^" in inner:
            return f" {inner} "
        return " "

    # Repeat to catch nested wrappers after inner braces are unwrapped.
    for _ in range(4):
        updated = _CMD_WORD_RE.sub(_replace_cmd, text)
        if updated == text:
            break
        text = updated
    # Unwrap \mathcal{L}, \mathbf{W}, etc. to their symbol letter(s).
    text = re.sub(
        r"\\(?:mathcal|mathbf|mathit|mathbb)\s*\{([^{}]*)\}",
        r" \1 ",
        text,
    )
    # Keep Greek math commands (e.g. \alpha -> alpha); drop layout/operator commands.
    text = re.sub(
        r"\\([A-Za-z]+)",
        lambda m: f" {m.group(1)} " if m.group(1) in _GREEK_COMMANDS else " ",
        text,
    )
    # Normalize braces around simple sub/superscripts without touching PE_{(pos,2i)}.
    text = _BRACE_SUBSUP_RE.sub(r"\1\2", text)
    text = _SUB_BEFORE_SUP_RE.sub(r"\1^\3_\2", text)
    return text


def _symbol_in_formula(sym_canon: str, formula: str) -> bool:
    """Return True if exact normalized symbol ``sym_canon`` occurs in ``formula``."""
    if not sym_canon or not formula:
        return False
    pattern = re.escape(sym_canon)
    if sym_canon[0].isupper() and ("_" in sym_canon or "^" in sym_canon):
        # Allow algebraic concatenation such as QW^Q_i or xW_1, but not inside another identifier suffix.
        left = r"(?<![_^0-9])"
    else:
        left = r"(?<![A-Za-z0-9_^])"
    # Disallow matching a shorter prefix of another symbol like d_k inside d_k2,
    # while permitting PE inside PE_(pos,2i) where '_' precedes '('.
    if "_" in sym_canon or "^" in sym_canon:
        right = r"(?![A-Za-z0-9_^])"
    else:
        right = r"(?![A-Za-z0-9^])(?!_[A-Za-z0-9])"
    return bool(re.search(left + pattern + right, formula))


def _clean_equation_terms(
    raw_latex: str,
    existing: list[str],
    symbols: list[dict[str, Any]],
) -> list[str]:
    raw = str(raw_latex or "")
    stripped = _strip_command_words_for_terms(raw)
    stripped_clean = stripped.replace("{", " ").replace("}", " ").replace("\\", " ")
    # Also keep a compact-sub/sup version of the formula with braces stripped around
    # multi-part scripts like W^{Q}_{i} -> W^Q_i so exact token matching works reliably.
    formula_norm = re.sub(r"\\_", "_", stripped)
    formula_norm = formula_norm.replace("{", "").replace("}", "").replace("\\", " ")
    formula_norm = _SUB_BEFORE_SUP_RE.sub(r"\1^\3_\2", formula_norm)
    terms: list[str] = []
    matched_spans: list[tuple[int, int]] = []

    def add(value: Any) -> bool:
        token = str(value or "").strip().strip(".,;:()[]")
        if not token or len(token) > 24:
            return False
        if token.endswith(("_", "^")):
            return False
        key = token.lower()
        if key in _LATEX_NOISE_TERMS:
            return False
        if len(token) == 1 and key == "g":
            return False
        if token not in terms:
            terms.append(token)
            return True
        return False

    # Match paper glossary symbols by exact normalized token (never base fallback).
    for sym in symbols:
        symbol = str(sym.get("symbol") or "").strip()
        if not symbol or symbol.endswith(("_", "^")):
            continue
        sym_canon = _normalize_symbol_token(symbol)
        if not sym_canon or sym_canon.lower() in _LATEX_NOISE_TERMS:
            continue
        if _symbol_in_formula(sym_canon, formula_norm):
            add(symbol)
            # Record spans of composite symbols so sub-pieces (e.g. d, model) aren't re-added.
            if "_" in sym_canon or "^" in sym_canon:
                for m in re.finditer(re.escape(sym_canon), stripped_clean):
                    matched_spans.append((m.start(), m.end()))

    def _inside_matched_span(start: int, end: int) -> bool:
        return any(s <= start and end <= e for s, e in matched_spans)

    # Free symbol-like tokens from the command-stripped LaTeX.
    for match in re.finditer(
        r"[A-Za-z][A-Za-z0-9]*(?:\^[A-Za-z0-9]+)?(?:_[A-Za-z0-9]+)?",
        stripped_clean,
    ):
        if _inside_matched_span(match.start(), match.end()):
            continue
        add(match.group(0))

    # Only carry forward existing terms that still occur in the formula when raw_latex exists.
    for item in existing:
        if not raw.strip():
            add(item)
            continue
        item_canon = _normalize_symbol_token(item)
        if item_canon and _symbol_in_formula(item_canon, formula_norm):
            add(item)
    return terms[:12]


_LIGATURES = {
    "\ufb00": "ff",
    "\ufb01": "fi",
    "\ufb02": "fl",
    "\ufb03": "ffi",
    "\ufb04": "ffl",
    "\ufb05": "st",
    "\ufb06": "st",
}
_REF_LABEL_PREFIX_RE = re.compile(r"^\s*\[(\d+)\]\s*")
_REF_LABEL_PREFIXES_RE = re.compile(r"^(?:\[\d+\]\s*)+")
_REF_BRACKET_LABEL_RE = re.compile(r"^\[(\d+)\]$")


def _normalize_references(raw_refs: Any) -> list[dict[str, Any]]:
    """Repair common reference extraction damage while preserving metadata."""
    items: list[dict[str, Any]] = []
    for index, raw in enumerate(_as_list(raw_refs)):
        if not isinstance(raw, dict):
            continue
        ref = copy.deepcopy(raw)
        ref["id"] = str(ref.get("id") or f"ref_{index + 1}")
        raw_text = normalize_ws(ref.get("raw") or ref.get("text") or "")
        for ligature, replacement in _LIGATURES.items():
            raw_text = raw_text.replace(ligature, replacement)
        label = normalize_ws(ref.get("label") or "")
        leading = _REF_LABEL_PREFIX_RE.match(raw_text)
        has_leading = leading is not None
        if has_leading:
            prefix_label = f"[{leading.group(1)}]"
            if not label:
                label = prefix_label
            raw_text = _REF_LABEL_PREFIXES_RE.sub("", raw_text).strip()
        ref["label"] = label
        ref["raw"] = raw_text
        ref["_has_leading_label"] = has_leading
        items.append(ref)

    label_counts: dict[str, int] = {}
    for item in items:
        lbl = normalize_ws(item.get("label") or "")
        if lbl:
            label_counts[lbl] = label_counts.get(lbl, 0) + 1

    merged: list[dict[str, Any]] = []
    for ref in items:
        if merged and not ref.get("_has_leading_label"):
            prev = merged[-1]
            prev_raw = str(prev.get("raw") or "")
            cur_raw = str(ref.get("raw") or "")
            label = normalize_ws(ref.get("label") or "")
            first_alpha = next((ch for ch in cur_raw if ch.isalpha()), "")
            fragment_lower = bool(first_alpha and first_alpha.islower())
            prev_ends_truncation = prev_raw.rstrip().endswith(("-", "–", "—"))
            label_duplicate = bool(label and label_counts.get(label, 0) > 1)
            missing_label = not label
            is_continuation = bool(
                cur_raw
                and prev_raw
                and (
                    prev_ends_truncation
                    or ((label_duplicate or missing_label) and fragment_lower)
                )
            )
            if is_continuation:
                p = prev_raw.rstrip()
                c = cur_raw.strip()
                if p.endswith("-") and c and (c[0].islower() or c[0].isdigit()):
                    prev["raw"] = normalize_ws(p[:-1] + c)
                elif p.endswith(("-", "–", "—")):
                    prev["raw"] = normalize_ws(p[:-1] + " " + c)
                else:
                    prev["raw"] = normalize_ws(p + " " + c)
                continue
        merged.append(ref)
    for ref in merged:
        ref.pop("_has_leading_label", None)

    max_num = 0
    for ref in merged:
        match = _REF_BRACKET_LABEL_RE.match(str(ref.get("label") or ""))
        if match:
            max_num = max(max_num, int(match.group(1)))

    out: list[dict[str, Any]] = []
    seen_labels: set[str] = set()
    seen_ids: set[str] = set()
    for index, ref in enumerate(merged):
        label = normalize_ws(ref.get("label") or "")
        if not label:
            candidate = len(out) + 1
            while f"[{candidate}]" in seen_labels:
                candidate += 1
            label = f"[{candidate}]"
        if label in seen_labels:
            existing = next(
                (x for x in out if x.get("label") == label and x.get("raw") == ref.get("raw")),
                None,
            )
            if existing is not None:
                continue
            match = _REF_BRACKET_LABEL_RE.match(label)
            if match:
                candidate = max_num + 1
                while f"[{candidate}]" in seen_labels:
                    candidate += 1
                max_num = candidate
                label = f"[{candidate}]"
            else:
                suffix = 2
                base = label
                while f"{base} ({suffix})" in seen_labels:
                    suffix += 1
                label = f"{base} ({suffix})"
        seen_labels.add(label)
        ref["label"] = label
        if _REF_BRACKET_LABEL_RE.match(label):
            ref["raw"] = _REF_LABEL_PREFIXES_RE.sub("", str(ref.get("raw") or "")).strip()
        rid = str(ref.get("id") or f"ref_{index + 1}")
        if rid in seen_ids:
            rid = f"{rid}_{index + 1}"
        seen_ids.add(rid)
        ref["id"] = rid
        out.append(ref)
    return out


def normalize_ir(ir: dict[str, Any]) -> dict[str, Any]:
    """Fill defaults, assign stable ids, and verify quote/numeric anchors."""
    base = empty_ir(str(ir.get("paper_id") or ""), str(ir.get("user_id") or ""))
    data = copy.deepcopy(ir or {})

    def merged(section: str) -> dict[str, Any]:
        out = dict(base[section])
        out.update(_as_dict(data.get(section)))
        return out

    data["schema_version"] = SCHEMA_VERSION
    data["paper_id"] = str(data.get("paper_id") or base["paper_id"])
    data["user_id"] = str(data.get("user_id") or "")
    data["metadata"] = merged("metadata")
    data["metadata"]["authors"] = _str_list(data["metadata"].get("authors"))
    data["metadata"]["categories"] = _str_list(data["metadata"].get("categories"))
    for key in (
        "title",
        "abstract",
        "year",
        "venue",
        "doi",
        "arxiv_id",
        "pdf_sha256",
        "source_kind",
        "source_ref",
        "language",
    ):
        value = data["metadata"].get(key)
        data["metadata"][key] = (
            str(value) if value not in (None, "") else base["metadata"].get(key, "")
        )

    source = merged("source")
    source["warnings"] = _str_list(source.get("warnings"))
    scanned = []
    for item in _as_list(source.get("scanned_pages")):
        try:
            scanned.append(int(item))
        except (TypeError, ValueError):
            continue
    source["scanned_pages"] = sorted(set(scanned))
    if source.get("quality_tier") not in (
        "born_digital",
        "hybrid",
        "degraded_scan",
        "scanned",
    ):
        source["quality_tier"] = "born_digital" if not scanned else "hybrid"
    try:
        source["page_count"] = int(source.get("page_count") or 0)
    except (TypeError, ValueError):
        source["page_count"] = 0
    data["source"] = source

    data["pages"] = [p for p in _as_list(data.get("pages")) if isinstance(p, dict)]

    # Blocks: deterministic ids and text fields.
    blocks: list[dict[str, Any]] = []
    seen_block_ids: set[str] = set()
    for index, raw in enumerate(_as_list(data.get("blocks"))):
        if not isinstance(raw, dict):
            continue
        block = dict(raw)
        block_id = str(block.get("id") or f"blk_{index + 1:04d}")
        if block_id in seen_block_ids:
            block_id = f"{block_id}_{index + 1}"
        seen_block_ids.add(block_id)
        block["id"] = block_id
        block["type"] = str(block.get("type") or "paragraph")
        block["text"] = str(block.get("text") or "")
        try:
            block["page"] = int(block.get("page") or 1)
        except (TypeError, ValueError):
            block["page"] = 1
        if "bbox" in block and block["bbox"] is not None:
            block["bbox"] = _clean_bbox(block.get("bbox"))
        blocks.append(block)
    if len(blocks) > MAX_BLOCKS:
        source["warnings"].append(
            f"truncated blocks from {len(blocks)} to {MAX_BLOCKS}"
        )
        blocks = blocks[:MAX_BLOCKS]
    data["blocks"] = blocks

    # Sections.
    sections: list[dict[str, Any]] = []
    seen_section_ids: set[str] = set()
    for index, raw in enumerate(_as_list(data.get("sections"))):
        if not isinstance(raw, dict):
            continue
        sec = dict(raw)
        sec_id = str(sec.get("id") or f"sec_{index + 1:03d}")
        if sec_id in seen_section_ids:
            sec_id = f"{sec_id}_{index + 1}"
        seen_section_ids.add(sec_id)
        sec["id"] = sec_id
        sec["title"] = normalize_ws(sec.get("title") or f"Section {index + 1}")
        try:
            sec["level"] = int(sec.get("level") or 1)
        except (TypeError, ValueError):
            sec["level"] = 1
        sec["blocks"] = [str(x) for x in _as_list(sec.get("blocks")) if str(x) in seen_block_ids]
        sections.append(sec)
    if not sections:
        sections = [
            {
                "id": "sec_001",
                "title": "Paper",
                "level": 1,
                "page": 1,
                "blocks": [b["id"] for b in blocks],
            }
        ]
    data["sections"] = sections
    for sec in sections:
        for bid in sec["blocks"]:
            for b in blocks:
                if b["id"] == bid and not b.get("section_id"):
                    b["section_id"] = sec["id"]

    # Figures.
    figures: list[dict[str, Any]] = []
    seen_stable_ids: set[str] = set()
    for index, raw in enumerate(_as_list(data.get("figures"))):
        if not isinstance(raw, dict):
            continue
        fig = dict(raw)
        base_fig_id = str(fig.get("id") or f"fig_{index + 1}")
        fig_id = base_fig_id
        suffix = 2
        while fig_id in seen_stable_ids:
            fig_id = f"{base_fig_id}_{suffix}"
            suffix += 1
        seen_stable_ids.add(fig_id)
        fig["id"] = fig_id
        fig["label"] = normalize_ws(fig.get("label") or f"Figure {index + 1}")
        fig["caption"] = normalize_ws(fig.get("caption") or "")
        fig["crop_relpath"] = str(fig.get("crop_relpath") or "")
        analysis = _as_dict(fig.get("analysis"))
        analysis.setdefault("plot_type", "")
        analysis.setdefault("axis", {})
        analysis.setdefault("series", [])
        analysis.setdefault("trend_summary", "")
        analysis.setdefault("uncertainty_notes", "")
        try:
            analysis["confidence"] = float(analysis.get("confidence") or 0.0)
        except (TypeError, ValueError):
            analysis["confidence"] = 0.0
        fig["analysis"] = analysis
        hotspots = []
        for hs_index, hs in enumerate(_as_list(fig.get("hotspots"))):
            if not isinstance(hs, dict):
                continue
            hotspot = dict(hs)
            hotspot["id"] = str(hotspot.get("id") or f"hs_{index + 1}_{hs_index + 1}")
            hotspot["label"] = normalize_ws(hotspot.get("label") or "")
            hotspot["explanation"] = normalize_ws(hotspot.get("explanation") or "")
            hotspot["bbox_norm"] = _clean_bbox(hotspot.get("bbox_norm"))
            hotspots.append(hotspot)
        fig["hotspots"] = hotspots
        panels = []
        for panel in _as_list(fig.get("panels")):
            if isinstance(panel, dict):
                p = dict(panel)
                p["label"] = normalize_ws(p.get("label") or "")
                p["crop_relpath"] = str(p.get("crop_relpath") or "")
                panels.append(p)
        fig["panels"] = panels
        figures.append(fig)
    data["figures"] = figures

    # Tables.
    tables = []
    seen_stable_ids = set()
    for index, raw in enumerate(_as_list(data.get("tables"))):
        if not isinstance(raw, dict):
            continue
        tbl = dict(raw)
        base_tbl_id = str(tbl.get("id") or f"tbl_{index + 1}")
        tbl_id = base_tbl_id
        suffix = 2
        while tbl_id in seen_stable_ids:
            tbl_id = f"{base_tbl_id}_{suffix}"
            suffix += 1
        seen_stable_ids.add(tbl_id)
        tbl["id"] = tbl_id
        tbl["label"] = normalize_ws(tbl.get("label") or f"Table {index + 1}")
        tbl["caption"] = normalize_ws(tbl.get("caption") or "")
        tbl["html"] = str(tbl.get("html") or "")
        tbl["units"] = normalize_ws(tbl.get("units") or "")
        tbl["footnotes"] = _str_list(tbl.get("footnotes"))
        tbl["crop_relpath"] = str(tbl.get("crop_relpath") or "")
        tbl["analysis"] = _as_dict(tbl.get("analysis"))
        tables.append(tbl)
    data["tables"] = tables

    # Equations.
    equations = []
    seen_stable_ids = set()
    for index, raw in enumerate(_as_list(data.get("equations"))):
        if not isinstance(raw, dict):
            continue
        eq = dict(raw)
        base_eq_id = str(eq.get("id") or f"eq_{index + 1}")
        eq_id = base_eq_id
        suffix = 2
        while eq_id in seen_stable_ids:
            eq_id = f"{base_eq_id}_{suffix}"
            suffix += 1
        seen_stable_ids.add(eq_id)
        eq["id"] = eq_id
        eq["label"] = normalize_ws(eq.get("label") or f"({index + 1})")
        eq["raw_latex"] = str(eq.get("raw_latex") or eq.get("latex") or "").strip()
        eq["context"] = normalize_ws(eq.get("context") or "")
        eq["terms"] = _str_list(eq.get("terms"))
        eq["verification"] = _as_dict(eq.get("verification"))
        equations.append(eq)
    data["equations"] = equations

    # Symbols.
    symbols = []
    for raw in _as_list(data.get("symbols")):
        if not isinstance(raw, dict):
            continue
        sym = dict(raw)
        sym["symbol"] = str(sym.get("symbol") or "").strip()
        if not sym["symbol"]:
            continue
        sym["name"] = normalize_ws(sym.get("name") or "")
        if "meaning" in sym:
            sym["meaning"] = normalize_ws(sym.get("meaning") or "")
        sym["role"] = str(sym.get("role") or "variable")
        sym["dimension"] = normalize_ws(sym.get("dimension") or "")
        sym["unit"] = normalize_ws(sym.get("unit") or "")
        sym["scope_section"] = str(sym.get("scope_section") or "")
        sym["first_defined_eq_id"] = str(sym.get("first_defined_eq_id") or "")
        sym["overloaded_with"] = [
            x for x in _as_list(sym.get("overloaded_with")) if isinstance(x, dict)
        ]
        symbols.append(sym)
    data["symbols"] = symbols
    for eq in equations:
        eq["terms"] = _clean_equation_terms(
            str(eq.get("raw_latex") or ""), _str_list(eq.get("terms")), symbols
        )

    # Equation edges.
    eq_ids = {e["id"] for e in equations}
    eq_edges = []
    for raw in _as_list(data.get("equation_edges")):
        if not isinstance(raw, dict):
            continue
        edge = dict(raw)
        if edge.get("src") in eq_ids and edge.get("dst") in eq_ids:
            edge["relation"] = str(edge.get("relation") or "derives")
            eq_edges.append(edge)
    data["equation_edges"] = eq_edges

    # References.
    data["references"] = _normalize_references(data.get("references"))

    # Text used to verify verbatim quotes (Layer 0 + metadata).
    haystack_parts = [
        str(data["metadata"].get("title") or ""),
        str(data["metadata"].get("abstract") or ""),
        *(str(b.get("text") or "") for b in blocks),
        *(str(f.get("caption") or "") for f in figures),
        *(str(t.get("caption") or "") for t in tables),
        *(strip_html(t.get("html") or "") for t in tables),
        *(str(note) for t in tables for note in _as_list(t.get("footnotes"))),
        *(str(e.get("context") or "") for e in equations),
        *(str(e.get("raw_latex") or "") for e in equations),
        *(str(s.get("title") or "") for s in sections),
    ]
    haystack = normalize_ws(" ".join(haystack_parts)).lower()

    rhetorical = []
    seen_ru: set[str] = set()
    for index, raw in enumerate(_as_list(data.get("rhetorical_units"))):
        if not isinstance(raw, dict):
            continue
        unit = dict(raw)
        ru_id = str(unit.get("id") or f"ru_{index + 1:04d}")
        if ru_id in seen_ru:
            ru_id = f"{ru_id}_{index + 1}"
        seen_ru.add(ru_id)
        unit["id"] = ru_id
        valid_types = {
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
        utype = str(unit.get("type") or "claim").lower()
        unit["type"] = utype if utype in valid_types else "claim"
        unit["text"] = normalize_ws(unit.get("text") or unit.get("statement") or "")
        unit["quote"] = normalize_ws(unit.get("quote") or "")
        unit["scope_conditions"] = _str_list(unit.get("scope_conditions"))
        if unit["quote"]:
            ok = _grounded(unit["quote"], haystack)
            unit["quote_grounded"] = ok
            unit["verification_status"] = "grounded" if ok else "ungrounded"
        else:
            unit["quote_grounded"] = False
            if unit.get("verification_status") not in ("grounded", "ungrounded"):
                unit["verification_status"] = "ungrounded"
        rhetorical.append(unit)
    data["rhetorical_units"] = rhetorical

    # Structural layer.
    structural = dict(base["structural"])
    raw_struct = _as_dict(data.get("structural"))
    structural.update(raw_struct)
    solvent = dict(base["structural"]["solvent"])
    solvent.update(_as_dict(raw_struct.get("solvent")))
    structural["solvent"] = {k: normalize_ws(v) for k, v in solvent.items()}
    ladder = dict(base["structural"]["abstract_ladder"])
    ladder.update(_as_dict(raw_struct.get("abstract_ladder")))
    structural["abstract_ladder"] = {
        k: normalize_ws(v) for k, v in ladder.items()
    }
    structural["mechanism_summary"] = normalize_ws(
        raw_struct.get("mechanism_summary") or ""
    )
    structural["mechanism_tags"] = _str_list(raw_struct.get("mechanism_tags"))
    structural["causal_triples"] = [
        t for t in _as_list(raw_struct.get("causal_triples")) if isinstance(t, dict)
    ]
    structural["state_variables"] = _str_list(raw_struct.get("state_variables"))
    structural["causal_dynamics"] = normalize_ws(raw_struct.get("causal_dynamics") or "")
    structural["failure_modes"] = _str_list(raw_struct.get("failure_modes"))
    structural["domain_tags"] = _str_list(raw_struct.get("domain_tags"))
    structural["taboo_terms_avoided"] = _str_list(
        raw_struct.get("taboo_terms_avoided")
    )
    prereqs = []
    seen_concepts: set[str] = set()
    for index, raw in enumerate(_as_list(raw_struct.get("prerequisites"))):
        if isinstance(raw, str):
            raw = {"name": raw}
        if not isinstance(raw, dict):
            continue
        prereq = dict(raw)
        name = normalize_ws(prereq.get("name") or prereq.get("concept") or "")
        if not name:
            continue
        cid = concept_id(prereq.get("concept_id") or name)
        if cid in seen_concepts:
            cid = f"{cid}-{index + 1}"
        seen_concepts.add(cid)
        prereq["concept_id"] = cid
        prereq["name"] = name
        prereq["description"] = normalize_ws(prereq.get("description") or "")
        prereq["depends_on"] = [
            concept_id(d) for d in _as_list(prereq.get("depends_on")) if str(d).strip()
        ]
        for score_key in ("difficulty", "importance"):
            raw_score = prereq.get(score_key)
            try:
                score = int(round(float(3 if raw_score is None else raw_score)))
            except (TypeError, ValueError):
                score = 3
            prereq[score_key] = max(1, min(5, score))
        probe = _as_dict(prereq.get("probe"))
        if probe:
            options = _str_list(probe.get("options"))
            if len(options) >= 2:
                try:
                    correct = int(probe.get("correct_index") or 0)
                except (TypeError, ValueError):
                    correct = 0
                normalized_probe: dict[str, Any] = {
                    "question": normalize_ws(probe.get("question") or ""),
                    "scenario": normalize_ws(probe.get("scenario") or ""),
                    "options": options[:6],
                    "correct_index": max(0, min(len(options[:6]) - 1, correct)),
                    "explanation": normalize_ws(probe.get("explanation") or ""),
                    "counterfactual": normalize_ws(probe.get("counterfactual") or ""),
                }
                if probe.get("source"):
                    normalized_probe["source"] = str(probe.get("source"))
                prereq["probe"] = normalized_probe
            else:
                prereq["probe"] = {}
        else:
            prereq["probe"] = {}
        prereqs.append(prereq)
    structural["prerequisites"] = prereqs
    structural["mechanism_summary"] = clean_placeholder_wording(
        structural.get("mechanism_summary")
    )
    structural["causal_dynamics"] = clean_placeholder_wording(
        structural.get("causal_dynamics")
    )
    structural["solvent"] = {
        k: clean_placeholder_wording(v) for k, v in structural["solvent"].items()
    }
    structural["abstract_ladder"] = {
        k: clean_placeholder_wording(v)
        for k, v in structural["abstract_ladder"].items()
    }
    data["structural"] = structural

    # Provenance.
    prov = dict(base["provenance"])
    prov.update(_as_dict(data.get("provenance")))
    prov["warnings"] = _str_list(prov.get("warnings"))
    prov["created_at"] = str(prov.get("created_at") or utc_now())
    data["provenance"] = prov

    # Preserve any extra caller fields round-trip (forward compatible).
    for key, value in data.items():
        if key not in base and key not in ("latex",):
            base[key] = value
    for key in base:
        if key in data:
            base[key] = data[key]
    return base


def _clean_bbox(value: Any) -> list[float]:
    if not isinstance(value, (list, tuple)):
        return []
    out: list[float] = []
    for item in list(value)[:6]:
        try:
            out.append(round(float(item), 3))
        except (TypeError, ValueError):
            return []
    return out


def iter_ir_texts(ir: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """Yield ``(json_path, text)`` for every public Layer-0/1/2 text value.

    Personal overlay nodes (Layer 3) live only in ``papers.db`` and are never
    part of the IR, so this iterator is safe for QA grounding and public export.
    """
    meta = _as_dict(ir.get("metadata"))
    for key in ("title", "abstract", "venue", "doi", "arxiv_id"):
        if meta.get(key):
            yield f"metadata.{key}", str(meta[key])
    for idx, block in enumerate(_as_list(ir.get("blocks"))):
        if isinstance(block, dict) and block.get("text"):
            yield f"blocks[{idx}].text", str(block["text"])
    for idx, section in enumerate(_as_list(ir.get("sections"))):
        if isinstance(section, dict) and section.get("title"):
            yield f"sections[{idx}].title", str(section["title"])
    for idx, fig in enumerate(_as_list(ir.get("figures"))):
        if not isinstance(fig, dict):
            continue
        if fig.get("caption"):
            yield f"figures[{idx}].caption", str(fig["caption"])
        analysis = _as_dict(fig.get("analysis"))
        for key in ("trend_summary", "plot_type", "uncertainty_notes"):
            if analysis.get(key):
                yield f"figures[{idx}].analysis.{key}", str(analysis[key])
    for idx, tbl in enumerate(_as_list(ir.get("tables"))):
        if not isinstance(tbl, dict):
            continue
        if tbl.get("caption"):
            yield f"tables[{idx}].caption", str(tbl["caption"])
        if tbl.get("html"):
            yield f"tables[{idx}].html", strip_html(tbl["html"])
        for note in _as_list(tbl.get("footnotes")):
            yield f"tables[{idx}].footnotes", str(note)
    for idx, eq in enumerate(_as_list(ir.get("equations"))):
        if not isinstance(eq, dict):
            continue
        for key in ("raw_latex", "context", "label"):
            if eq.get(key):
                yield f"equations[{idx}].{key}", str(eq[key])
    for idx, ru in enumerate(_as_list(ir.get("rhetorical_units"))):
        if not isinstance(ru, dict):
            continue
        for key in ("text", "quote"):
            if ru.get(key):
                yield f"rhetorical_units[{idx}].{key}", str(ru[key])
    structural = _as_dict(ir.get("structural"))
    for key, value in _as_dict(structural.get("solvent")).items():
        if value:
            yield f"structural.solvent.{key}", str(value)
    for key, value in _as_dict(structural.get("abstract_ladder")).items():
        if value:
            yield f"structural.abstract_ladder.{key}", str(value)
    for key in (
        "mechanism_summary",
        "causal_dynamics",
    ):
        if structural.get(key):
            yield f"structural.{key}", str(structural[key])
    for key in (
        "mechanism_tags",
        "state_variables",
        "failure_modes",
        "domain_tags",
    ):
        for idx, item in enumerate(_as_list(structural.get(key))):
            if item:
                yield f"structural.{key}[{idx}]", str(item)
    for idx, triple in enumerate(_as_list(structural.get("causal_triples"))):
        if isinstance(triple, dict):
            for key, value in triple.items():
                if value:
                    yield f"structural.causal_triples[{idx}].{key}", str(value)
    for idx, prereq in enumerate(_as_list(structural.get("prerequisites"))):
        if not isinstance(prereq, dict):
            continue
        for key in ("name", "description"):
            if prereq.get(key):
                yield f"structural.prerequisites[{idx}].{key}", str(prereq[key])
        probe = _as_dict(prereq.get("probe"))
        for key in ("question", "scenario", "explanation", "counterfactual"):
            if probe.get(key):
                yield f"structural.prerequisites[{idx}].probe.{key}", str(probe[key])
        for opt in _as_list(probe.get("options")):
            if opt:
                yield f"structural.prerequisites[{idx}].probe.options", str(opt)


def flatten_ir_text(ir: dict[str, Any], *, limit: int | None = None) -> str:
    """Join all public IR text for search, embeddings and grounding."""
    text = "\n".join(value for _, value in iter_ir_texts(ir))
    text = normalize_ws(text)
    if limit is not None and len(text) > limit:
        return text[:limit]
    return text


def normalize_numeric(token: str) -> str:
    cleaned = str(token or "").strip().replace(",", "").rstrip("%")
    cleaned = cleaned.removeprefix("+")
    try:
        value = float(cleaned)
    except ValueError:
        return cleaned
    if not math.isfinite(value):
        return cleaned
    if value == 0:
        return "0"
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return format(value, ".10g")


def numeric_tokens(text: Any) -> set[str]:
    """Extract sign-preserving normalized numeric tokens from free text."""
    out: set[str] = set()
    raw_text = str(text or "")
    for match in _NUM_RE.finditer(raw_text):
        token = match.group(0).rstrip(".,")
        if not token or token in {"-", "+"}:
            continue
        # Ignore standalone hex-like hashes (e.g. "0248ccaf1e77" already blocked by lookahead).
        normalized = normalize_numeric(token)
        if normalized:
            out.add(normalized)
    return out


_IR_TOP_LEVEL_KEYS = frozenset(
    {
        "schema_version",
        "paper_id",
        "metadata",
        "sections",
        "blocks",
        "figures",
        "tables",
        "equations",
        "references",
        "structural",
        "rhetorical_units",
        "cited_claims",
        "provenance",
    }
)
_STRUCTURAL_WORD_RE = (
    r"(?:figure|fig\.?|table|tbl\.?|section|sec\.?|equation|eq\.?|appendix|"
    r"page|step|layer|tier|part|phase|stage|panel|block|item|references?|ref\.?|"
    r"row|column|col\.?|line|algorithm|theorem|lemma|proposition|corollary|"
    r"definition|remark|example|chapter|listing)"
)
_STRUCTURAL_INDEX_RE = re.compile(
    rf"\b{_STRUCTURAL_WORD_RE}(?![A-Za-z])\s*\(?"
    r"(?:\d+(?:\.\d+)*(?:[-–—]\d+(?:\.\d+)*)?[a-zA-Z]?|[A-Z](?:\.\d+)*(?:/[A-Z])?)"
    r"\)?(?![\d%])(?!\.\d)",
    re.IGNORECASE,
)
_CITATION_LABEL_RE = re.compile(
    r"\[[0-9]+(?:\s*[,;–—-]\s*[0-9]+)*\]"
)
_MATH_REGION_RE = re.compile(
    r"\$\$[\s\S]+?\$\$|(?<!\\)\$[^$\n]+?(?<!\\)\$|\\\([\s\S]+?\\\)|\\\[[\s\S]+?\\\]"
)
_BARE_LATEX_SPAN_RE = re.compile(
    r"\\(?:[A-Za-z]+)\*?"
    r"(?:\s*\[[^\]]*\])?"
    r"(?:\s*\{[^{}]*\})*"
    r"(?:(?:_|\^)\s*(?:\{[^{}]*\}|[A-Za-z0-9]))*"
    r"(?:\s*=\s*[-+]?(?:10\^\{[^}]+\}|\d+(?:\.\d+)?(?:[eE][-+]?\d+)?%?))?"
)
_HEX_OR_PREFIXED_ID_RE = re.compile(
    r"\b[A-Za-z][A-Za-z0-9_-]*:[0-9a-fA-F]{6,}\b|"
    r"\b(?=[0-9a-fA-F]*[a-fA-F])(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{8,}\b"
)
_HYPHENATED_MODEL_ID_RE = re.compile(
    r"\b(?=[A-Za-z0-9_.-]*\d)[A-Za-z][A-Za-z0-9_]*(?:[.-][A-Za-z0-9_]+)+\b"
)
_DOTTED_VERSION_ID_RE = re.compile(
    r"\b(?:[A-Za-z][A-Za-z0-9_]*-)*[A-Za-z][A-Za-z0-9_]*\.\d+(?:\.\d+)*\b"
)
_URL_RE = re.compile(r"https?://[^\s<>\"'`)\]]+", re.IGNORECASE)
_ARXIV_ID_RE = re.compile(r"\barxiv:\s*\d{4}\.\d{4,5}(?:v\d+)?", re.IGNORECASE)
_ARXIV_URL_RE = re.compile(
    r"\b(?:https?://)?(?:www\.)?arxiv\.org/(?:abs|pdf)/\d{4}\.\d{4,5}(?:v\d+)?(?:\.pdf)?",
    re.IGNORECASE,
)
_DOI_RE = re.compile(
    r"\b(?:doi:\s*)?10\.\d{4,9}/[^\s<>\"'`)\]]+",
    re.IGNORECASE,
)
_COLON_TECH_ID_RE = re.compile(
    r"\b[A-Za-z][A-Za-z0-9_-]*:[A-Za-z0-9._/-]*\d[A-Za-z0-9._/-]*"
)


def protected_numeric_spans(text: Any) -> list[tuple[int, int]]:
    """Return character spans whose numbers must not be treated as claim data.

    Covers math regions/LaTeX commands, IDs/hex/prefixed IDs, arXiv/DOI/URLs,
    hyphen/dot model identifiers, dotted version IDs, structural references and
    integer citation labels.
    """
    raw = str(text or "")
    if not raw:
        return []
    spans: list[tuple[int, int]] = []
    for regex in (
        _MATH_REGION_RE,
        _BARE_LATEX_SPAN_RE,
        _URL_RE,
        _ARXIV_ID_RE,
        _ARXIV_URL_RE,
        _DOI_RE,
        _COLON_TECH_ID_RE,
        _HEX_OR_PREFIXED_ID_RE,
        _HYPHENATED_MODEL_ID_RE,
        _DOTTED_VERSION_ID_RE,
        _STRUCTURAL_INDEX_RE,
        _CITATION_LABEL_RE,
    ):
        for match in regex.finditer(raw):
            if match.end() > match.start():
                spans.append((match.start(), match.end()))
    return spans


def _mask_protected_numeric_spans(text: str) -> str:
    spans = protected_numeric_spans(text)
    if not spans:
        return text
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    parts: list[str] = []
    pos = 0
    for start, end in merged:
        if start > pos:
            parts.append(text[pos:start])
        parts.append(" " * (end - start))
        pos = max(pos, end)
    if pos < len(text):
        parts.append(text[pos:])
    return "".join(parts)


def _collect_json_numbers(value: Any, out: set[str]) -> None:
    if isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return
        out.add(normalize_numeric(str(value)))
        return
    if isinstance(value, str):
        out.update(numeric_tokens(value))
        return
    if isinstance(value, dict):
        for item in value.values():
            _collect_json_numbers(item, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_json_numbers(item, out)


def collect_ir_numbers(ir: dict[str, Any]) -> set[str]:
    """All normalized numbers present in Layer-0 content fields (plus explicitly
    tagged ``vlm_extracted_numbers``). Never includes bboxes, timestamps, IDs,
    confidence scores, or Layer-2 outputs.
    """
    out: set[str] = set()
    if not isinstance(ir, dict):
        _collect_json_numbers(ir, out)
        return out
    if not any(key in ir for key in _IR_TOP_LEVEL_KEYS):
        _collect_json_numbers(ir, out)
        return out

    meta = _as_dict(ir.get("metadata"))
    for key in ("title", "abstract", "year", "venue", "doi", "arxiv_id"):
        if meta.get(key):
            out.update(numeric_tokens(meta[key]))
    for section in _as_list(ir.get("sections")):
        if isinstance(section, dict) and section.get("title"):
            out.update(numeric_tokens(section["title"]))
    for block in _as_list(ir.get("blocks")):
        if isinstance(block, dict) and block.get("text"):
            out.update(numeric_tokens(block["text"]))
    for fig in _as_list(ir.get("figures")):
        if not isinstance(fig, dict):
            continue
        for key in ("label", "caption"):
            if fig.get(key):
                out.update(numeric_tokens(fig[key]))
        for token in _as_list(fig.get("vlm_numbers")):
            out.update(numeric_tokens(token))
    for tbl in _as_list(ir.get("tables")):
        if not isinstance(tbl, dict):
            continue
        for key in ("label", "caption", "units"):
            if tbl.get(key):
                out.update(numeric_tokens(tbl[key]))
        if tbl.get("html"):
            out.update(numeric_tokens(strip_html(tbl["html"])))
        for note in _as_list(tbl.get("footnotes")):
            out.update(numeric_tokens(note))
        for token in _as_list(tbl.get("vlm_numbers")):
            out.update(numeric_tokens(token))
    for eq in _as_list(ir.get("equations")):
        if not isinstance(eq, dict):
            continue
        for key in ("label", "raw_latex", "context"):
            if eq.get(key):
                out.update(numeric_tokens(eq[key]))
    for ref in _as_list(ir.get("references")):
        if isinstance(ref, dict) and ref.get("raw"):
            out.update(numeric_tokens(ref["raw"]))
    for token in _as_list(ir.get("vlm_extracted_numbers")):
        out.update(numeric_tokens(token))
    return out


def ungrounded_numbers(
    text: str, ir: dict[str, Any], *, allow_small_ints: bool = False
) -> list[str]:
    """Return numeric tokens in ``text`` not grounded in Layer-0 IR numbers.

    Structural reference indices (e.g. ``Figure 2``, ``Table 1``, ``Step 3``)
    and plausible 4-digit years (1900-2100) are ignored to avoid false
    positives, while claim-critical single digits (e.g. ``5%``, ``-3``, ``+2``)
    are checked unless ``allow_small_ints=True``.
    """
    allowed = collect_ir_numbers(ir)
    check_text = _mask_protected_numeric_spans(str(text or ""))
    missing: list[str] = []
    for token in sorted(numeric_tokens(check_text)):
        if token in allowed:
            continue
        try:
            number = float(token)
        except ValueError:
            missing.append(token)
            continue
        if allow_small_ints and token in {str(i) for i in range(10)}:
            continue
        if 1900 <= number <= 2100 and number == int(number):
            continue
        missing.append(token)
    return missing


def summarize_ir(ir: dict[str, Any]) -> dict[str, Any]:
    """Compact API-friendly summary of a canonical IR."""
    meta = _as_dict(ir.get("metadata"))
    structural = _as_dict(ir.get("structural"))
    return {
        "paper_id": ir.get("paper_id", ""),
        "title": meta.get("title", ""),
        "authors": _str_list(meta.get("authors")),
        "abstract": meta.get("abstract", ""),
        "year": meta.get("year", ""),
        "venue": meta.get("venue", ""),
        "doi": meta.get("doi", ""),
        "arxiv_id": meta.get("arxiv_id", ""),
        "source": _as_dict(ir.get("source")),
        "sections": [
            {"id": s.get("id"), "title": s.get("title"), "level": s.get("level")}
            for s in _as_list(ir.get("sections"))
            if isinstance(s, dict)
        ],
        "counts": {
            "blocks": len(_as_list(ir.get("blocks"))),
            "figures": len(_as_list(ir.get("figures"))),
            "tables": len(_as_list(ir.get("tables"))),
            "equations": len(_as_list(ir.get("equations"))),
            "rhetorical_units": len(_as_list(ir.get("rhetorical_units"))),
            "prerequisites": len(
                _as_list(_as_dict(structural).get("prerequisites"))
            ),
        },
        "structural": {
            "solvent": _as_dict(structural.get("solvent")),
            "abstract_ladder": _as_dict(structural.get("abstract_ladder")),
            "mechanism_summary": structural.get("mechanism_summary", ""),
            "mechanism_tags": _str_list(structural.get("mechanism_tags")),
            "domain_tags": _str_list(structural.get("domain_tags")),
            "prerequisites": _as_list(structural.get("prerequisites")),
        },
        "provenance": _as_dict(ir.get("provenance")),
    }


def ir_hash(ir: dict[str, Any]) -> str:
    import json

    return hashlib.sha256(
        json.dumps(ir, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


__all__ = [
    "MAX_BLOCKS",
    "SCHEMA_VERSION",
    "clean_placeholder_wording",
    "collect_ir_numbers",
    "concept_id",
    "empty_ir",
    "flatten_ir_text",
    "ir_hash",
    "iter_ir_texts",
    "new_id",
    "normalize_ir",
    "normalize_numeric",
    "normalize_ws",
    "numeric_tokens",
    "paper_node_id",
    "protected_numeric_spans",
    "slugify",
    "strip_html",
    "summarize_ir",
    "ungrounded_numbers",
    "utc_now",
]
