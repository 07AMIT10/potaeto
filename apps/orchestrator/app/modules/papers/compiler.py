"""Deterministic + LLM-assisted explainer compiler and single-file HTML builder.

Public functions
----------------
``deterministic_blueprint(ir, calibration, personal_context, analogies) -> dict``
``await build_blueprint(ir, calibration, personal_context, analogies, llm, *, cache=None, paper_id=None) -> dict``
``await repair_blueprint(blueprint, ungrounded, ir, llm, *, cache=None, paper_id=None) -> dict``
``sanitize_blueprint(blueprint, personal_context) -> dict``
``blueprint_text(blueprint) -> str``
``compile_explainer(ir, calibration, blueprint, analogies, paths, *, paper_id, explainer_id, vendor_dir=None, strip_personal=False) -> dict``
``await compile_with_qa(ir, calibration, personal_context, analogies, llm, paths, *, paper_id, explainer_id, cache=None) -> dict``

Every emitted artifact is a single offline HTML file with a strict CSP meta tag,
inlined vendored JS/CSS/fonts, data-URI figures, no network APIs, a guarded
``papers.v1`` postMessage bridge, and escaped user/paper text.
"""

from __future__ import annotations

import base64
import copy
import html as _html
import io
import json
import logging
import re
from pathlib import Path
from typing import Any

from app.modules.papers import ir as ir_mod
from app.modules.papers.ir import (
    collect_ir_numbers,
    normalize_ir,
    normalize_ws,
    numeric_tokens,
    slugify,
    strip_html,
    ungrounded_numbers,
    utc_now,
)
from app.modules.papers.llm import PaperModelError
from app.modules.papers.settings import (
    ARTIFACT_CSP,
    ARTIFACT_SIZE_MAX_BYTES,
    ARTIFACT_SIZE_WARN_BYTES,
    BRIDGE_PROTOCOL,
    DEPTH_TIERS,
    GOAL_DEPTH_TIERS,
    GOALS,
    PROMPT_VERSIONS,
)
from app.modules.papers.storage import clean_id

logger = logging.getLogger(__name__)

_TIER_LABELS = {
    "eli12": "ELI12",
    "first_principles": "First Principles",
    "practitioner": "Practitioner",
    "critic": "Frontier Critic",
}
_MICRO_PARAM_LABELS = {
    "gain": "Mechanism strength",
    "strength": "Mechanism strength",
    "residual_scale": "Residual magnitude",
    "plain_slope": "Plain degradation slope",
    "coupling": "Coupling strength",
    "intervention": "Intervention strength",
    "noise": "Noise level",
    "temperature": "Temperature",
}
_GOAL_LABELS = {
    "overview": "Overview",
    "first_principles": "First principles",
    "reimplement": "Reimplement",
    "critique": "Critique",
    "cross_pollinate": "Cross-pollinate",
}
_MODEL_FATAL_CODES = frozenset(
    {
        "provider_auth",
        "provider_missing",
        "invalid_model",
        "provider_invalid",
        "vision_unsupported",
    }
)

_TEMPLATE_URL_RE = ir_mod._NUM_RE
_MATH_REGION_RE = re.compile(r"\$\$[\s\S]+?\$\$|\$[^$\n]+?\$|\\\([\s\S]+?\\\)|\\\[[\s\S]+?\\\]")
_NON_NARRATIVE_KEYS = frozenset(
    {
        "source",
        "schema_label",
        "schema_tag",
        "source_domain",
        "target_domain",
        "tier",
        "tier_focus",
        "kind",
        "symbol",
        "doi",
        "url",
        "units",
        "dimension",
        "id",
        "kernel",
    }
)
_HEX_OR_PREFIXED_ID_RE = re.compile(
    r"\b[A-Za-z][A-Za-z0-9_-]*:[0-9a-fA-F]{6,}\b|\b(?=[0-9a-fA-F]*[a-fA-F])(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{8,}\b"
)
_GENERIC_SANITIZE_STOPWORDS = frozenset(
    {
        "net", "work", "data", "time", "code", "text", "area", "loss", "head",
        "core", "base", "flow", "loop", "map", "plan", "rate", "rule", "task",
        "test", "type", "user", "view", "word", "form", "line", "list", "mode",
        "name", "node", "note", "page", "part", "path", "play", "read", "real",
        "role", "root", "save", "self", "send", "show", "size", "step", "stop",
        "term", "tool", "tree", "unit", "well", "math", "art", "law", "bio",
        "web", "app", "api", "llm", "ml", "ai", "cs", "deep", "grid", "model",
        "layer", "graph", "scale", "value", "score", "state", "study", "paper",
        "learn", "train", "error", "input", "field", "space", "point", "power",
    }
)
_ROLE_LABELS = frozenset(
    {"variable", "parameter", "hyperparam", "operator", "term", "constant", "function", "index"}
)


def _is_non_narrative_key(key: str, parent_key: str = "") -> bool:
    lk = str(key).lower()
    if lk in _NON_NARRATIVE_KEYS or lk.startswith("_") or lk.endswith("_id") or lk.endswith("_ids"):
        return True
    if str(parent_key or "").lower() == "source_refs" and lk in ("id", "label"):
        return True
    return False


def _symbol_in_latex(symbol: str, raw_latex: str) -> bool:
    """True when ``symbol`` genuinely appears as a math token in ``raw_latex``."""
    sym = str(symbol or "").strip()
    latex = str(raw_latex or "")
    if not sym or not latex:
        return False
    # Strip LaTeX formatting wrappers for flexible matching (e.g. d_{\text{model}} -> d_model).
    norm_latex = re.sub(r"\\(?:text|mathrm|mathbf|mathit|operatorname|mathcal)\{([^}]*)\}", r"\1", latex)
    norm_latex = norm_latex.replace("\\_", "_")
    norm_latex = re.sub(r"_\{([^}]*)\}", r"_\1", norm_latex)
    norm_latex = re.sub(r"\^\{([^}]*)\}", r"^\1", norm_latex)
    # Strip pure command names before single-letter checks so 'x' doesn't match '\max' or 'i' inside '\sin'.
    cmd_stripped = re.sub(r"\\[a-zA-Z]+", " ", norm_latex)
    if sym in ("alpha", "beta", "gamma", "delta", "epsilon", "varepsilon", "theta", "lambda", "mu", "sigma", "tau", "phi", "psi", "omega", "Delta", "Sigma", "Omega"):
        if re.search(rf"\\{re.escape(sym)}(?![A-Za-z])", latex):
            return True
    if len(sym) == 1 and sym.isalpha():
        return bool(re.search(rf"(?<![A-Za-z\\]){re.escape(sym)}(?![A-Za-z])", cmd_stripped))
    if sym.startswith("\\"):
        return sym in latex
    if "_" in sym or "^" in sym:
        if sym in norm_latex or sym in latex:
            return True
        # Handle W^Q_i matching W_i^Q or W_{i}^{Q}
        parts = [p for p in re.split(r"[_^]", sym) if p]
        if len(parts) == 3 and "^" in sym and "_" in sym:
            base, p1, p2 = parts
            if f"{base}^{p1}_{p2}" in norm_latex or f"{base}_{p2}^{p1}" in norm_latex:
                return True
            if f"{base}_{p1}^{p2}" in norm_latex or f"{base}^{p2}_{p1}" in norm_latex:
                return True
        return False
    return bool(re.search(rf"(?<![A-Za-z\\]){re.escape(sym)}(?![A-Za-z])", norm_latex))


def _concise_figure_title(label: str, caption: str, candidate: str = "") -> str:
    """Prefer a concise <=80-char title rather than a multi-sentence caption dump."""
    cand = normalize_ws(candidate)
    if cand and len(cand) <= 80 and cand.count(". ") <= 1 and not cand.endswith(("...", "…")):
        return cand
    lbl = normalize_ws(label) or "Figure"
    cap = normalize_ws(caption)
    if not cap:
        return lbl
    first = _first_sentence(cap)
    # Remove leading "Figure N:" duplication if present.
    first = re.sub(rf"^{re.escape(lbl)}\s*[:.\-–—]\s*", "", first, flags=re.I).strip()
    if not first:
        return lbl
    if len(first) <= 68:
        return f"{lbl}: {first}" if lbl.lower() not in first.lower() else first
    clause = re.split(r"[;:,]\s+|\s+—\s+|\s+-\s+", first, maxsplit=1)[0].strip()
    if 6 <= len(clause) <= 68:
        return clause if lbl.lower() in clause.lower() else f"{lbl}: {clause}"
    return lbl


def _strip_step_prefix(step: str) -> str:
    text = str(step or "").strip()
    text = re.sub(r"^\*\*(?:Paper context|Verification note)\.\*\*\s*", "", text, flags=re.I)
    text = re.sub(r"^(?:Paper context|Verification note)[.:]\s*", "", text, flags=re.I)
    return text.strip()


def _detect_sim_kernel(sim: dict[str, Any]) -> str:
    existing = str(sim.get("kernel") or "").strip().lower()
    if existing in ("softmax_scaling", "inverse_split", "warmup_schedule", "linear"):
        return existing
    hay = " ".join(str(sim.get(k) or "") for k in ("id", "title", "expression", "formula", "description")).lower()
    if "softmax" in hay and ("d_k" in hay or "sqrt" in hay or "scal" in hay or "saturation" in hay):
        return "softmax_scaling"
    if ("d_model" in hay and ("/ h" in hay or "/h" in hay or "head" in hay)) or ("multi-head" in hay and "decomposition" in hay):
        return "inverse_split"
    if "warmup" in hay or "lrate" in hay or ("step" in hay and "d_model" in hay and "-0.5" in hay):
        return "warmup_schedule"
    return "linear"


def _extract_calibration_diagnostics(calibration: Any) -> dict[str, Any]:
    vec = _calibration_vector(calibration)
    skip_concepts = _str_list(vec.get("skip_concepts"))
    ioed_flags: list[str] = []
    for item in _as_list(vec.get("ioed_flags")):
        if isinstance(item, str) and item.strip():
            ioed_flags.append(item.strip())
        elif isinstance(item, dict):
            txt = _first_nonempty(item.get("label"), item.get("concept"), item.get("message"), item.get("concept_id"))
            if txt:
                ioed_flags.append(txt)
    misconceptions: list[str] = []
    for item in _as_list(vec.get("misconceptions")):
        if isinstance(item, str) and item.strip():
            misconceptions.append(item.strip())
        elif isinstance(item, dict):
            txt = _first_nonempty(item.get("message"), item.get("description"), item.get("label"), item.get("concept"))
            if txt:
                misconceptions.append(txt)
    dag_mastery: dict[str, float] = {}
    raw_mastery = vec.get("dag_mastery")
    if isinstance(raw_mastery, dict):
        for k, v in raw_mastery.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                dag_mastery[str(k)] = max(0.0, min(1.0, float(v)))
            elif isinstance(v, str) and v.strip().lower() in ("mastered", "skip", "known"):
                dag_mastery[str(k)] = 1.0
    feynman_text = _str_or(vec.get("feynman_text"))[:600]
    return {
        "skip_concepts": skip_concepts,
        "ioed_flags": ioed_flags,
        "misconceptions": misconceptions,
        "dag_mastery": dag_mastery,
        "feynman_text": feynman_text,
    }


def _symbol_meaning_note(sym: dict[str, Any], *, symbol: str, include_scope: bool = True) -> str:
    """Build a crisp symbol meaning without echoing ``name`` verbatim."""
    name = _first_nonempty(sym.get("name"), symbol)
    meaning = _first_nonempty(sym.get("meaning"), sym.get("description"))
    if meaning and meaning.strip().lower() != name.strip().lower():
        return meaning.strip()
    role = _first_nonempty(sym.get("role"), "")
    scope = _first_nonempty(sym.get("scope_section"), "") if include_scope else ""
    if scope:
        if role and role.lower() not in ("term",):
            return f"{role.capitalize()} introduced in {scope}."
        return f"Introduced in {scope}."
    if role and role.lower() not in _ROLE_LABELS:
        return f"{role.capitalize()} in the paper's equations."
    if role.lower() == "hyperparam":
        return "Model hyperparameter controlling capacity or scaling."
    if role.lower() == "operator":
        return "Mathematical operator applied in the equation."
    if role.lower() == "parameter":
        return "Tunable parameter in the paper's formulation."
    return "Quantity used in the paper's equations."


def _table_summary(tbl: dict[str, Any]) -> dict[str, Any]:
    """Extract compact structured header/row metadata from a table's HTML."""
    raw_html = str(tbl.get("html") or "")
    headers: list[str] = []
    rows_preview: list[list[str]] = []
    row_count = 0
    col_count = 0
    if raw_html:
        row_matches = re.findall(r"(?is)<tr\b[^>]*>(.*?)</tr>", raw_html)
        row_count = len(row_matches)
        for idx, row_html in enumerate(row_matches[:8]):
            cells = [
                normalize_ws(strip_html(c))
                for c in re.findall(r"(?is)<t[hd]\b[^>]*>(.*?)</t[hd]>", row_html)
            ]
            if not cells:
                continue
            col_count = max(col_count, len(cells))
            if idx == 0 and (re.search(r"(?i)<th\b", row_html) or not headers):
                headers = [c[:50] for c in cells[:12]]
            else:
                rows_preview.append([c[:40] for c in cells[:10]])
    return {
        "headers": headers,
        "row_count": row_count,
        "col_count": col_count,
        "rows_preview": rows_preview[:5],
    }


# ────────────────────────────────────────────────────────────────────────────
# Small helpers
# ────────────────────────────────────────────────────────────────────────────


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _text(value: Any) -> str:
    return normalize_ws(value) if isinstance(value, str) else ("" if value is None else normalize_ws(str(value)))


def _str_or(value: Any, default: str = "") -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return default


def _str_list(value: Any) -> list[str]:
    out: list[str] = []
    for item in _as_list(value):
        text = item.strip() if isinstance(item, str) else ""
        if text and text not in out:
            out.append(text)
    return out


def _first_nonempty(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _first_sentence(text: Any) -> str:
    clean = normalize_ws(text)
    if not clean:
        return ""
    parts = re.split(r"(?<=[.!?])\s+", clean, maxsplit=1)
    return parts[0].strip() if parts else clean


def _clean_reference_text(text: Any, label: Any = "") -> str:
    """Avoid showing a citation label twice (once as label, once in raw text)."""
    clean = normalize_ws(text)
    if not clean:
        return ""
    lbl = normalize_ws(label)
    if not lbl or re.match(r"^\[\d+\]$", lbl):
        return re.sub(r"^(?:\[\d+\]\s*)+", "", clean).strip()
    if clean.lower().startswith(lbl.lower()):
        tail = clean[len(lbl):].lstrip(" .:;,-–—")
        if tail:
            return tail
    return clean


def _calibration_vector(calibration: Any) -> dict[str, Any]:
    if not isinstance(calibration, dict):
        return {}
    vec = calibration.get("vector")
    if isinstance(vec, dict):
        merged = dict(calibration)
        merged.update(vec)
        return merged
    return calibration


def _anchor_domains(personal_context: Any, calibration: Any = None) -> list[tuple[str, str]]:
    """Return deduped ``(domain, label)`` pairs; explicit calibration anchors win."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()

    def pretty(raw: str) -> str:
        text = raw.strip().replace("_", " ").replace("-", " ")
        return " ".join(word.capitalize() if not word.isupper() else word for word in text.split())

    def add(item: Any) -> None:
        if isinstance(item, str):
            domain = item.strip()
            label = pretty(domain)
        elif isinstance(item, dict):
            domain = _first_nonempty(item.get("domain"), item.get("label"), item.get("name"))
            label = _first_nonempty(item.get("label"), item.get("domain"), item.get("name"))
            if domain and "_" in domain and label == domain:
                label = pretty(domain)
        else:
            return
        if not domain and not label:
            return
        key = slugify(domain or label, max_len=64)
        if key and key not in seen and (len(domain) >= 2 or len(label) >= 2):
            seen.add(key)
            out.append((domain, label))

    vec = _calibration_vector(calibration)
    vec_anchors = _as_list(vec.get("anchor_domains"))
    if vec_anchors:
        # User-chosen anchor domains are authoritative; personal seeds only fill
        # when the user explicitly skipped anchor selection.
        for item in vec_anchors[:4]:
            add(item)
        return out[:4]
    pc = _as_dict(personal_context)
    for item in _as_list(pc.get("anchor_domains"))[:3]:
        add(item)
    return out[:3]


def _default_tier(calibration: Any) -> str:
    vec = _calibration_vector(calibration)
    tier = str(vec.get("depth_tier") or "").strip()
    if tier in DEPTH_TIERS:
        return tier
    goal = str(vec.get("goal") or "").strip()
    if goal in GOAL_DEPTH_TIERS:
        return GOAL_DEPTH_TIERS[goal]
    return "first_principles"


def _section_focus_tier(index: int, default_tier: str) -> str:
    order = [default_tier] + [t for t in DEPTH_TIERS if t != default_tier]
    return order[index % len(order)]


def _matrix_points() -> list[dict[str, Any]]:
    return [
        {"row": 0, "col": 0, "value": 0.8, "label": "state A to A"},
        {"row": 0, "col": 1, "value": 0.3, "label": "state A to B"},
        {"row": 0, "col": 2, "value": 0.15, "label": "state A to C"},
        {"row": 1, "col": 0, "value": 0.5, "label": "state B to A"},
        {"row": 1, "col": 1, "value": 0.2, "label": "state B to B"},
        {"row": 1, "col": 2, "value": 0.45, "label": "state B to C"},
        {"row": 2, "col": 0, "value": 0.1, "label": "state C to A"},
        {"row": 2, "col": 1, "value": 0.6, "label": "state C to B"},
        {"row": 2, "col": 2, "value": 0.9, "label": "state C to C"},
    ]


def _softmax_max(scores: list[float]) -> float:
    import math

    top = max(scores)
    exps = [math.exp(z - top) for z in scores]
    total = sum(exps)
    return round(max(e / total for e in exps), 4)


def _kernel_points(kernel: str, params: list[dict[str, Any]] | None = None) -> list[dict[str, float]]:
    """Compute real deterministic points for named math kernels (no fake curves)."""
    import math

    k = str(kernel or "").lower()
    plist = [p for p in (params or []) if isinstance(p, dict)]
    if k == "softmax_scaling":
        base_z = [-1.1, -0.4, 0.2, 0.65, 1.35, -0.75, 0.1, 0.9]
        d_selected = 64.0
        for p in plist:
            if str(p.get("id")) in ("d_k", "dk") and isinstance(p.get("default"), (int, float)) and not isinstance(p.get("default"), bool):
                d_selected = max(1.0, min(512.0, float(p["default"])))
        grid = [1.0, 2.0, 4.0, 8.0, 16.0, 24.0, 32.0, 48.0, 64.0, 96.0, 128.0]
        if all(abs(d_selected - g) > 1e-9 for g in grid):
            grid.append(round(d_selected, 2))
        pts: list[dict[str, float]] = []
        for d in sorted(set(grid)):
            rel = math.sqrt(d / d_selected)
            scaled = _softmax_max([(z * rel) / math.sqrt(d) for z in base_z])
            pts.append({"x": float(d), "y": scaled})
        return pts
    if k == "inverse_split":
        d_model = 512.0
        h_selected = 8.0
        for p in plist:
            pid = str(p.get("id"))
            if pid == "d_model" and isinstance(p.get("default"), (int, float)) and not isinstance(p.get("default"), bool):
                d_model = max(64.0, float(p["default"]))
            if pid in ("h", "heads", "n_heads") and isinstance(p.get("default"), (int, float)) and not isinstance(p.get("default"), bool):
                h_selected = max(1.0, min(32.0, round(float(p["default"]))))
        h_max = max(2, int(round(h_selected)))
        return [{"x": float(h), "y": round(d_model / h, 2)} for h in range(1, h_max + 1)]
    if k == "warmup_schedule":
        d_model = 512.0
        warmup = 4000.0
        for p in plist:
            pid = str(p.get("id"))
            if pid == "d_model" and isinstance(p.get("default"), (int, float)) and not isinstance(p.get("default"), bool):
                d_model = max(64.0, float(p["default"]))
            if pid in ("warmup", "warmup_steps") and isinstance(p.get("default"), (int, float)) and not isinstance(p.get("default"), bool):
                warmup = max(100.0, float(p["default"]))
        pts = []
        for step in (500, 1000, 2000, 4000, 8000, 16000, 32000):
            lr = (d_model ** -0.5) * min(step ** -0.5, step * (warmup ** -1.5))
            pts.append({"x": float(step), "y": round(lr, 6)})
        return pts
    return []


def _curve_signature(points: Any) -> tuple[tuple[float, float], ...]:
    out: list[tuple[float, float]] = []
    for point in _as_list(points):
        if not isinstance(point, dict):
            continue
        x, y = point.get("x"), point.get("y")
        if isinstance(x, (int, float)) and isinstance(y, (int, float)) and not isinstance(x, bool) and not isinstance(y, bool):
            out.append((round(float(x), 4), round(float(y), 4)))
    return tuple(out)


def _kernel_applicability(ir: dict[str, Any]) -> dict[str, bool]:
    """Detect named math kernels from equations, terms and structural fields."""
    data = _as_dict(ir)
    equations = [e for e in _as_list(data.get("equations")) if isinstance(e, dict)]
    parts: list[str] = []
    raw_parts: list[str] = []
    term_set: set[str] = set()
    for eq in equations:
        raw = _str_or(eq.get("raw_latex"))
        context = _str_or(eq.get("context"))
        terms = _str_list(eq.get("terms"))
        raw_parts.append(raw)
        parts.extend([raw, context, " ".join(terms)])
        for term in terms:
            term_set.add(str(term).strip().lower())
    structural = _as_dict(data.get("structural"))
    for key in ("mechanism_summary", "causal_dynamics"):
        parts.append(_str_or(structural.get(key)))
    for key in ("mechanism_tags", "state_variables", "failure_modes", "domain_tags"):
        parts.extend(_str_list(structural.get(key)))
    solvent = _as_dict(structural.get("solvent"))
    parts.extend(_str_or(v) for v in solvent.values())
    for triple in _as_list(structural.get("causal_triples")):
        if isinstance(triple, dict):
            parts.extend(_str_or(triple.get(k)) for k in ("cause", "effect", "relation"))
    for pre in _as_list(structural.get("prerequisites")):
        if isinstance(pre, dict):
            parts.extend([_str_or(pre.get("name")), _str_or(pre.get("description"))])
    hay = " ".join(p for p in parts if p).lower()
    eq_blob = " ".join(p for p in raw_parts if p).lower()
    softmax = "softmax" in hay and bool(re.search(r"d[_ ]?k|sqrt|scal|attention|temperature", hay))
    warmup = "warmup" in hay or "lrate" in hay or ("learning rate" in hay and "schedule" in hay)
    inverse_split = bool(
        re.search(r"d[_\s]*(?:\{\\?[^}]*model[^}]*\}|model)\s*/\s*h\b", hay)
        or re.search(r"d_?k\s*=\s*d_?model\s*/\s*h", hay)
        or re.search(r"multi-?head|multihead|head\s+decomposition|head_?\{?i\b|per[- ]head", hay)
        or ("d_model" in hay and "h" in term_set and ("d_k" in term_set or "head" in hay))
        or ("d_model" in hay and "head" in hay and re.search(r"split|decomposition|concat", hay) is not None)
        or ("d_model" in eq_blob and "head" in hay)
    )
    return {"softmax_scaling": softmax, "inverse_split": inverse_split, "warmup_schedule": warmup}


def _grounding_ir(ir: dict[str, Any]) -> dict[str, Any]:
    """Include figure analysis & hotspot prose in IR copy used for grounding checks."""
    if not isinstance(ir, dict):
        return {}
    extra_blocks = list(ir.get("blocks") or [])
    for fig in _as_list(ir.get("figures")):
        if not isinstance(fig, dict):
            continue
        analysis = _as_dict(fig.get("analysis"))
        chunks = [
            _str_or(fig.get("caption")),
            _str_or(analysis.get("trend_summary")),
            _str_or(analysis.get("uncertainty_notes")),
            json.dumps(analysis.get("axis") or {}, ensure_ascii=False),
            json.dumps(analysis.get("series") or [], ensure_ascii=False),
        ]
        for hs in _as_list(fig.get("hotspots")):
            if isinstance(hs, dict):
                chunks.append(_str_or(hs.get("label")))
                chunks.append(_str_or(hs.get("explanation")))
        joined = " ".join(c for c in chunks if c)
        if joined:
            extra_blocks.append({"id": f"_fig_ground_{fig.get('id')}", "text": joined})
    out = dict(ir)
    out["blocks"] = extra_blocks
    return out


def _math_latex_placeholder() -> str:
    return ""


# ────────────────────────────────────────────────────────────────────────────
# Deterministic blueprint
# ────────────────────────────────────────────────────────────────────────────

_ANALOGY_TEMPLATES: dict[str, dict[str, Any]] = {
    "feedback_loop": {
        "source_domain": "Control engineering",
        "example": "A home thermostat cycling the heater",
        "schema": "A sensor measures the gap to a target, and that gap feeds back to adjust the actuator.",
        "mapping": [
            ("Measured gap (thermostat sensor)", "The paper's tracked state variable", "Both compare a current state against a target condition"),
            ("Heater actuator", "The paper's corrective mechanism", "Both apply a correction proportional to the observed gap"),
            ("Room temperature drift", "Uncontrolled background variation", "Both introduce disturbances the loop must tolerate"),
        ],
        "disanalogies": [
            "A thermostat has a single scalar target, whereas the paper's mechanism may couple several interacting quantities.",
            "Home heating is physically local and slow, so delay and noise patterns differ from the paper's stated setting.",
            "The thermostat metaphor hides the paper's scope conditions and failure modes.",
        ],
    },
    "amortized_bottleneck": {
        "source_domain": "Manufacturing",
        "example": "A factory line with one slow workstation",
        "schema": "A fixed costly step is reused or cached so its cost is spread across many cheap operations.",
        "mapping": [
            ("Slow workstation setup", "The expensive reusable component", "Both pay a large one-time cost before many uses"),
            ("Batch of identical parts", "Repeated downstream queries", "Both amortize the setup across repeated work"),
            ("Queue building before the station", "The bottleneck the paper tries to relieve", "Both concentrate delay at the shared step"),
        ],
        "disanalogies": [
            "Factory parts are interchangeable, while the paper's inputs may vary in ways that reduce reuse.",
            "A production line can buffer inventory, whereas the paper's setting may face memory or latency limits.",
            "The analogy does not capture the paper's stated failure modes under distribution shift.",
        ],
    },
    "minimax_equilibrium": {
        "source_domain": "Game theory",
        "example": "Two players choosing mixed strategies in a simple game",
        "schema": "Each side chooses a strategy anticipating the other, and the stable point balances worst-case outcomes.",
        "mapping": [
            ("Player choosing a mixed strategy", "The paper's optimizing agent or learner", "Both select behavior against an adversarial counterpart"),
            ("Worst-case payoff", "The paper's robustness objective", "Both evaluate decisions by their weakest-case result"),
            ("Equilibrium mix", "The paper's balanced operating point", "Both settle where no side gains by deviating alone"),
        ],
        "disanalogies": [
            "A two-player game assumes clear opponents, while the paper's uncertainty may not behave like a rational adversary.",
            "Equilibrium analysis focuses on stable points, so it can miss transient dynamics the paper measures.",
            "The analogy ignores the paper's specific constraints and cost terms.",
        ],
    },
    "phase_transition": {
        "source_domain": "Physics",
        "example": "Water changing from liquid to ice as temperature drops",
        "schema": "A smooth change in a control parameter produces a sharp qualitative change in collective behavior.",
        "mapping": [
            ("Temperature control parameter", "The paper's operating parameter", "Both tune how strongly one effect dominates"),
            ("Ordered ice lattice", "The paper's structured regime", "Both emerge suddenly beyond a threshold"),
            ("Disordered liquid", "The paper's baseline regime", "Both persist until the control parameter crosses over"),
        ],
        "disanalogies": [
            "Physical phase transitions conserve energy and matter, while the paper's system may have no such conservation law.",
            "Thermodynamic limits are exact in physics, whereas the paper's threshold may depend on finite-size or data details.",
            "The analogy does not explain the paper's stated mechanism or its failure modes.",
        ],
    },
    "sparse_credit_assignment": {
        "source_domain": "Education",
        "example": "Coaching a team when only the final score is visible",
        "schema": "A delayed aggregate outcome must be attributed back to many earlier individual actions.",
        "mapping": [
            ("Final score", "The paper's aggregate feedback signal", "Both arrive after many contributing decisions"),
            ("Player actions during the game", "The paper's intermediate steps", "Both need credit or blame despite noisy feedback"),
            ("Coach reviewing the recording", "The paper's credit assignment method", "Both reconstruct which actions mattered"),
        ],
        "disanalogies": [
            "A coach can watch a recording, whereas the paper's learner may only observe a scalar outcome.",
            "Team sports credit is partly social, while the paper's mechanism is formal and reproducible.",
            "The analogy omits the paper's precise assumptions about feedback delay and variance.",
        ],
    },
    "rate_distortion_tradeoff": {
        "source_domain": "Information theory",
        "example": "Compressing a photo to a smaller file size",
        "schema": "Reducing the amount of stored information trades off against distortion in what can be reconstructed.",
        "mapping": [
            ("File size budget", "The paper's capacity or resource limit", "Both bound how much information can be kept"),
            ("Image fidelity loss", "The paper's error or distortion measure", "Both grow as the budget becomes tighter"),
            ("Compression codec", "The paper's encoding mechanism", "Both choose what detail to preserve under a limit"),
        ],
        "disanalogies": [
            "Photo compression has a fixed perceptual quality target, while the paper's trade-off may involve learned representations.",
            "The codec analogy assumes a stationary source distribution, which the paper's setting may violate.",
            "The analogy does not capture the paper's stated optimization objective in full.",
        ],
    },
    "annealing_schedule": {
        "source_domain": "Materials science",
        "example": "Slowly cooling heated metal to settle into a stable structure",
        "schema": "Gradually reducing a noise or temperature parameter lets a system settle into a low-energy configuration.",
        "mapping": [
            ("Cooling rate", "The paper's schedule or step-size control", "Both determine how fast exploration is reduced"),
            ("Metal crystal grains", "The paper's learned parameters or states", "Both reorganize as the schedule progresses"),
            ("Trapped defects from fast cooling", "The paper's poor local outcomes", "Both arise when the schedule moves too quickly"),
        ],
        "disanalogies": [
            "Heated metal follows physical energy minimization, while the paper's objective may be non-convex and data dependent.",
            "Materials annealing has no training data, so generalization effects in the paper have no counterpart.",
            "The analogy does not specify the paper's actual schedule or stopping rule.",
        ],
    },
    "credit_delay": {
        "source_domain": "Animal training",
        "example": "Praising a puppy long after it sat down",
        "schema": "An outcome arrives after a delay, so linking it to the right earlier action becomes ambiguous.",
        "mapping": [
            ("Delayed praise", "The paper's delayed feedback signal", "Both arrive after intermediate actions are finished"),
            ("Puppy's earlier action", "The action that should receive credit", "Both must be linked to a later outcome"),
            ("Training timeline", "The paper's sequence of decisions", "Both create ambiguity as the gap grows"),
        ],
        "disanalogies": [
            "Animal training relies on social cues, while the paper's feedback is formal and numeric.",
            "A trainer can shorten the delay, whereas the paper's setting may have a fixed delay structure.",
            "The analogy does not capture the paper's stated assumptions about credit variance.",
        ],
    },
    "symmetry_breaking": {
        "source_domain": "Everyday life",
        "example": "A spinning coin landing on one side",
        "schema": "A symmetric starting state becomes an asymmetric outcome through a small perturbation.",
        "mapping": [
            ("Spinning coin", "The paper's symmetric initial condition", "Both begin without a preferred outcome"),
            ("Tiny tilt in the toss", "The paper's symmetry-breaking perturbation", "Both select between otherwise equivalent options"),
            ("Landing side", "The paper's chosen branch or specialization", "Both become stable once the symmetry breaks"),
        ],
        "disanalogies": [
            "A coin toss is dominated by chance, whereas the paper's symmetry breaking may be systematic.",
            "The coin analogy has no learned representation, so the paper's training dynamics are missing.",
            "The analogy hides the paper's specific mechanism and its stated failure modes.",
        ],
    },
}

_GENERIC_ANALOGY_TEMPLATE: dict[str, Any] = {
    "source_domain": "General systems",
    "example": "A carefully tuned workshop workflow",
    "schema": "A repeating structure links a constraint, a compensating mechanism and an observable outcome.",
    "mapping": [
        ("Workshop constraint", "The paper's key constraint", "Both limit what the system can achieve directly"),
        ("Workflow adjustment", "The paper's mechanism", "Both compensate for the constraint in a structured way"),
        ("Finished output", "The paper's measured outcome", "Both reflect how well the adjustment works"),
    ],
    "disanalogies": [
        "A workshop workflow is designed by people, while the paper's mechanism emerges from a formal procedure with its own assumptions.",
        "Everyday examples hide edge cases and quantitative trade-offs that the paper's setting exposes.",
        "The analogy does not capture the paper's stated scope conditions or failure modes.",
    ],
}

_TWIN_LIBRARY: dict[str, list[dict[str, str]]] = {
    "feedback_loop": [
        {"domain": "Ecology", "example": "Predator and prey populations regulating each other", "structure": "Population change feeds back into its own future growth."},
        {"domain": "Economics", "example": "Central bank reacting to inflation readings", "structure": "A measured gap triggers a corrective policy adjustment."},
    ],
    "amortized_bottleneck": [
        {"domain": "Manufacturing", "example": "Shared tooling setup before a production batch", "structure": "One costly preparation serves many repeated operations."},
        {"domain": "Computer systems", "example": "A lookup cache in front of a slow database", "structure": "A reusable result absorbs the cost of repeated requests."},
    ],
    "minimax_equilibrium": [
        {"domain": "Security planning", "example": "Defending a network against worst-case intrusion paths", "structure": "A strategy is chosen to limit the strongest counter-move."},
        {"domain": "Evolutionary biology", "example": "Competing species balancing resource strategies", "structure": "Stable coexistence arises from mutual best responses."},
    ],
    "phase_transition": [
        {"domain": "Ecology", "example": "A lake flipping from clear to murky water", "structure": "A gradual driver pushes a system across a sharp regime boundary."},
        {"domain": "Social systems", "example": "A behavior spreading rapidly after a tipping point", "structure": "Small local changes trigger a collective shift in state."},
    ],
    "sparse_credit_assignment": [
        {"domain": "Education", "example": "Attributing a team score to individual contributions", "structure": "An aggregate outcome must be traced back to many separate actions."},
        {"domain": "Sports analytics", "example": "Rating players from sparse match highlights", "structure": "A delayed summary signal is decomposed into component effects."},
    ],
    "rate_distortion_tradeoff": [
        {"domain": "Audio engineering", "example": "Streaming music at a lower bitrate", "structure": "Fewer bits reduce fidelity but keep the signal usable."},
        {"domain": "Cartography", "example": "Simplified maps for faster rendering", "structure": "Geometry is coarsened to fit a size budget."},
    ],
    "annealing_schedule": [
        {"domain": "Operations research", "example": "Cooling a factory schedule search from broad to local moves", "structure": "Exploration narrows gradually until a stable configuration forms."},
        {"domain": "Metallurgy", "example": "Tempering glass to relieve internal stress", "structure": "Controlled cooling removes unstable configurations."},
    ],
    "credit_delay": [
        {"domain": "Finance", "example": "Attributing portfolio changes to trades made weeks earlier", "structure": "Outcomes arrive late and must be matched to earlier decisions."},
        {"domain": "Education", "example": "Feedback on a project turned in long before grading", "structure": "A delayed judgement makes credit assignment ambiguous."},
    ],
    "symmetry_breaking": [
        {"domain": "Biology", "example": "Embryo cells choosing left-right body axes", "structure": "A symmetric starting state resolves into distinct roles."},
        {"domain": "Economics", "example": "Markets converging on one standards format", "structure": "Small early differences select among equivalent options."},
    ],
}

_GENERIC_TWINS: list[dict[str, str]] = [
    {"domain": "Engineering", "example": "A reusable component absorbing repeated demand", "structure": "A shared structure carries load for many downstream steps."},
    {"domain": "Biology", "example": "A homeostatic loop holding a variable near a set point", "structure": "Feedback reduces the gap between current and target state."},
    {"domain": "Economics", "example": "Incentives shifting behavior at a system boundary", "structure": "A local rule produces an aggregate pattern."},
]


def _deterministic_analogy(
    *,
    ir: dict[str, Any],
    calibration: Any,
    personal_context: Any,
    analogies: list[Any],
) -> dict[str, Any]:
    structural = _as_dict(ir.get("structural"))
    tags = _str_list(structural.get("mechanism_tags"))
    tag = tags[0] if tags else (_str_list(structural.get("domain_tags"))[0] if _str_list(structural.get("domain_tags")) else "mechanism")
    tag_slug = slugify(tag) or "mechanism"
    template = _ANALOGY_TEMPLATES.get(tag) or _GENERIC_ANALOGY_TEMPLATE
    anchors = _anchor_domains(personal_context, calibration)
    source_domain = anchors[0][1] if anchors and anchors[0][1] else template["source_domain"]
    target_domain = _first_nonempty(*_str_list(structural.get("domain_tags")), source_domain if source_domain != template["source_domain"] else "the paper's field")
    if not target_domain:
        target_domain = "the paper's field"
    eqs = [e for e in _as_list(ir.get("equations")) if isinstance(e, dict) and _str_or(e.get("raw_latex"))]
    symbols = [s for s in _as_list(ir.get("symbols")) if isinstance(s, dict) and _str_or(s.get("symbol"))]
    if eqs:
        raw = _str_or(eqs[0].get("raw_latex"))
        escape_hatch = (
            f"Formal constraint: the analogy stops where the paper's stated expression {raw} "
            "and its assumptions no longer hold."
        )
        term_notes = {}
    elif symbols:
        sym = _str_or(symbols[0].get("symbol"))
        dim = _first_nonempty(symbols[0].get("dimension"), symbols[0].get("unit"), symbols[0].get("name"))
        escape_hatch = (
            f"Formal constraint: the comparison stops at the dimensional and scope conditions "
            f"of {sym}" + (f" ({dim})" if dim else "") + "."
        )
    else:
        escape_hatch = "Formal constraint: the comparison stops where the paper's stated scope conditions and assumptions fail."
    mechanism = _first_nonempty(
        structural.get("mechanism_summary"),
        _as_dict(structural.get("solvent")).get("mechanism"),
        "the paper's stated mechanism",
    )
    failure_modes = _str_list(structural.get("failure_modes"))
    disanalogies = list(template["disanalogies"])
    if failure_modes:
        disanalogies.append(f"The analogy does not reproduce the paper's stated failure mode: {failure_modes[0]}.")
    # keep at least two concrete disanalogies, cap at four
    disanalogies = [d for d in disanalogies if d][:4]
    if len(disanalogies) < 2:
        disanalogies.extend(
            [
                "The anchor system has different boundary conditions than the paper's stated setting.",
                "The mapping hides quantitative trade-offs that the paper's formal treatment captures.",
            ][: 2 - len(disanalogies)]
        )
    mapping = []
    for idx, (role, mech, inv) in enumerate(template["mapping"]):
        anchor_role = f"{role} (anchored in {source_domain})" if idx == 0 and source_domain != template["source_domain"] else role
        mapping.append(
            {
                "source_role": anchor_role,
                "paper_mechanism": _first_nonempty(mech, mechanism),
                "shared_invariant": inv,
            }
        )
    schema_label = f"schema:{tag_slug}"
    schema_summary = _first_nonempty(mechanism, template["schema"])
    return {
        "analogy_id": f"analogy_det_{tag_slug}",
        "title": f"{template['example']} as a lens on the paper",
        "source_domain": source_domain,
        "target_domain": target_domain,
        "structural_mapping": mapping,
        "disanalogies": disanalogies,
        "formal_escape_hatch": escape_hatch,
        "schema_label": schema_label,
        "schema_summary": schema_summary,
        "transfer_prompt": (
            f"Where does this {str(tag).replace('_', ' ')} pattern appear outside the paper's field, "
            "and what technique from that domain could address the paper's stated limitation?"
        ),
        "confidence": 0.5,
        "source": "deterministic",
        "verifier": {"correspondence_ok": True, "breakdown_ok": True},
    }


def _normalize_analogy_card(
    raw: Any,
    *,
    index: int,
    fallback: dict[str, Any],
    ir: dict[str, Any],
) -> dict[str, Any]:
    card = copy.deepcopy(fallback)
    if isinstance(raw, dict):
        for key in (
            "analogy_id",
            "title",
            "source_domain",
            "target_domain",
            "formal_escape_hatch",
            "schema_label",
            "schema_summary",
            "transfer_prompt",
            "source",
        ):
            value = _str_or(raw.get(key))
            if value:
                # Never overwrite the provenance label with an analogy ID hash.
                if key == "source" and re.match(r"^analogy\s*:", value, re.I):
                    continue
                card[key] = value
        if raw.get("analogy_id") is None or not isinstance(raw.get("analogy_id"), str):
            card["analogy_id"] = f"analogy_{index + 1}"
        mapping = raw.get("structural_mapping")
        rows: list[dict[str, str]] = []
        if isinstance(mapping, list):
            for row in mapping:
                if isinstance(row, dict):
                    coerced = {
                        "source_role": _text(row.get("source_role")),
                        "paper_mechanism": _text(row.get("paper_mechanism")),
                        "shared_invariant": _text(row.get("shared_invariant")),
                    }
                    if coerced["source_role"] or coerced["paper_mechanism"] or coerced["shared_invariant"]:
                        rows.append(coerced)
        if rows:
            card["structural_mapping"] = rows
        dis = _str_list(raw.get("disanalogies"))
        if dis:
            card["disanalogies"] = dis
        if isinstance(raw.get("confidence"), (int, float)) and not isinstance(raw.get("confidence"), bool):
            card["confidence"] = max(0.0, min(1.0, float(raw["confidence"])))
        if isinstance(raw.get("verifier"), dict):
            card["verifier"] = {
                "correspondence_ok": bool(raw["verifier"].get("correspondence_ok", True)),
                "breakdown_ok": bool(raw["verifier"].get("breakdown_ok", True)),
            }
    # Mandatory completeness invariants.
    if not card.get("structural_mapping"):
        card["structural_mapping"] = copy.deepcopy(fallback["structural_mapping"])
    if not card.get("disanalogies") or len(card["disanalogies"]) < 2:
        existing = [d for d in _str_list(card.get("disanalogies")) if d]
        for d in fallback.get("disanalogies", []):
            if d not in existing and len(existing) < 2:
                existing.append(d)
        while len(existing) < 2:
            existing.append("The analogy has different boundary conditions than the paper's stated setting.")
        card["disanalogies"] = existing[:4]
    if not _str_or(card.get("formal_escape_hatch")):
        card["formal_escape_hatch"] = fallback["formal_escape_hatch"]
    if not _str_or(card.get("schema_label")):
        card["schema_label"] = fallback["schema_label"]
    if not _str_or(card.get("schema_summary")):
        card["schema_summary"] = fallback["schema_summary"]
    if not _str_or(card.get("transfer_prompt")):
        card["transfer_prompt"] = fallback["transfer_prompt"]
    if not _str_or(card.get("title")):
        card["title"] = fallback["title"]
    if not _str_or(card.get("source_domain")):
        card["source_domain"] = fallback["source_domain"]
    if not _str_or(card.get("target_domain")):
        card["target_domain"] = fallback["target_domain"]
    if not _str_or(card.get("analogy_id")):
        card["analogy_id"] = f"analogy_{index + 1}"
    return card


def _deterministic_radar(
    *,
    ir: dict[str, Any],
    cards: list[dict[str, Any]],
    calibration: Any,
) -> dict[str, Any]:
    structural = _as_dict(ir.get("structural"))
    tags = _str_list(structural.get("mechanism_tags"))
    tag = tags[0] if tags else "mechanism"
    schema_tag = _first_nonempty(
        cards[0].get("schema_label") if cards else "",
        f"schema:{slugify(tag)}",
    )
    twins = list(_TWIN_LIBRARY.get(tag) or _GENERIC_TWINS)
    # ensure at least two twins and prefer outside paper domain tags
    if len(twins) < 2:
        twins = (twins + _GENERIC_TWINS)[:2]
    twins = [dict(t) for t in twins[:3]]
    return {
        "schema_tag": schema_tag,
        "twins": twins,
        "transfer_prompt": (
            "Where does this pattern show up in a familiar domain, and which technique from there "
            "could address the paper's stated limitation?"
        ),
    }


def deterministic_blueprint(
    ir: dict[str, Any],
    calibration: Any,
    personal_context: Any,
    analogies: Any,
) -> dict[str, Any]:
    """Fully-populated blueprint derived solely from the IR/calibration/analogies."""
    data = normalize_ir(ir or {})
    meta = _as_dict(data.get("metadata"))
    structural = _as_dict(data.get("structural"))
    solvent = _as_dict(structural.get("solvent"))
    ladder = _as_dict(structural.get("abstract_ladder"))
    blocks = [b for b in _as_list(data.get("blocks")) if isinstance(b, dict)]
    block_by_id = {str(b.get("id")): b for b in blocks}
    ir_sections = [s for s in _as_list(data.get("sections")) if isinstance(s, dict)]
    if not ir_sections:
        ir_sections = [{"id": "sec_001", "title": "Paper", "blocks": [b.get("id") for b in blocks]}]
    default_tier = _default_tier(calibration)

    # ── Narrative core ───────────────────────────────────────────────────
    title = _first_nonempty(meta.get("title"), "Research paper explainer")
    abstract = _first_nonempty(meta.get("abstract"), "")
    one_sentence = _first_nonempty(
        solvent.get("purpose"),
        _first_sentence(abstract),
        structural.get("mechanism_summary"),
        solvent.get("background"),
        _first_nonempty(meta.get("title"), "This paper presents a structured mechanism with stated evidence."),
    )
    subtitle = _first_nonempty(
        " · ".join([p for p in [normalize_ws(meta.get("venue")), normalize_ws(meta.get("year"))] if p]),
        normalize_ws(meta.get("venue")),
        normalize_ws(meta.get("year")),
        "Interactive research explainer",
    )

    def tier_summary(tier: str, fallback_chain: tuple[Any, ...]) -> str:
        return _first_nonempty(ladder.get(tier), *fallback_chain)

    mechanism_summary = _first_nonempty(
        structural.get("mechanism_summary"),
        solvent.get("mechanism"),
    )
    tiers = {
        "eli12": {
            "summary": tier_summary(
                "eli12",
                (
                    solvent.get("purpose"),
                    one_sentence,
                    "This paper explains one main idea in plain language.",
                ),
            ),
            "sections": [],
        },
        "first_principles": {
            "summary": tier_summary(
                "first_principles",
                (
                    solvent.get("background"),
                    mechanism_summary,
                    one_sentence,
                ),
            ),
            "sections": [],
        },
        "practitioner": {
            "summary": tier_summary(
                "practitioner",
                (
                    solvent.get("mechanism"),
                    solvent.get("findings"),
                    mechanism_summary,
                    one_sentence,
                ),
            ),
            "sections": [],
        },
        "critic": {
            "summary": tier_summary(
                "critic",
                (
                    solvent.get("findings"),
                    _str_list(structural.get("failure_modes"))[0] if _str_list(structural.get("failure_modes")) else "",
                    "Critically examine the paper's stated assumptions, scope conditions and failure modes.",
                ),
            ),
            "sections": [],
        },
    }

    # ── Figures / equations / tables / sections ──────────────────────────
    figures = [f for f in _as_list(data.get("figures")) if isinstance(f, dict)]
    fig_by_id = {str(f.get("id")): f for f in figures if f.get("id")}
    equations = [e for e in _as_list(data.get("equations")) if isinstance(e, dict)]
    eq_by_id = {str(e.get("id")): e for e in equations if e.get("id")}
    symbols = [s for s in _as_list(data.get("symbols")) if isinstance(s, dict) and _str_or(s.get("symbol"))]
    references = [r for r in _as_list(data.get("references")) if isinstance(r, dict)]
    prereqs = [p for p in _as_list(structural.get("prerequisites")) if isinstance(p, dict)]
    rhetorical = [r for r in _as_list(data.get("rhetorical_units")) if isinstance(r, dict)]

    fig_ids = list(fig_by_id.keys())
    eq_ids = list(eq_by_id.keys())
    generated_sections: list[dict[str, Any]] = []
    figure_section: dict[str, str] = {}
    section_poe: dict[str, str] = {}

    def _clip(text: Any, limit: int = 900) -> str:
        clean = normalize_ws(text)
        if len(clean) <= limit:
            return clean
        cut = clean[:limit]
        boundary = max(cut.rfind(". "), cut.rfind("; "), cut.rfind(" "))
        if boundary > limit * 0.6:
            cut = cut[:boundary]
        return cut.rstrip(" ,;:") + "…"

    def _section_texts(sec: dict[str, Any]) -> str:
        texts: list[str] = []
        for bid in _as_list(sec.get("blocks")):
            block = block_by_id.get(str(bid))
            if block and _str_or(block.get("text")):
                texts.append(str(block["text"]).strip())
        if not texts:
            sid = str(sec.get("id") or "")
            texts = [
                str(b.get("text")).strip()
                for b in blocks
                if sid and str(b.get("section_id") or "") == sid and _str_or(b.get("text"))
            ]
        return normalize_ws(" ".join(texts))

    def _pick_ir_sections(pattern: str, *, exclude: set[str] | None = None, limit: int = 2) -> list[tuple[str, str]]:
        regex = re.compile(pattern, re.IGNORECASE)
        excluded = {str(x).lower() for x in (exclude or set())}
        picked: list[tuple[str, str]] = []
        for sec in ir_sections:
            title = _first_nonempty(sec.get("title"), "")
            sid = str(sec.get("id") or "")
            if not title or sid.lower() in excluded or title.lower() in excluded or title.lower() in ("paper", "abstract"):
                continue
            if regex.search(title):
                text = _section_texts(sec)
                if text:
                    picked.append((title, _clip(text, 650)))
            if len(picked) >= limit:
                break
        return picked

    def _claim_bullets(types: set[str], *, limit: int = 6) -> list[str]:
        bullets: list[str] = []
        for unit in rhetorical:
            if str(unit.get("type") or "").lower() not in types:
                continue
            text = _clip(unit.get("text") or unit.get("quote"), 220)
            quote = _clip(unit.get("quote"), 220)
            if not text:
                continue
            line = f"- {text}"
            if quote and quote.lower() not in text.lower():
                line += f" *(“{quote}”)*"
            scopes = _str_list(unit.get("scope_conditions"))
            if scopes:
                line += f" — _scope: {_clip(scopes[0], 100)}_"
            if line not in bullets:
                bullets.append(line)
            if len(bullets) >= limit:
                break
        return bullets

    used_ir_titles: set[str] = set()
    # 1) Overview & motivation
    overview_parts: list[str] = []
    if abstract:
        overview_parts.append(_clip(abstract, 850))
    if solvent.get("background") or solvent.get("purpose"):
        overview_parts.append(
            _clip(
                " ".join(
                    p for p in (
                        _str_or(solvent.get("background")),
                        _str_or(solvent.get("purpose")),
                    ) if p
                ),
                500,
            )
        )
    if mechanism_summary:
        overview_parts.append(f"**Core idea.** {_clip(mechanism_summary, 420)}")
    generated_sections.append(
        {
            "id": "overview",
            "title": "Overview & Motivation",
            "tier_focus": "eli12" if default_tier == "eli12" else "first_principles",
            "body_md": "\n\n".join(p for p in overview_parts if p) or _clip(one_sentence, 700),
            "figure_ids": [],
            "equation_ids": [],
            "micro_experiment_ids": [],
            "quiz_ids": [],
            "source_refs": [],
        }
    )

    # 2) Core mechanism
    mechanism_parts = []
    if solvent.get("mechanism") or mechanism_summary:
        mechanism_parts.append(f"**How it works.** {_clip(_first_nonempty(solvent.get('mechanism'), mechanism_summary), 750)}")
    if structural.get("causal_dynamics"):
        mechanism_parts.append(_clip(structural.get("causal_dynamics"), 420))
    triples = [t for t in _as_list(structural.get("causal_triples")) if isinstance(t, dict)][:4]
    if triples:
        rows = []
        for t in triples:
            cause = _clip(t.get("cause"), 110)
            effect = _clip(t.get("effect"), 110)
            rel = _clip(t.get("relation") or "affects", 40)
            if cause and effect:
                rows.append(f"- **{cause}** {rel} **{effect}**")
        if rows:
            mechanism_parts.append("\n".join(rows))
    state_vars = _str_list(structural.get("state_variables"))
    if state_vars:
        mechanism_parts.append("**Key state variables:** " + ", ".join(_clip(v, 60) for v in state_vars[:6]) + ".")
    tag_list = _str_list(structural.get("mechanism_tags"))
    if tag_list:
        mechanism_parts.append("**Structural tags:** " + ", ".join(f"`{t}`" for t in tag_list[:5]) + ".")
    generated_sections.append(
        {
            "id": "mechanism",
            "title": "Core Mechanism",
            "tier_focus": "first_principles",
            "body_md": "\n\n".join(p for p in mechanism_parts if p) or _clip(mechanism_summary or one_sentence, 700),
            "figure_ids": [],
            "equation_ids": [],
            "micro_experiment_ids": [],
            "quiz_ids": [],
            "source_refs": [],
        }
    )

    # 3) Method & architecture (source sections, tightly excerpted)
    method_parts: list[str] = []
    method_picks = _pick_ir_sections(
        r"method|model|architect|approach|design|algorithm|framework|formulat|encoder|decoder|attention|network|mechanism|pipeline|system",
        limit=3,
    )
    for sec_title, text in method_picks:
        used_ir_titles.add(sec_title.lower())
        method_parts.append(f"**{sec_title}.** {text}")
    if not method_parts:
        method_parts.append(_clip(_first_nonempty(solvent.get("mechanism"), mechanism_summary, abstract), 1200))
    generated_sections.append(
        {
            "id": "method",
            "title": "Method & Architecture",
            "tier_focus": "practitioner",
            "body_md": "\n\n".join(method_parts),
            "figure_ids": [],
            "equation_ids": [],
            "micro_experiment_ids": [],
            "quiz_ids": [],
            "source_refs": [],
        }
    )

    # 4) Equations & formal structure
    if eq_ids:
        eq_lines: list[str] = []
        for eq in equations[:12]:
            label = _str_or(eq.get("label"), str(eq.get("id")))
            ctx = _clip(eq.get("context") or "Formal relation used by the paper's stated mechanism.", 220)
            eq_lines.append(f"- **Equation {label}:** {ctx}")
        symbol_bits = []
        for sym in symbols[:12]:
            sym_name = _str_or(sym.get("name"), _str_or(sym.get("symbol")))
            sym_role = _str_or(sym.get("role"), "")
            if sym_name:
                symbol_bits.append(f"`{_str_or(sym.get('symbol'))}` = {sym_name}" + (f" ({sym_role})" if sym_role else ""))
        eq_body = "\n".join(eq_lines)
        if symbol_bits:
            eq_body += "\n\n**Symbols:** " + "; ".join(symbol_bits) + "."
        dissected = False
        for eq in equations[:12]:
            if _str_or(eq.get("crop_relpath")):
                dissected = True
                break
        eq_body += "\n\nUse the linked equation cards below to inspect each symbol and its cross-references."
        generated_sections.append(
            {
                "id": "equations",
                "title": "Equations & Formal Structure",
                "tier_focus": "first_principles",
                "body_md": eq_body,
                "figure_ids": [],
                "equation_ids": list(eq_ids),
                "micro_experiment_ids": [],
                "quiz_ids": [],
                "source_refs": [],
            }
        )
    else:
        dissected = False

    # 5) Evidence & results
    evidence_parts: list[str] = []
    for sec_title, text in _pick_ir_sections(
        r"result|experiment|evaluat|ablation|analysis|benchmark|case study|performance|comparison",
        exclude=used_ir_titles,
        limit=3,
    ):
        used_ir_titles.add(sec_title.lower())
        evidence_parts.append(f"**{sec_title}.** {text}")
    claim_bullets = _claim_bullets({"evidence", "ablation", "baseline", "claim", "method"}, limit=6)
    if claim_bullets:
        evidence_parts.append("**Grounded claims from the paper:**\n" + "\n".join(claim_bullets))
    if not evidence_parts:
        evidence_parts.append(
            _clip(
                _first_nonempty(
                    solvent.get("findings"),
                    "The source document does not expose a separate results section; inspect the linked tables and source references.",
                ),
                800,
            )
        )
    generated_sections.append(
        {
            "id": "evidence",
            "title": "Evidence & Results",
            "tier_focus": "practitioner",
            "body_md": "\n\n".join(evidence_parts),
            "figure_ids": [],
            "equation_ids": [],
            "micro_experiment_ids": [],
            "quiz_ids": [],
            "source_refs": [],
        }
    )

    # 6) Limitations, assumptions & scope
    limitation_parts: list[str] = []
    failure_modes = _str_list(structural.get("failure_modes"))
    if failure_modes:
        limitation_parts.append("**Where the mechanism breaks:**\n" + "\n".join(f"- {_clip(fm, 200)}" for fm in failure_modes[:5]))
    scope_bullets = _claim_bullets({"limitation", "caveat", "assumption"}, limit=5)
    if scope_bullets:
        limitation_parts.append("**Stated scope conditions and caveats:**\n" + "\n".join(scope_bullets))
    if solvent.get("findings"):
        limitation_parts.append(f"**Reported findings (with scope):** {_clip(solvent.get('findings'), 420)}")
    if not limitation_parts:
        limitation_parts.append(
            "Treat any claim as bounded by the paper's stated assumptions, dataset and evaluation regime; check the equations and scope conditions before transferring results."
        )
    generated_sections.append(
        {
            "id": "limitations",
            "title": "Limitations & Scope",
            "tier_focus": "critic",
            "body_md": "\n\n".join(limitation_parts),
            "figure_ids": [],
            "equation_ids": [],
            "micro_experiment_ids": [],
            "quiz_ids": [],
            "source_refs": [],
        }
    )

    # 7) Cross-domain connections (analogy cards follow in the sandbox/end panel)
    anchor_bits = _str_list(_as_dict(calibration).get("anchor_domains"))
    connection_text = (
        "The structural mapping cards at the end translate this paper's causal mechanism into "
        + (
            "your anchor domains (" + ", ".join(a.replace("_", " ") for a in anchor_bits[:3]) + ")."
            if anchor_bits
            else "other fields, while making each analogy's breakdown conditions explicit."
        )
    )
    future_bullets = _claim_bullets({"open_question", "future_work", "hypothesis"}, limit=4)
    if future_bullets:
        connection_text += "\n\n**Open questions and next steps from the paper:**\n" + "\n".join(future_bullets)
    generated_sections.append(
        {
            "id": "connections",
            "title": "Cross-Domain Connections & Next Steps",
            "tier_focus": "critic" if default_tier == "critic" else "practitioner",
            "body_md": connection_text,
            "figure_ids": [],
            "equation_ids": [],
            "micro_experiment_ids": [],
            "quiz_ids": [],
            "source_refs": [],
        }
    )

    # Distribute figures across the most relevant narrative sections.
    section_by_id = {sec["id"]: sec for sec in generated_sections}
    figure_targets = ["mechanism", "method", "method", "evidence", "evidence", "method", "evidence", "mechanism"]
    for i, fid in enumerate(fig_ids):
        target_id = figure_targets[min(i, len(figure_targets) - 1)]
        if target_id not in section_by_id or not section_by_id[target_id]["body_md"].strip():
            target_id = "overview"
        section_by_id[target_id]["figure_ids"].append(fid)
        figure_section[fid] = target_id

    # Ensure every equation is referenced (equations section when present).
    if eq_ids and "equations" not in section_by_id:
        section_by_id["mechanism"]["equation_ids"].extend(eq_ids)

    # ── Equation dissections ─────────────────────────────────────────────
    symbol_by_name: dict[str, dict[str, Any]] = {}
    for sym in symbols:
        symbol_by_name[str(sym.get("symbol")).strip()] = sym
    equation_dissections: list[dict[str, Any]] = []
    for eq in equations:
        eq_id = str(eq.get("id"))
        label = _str_or(eq.get("label"), "equation")
        raw = _str_or(eq.get("raw_latex"))
        context = _str_or(eq.get("context"))
        terms = [t for t in _str_list(eq.get("terms")) if not raw or _symbol_in_latex(t, raw)]
        if not terms:
            # discover known symbols mentioned in the expression
            for sym_name in symbol_by_name:
                if sym_name and _symbol_in_latex(sym_name, raw) and sym_name not in terms:
                    terms.append(sym_name)
            terms = terms[:10]
        term_notes: dict[str, str] = {}
        units: dict[str, str] = {}
        for term in terms:
            sym = symbol_by_name.get(term)
            if sym is None:
                sym = symbol_by_name.get(str(term).rstrip("_"))
            if sym is None:
                continue
            note = _symbol_meaning_note(sym, symbol=term)
            dim = _first_nonempty(sym.get("dimension"), sym.get("unit"))
            term_notes[term] = note
            if dim:
                units[term] = dim
        if not term_notes:
            fallback_terms = [s for s in symbol_by_name if s and _symbol_in_latex(s, raw)][:6]
            for term in fallback_terms:
                sym = symbol_by_name[term]
                term_notes[term] = _symbol_meaning_note(sym, symbol=term)
                dim = _first_nonempty(sym.get("dimension"), sym.get("unit"))
                if dim:
                    units[term] = dim
        steps: list[str] = []
        if context:
            steps.append(_strip_step_prefix(context))
        verification = _as_dict(eq.get("verification"))
        for key in ("notes", "summary", "detail", "status"):
            vtext = verification.get(key)
            if isinstance(vtext, str) and vtext.strip():
                cleaned_v = _strip_step_prefix(vtext)
                if cleaned_v and cleaned_v != (steps[0] if steps else ""):
                    steps.append(cleaned_v)
                break
        if not steps:
            steps.append(
                f"{label} states a formal relationship among the paper's defined symbols."
                if label
                else "The paper states a formal relationship among its defined symbols."
            )
        raw_lower = raw.lower()
        if "ffn" in raw_lower or "max(0" in raw_lower or "feed-forward" in raw_lower:
            title_text = "Position-wise feed-forward network"
        elif "pe_{" in raw_lower or "pe_" in raw_lower:
            if "cos" in raw_lower:
                title_text = "Sinusoidal positional encoding (cosine)"
            elif "sin" in raw_lower:
                title_text = "Sinusoidal positional encoding (sine)"
            else:
                title_text = "Positional encoding"
        elif "lrate" in raw_lower or "warmup" in raw_lower:
            title_text = "Learning-rate warmup schedule"
        else:
            title_text = f"Equation {label}" if label else "Equation"
        equation_dissections.append(
            {
                "equation_id": eq_id,
                "title": title_text,
                "steps": steps,
                "term_notes": term_notes,
                "units": units,
            }
        )

    # ── Figure overlays ──────────────────────────────────────────────────
    figure_overlays: list[dict[str, Any]] = []
    for fig in figures:
        fid = str(fig.get("id"))
        label = _str_or(fig.get("label"), "figure")
        caption = _str_or(fig.get("caption"))
        analysis = _as_dict(fig.get("analysis"))
        trend = _first_nonempty(analysis.get("trend_summary"), caption, f"{label} highlights the paper's stated evidence.")
        hotspots: list[dict[str, Any]] = []
        raw_fig_hotspots = [hs for hs in _as_list(fig.get("hotspots"))[:10] if isinstance(hs, dict)]
        for j, hs in enumerate(raw_fig_hotspots):
            bbox = [float(v) for v in _as_list(hs.get("bbox_norm"))[:4] if isinstance(v, (int, float))] if len(_as_list(hs.get("bbox_norm"))) >= 4 else []
            x, y, w, h = 0.1 + (j % 3) * 0.28, 0.12 + (j // 3) * 0.3, 0.24, 0.22
            if len(bbox) == 4:
                b0, b1, b2, b3 = bbox
                if 0.0 <= b0 <= 1.0 and 0.0 <= b1 <= 1.0 and b2 <= 1.0 and b3 <= 1.0 and b2 > b0 and b3 > b1:
                    x, y, w, h = b0, b1, max(0.02, b2 - b0), max(0.02, b3 - b1)
                else:
                    x, y, w, h = b0, b1, b2, b3
            if max(x, y, w, h) > 1.5:
                scale = max(x + w, y + h, 1.0)
                if scale > 1.5:
                    x, y, w, h = x / scale, y / scale, w / scale, h / scale
            x = min(max(x, 0.0), 0.9)
            y = min(max(y, 0.0), 0.9)
            w = min(max(w, 0.04), 1.0 - x)
            h = min(max(h, 0.04), 1.0 - y)
            hs_label = _first_nonempty(hs.get("label"), "Annotated region")
            hs_explain = _first_nonempty(hs.get("explanation"), caption, trend)
            hs_id = _str_or(hs.get("id"), f"{fid}_hs_{j + 1}")
            hotspots.append(
                {
                    "id": hs_id,
                    "label": hs_label,
                    "x": round(x, 4),
                    "y": round(y, 4),
                    "w": round(w, 4),
                    "h": round(h, 4),
                    "explanation": hs_explain,
                    "bbox_locked": len(bbox) == 4,
                }
            )
        plot_type = str(analysis.get("plot_type") or "").lower()
        series_list = [s for s in _as_list(analysis.get("series")) if isinstance(s, dict)]
        series_points: list[dict[str, float]] = []
        for s_item in series_list:
            vals = [float(v) for v in _as_list(s_item.get("values")) if isinstance(v, (int, float)) and not isinstance(v, bool)]
            if len(vals) >= 2:
                denom = max(1, len(vals) - 1)
                series_points = [{"x": round(k / denom, 4), "y": round(v, 4)} for k, v in enumerate(vals[:24])]
                break
        is_schematic = any(tok in plot_type for tok in ("diagram", "architecture", "bipartite", "attention", "schematic", "other"))
        bespoke: dict[str, Any] | None = None
        if series_points and not is_schematic:
            kind = "bar" if "bar" in plot_type else ("scatter" if ("scatter" in plot_type or "dot" in plot_type) else "line")
            axis = _as_dict(analysis.get("axis"))
            x_label = _first_nonempty(axis.get("x_label"), axis.get("x"), axis.get("x_title"), "Step")
            y_label = _first_nonempty(axis.get("y_label"), axis.get("y"), axis.get("y_title"), "Value")
            bespoke = {
                "kind": kind,
                "label": "Illustrative model",
                "description": trend,
                "params": [
                    {"id": "gain", "label": "Mechanism strength", "min": 0.0, "max": 2.0, "step": 0.1, "default": 1.0},
                    {"id": "offset", "label": "Baseline offset", "min": 0.0, "max": 0.5, "step": 0.05, "default": 0.0},
                ],
                "expression": "y = gain * f(x) + offset",
                "kernel": "linear",
                "points": series_points,
                "x_label": x_label,
                "y_label": y_label,
            }
        figure_overlays.append(
            {
                "figure_id": fid,
                "title": _concise_figure_title(label, caption),
                "hotspots": hotspots,
                "bespoke": bespoke,
            }
        )

    # ── Simulations ──────────────────────────────────────────────────────
    first_eq = _first_nonempty(equations[0].get("raw_latex")) if equations else ""
    formula_text = first_eq or "y = a \\cdot x"
    simulations: list[dict[str, Any]] = []
    kernel_signals = _kernel_applicability(data)
    named_specs: list[dict[str, Any]] = []
    if kernel_signals["softmax_scaling"]:
        named_specs.append(
            {
                "id": "sim_softmax_scaling",
                "title": "Scaled Dot-Product Softmax Saturation",
                "kind": "slider_plot",
                "kernel": "softmax_scaling",
                "description": "Compare scaled vs unscaled softmax saturation as key dimension d_k changes.",
                "formula": r"\mathrm{softmax}(QK^T / \sqrt{d_k})",
                "x_label": "Key dimension d_k",
                "y_label": "Max attention weight (0–1)",
                "params": [
                    {"id": "d_k", "label": "d_k", "min": 1.0, "max": 128.0, "step": 1.0, "default": 64.0},
                ],
                "points": _kernel_points("softmax_scaling", [{"id": "d_k", "default": 64.0}]),
                "expression": "max(softmax(scores / sqrt(d_k)))",
                "label": "Exact kernel",
            }
        )
    if kernel_signals["inverse_split"]:
        named_specs.append(
            {
                "id": "sim_inverse_split",
                "title": "Multi-Head Dimension Split",
                "kind": "slider_plot",
                "kernel": "inverse_split",
                "description": "Compare per-head dimension d_k = d_model / h as the number of heads h changes.",
                "formula": r"d_k = d_{\text{model}} / h",
                "x_label": "Number of heads (h)",
                "y_label": "Dimension per head (d_k)",
                "params": [
                    {"id": "h", "label": "Number of heads (h)", "min": 1.0, "max": 16.0, "step": 1.0, "default": 8.0},
                    {"id": "d_model", "label": "Model dimension (d_model)", "min": 128.0, "max": 1024.0, "step": 64.0, "default": 512.0},
                ],
                "points": _kernel_points(
                    "inverse_split",
                    [{"id": "h", "default": 8.0}, {"id": "d_model", "default": 512.0}],
                ),
                "expression": "d_k = d_model / h",
                "label": "Exact kernel",
            }
        )
    if kernel_signals["warmup_schedule"]:
        named_specs.append(
            {
                "id": "sim_warmup_schedule",
                "title": "Learning-Rate Warmup Schedule",
                "kind": "slider_plot",
                "kernel": "warmup_schedule",
                "description": "Explore how warmup_steps and d_model shape the inverse-square-root learning-rate schedule.",
                "formula": r"lrate = d_{\text{model}}^{-0.5} \cdot \min(step^{-0.5}, step \cdot warmup^{-1.5})",
                "x_label": "Training step",
                "y_label": "Learning rate",
                "params": [
                    {"id": "warmup_steps", "label": "warmup_steps", "min": 500.0, "max": 8000.0, "step": 250.0, "default": 4000.0},
                    {"id": "d_model", "label": "d_model", "min": 128.0, "max": 1024.0, "step": 64.0, "default": 512.0},
                ],
                "points": _kernel_points("warmup_schedule", [{"id": "warmup_steps", "default": 4000.0}, {"id": "d_model", "default": 512.0}]),
                "expression": "d_model^-0.5 * min(step^-0.5, step * warmup^-1.5)",
                "label": "Exact kernel",
            }
        )

    def _add_slider_sim(sim: dict[str, Any]) -> None:
        kernel = str(sim.get("kernel") or "")
        signature = _curve_signature(sim.get("points"))
        for existing in simulations:
            if str(existing.get("kind") or "slider_plot") != "slider_plot":
                continue
            existing_kernel = str(existing.get("kernel") or "")
            if kernel in ("softmax_scaling", "inverse_split", "warmup_schedule") and existing_kernel == kernel:
                return
            if signature and signature == _curve_signature(existing.get("points")):
                return
        simulations.append(sim)

    # Build slider plots only from figures with real numeric series (avoid identical fake curves).
    max_figure_sims = max(0, 4 - len(named_specs))
    for i, fig in enumerate(figures[:max_figure_sims]):
        fid = str(fig.get("id"))
        analysis = _as_dict(fig.get("analysis"))
        axis = _as_dict(analysis.get("axis"))
        series_list = [s for s in _as_list(analysis.get("series")) if isinstance(s, dict)]
        pts: list[dict[str, float]] = []
        for s_item in series_list:
            vals = [float(v) for v in _as_list(s_item.get("values")) if isinstance(v, (int, float)) and not isinstance(v, bool)]
            if len(vals) >= 2:
                denom = max(1, len(vals) - 1)
                pts = [{"x": round(k / denom, 4), "y": round(v, 4)} for k, v in enumerate(vals[:24])]
                break
        if not pts:
            continue
        x_label = _first_nonempty(axis.get("x_label"), axis.get("x"), axis.get("x_title"), "Step")
        y_label = _first_nonempty(axis.get("y_label"), axis.get("y"), axis.get("y_title"), "Reported value")
        trend = _first_nonempty(analysis.get("trend_summary"), fig.get("caption"), f"Explore the series reported in {fig.get('label') or 'the figure'}.")
        _add_slider_sim(
            {
                "id": f"sim_{slugify(fid)}_{i + 1}",
                "title": f"Explore: {_str_or(fig.get('label'), 'figure')}",
                "kind": "slider_plot",
                "kernel": "linear",
                "description": trend,
                "formula": formula_text,
                "x_label": x_label,
                "y_label": y_label,
                "params": [
                    {"id": "gain", "label": "Mechanism strength", "min": 0.0, "max": 2.0, "step": 0.1, "default": 1.0},
                ],
                "points": pts,
                "expression": "y = gain * f(x)",
                "label": "Illustrative model",
            }
        )
    # Named kernels are included even when figure-derived simulations exist (capped at 4 slider plots total).
    for spec in named_specs:
        _add_slider_sim(spec)
    # No synthetic fallback curve: omit slider simulations when the IR has no real series or equation kernel.
    if prereqs or _as_list(structural.get("causal_triples")):
        nodes: list[dict[str, str]] = []
        edges: list[dict[str, str]] = []
        if prereqs:
            for j, pre in enumerate(prereqs[:8]):
                name = _first_nonempty(pre.get("name"), "")
                if not name:
                    continue
                node_id = _str_or(pre.get("concept_id"), f"node_{j + 1}")
                nodes.append({"id": node_id, "label": name})
            for pre in prereqs[:8]:
                dst = _str_or(pre.get("concept_id"))
                for dep in _as_list(pre.get("depends_on")):
                    dep_id = str(dep)
                    if dep_id in {n["id"] for n in nodes} and dst:
                        edges.append({"from": dep_id, "to": dst})
            if len(nodes) > 1 and not edges:
                for a, b in zip(nodes, nodes[1:]):
                    edges.append({"from": a["id"], "to": b["id"]})
        else:
            for j, triple in enumerate(_as_list(structural.get("causal_triples"))[:8]):
                if not isinstance(triple, dict):
                    continue
                cause = _first_nonempty(triple.get("cause"), triple.get("src"), triple.get("from"), triple.get("x"))
                effect = _first_nonempty(triple.get("effect"), triple.get("dst"), triple.get("to"), triple.get("y"))
                if cause:
                    nodes.append({"id": f"cause_{j + 1}", "label": cause})
                if effect:
                    nodes.append({"id": f"effect_{j + 1}", "label": effect})
                if cause and effect:
                    edges.append({"from": f"cause_{j + 1}", "to": f"effect_{j + 1}"})
        if nodes:
            simulations.append(
                {
                    "id": "sim_dag",
                    "title": "Mechanism and prerequisite map",
                    "kind": "dag",
                    "description": _first_nonempty(
                        structural.get("causal_dynamics"),
                        mechanism_summary,
                        "Illustrative dependency map of the paper's stated concepts.",
                    ),
                    "formula": "",
                    "x_label": "",
                    "y_label": "",
                    "params": [
                        {"id": "intervention", "label": "Intervention strength", "min": 0.0, "max": 1.0, "step": 0.1, "default": 1.0},
                    ],
                    "points": nodes,
                    "edges": edges,
                    "expression": "",
                    "label": "Illustrative model",
                }
            )
    if _as_list(structural.get("causal_triples")) or len(_str_list(structural.get("state_variables"))) >= 2:
        simulations.append(
            {
                "id": "sim_matrix",
                "title": "State interaction matrix",
                "kind": "matrix",
                "description": _first_nonempty(
                    structural.get("causal_dynamics"),
                    mechanism_summary,
                    "Illustrative matrix of how the paper describes state interactions.",
                ),
                "formula": "",
                "x_label": "",
                "y_label": "",
                "params": [
                    {"id": "coupling", "label": "Coupling strength", "min": 0.0, "max": 1.5, "step": 0.1, "default": 1.0},
                ],
                "points": _matrix_points(),
                "expression": "",
                "label": "Illustrative model",
            }
        )

    # ── POE gates (one per section that has a figure) ────────────────────
    poe_gates: list[dict[str, Any]] = []
    for sec in generated_sections:
        if not sec["figure_ids"]:
            continue
        fid = sec["figure_ids"][0]
        fig = fig_by_id.get(fid, {})
        analysis = _as_dict(fig.get("analysis"))
        label = _str_or(fig.get("label"), "the figure")
        reveal = _first_nonempty(
            analysis.get("trend_summary"),
            fig.get("caption"),
            f"The figure illustrates the paper's stated result for {label}.",
        )
        gate_id = f"poe_{slugify(sec['id'])}"
        poe_gates.append(
            {
                "id": gate_id,
                "figure_id": fid,
                "section_id": sec["id"],
                "prompt": f"Before revealing {label}, predict what the plotted evidence shows.",
                "options": [
                    f"The figure supports the trend described in the paper's caption for {label}.",
                    "The figure shows the opposite pattern to the paper's stated trend.",
                    "The figure shows no clear difference.",
                ],
                "correct_index": 0,
                "reveal": reveal,
            }
        )
        if not sec.get("poe_id"):
            sec["poe_id"] = gate_id

    # ── Analogy cards + isomorphism radar ────────────────────────────────
    fallback_card = _deterministic_analogy(
        ir=data,
        calibration=calibration,
        personal_context=personal_context,
        analogies=analogies,
    )
    analogy_cards: list[dict[str, Any]] = []
    seen_analogy_ids: set[str] = set()
    for i, raw in enumerate(_as_list(analogies)):
        if not isinstance(raw, dict):
            continue
        card = _normalize_analogy_card(raw, index=i, fallback=fallback_card, ir=data)
        if card["analogy_id"] in seen_analogy_ids:
            card["analogy_id"] = f"{card['analogy_id']}_{i + 1}"
        seen_analogy_ids.add(card["analogy_id"])
        analogy_cards.append(card)
    if not analogy_cards:
        analogy_cards = [fallback_card]
    radar = _deterministic_radar(ir=data, cards=analogy_cards, calibration=calibration)

    # ── Micro experiments ────────────────────────────────────────────────
    micro_experiments: list[dict[str, Any]] = [
        {
            "id": "me_remove_mechanism",
            "title": "What if the core mechanism is switched off?",
            "prompt": "Compare the default setting with the case where the paper's stated mechanism is switched off, and note how the output responds.",
            "what_to_watch": _first_nonempty(
                mechanism_summary,
                structural.get("causal_dynamics"),
                "Watch how the outcome changes when the mechanism is removed.",
            ),
            "preset": {"gain": 0.0},
        }
    ]
    failure_modes = _str_list(structural.get("failure_modes"))
    if failure_modes:
        micro_experiments.append(
            {
                "id": "me_failure_mode",
                "title": f"Break this assumption: {failure_modes[0]}",
                "prompt": "Consider the condition that stresses the paper's stated failure mode and note how the response changes.",
                "what_to_watch": _first_nonempty(
                    structural.get("causal_dynamics"),
                    mechanism_summary,
                    "Observe where the stated mechanism breaks down.",
                ),
                "preset": {"gain": 0.2},
            }
        )
    else:
        micro_experiments.append(
            {
                "id": "me_parameter_shift",
                "title": "What if the key parameter changes sharply?",
                "prompt": "Compare the default parameter value with a sharp shift away from it, and note how the output changes.",
                "what_to_watch": _first_nonempty(
                    structural.get("causal_dynamics"),
                    mechanism_summary,
                    "Track how sensitive the outcome is to the stated parameter.",
                ),
                "preset": {"gain": 1.5},
            }
        )

    for item in micro_experiments:
        _bind_micro_experiment(item, simulations)

    # ── Glossary ─────────────────────────────────────────────────────────
    glossary: list[dict[str, str]] = []
    seen_symbols: set[str] = set()
    for sym in symbols:
        symbol = _str_or(sym.get("symbol"))
        if not symbol or symbol in seen_symbols:
            continue
        seen_symbols.add(symbol)
        name = _first_nonempty(sym.get("name"), symbol)
        meaning = _symbol_meaning_note(sym, symbol=symbol, include_scope=True)
        glossary.append(
            {
                "symbol": symbol,
                "name": name,
                "meaning": meaning,
                "dimension": _first_nonempty(sym.get("dimension"), sym.get("unit"), "unspecified"),
            }
        )
    if not glossary:
        for eq in equations:
            for term in _str_list(eq.get("terms")):
                if term in seen_symbols:
                    continue
                seen_symbols.add(term)
                glossary.append(
                    {
                        "symbol": term,
                        "name": term,
                        "meaning": f"Term used in the paper's stated equation {_str_or(eq.get('label'), 'context')}.",
                        "dimension": "unspecified",
                    }
                )
    if not glossary:
        glossary.append(
            {
                "symbol": "x",
                "name": "input",
                "meaning": "Input quantity referenced by the paper's stated model.",
                "dimension": "unspecified",
            }
        )

    # ── Quiz from prerequisite probes ────────────────────────────────────
    quiz: list[dict[str, Any]] = []
    used_quiz_ids: set[str] = set()
    for i, pre in enumerate(prereqs[:8]):
        probe = _as_dict(pre.get("probe"))
        options = _str_list(probe.get("options"))
        name = _first_nonempty(pre.get("name"), "this prerequisite")
        desc = _first_nonempty(pre.get("description"), "")
        if len(options) >= 2:
            question = _first_nonempty(
                probe.get("question"),
                f"Which statement best matches the prerequisite {name}?",
            )
            try:
                correct = int(probe.get("correct_index") or 0)
            except (TypeError, ValueError):
                correct = 0
            correct = max(0, min(len(options) - 1, correct))
            explanation = _first_nonempty(
                probe.get("explanation"),
                probe.get("counterfactual"),
                desc,
                f"The correct answer follows from the stated prerequisite {name}.",
            )
        else:
            question = _first_nonempty(probe.get("question"), f"Which statement best describes {name}?")
            if desc:
                options = [
                    desc,
                    f"{name} is unrelated to the paper's stated mechanism.",
                    f"{name} applies only after the paper's stated conclusion.",
                ]
            else:
                options = [
                    f"{name} is a prerequisite concept for the paper's stated mechanism.",
                    f"{name} is unrelated to the paper's stated mechanism.",
                    f"{name} applies only after the paper's stated conclusion.",
                ]
            correct = 0
            explanation = _first_nonempty(desc, f"{name} is a stated prerequisite for the paper's argument.")
        qid = f"quiz_{i + 1}"
        while qid in used_quiz_ids:
            qid = f"{qid}_x"
        used_quiz_ids.add(qid)
        quiz.append(
            {
                "id": qid,
                "concept_id": _first_nonempty(pre.get("concept_id"), ir_mod.concept_id(name)),
                "question": question,
                "options": options[:6],
                "correct_index": max(0, min(len(options[:6]) - 1, correct)),
                "explanation": explanation,
                "tier": "first_principles",
            }
        )
    if not quiz:
        answer = _first_nonempty(one_sentence, "It states the paper's mechanism and scope.")
        quiz.append(
            {
                "id": "quiz_1",
                "concept_id": "concept:main-idea",
                "question": "What is the central idea of this explainer?",
                "options": [
                    answer,
                    "It argues that the paper has no mechanism.",
                    "It focuses only on publication metadata.",
                ],
                "correct_index": 0,
                "explanation": answer,
                "tier": "eli12",
            }
        )

    # ── Place micro-experiments / quizzes / cited source refs semantically (no modulo scatter)
    sec_by_id = {str(s.get("id")): s for s in generated_sections}
    for item in micro_experiments:
        target = sec_by_id.get("limitations") if "failure" in str(item.get("id")) else sec_by_id.get("mechanism")
        if target is None:
            target = generated_sections[0]
        target["micro_experiment_ids"].append(item["id"])
    quiz_target = sec_by_id.get("evidence") or sec_by_id.get("connections") or generated_sections[-1]
    for item in quiz:
        quiz_target["quiz_ids"].append(item["id"])

    source_refs: list[dict[str, str]] = []
    seen_refs: set[str] = set()
    for i, ref in enumerate(references):
        rid = _str_or(ref.get("id"), f"ref_{i + 1}")
        if rid in seen_refs:
            continue
        seen_refs.add(rid)
        ref_label = _first_nonempty(ref.get("label"), f"[{i + 1}]")
        source_refs.append(
            {
                "id": rid,
                "label": ref_label,
                "text": _clean_reference_text(
                    _first_nonempty(ref.get("raw"), ref.get("text"), ""), ref_label
                ),
            }
        )
    # Only attach citations to sections whose prose actually cites that reference label.
    for sec in generated_sections:
        body = str(sec.get("body_md") or "")
        for ref in source_refs:
            lbl = str(ref.get("label") or "").strip()
            if lbl and lbl.startswith("[") and lbl in body and ref["id"] not in sec["source_refs"]:
                sec["source_refs"].append(ref["id"])

    blueprint = {
        "title": title,
        "subtitle": subtitle,
        "one_sentence": one_sentence,
        "tiers": tiers,
        "sections": generated_sections,
        "equation_dissections": equation_dissections,
        "figure_overlays": figure_overlays,
        "simulations": simulations,
        "poe_gates": poe_gates,
        "analogy_cards": analogy_cards,
        "isomorphism_radar": radar,
        "micro_experiments": micro_experiments,
        "glossary": glossary,
        "quiz": quiz,
        "source_refs": source_refs,
    }
    return blueprint


# ────────────────────────────────────────────────────────────────────────────
# Grounding repair helpers
# ────────────────────────────────────────────────────────────────────────────


def blueprint_text(blueprint: Any) -> str:
    """Join all human-visible narrative strings from a blueprint."""
    out: list[str] = []

    def walk(value: Any, parent_key: str = "") -> None:
        if isinstance(value, str):
            if value.strip():
                out.append(value.strip())
            return
        if isinstance(value, dict):
            for key, item in value.items():
                sk = str(key)
                if _is_non_narrative_key(sk, parent_key):
                    continue
                walk(item, sk)
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                walk(item, parent_key)

    walk(blueprint if blueprint is not None else {})
    return "\n".join(out)


def _merged_protected_spans(text: str) -> list[tuple[int, int]]:
    spans = ir_mod.protected_numeric_spans(text)
    if not spans:
        return []
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _in_spans(pos: int, spans: list[tuple[int, int]]) -> bool:
    return any(s <= pos < e for s, e in spans)


def _overlaps_spans(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(s < end and e > start for s, e in spans)


def _token_is_grounded(token: str, allowed: set[str]) -> bool:
    if token in allowed:
        return True
    try:
        number = float(token)
    except ValueError:
        return False
    if 1900 <= number <= 2100 and number == int(number):
        return True
    return False


def _replace_ungrounded_in_string(text: str, ir: dict[str, Any], *, latex: bool = False) -> str:
    if not isinstance(text, str) or not text:
        return text
    if not ungrounded_numbers(text, ir):
        return text
    allowed = collect_ir_numbers(ir)
    spans = _merged_protected_spans(text)
    pieces: list[str] = []
    last = 0
    for match in _TEMPLATE_URL_RE.finditer(text):
        raw_token = match.group(0)
        token = raw_token.rstrip(".,")
        if not token:
            continue
        tok_start = match.start()
        tok_end = tok_start + len(token)
        if _overlaps_spans(tok_start, tok_end, spans):
            continue
        normalized = ir_mod.normalize_numeric(token)
        if not normalized or _token_is_grounded(normalized, allowed):
            continue
        replacement = "a stated share" if token.endswith("%") else ("0" if latex else "a stated value")
        pieces.append(text[last:tok_start])
        pieces.append(replacement)
        last = tok_end
    if not pieces:
        return text
    pieces.append(text[last:])
    return "".join(pieces)


def _replace_ungrounded_in_obj(
    value: Any, ir: dict[str, Any], *, key: str = "", parent_key: str = ""
) -> Any:
    lk = str(key).lower()
    if isinstance(value, str):
        if lk in {"formula", "expression", "raw_latex", "latex"}:
            return _replace_ungrounded_in_string(value, ir, latex=True)
        return _replace_ungrounded_in_string(value, ir)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            sk = str(k)
            if _is_non_narrative_key(sk, str(key)):
                out[k] = v
            else:
                out[k] = _replace_ungrounded_in_obj(v, ir, key=sk, parent_key=str(key))
        return out
    if isinstance(value, list):
        return [
            _replace_ungrounded_in_obj(item, ir, key=key, parent_key=parent_key)
            for item in value
        ]
    return value


# ────────────────────────────────────────────────────────────────────────────
# Sanitization (strip personal references)
# ────────────────────────────────────────────────────────────────────────────

_PERSONAL_DROP_KEYS = frozenset(
    {
        "personal_context",
        "personal_notes",
        "personalization",
        "anchor_domains",
        "lesson_snippets",
        "journal",
        "journal_notes",
        "journal_included",
        "user_notes",
        "user_context",
        "private_notes",
    }
)

_PERSONAL_PHRASE_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bfrom\s+your\s+self\s+journal\b", re.I), "from general background"),
    (re.compile(r"\bfrom\s+your\s+journal(?:\s+entries?)?\b", re.I), "from general background"),
    (re.compile(r"\bfrom\s+your\s+notes\b", re.I), "from general background"),
    (re.compile(r"\bself\s+journal\b", re.I), "general background"),
    (re.compile(r"\byour\s+self\s+journal\b", re.I), "general background"),
    (re.compile(r"\byour\s+journal(?:\s+entries?)?\b", re.I), "general background"),
    (re.compile(r"\byour\s+notes\b", re.I), "general background"),
    (re.compile(r"\bjournal\s+entries?\b", re.I), "general background"),
    (re.compile(r"\btuned\s+for\s+you\b", re.I), "Calibrated"),
    (re.compile(r"\bpersonalized\s+for\s+you\b", re.I), "Calibrated"),
    (re.compile(r"\bpersonalized\b", re.I), "calibrated"),
    (re.compile(r"\bpersonalised\b", re.I), "calibrated"),
    (re.compile(r"\bcalibrated\s+to\s+your\b", re.I), "calibrated to a general"),
    (re.compile(r"\bbased\s+on\s+your\b", re.I), "based on general"),
    (re.compile(r"\byou\s+mentioned\b", re.I), "the background mentions"),
    (re.compile(r"\byour\s+anchor\s+domain\b", re.I), "a general domain"),
    (re.compile(r"\byour\s+background\b", re.I), "general background"),
    (re.compile(r"\byour\s+interests\b", re.I), "general interests"),
    (re.compile(r"\byour\s+own\s+domain\b", re.I), "a familiar domain"),
    (re.compile(r"\byour\s+domain\b", re.I), "a familiar domain"),
    (re.compile(r"\bfor\s+you\b", re.I), "for the reader"),
]


def _personal_patterns(personal_context: Any, calibration: Any = None) -> list[tuple[str, str]]:
    """Collect sensitive phrases with neutral replacements, longest first."""
    patterns: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(phrase: Any, replacement: str) -> None:
        if not isinstance(phrase, str):
            return
        cleaned = phrase.strip()
        if len(cleaned) < 4:
            return
        if " " not in cleaned and cleaned.lower() in _GENERIC_SANITIZE_STOPWORDS:
            return
        variants = {cleaned, normalize_ws(cleaned)}
        if "_" in cleaned:
            variants.add(cleaned.replace("_", " "))
        if "-" in cleaned:
            variants.add(cleaned.replace("-", " "))
        for variant in list(variants):
            if variant and len(variant) >= 4:
                variants.add(normalize_ws(variant))
        for variant in variants:
            if not variant or len(variant) < 4:
                continue
            if " " not in variant and variant.lower() in _GENERIC_SANITIZE_STOPWORDS:
                continue
            key = variant.lower()
            if key not in seen:
                seen.add(key)
                patterns.append((variant, replacement))

    pc = _as_dict(personal_context)
    for item in _as_list(pc.get("anchor_domains")):
        if isinstance(item, str):
            add(item, "a general domain")
        elif isinstance(item, dict):
            add(item.get("domain"), "a general domain")
            add(item.get("label"), "a general domain")
            add(item.get("name"), "a general domain")
    vec = _calibration_vector(calibration)
    for item in _as_list(vec.get("anchor_domains")):
        if isinstance(item, str):
            add(item, "a general domain")
        elif isinstance(item, dict):
            add(item.get("domain"), "a general domain")
            add(item.get("label"), "a general domain")
    for item in _as_list(pc.get("interests")):
        if isinstance(item, str):
            add(item, "a general topic")
    # Calibration diagnostics are private learner state: strip them from public artifacts.
    diagnostics = _extract_calibration_diagnostics(calibration)

    def add_text_with_clauses(raw_text: Any, replacement: str = "") -> None:
        text = normalize_ws(raw_text)
        if not text:
            return
        add(text, replacement)
        for clause in re.split(r"[.!?;:\n]+", text):
            clause = clause.strip(" ,–—-")
            if len(clause) >= 8 and " " in clause:
                add(clause, replacement)
        for clause in re.split(r",+", text):
            clause = clause.strip(" .;:–—-")
            if len(clause) >= 12 and " " in clause:
                add(clause, replacement)

    def add_concept_key(raw_key: Any) -> None:
        if not isinstance(raw_key, str):
            return
        raw = raw_key.strip()
        if not raw:
            return
        add(raw, "")
        stripped = re.sub(r"^(?:concept|paper|node|topic|skill):", "", raw, flags=re.I)
        if stripped != raw:
            add(stripped, "")

    for item in _as_list(diagnostics.get("ioed_flags")) + _as_list(diagnostics.get("misconceptions")):
        add(item, "")
        add_text_with_clauses(item, "")
    for item in _as_list(diagnostics.get("skip_concepts")) + list(_as_dict(diagnostics.get("dag_mastery")).keys()):
        add_concept_key(item)
    for raw_key, raw_val in _as_dict(vec.get("dag_mastery")).items():
        add_concept_key(raw_key)
        if isinstance(raw_val, dict):
            for label_key in ("label", "name", "concept", "title"):
                add_text_with_clauses(raw_val.get(label_key), "")
    for raw_item in _as_list(vec.get("skip_concepts")):
        if isinstance(raw_item, dict):
            for label_key in ("concept_id", "id", "label", "name", "concept"):
                add_concept_key(raw_item.get(label_key))
    feynman_raw = _str_or(vec.get("feynman_text"))
    if feynman_raw:
        add(feynman_raw, "")
        add_text_with_clauses(feynman_raw, "")
    snippets: list[str] = []
    for item in _as_list(pc.get("lesson_snippets")):
        if isinstance(item, str):
            snippets.append(item)
        elif isinstance(item, dict) and isinstance(item.get("text"), str):
            snippets.append(item["text"])
    for snippet in snippets:
        add(snippet, "")
        for clause in re.split(r"[.!?;:\n]+", snippet):
            clause = clause.strip()
            if len(clause) >= 8:
                add(clause, "")
    patterns.sort(key=lambda pair: len(pair[0]), reverse=True)
    return patterns


def _sanitize_text(text: str, patterns: list[tuple[str, str]]) -> str:
    if not isinstance(text, str) or not text:
        return text
    result = text
    for phrase, replacement in patterns:
        if len(phrase.strip()) < 4:
            continue
        if " " not in phrase.strip() and phrase.strip().lower() in _GENERIC_SANITIZE_STOPWORDS:
            continue
        pattern = r"(?<!\w)" + re.escape(phrase) + r"(?!\w)"
        result = re.sub(pattern, replacement.replace("\\", "\\\\"), result, flags=re.I)
    for regex, replacement in _PERSONAL_PHRASE_RULES:
        result = regex.sub(replacement, result)
    if any(p in text.lower() for p in ("journal", "for you", "your ")):
        result = re.sub(r"\s{2,}", " ", result)
        result = re.sub(r"\s+([.,;:!?])", r"\1", result)
        result = re.sub(r"([.,;:!?])(?:\s*[.,;:!?])+", r"\1", result)
        result = result.strip()
    return result


def _sanitize_obj(value: Any, patterns: list[tuple[str, str]], *, key: str = "") -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            sk = str(k)
            slk = sk.lower()
            if slk in _PERSONAL_DROP_KEYS or "personal" in slk or slk == "journal":
                continue
            out[k] = _sanitize_obj(v, patterns, key=sk)
        return out
    if isinstance(value, list):
        return [_sanitize_obj(item, patterns, key=key) for item in value]
    if isinstance(value, str):
        return _sanitize_text(value, patterns)
    return value


def sanitize_blueprint(
    blueprint: dict[str, Any],
    personal_context: Any,
    *,
    calibration: Any = None,
) -> dict[str, Any]:
    """Deep-copy a blueprint with personal references neutralized/removed."""
    patterns = _personal_patterns(personal_context, calibration)
    return _sanitize_obj(copy.deepcopy(blueprint if isinstance(blueprint, dict) else {}), patterns)


# ────────────────────────────────────────────────────────────────────────────
# LLM blueprint build / merge / repair
# ────────────────────────────────────────────────────────────────────────────


def _condense_ir(ir: dict[str, Any], *, max_chars: int = 40000) -> dict[str, Any]:
    """Compact the IR for the blueprint prompt (40k chars by default).

    Preserves VLM hotspot ``bbox_norm`` coordinates, structured table summaries,
    references, all figures, all equations, and substantive section prose.
    """
    data = ir
    meta = _as_dict(data.get("metadata"))
    structural = _as_dict(data.get("structural"))
    blocks = [b for b in _as_list(data.get("blocks")) if isinstance(b, dict)]
    block_by_id = {str(b.get("id")): b for b in blocks}

    def clip(value: Any, limit: int) -> str:
        text = normalize_ws(value)
        return text if len(text) <= limit else text[:limit].rstrip() + "…"

    raw_sections = [sec for sec in _as_list(data.get("sections")) if isinstance(sec, dict)]
    generic = {"paper", "abstract", "references", "acknowledgements", "acknowledgments"}
    priority_sections = []
    other_sections = []
    for sec in raw_sections:
        title = _str_or(sec.get("title"))
        if not title or title.strip().lower() in generic:
            continue
        target = priority_sections if re.search(
            r"intro|background|method|model|architect|approach|design|algorithm|formula|attention|mechanism|result|experiment|evaluat|ablation|analysis|limitation|conclusion|discussion",
            title,
            re.IGNORECASE,
        ) else other_sections
        target.append(sec)
    picked_sections = (priority_sections + other_sections)[:16]
    sections = []
    for sec in picked_sections:
        sid = str(sec.get("id") or "")
        texts = []
        for bid in _as_list(sec.get("blocks")):
            block = block_by_id.get(str(bid))
            if block and _str_or(block.get("text")):
                texts.append(str(block["text"]).strip())
        if not texts:
            texts = [
                str(b.get("text")).strip()
                for b in blocks
                if sid and str(b.get("section_id") or "") == sid and _str_or(b.get("text"))
            ]
        sections.append(
            {
                "id": sid,
                "title": _str_or(sec.get("title")),
                "text": clip(" ".join(texts), 900),
            }
        )

    figures = []
    for fig in [f for f in _as_list(data.get("figures")) if isinstance(f, dict)][:12]:
        analysis = _as_dict(fig.get("analysis"))
        axis = _as_dict(analysis.get("axis"))
        hs_list = []
        for h in _as_list(fig.get("hotspots")):
            if not isinstance(h, dict):
                continue
            hs_entry: dict[str, Any] = {
                "id": _str_or(h.get("id")),
                "label": clip(h.get("label"), 80),
                "explanation": clip(h.get("explanation"), 200),
            }
            bbox = _as_list(h.get("bbox_norm"))
            if len(bbox) >= 4:
                hs_entry["bbox_norm"] = [round(float(v), 4) for v in bbox[:4] if isinstance(v, (int, float))]
            hs_list.append(hs_entry)
        figures.append(
            {
                "id": str(fig.get("id") or ""),
                "label": _str_or(fig.get("label")),
                "caption": clip(fig.get("caption"), 320),
                "plot_type": clip(analysis.get("plot_type"), 100),
                "trend_summary": clip(analysis.get("trend_summary"), 260),
                "uncertainty_notes": clip(analysis.get("uncertainty_notes"), 180),
                "axis": {
                    "x_label": clip(axis.get("x_label"), 60),
                    "y_label": clip(axis.get("y_label"), 60),
                    "x_scale": clip(axis.get("x_scale"), 24),
                    "y_scale": clip(axis.get("y_scale"), 24),
                    "units_x": clip(axis.get("units_x"), 30),
                    "units_y": clip(axis.get("units_y"), 30),
                },
                "hotspots": hs_list,
            }
        )

    tables = []
    for t in [t for t in _as_list(data.get("tables")) if isinstance(t, dict)][:10]:
        summary = _table_summary(t)
        tables.append(
            {
                "id": str(t.get("id") or ""),
                "label": _str_or(t.get("label")),
                "caption": clip(t.get("caption"), 220),
                "headers": summary["headers"],
                "row_count": summary["row_count"],
                "col_count": summary["col_count"],
                "rows_preview": summary["rows_preview"],
                "html_text": clip(strip_html(t.get("html")), 700),
                "units": clip(t.get("units"), 80),
                "footnotes": [clip(n, 140) for n in _str_list(t.get("footnotes"))[:3]],
            }
        )
    equations = [
        {
            "id": str(e.get("id") or ""),
            "label": _str_or(e.get("label")),
            "raw_latex": clip(e.get("raw_latex"), 320),
            "context": clip(e.get("context"), 260),
            "terms": _str_list(e.get("terms"))[:12],
        }
        for e in [e for e in _as_list(data.get("equations")) if isinstance(e, dict)][:16]
    ]
    symbols = [
        {
            "symbol": _str_or(sg.get("symbol")),
            "name": clip(sg.get("name"), 80),
            "role": _str_or(sg.get("role")),
            "meaning": clip(_first_nonempty(sg.get("meaning"), sg.get("description")), 120),
            "unit": clip(sg.get("unit"), 30),
            "dimension": clip(sg.get("dimension"), 40),
        }
        for sg in [s for s in _as_list(data.get("symbols")) if isinstance(s, dict)][:32]
        if _str_or(sg.get("symbol"))
    ]
    prereqs = []
    for pre in [p for p in _as_list(structural.get("prerequisites")) if isinstance(p, dict)][:10]:
        prereqs.append(
            {
                "concept_id": _str_or(pre.get("concept_id")),
                "name": _str_or(pre.get("name")),
                "description": clip(pre.get("description"), 200),
                "depends_on": _str_list(pre.get("depends_on"))[:5],
            }
        )
    solvent_in = _as_dict(structural.get("solvent"))
    ladder_in = _as_dict(structural.get("abstract_ladder"))
    condensed: dict[str, Any] = {
        "metadata": {
            "title": _str_or(meta.get("title")),
            "authors": _str_list(meta.get("authors"))[:12],
            "abstract": clip(meta.get("abstract"), 900),
            "year": _str_or(meta.get("year")),
            "venue": _str_or(meta.get("venue")),
            "doi": _str_or(meta.get("doi")),
            "arxiv_id": _str_or(meta.get("arxiv_id")),
            "categories": _str_list(meta.get("categories"))[:6],
        },
        "sections": sections,
        "figures": figures,
        "tables": tables,
        "equations": equations,
        "symbols": symbols,
        "structural": {
            "solvent": {k: clip(v, 360) for k, v in solvent_in.items()},
            "abstract_ladder": {k: clip(v, 360) for k, v in ladder_in.items()},
            "mechanism_summary": clip(structural.get("mechanism_summary"), 420),
            "mechanism_tags": _str_list(structural.get("mechanism_tags"))[:8],
            "causal_triples": [
                {
                    "cause": clip(t.get("cause"), 100),
                    "effect": clip(t.get("effect"), 100),
                    "relation": clip(t.get("relation"), 40),
                }
                for t in _as_list(structural.get("causal_triples"))[:8]
                if isinstance(t, dict)
            ],
            "state_variables": [clip(v, 80) for v in _str_list(structural.get("state_variables"))[:10]],
            "causal_dynamics": clip(structural.get("causal_dynamics"), 320),
            "failure_modes": [clip(v, 180) for v in _str_list(structural.get("failure_modes"))[:6]],
            "domain_tags": _str_list(structural.get("domain_tags"))[:8],
            "prerequisites": prereqs,
        },
        "rhetorical_units": [
            {
                "type": _str_or(r.get("type")),
                "text": clip(r.get("text"), 220),
                "quote": clip(r.get("quote"), 200),
                "scope_conditions": [clip(c, 90) for c in _str_list(r.get("scope_conditions"))[:2]],
            }
            for r in [r for r in _as_list(data.get("rhetorical_units")) if isinstance(r, dict)][:16]
        ],
        "references": [
            {"id": _str_or(r.get("id")), "label": _str_or(r.get("label")), "raw": clip(r.get("raw"), 180)}
            for r in [r for r in _as_list(data.get("references")) if isinstance(r, dict)][:16]
        ],
    }
    # Soft budget shrink rounds: never shrink sections below 200 chars, never drop references or hotspot bbox_norm.
    for shrink_round in range(4):
        if len(json.dumps(condensed, ensure_ascii=False)) <= max_chars:
            break
        if shrink_round == 0:
            condensed["sections"] = condensed["sections"][:12]
            for sec in condensed["sections"]:
                sec["text"] = sec["text"][:520]
            condensed["tables"] = condensed["tables"][:8]
            for tbl in condensed["tables"]:
                tbl["html_text"] = tbl["html_text"][:420]
            condensed["rhetorical_units"] = condensed["rhetorical_units"][:12]
            condensed["references"] = condensed["references"][:12]
        elif shrink_round == 1:
            condensed["sections"] = condensed["sections"][:10]
            for sec in condensed["sections"]:
                sec["text"] = sec["text"][:360]
            for fig in condensed["figures"]:
                fig["caption"] = fig["caption"][:200]
                fig["trend_summary"] = fig["trend_summary"][:160]
            condensed["tables"] = condensed["tables"][:6]
            for tbl in condensed["tables"]:
                tbl["html_text"] = tbl["html_text"][:260]
                tbl["rows_preview"] = tbl["rows_preview"][:3]
            condensed["rhetorical_units"] = condensed["rhetorical_units"][:8]
            condensed["references"] = condensed["references"][:8]
        elif shrink_round == 2:
            condensed["sections"] = condensed["sections"][:8]
            for sec in condensed["sections"]:
                sec["text"] = sec["text"][:240]
            condensed["tables"] = condensed["tables"][:4]
            condensed["symbols"] = condensed["symbols"][:20]
            condensed["references"] = condensed["references"][:6]
        else:
            condensed["sections"] = condensed["sections"][:8]
            for sec in condensed["sections"]:
                sec["text"] = sec["text"][:200]
            condensed["rhetorical_units"] = condensed["rhetorical_units"][:5]
            condensed["tables"] = condensed["tables"][:3]
            condensed["references"] = condensed["references"][:5]
            condensed["metadata"]["abstract"] = condensed["metadata"]["abstract"][:420]
    return condensed


def _prompt_personal_context(personal_context: Any) -> dict[str, Any]:
    pc = _as_dict(personal_context)
    anchors = []
    for item in _as_list(pc.get("anchor_domains"))[:6]:
        if isinstance(item, str):
            anchors.append({"domain": item, "label": item})
        elif isinstance(item, dict):
            anchors.append(
                {
                    "domain": _str_or(item.get("domain")),
                    "label": _str_or(item.get("label")),
                    "weight": item.get("weight", 1.0),
                }
            )
    snippets = []
    for item in _as_list(pc.get("lesson_snippets"))[:6]:
        text = item if isinstance(item, str) else (item.get("text") if isinstance(item, dict) else "")
        if isinstance(text, str) and text.strip():
            snippets.append(
                {
                    "text": text.strip()[:280],
                    "source": _str_or(item.get("source")) if isinstance(item, dict) else "",
                }
            )
    return {
        "anchor_domains": anchors,
        "familiar_concepts": _str_list(pc.get("familiar_concepts"))[:10],
        "interests": _str_list(pc.get("interests"))[:8],
        "lesson_snippets": snippets,
        "journal_included": bool(pc.get("journal_included")),
    }


def _prompt_analogies(analogies: Any) -> list[dict[str, Any]]:
    out = []
    for raw in _as_list(analogies)[:4]:
        if not isinstance(raw, dict):
            continue
        out.append(
            {
                "analogy_id": _str_or(raw.get("analogy_id")),
                "title": _str_or(raw.get("title"))[:200],
                "source_domain": _str_or(raw.get("source_domain")),
                "target_domain": _str_or(raw.get("target_domain")),
                "structural_mapping": _as_list(raw.get("structural_mapping"))[:6],
                "disanalogies": _str_list(raw.get("disanalogies"))[:4],
                "formal_escape_hatch": _str_or(raw.get("formal_escape_hatch"))[:400],
                "schema_label": _str_or(raw.get("schema_label")),
                "schema_summary": _str_or(raw.get("schema_summary"))[:400],
                "transfer_prompt": _str_or(raw.get("transfer_prompt"))[:400],
                "confidence": raw.get("confidence", 0.5),
            }
        )
    return out


_BLUEPRINT_INSTRUCTIONS = """You are compiling an interactive research-paper explainer blueprint as STRICT JSON.

Return ONLY one JSON object whose TOP-LEVEL keys are exactly the keys below (do NOT omit the top-level object or nest it under another key):
- title, subtitle, one_sentence
- tiers: {eli12:{summary,sections:[]}, first_principles:{...}, practitioner:{...}, critic:{...}}
- sections: [{id,title,tier_focus,body_md,figure_ids:[],equation_ids:[],poe_id?,micro_experiment_ids:[],quiz_ids:[],source_refs:[]}]
- equation_dissections: [{equation_id,title,steps:[...],term_notes:{symbol:meaning},units:{symbol:dimension}}]
- figure_overlays: [{figure_id,title,hotspots:[{id,label,x,y,w,h,explanation}],bespoke:{kind,label,description,params:[{id,label,min,max,step,default}],expression,points:[{x,y}],x_label,y_label}}]
- simulations: [{id,title,kind:"slider_plot"|"dag"|"matrix",description,formula,x_label,y_label,params:[{id,label,min,max,step,default}],points:[...],expression,label:"Illustrative model"}]
- poe_gates: [{id,figure_id,section_id,prompt,options:[...],correct_index,reveal}]
- analogy_cards: [{analogy_id,title,source_domain,target_domain,structural_mapping:[{source_role,paper_mechanism,shared_invariant}],disanalogies:[...at least 2...],formal_escape_hatch,schema_label,schema_summary,transfer_prompt,confidence,source}]
- isomorphism_radar: {schema_tag,twins:[{domain,example,structure}, ...at least 2 outside the paper field...],transfer_prompt}
- micro_experiments: [{id,title,prompt,what_to_watch,sim_id?,param_id?,preset?}]
- glossary: [{symbol,name,meaning,dimension}]
- quiz: [{id,concept_id,question,options:[...],correct_index,explanation,tier}]
- source_refs: [{id,label,text}]

ABSOLUTE GROUNDING RULES:
1. NEVER invent numbers, statistics, percentages, p-values, sample sizes, years, table rows, figure trends, citations or claims that are not present in the provided IR text.
2. Only use figures that appear in the provided IR text. If a numeric value is not in the IR, describe the direction or mechanism qualitatively instead of naming a number.
3. Every figure_id, equation_id, concept_id, section_id, symbol and source reference must correspond to IDs/entries provided in the IR. Do not invent new IDs.
4. Analogy cards are mandatory: include a side-by-side structural mapping table (Anchor Role | Paper Mechanism | Shared Invariant), at least two concrete disanalogies ("Where This Analogy Breaks"), and an exact formal escape hatch naming a math term/constraint or stated scope condition. Keep the analogy's two domains visible.
5. Tailor tone and explanations to calibration.depth_tier, calibration.goal, anchor domains and lesson snippets, but never copy private lesson text verbatim and never mention journal entries.
6. Narrative explanations must be clear, substantive and specific to this paper, not generic filler.
7. CONCISE OUTPUT BUDGET (strict — the whole JSON must fit comfortably in ~6000 tokens):
   synthesize a GUIDED explainer, do NOT enumerate every paper section. Provide 7-10
   sections max with stable semantic ids (e.g. overview, mechanism, method, equations,
   evidence, limitations, connections), each body_md 90-170 words of clear prose using
   short paragraphs/bullets; cite figure/equation IDs inside the matching section.
   tiers.summary <= 70 words each; equation_dissections: cover ALL equations in the IR (matching symbols actually present in each raw_latex);
   figure_overlays: cover ALL IR figures with concise <=80-char titles and match existing hotspot IDs without modifying VLM bbox_norm coordinates;
   simulations <= 3 (prefer named kernels: "softmax_scaling", "inverse_split", "warmup_schedule" when applicable); poe_gates <= 4; micro_experiments
   <= 5 (set sim_id + param_id only to an existing simulation parameter to make it interactive; omit both for a read-only inspection prompt; never inject extra preset parameters); analogy_cards <= 3 (keep disanalogies + escape hatch; keep "source" as provenance like "llm", never an analogy ID); glossary <= 24 (separate concise meaning without echoing name); quiz
   <= 5; source_refs <= 12. Each figure_id and equation_id should belong to ONE canonical section only.
   If calibration diagnostics include ioed_flags, misconceptions, skip_concepts, dag_mastery, or feynman_text, gently address gaps/misconceptions and avoid repeating mastered basics.
   Prefer crisp, insight-dense sentences over repetition.
"""


def _merge_tier_sections(raw: Any) -> list[Any]:
    out: list[Any] = []
    for item in _as_list(raw)[:8]:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, dict):
            clean = {k: v for k, v in item.items() if isinstance(k, str) and isinstance(v, (str, list))}
            if clean:
                out.append(clean)
    return out


def _renderable_simulations(simulations: Any) -> list[dict[str, Any]]:
    """Drop uncompilable generic linear charts that lack trusted numeric data."""
    out: list[dict[str, Any]] = []
    for sim in _as_list(simulations):
        if not isinstance(sim, dict):
            continue
        kind = str(sim.get("kind") or "slider_plot")
        if kind == "slider_plot":
            kernel = str(sim.get("kernel") or "linear")
            if kernel == "linear":
                pts = _valid_sim_points(sim.get("points"), "slider_plot")
                if not pts:
                    continue
        out.append(sim)
    return out


def _coerce_float(value: Any, default: float) -> float:
    try:
        if isinstance(value, bool):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _valid_sim_points(raw_points: Any, kind: str) -> list[dict[str, Any]] | None:
    """Return cleaned points for a simulation kind, or None when unusable."""
    if not isinstance(raw_points, list) or not raw_points:
        return None
    pts = [copy.deepcopy(p) for p in raw_points[:64] if isinstance(p, dict)]
    if not pts:
        return None
    if kind == "matrix":
        valid = [
            p
            for p in pts
            if isinstance(p.get("value"), (int, float)) and not isinstance(p.get("value"), bool)
        ]
        return valid or None
    if kind == "dag":
        valid = [p for p in pts if _str_or(p.get("label") or p.get("id"))]
        return valid or None
    valid = [
        p
        for p in pts
        if isinstance(p.get("x"), (int, float))
        and isinstance(p.get("y"), (int, float))
        and not isinstance(p.get("x"), bool)
        and not isinstance(p.get("y"), bool)
    ]
    return valid if len(valid) >= 2 else None


def _looks_like_causal_mask_sim(sim: dict[str, Any]) -> bool:
    hay = " ".join(str(sim.get(k) or "") for k in ("title", "formula", "expression")).lower()
    return "mask" in hay and any(
        token in hay for token in ("causal", "masked_scores", "j <= i", "future")
    )


def _find_sim_param(
    simulations: Any, sim_id: str, param_id: str
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    if not sim_id or not param_id:
        return None
    for sim in _as_list(simulations):
        if not isinstance(sim, dict) or str(sim.get("id") or "") != str(sim_id):
            continue
        for param in _as_list(sim.get("params")):
            if isinstance(param, dict) and str(param.get("id") or "") == str(param_id):
                return sim, param
    return None


def _bind_micro_experiment(exp: dict[str, Any], simulations: Any) -> bool:
    """Validate an explicit simulation binding or bind by matching preset param."""
    sims = [s for s in _as_list(simulations) if isinstance(s, dict)]
    sim_id = _str_or(exp.get("sim_id"))
    param_id = _str_or(exp.get("param_id"))
    if sim_id or param_id:
        found = _find_sim_param(sims, sim_id, param_id)
        if found:
            exp["sim_id"] = str(found[0].get("id") or "")
            exp["param_id"] = str(found[1].get("id") or "")
            return True
        exp.pop("sim_id", None)
        exp.pop("param_id", None)
        return False
    preset = exp.get("preset") if isinstance(exp.get("preset"), dict) else {}
    if not preset:
        return False
    ordered = sorted(
        sims,
        key=lambda s: 0 if str(s.get("kind") or "slider_plot") == "slider_plot" else 1,
    )
    for key in preset:
        key_str = str(key)
        for sim in ordered:
            for param in _as_list(sim.get("params")):
                if isinstance(param, dict) and str(param.get("id") or "") == key_str:
                    exp["sim_id"] = str(sim.get("id") or "")
                    exp["param_id"] = key_str
                    return True
    return False


_READ_ONLY_MICRO_REPLACEMENTS = (
    (re.compile(r"\bmove\s+the\s+slider\s+to\b", re.I), "Consider how to"),
    (re.compile(r"\badjust\s+the\s+slider\s+to\b", re.I), "Consider how to"),
    (re.compile(r"\bpush\s+the\s+slider\s+to\b", re.I), "Consider how to"),
    (re.compile(r"\bdrag\s+the\s+slider\s+to\b", re.I), "Consider how to"),
    (re.compile(r"\bset\s+the\s+slider\s+to\b", re.I), "Consider setting the value to"),
    (re.compile(r"\bapply\s+the\s+preset\s+that\b", re.I), "Consider the condition that"),
    (re.compile(r"\bapply\s+the\s+preset\s+to\b", re.I), "Consider how to"),
    (re.compile(r"\bapply\s+the\s+preset\b", re.I), "Consider this scenario"),
    (re.compile(r"\buse\s+the\s+preset\s+that\b", re.I), "Consider the condition that"),
    (re.compile(r"\buse\s+the\s+preset\b", re.I), "Consider this scenario"),
    (re.compile(r"\bclick\s+the\s+preset\b", re.I), "Consider this scenario"),
    (re.compile(r"\bthe\s+slider\b", re.I), "this comparison"),
    (re.compile(r"\bthe\s+preset\b", re.I), "this comparison"),
    (re.compile(r"\bslider\b", re.I), "comparison"),
    (re.compile(r"\bpreset\b", re.I), "comparison"),
)


def _read_only_micro_prompt(text: Any) -> str:
    clean = _str_or(text)
    if not clean:
        return ""
    for pattern, replacement in _READ_ONLY_MICRO_REPLACEMENTS:
        clean = pattern.sub(replacement, clean)
    return normalize_ws(clean)


def _micro_param_spec(exp: dict[str, Any]) -> dict[str, Any]:
    """Choose a readable control label and range for a micro-experiment."""
    title = _str_or(exp.get("title"))
    prompt = _str_or(exp.get("prompt"))
    watch = _str_or(exp.get("what_to_watch"))
    preset = exp.get("preset") if isinstance(exp.get("preset"), dict) else {}
    first_key = next(iter(preset.keys()), "gain")
    preset_val: float | None = None
    for value in preset.values():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            preset_val = float(value)
            break
    hay = f"{title} {prompt} {watch}".lower()
    preset_key = str(first_key)
    if re.search(r"\bheads?\b", hay) and re.search(
        r"head count|ablate head|multi-?head|multiple heads|single[- ]head|\bh\s*=|"
        r"\bheads?\s+(with|of|count)|number of heads|implement h|heads?\s*\(",
        hay,
    ):
        return {
            "label": "Head count (h)",
            "min": 1.0,
            "max": 12.0,
            "step": 1.0,
            "value": 8.0,
            "preset_value": 1.0,
            "preset_key": preset_key,
        }
    if re.search(r"\b(layer count|stack|encoder layers|decoder layers|layers?)\b", hay) and re.search(
        r"\bn\s*=\s*\d+|layer count|stack .*layer|check gradient flow across depth|stack residual",
        hay,
    ):
        return {
            "label": "Layer count (N)",
            "min": 1.0,
            "max": 12.0,
            "step": 1.0,
            "value": 6.0,
            "preset_value": 1.0,
            "preset_key": preset_key,
        }
    if "residual" in hay and re.search(
        r"residual (magnitude|scale)|residual-magnitude|push the residual scale|residual scale",
        hay,
    ):
        return {
            "label": "Residual scale",
            "min": 0.0,
            "max": 1.0,
            "step": 0.05,
            "value": 0.3,
            "preset_value": 0.8,
            "preset_key": preset_key,
        }
    if re.search(r"causal mask|apply causal mask|mask before softmax|masked_scores|causal masking", hay):
        return {
            "label": "Causal mask strength",
            "min": 0.0,
            "max": 1.0,
            "step": 0.05,
            "value": 1.0,
            "preset_value": 0.2,
            "preset_key": preset_key,
        }
    if re.search(r"positional encod|sinusoidal", hay):
        return {
            "label": "Encoding strength",
            "min": 0.0,
            "max": 1.0,
            "step": 0.05,
            "value": 1.0,
            "preset_value": 0.2,
            "preset_key": preset_key,
        }
    if re.search(r"scal(e|ing)|1/sqrt|sqrt\(d_k\)|d_k", hay) and "mask" not in hay:
        return {
            "label": "Scaling strength",
            "min": 0.0,
            "max": 1.5,
            "step": 0.05,
            "value": 1.0,
            "preset_value": 0.0,
            "preset_key": preset_key,
        }
    label = _MICRO_PARAM_LABELS.get(
        preset_key.lower(), preset_key.replace("_", " ").title() or "Mechanism strength"
    )
    return {
        "label": label,
        "min": 0.0,
        "max": 1.5,
        "step": 0.05,
        "value": 1.0,
        "preset_value": preset_val if preset_val is not None else 0.0,
        "preset_key": preset_key,
    }


def _coerce_sim(raw: dict[str, Any], template: dict[str, Any], index: int) -> dict[str, Any]:
    sim = copy.deepcopy(template)
    kind = _str_or(raw.get("kind"))
    if kind in ("slider_plot", "dag", "matrix"):
        sim["kind"] = kind
    sim["id"] = _str_or(raw.get("id"), sim.get("id") or f"sim_{index + 1}")
    for key in ("title", "description", "formula", "x_label", "y_label", "expression", "label"):
        val = _str_or(raw.get(key))
        if val:
            sim[key] = val
    if not _str_or(sim.get("label")):
        sim["label"] = "Illustrative model"
    params: list[dict[str, Any]] = []
    raw_params = raw.get("params")
    if isinstance(raw_params, list) and raw_params:
        for j, rp in enumerate(raw_params[:6]):
            if not isinstance(rp, dict):
                continue
            template_param = (template.get("params") or [{}])[min(j, len(template.get("params") or [{}]) - 1)]
            pmin = _coerce_float(rp.get("min"), _coerce_float(template_param.get("min"), 0.0))
            pmax = _coerce_float(rp.get("max"), _coerce_float(template_param.get("max"), 1.0))
            if pmax <= pmin:
                pmax = pmin + 1.0
            params.append(
                {
                    "id": _str_or(rp.get("id"), f"param_{j + 1}"),
                    "label": _str_or(rp.get("label"), f"Parameter {j + 1}"),
                    "min": pmin,
                    "max": pmax,
                    "step": max(0.001, _coerce_float(rp.get("step"), 0.05)),
                    "default": _coerce_float(rp.get("default"), (pmin + pmax) / 2.0),
                }
            )
    if not params:
        params = copy.deepcopy(template.get("params") or [{"id": "gain", "label": "Mechanism strength", "min": 0.0, "max": 2.0, "step": 0.1, "default": 1.0}])
    sim["params"] = params
    final_kind = str(sim.get("kind") or "slider_plot")
    if final_kind == "slider_plot":
        sim["kernel"] = _detect_sim_kernel(sim)
    if final_kind == "matrix":
        # Only trusted template/IR structural points are kept; never accept LLM-invented cell values.
        pts = _valid_sim_points(template.get("points"), "matrix") if template.get("kind") == "matrix" else None
        sim["points"] = pts or _matrix_points()
        sim.pop("edges", None)
    elif final_kind == "dag":
        pts = _valid_sim_points(template.get("points"), "dag") if template.get("kind") == "dag" else None
        if pts is None:
            pts = [
                {"id": "input", "label": "Input"},
                {"id": "mechanism", "label": "Mechanism"},
                {"id": "outcome", "label": "Outcome"},
            ]
        sim["points"] = pts
        node_ids = {str(p.get("id") or "") for p in pts}
        raw_edges = raw.get("edges") if isinstance(raw.get("edges"), list) else None
        if raw_edges is None and template.get("kind") == "dag":
            raw_edges = template.get("edges")
        edges: list[dict[str, str]] = []
        for edge in _as_list(raw_edges)[:64]:
            if not isinstance(edge, dict):
                continue
            src = str(edge.get("from") or edge.get("src") or "")
            dst = str(edge.get("to") or edge.get("dst") or "")
            if src in node_ids and dst in node_ids:
                edges.append({"from": src, "to": dst})
        if not edges and len(pts) > 1:
            for a, b in zip(pts, pts[1:]):
                aid, bid = str(a.get("id") or ""), str(b.get("id") or "")
                if aid and bid:
                    edges.append({"from": aid, "to": bid})
        sim["edges"] = edges
    else:
        kernel = str(sim.get("kernel") or _detect_sim_kernel(sim))
        sim["kernel"] = kernel
        if kernel in ("softmax_scaling", "inverse_split", "warmup_schedule"):
            # Trusted named kernels always compute their own series; ignore LLM points.
            sim["points"] = _kernel_points(kernel, params)
            if not _str_or(sim.get("label")) or sim.get("label") == "Illustrative model":
                sim["label"] = "Exact kernel"
        else:
            # Generic linear models use template/IR points only; LLM-invented points are ignored.
            pts = (
                _valid_sim_points(template.get("points"), "slider_plot")
                if template.get("kind") in (None, "", "slider_plot")
                else None
            )
            if pts:
                sim["points"] = pts
                if not _str_or(sim.get("label")):
                    sim["label"] = "Illustrative model"
            else:
                # No trusted IR/template series exists: do not substitute an invented curve.
                sim["points"] = []
                sim["label"] = "Illustrative model"
        if isinstance(raw.get("edges"), list) and raw["edges"]:
            sim["edges"] = copy.deepcopy(raw["edges"][:64])
        else:
            sim.pop("edges", None)
    if str(sim.get("kind") or "slider_plot") == "slider_plot" and _looks_like_causal_mask_sim(sim):
        sim["kind"] = "matrix"
        sim["points"] = _matrix_points()
        sim.pop("edges", None)
        seq_param = next(
            (p for p in params if str(p.get("id") or "") != "coupling"), None
        )
        if seq_param is None:
            seq_param = {
                "id": "n",
                "label": "sequence length",
                "min": 2.0,
                "max": 12.0,
                "step": 1.0,
                "default": 6.0,
            }
        else:
            raw_label = str(seq_param.get("label") or "")
            seq_param["id"] = "n"
            if not raw_label or "position" in raw_label.lower():
                seq_param["label"] = "sequence length"
            pmin = max(2.0, _coerce_float(seq_param.get("min"), 2.0))
            pmax_orig = _coerce_float(seq_param.get("max"), max(8.0, pmin + 4.0))
            pmax = min(12.0, max(pmin + 1.0, pmax_orig))
            pdflt = min(max(_coerce_float(seq_param.get("default"), 6.0), pmin), pmax)
            seq_param.update({"min": pmin, "max": pmax, "step": 1.0, "default": pdflt})
        sim["params"] = [seq_param]
        if not _str_or(sim.get("x_label")):
            sim["x_label"] = "key position j"
        if not _str_or(sim.get("y_label")):
            sim["y_label"] = "query position i"
    return sim


def _coerce_hotspot(raw: dict[str, Any], template: dict[str, Any], index: int, fig_id: str) -> dict[str, Any]:
    hs = copy.deepcopy(template)
    hs["id"] = _str_or(raw.get("id"), hs.get("id") or f"{fig_id}_hs_{index + 1}")
    for key in ("label", "explanation"):
        val = _str_or(raw.get(key))
        if val:
            hs[key] = val
    for key, default in (("x", hs.get("x", 0.1)), ("y", hs.get("y", 0.1)), ("w", hs.get("w", 0.3)), ("h", hs.get("h", 0.2))):
        hs[key] = round(min(max(_coerce_float(raw.get(key), float(default)), 0.0), 1.0), 4)
    if hs.get("w", 0) <= 0:
        hs["w"] = 0.1
    if hs.get("h", 0) <= 0:
        hs["h"] = 0.1
    if hs["x"] + hs["w"] > 1.0:
        hs["w"] = round(max(0.02, 1.0 - hs["x"]), 4)
    if hs["y"] + hs["h"] > 1.0:
        hs["h"] = round(max(0.02, 1.0 - hs["y"]), 4)
    return hs


def _glossary_symbol_keys(symbol: Any) -> set[str]:
    raw = str(symbol or "").strip()
    if not raw:
        return set()
    variants = {raw.lower(), raw.strip("_^ ").lower()}
    try:
        norm = ir_mod._normalize_symbol_token(raw)
    except Exception:  # noqa: BLE001 - tolerant symbol normalization
        norm = raw
    norm_clean = str(norm or "").strip().strip("_^ ").lower()
    if norm_clean:
        variants.add(norm_clean)
    cleaned = re.sub(r"\\(?:text|mathrm|mathbf|mathit|operatorname|mathcal|mathbb)\{([^}]*)\}", r"\1", raw)
    cleaned = cleaned.replace("\\_", "_").replace("{", "").replace("}", "")
    cleaned = cleaned.strip().strip("_^ ").lower()
    if cleaned:
        variants.add(cleaned)
    return {v for v in variants if v}


def _allowed_glossary_symbols(base_glossary: Any, ir: Any) -> dict[str, str]:
    allowed: dict[str, str] = {}

    def register(raw_symbol: Any, canonical: Any = None) -> None:
        raw = str(raw_symbol or "").strip()
        if not raw:
            return
        canon = str(canonical or raw).strip()
        for key in _glossary_symbol_keys(raw):
            allowed.setdefault(key, canon)

    for entry in _as_list(base_glossary):
        if not isinstance(entry, dict):
            continue
        symbol = _str_or(entry.get("symbol"))
        register(symbol)
        name = _str_or(entry.get("name"))
        if name and len(name) >= 2:
            for key in _glossary_symbol_keys(name):
                allowed.setdefault(key, symbol)
    data = _as_dict(ir)
    for sym_entry in _as_list(data.get("symbols")):
        if not isinstance(sym_entry, dict):
            continue
        symbol = _str_or(sym_entry.get("symbol"))
        register(symbol)
        name = _str_or(sym_entry.get("name"))
        if name and len(name) >= 2:
            for key in _glossary_symbol_keys(name):
                allowed.setdefault(key, symbol)
    for eq in _as_list(data.get("equations")):
        if isinstance(eq, dict):
            for term in _str_list(eq.get("terms")):
                register(term)
    return allowed


def _merge_blueprint(
    base: dict[str, Any], llm_out: Any, *, ir: dict[str, Any] | None = None
) -> tuple[dict[str, Any], bool]:
    """Merge a candidate blueprint over ``base`` filling every missing field.

    Returns ``(blueprint, recognized)`` where ``recognized`` is False when the
    candidate has no usable blueprint structure.
    """
    if not isinstance(llm_out, dict):
        return copy.deepcopy(base), False
    recognized_keys = {
        "title", "subtitle", "one_sentence", "tiers", "sections", "equation_dissections",
        "figure_overlays", "simulations", "poe_gates", "analogy_cards", "isomorphism_radar",
        "micro_experiments", "glossary", "quiz", "source_refs",
    }
    if not (recognized_keys & set(llm_out.keys())):
        return copy.deepcopy(base), False

    out = copy.deepcopy(base)
    paper_title = _str_or(_as_dict(_as_dict(ir).get("metadata")).get("title"))
    for key in ("title", "subtitle", "one_sentence"):
        val = _str_or(llm_out.get(key))
        if val:
            out[key] = val
    if paper_title:
        # Keep the real paper title verbatim; framing belongs in subtitle.
        out["title"] = paper_title

    # tiers
    raw_tiers = llm_out.get("tiers")
    if isinstance(raw_tiers, dict):
        for tier in DEPTH_TIERS:
            raw_tier = raw_tiers.get(tier)
            if not isinstance(raw_tier, dict):
                continue
            summary = _str_or(raw_tier.get("summary"))
            if summary:
                out["tiers"][tier]["summary"] = summary
            if isinstance(raw_tier.get("sections"), list):
                out["tiers"][tier]["sections"] = _merge_tier_sections(raw_tier["sections"])

    # Build IR equation latex lookup so equation term_notes only keep symbols present in raw_latex.
    ir_eq_latex = {
        str(e.get("id")): _str_or(e.get("raw_latex"))
        for e in _as_list(_as_dict(ir).get("equations"))
        if isinstance(e, dict) and e.get("id")
    }
    ir_fig_meta = {
        str(f.get("id")): f
        for f in _as_list(_as_dict(ir).get("figures"))
        if isinstance(f, dict) and f.get("id")
    }

    # equation dissections by equation_id (merged before sections)
    raw_diss = llm_out.get("equation_dissections")
    if isinstance(raw_diss, list):
        by_eq = {d.get("equation_id"): d for d in out.get("equation_dissections", []) if isinstance(d, dict)}
        result = []
        seen = set()
        for raw in raw_diss:
            if not isinstance(raw, dict):
                continue
            eq_id = _str_or(raw.get("equation_id"))
            if eq_id not in by_eq or eq_id in seen:
                continue
            seen.add(eq_id)
            item = copy.deepcopy(by_eq[eq_id])
            raw_latex = ir_eq_latex.get(eq_id, "")
            title = _str_or(raw.get("title"))
            if title and not re.match(r"^equation\s*(\(?[\w.-]+\)?)?$", title.strip(), re.I):
                item["title"] = title
            raw_notes = raw.get("term_notes")
            if isinstance(raw_notes, dict) and any(isinstance(v, str) and v.strip() for v in raw_notes.values()):
                # LLM notes are authoritative when provided; filter to symbols matching raw_latex when available.
                filtered_notes: dict[str, str] = {}
                for k, v in raw_notes.items():
                    sk = str(k).strip()
                    if not isinstance(v, str) or not v.strip() or not sk:
                        continue
                    if raw_latex and not _symbol_in_latex(sk, raw_latex):
                        continue
                    filtered_notes[sk] = v.strip()
                item["term_notes"] = filtered_notes or {
                    str(k): str(v).strip()
                    for k, v in (item.get("term_notes") or {}).items()
                    if isinstance(v, str) and v.strip() and (not raw_latex or _symbol_in_latex(str(k), raw_latex))
                }
            elif raw_latex:
                item["term_notes"] = {
                    str(k): str(v).strip()
                    for k, v in (item.get("term_notes") or {}).items()
                    if isinstance(v, str) and v.strip() and _symbol_in_latex(str(k), raw_latex)
                }
            raw_units = raw.get("units")
            if isinstance(raw_units, dict) and any(isinstance(v, str) and v.strip() for v in raw_units.values()):
                filtered_units: dict[str, str] = {}
                for k, v in raw_units.items():
                    sk = str(k).strip()
                    if not isinstance(v, str) or not v.strip() or not sk:
                        continue
                    if raw_latex and not _symbol_in_latex(sk, raw_latex):
                        continue
                    filtered_units[sk] = v.strip()
                item["units"] = filtered_units
            elif raw_latex:
                item["units"] = {
                    str(k): str(v).strip()
                    for k, v in (item.get("units") or {}).items()
                    if isinstance(v, str) and v.strip() and _symbol_in_latex(str(k), raw_latex)
                }
            known_note_keys = {str(k) for k in (item.get("term_notes") or {}).keys()}
            steps = []
            for step in _as_list(raw.get("steps")):
                if isinstance(step, str) and step.strip():
                    stext = _strip_step_prefix(step)
                elif isinstance(step, dict):
                    stext = _strip_step_prefix(_first_nonempty(step.get("text"), step.get("description"), step.get("title")))
                else:
                    stext = ""
                if not stext:
                    continue
                if re.match(r"^(Read the stated expression|Identify the linked terms)\s*:", stext, re.I):
                    continue
                prefix = re.match(r"^([^\s:]{1,24}):\s", stext)
                if prefix and prefix.group(1) in known_note_keys:
                    continue
                steps.append(stext)
            if steps:
                item["steps"] = steps
            result.append(item)
        for d in out.get("equation_dissections", []):
            if isinstance(d, dict) and d.get("equation_id") not in seen:
                result.append(copy.deepcopy(d))
        out["equation_dissections"] = result

    # figure overlays by figure_id — match hotspots by ID and protect VLM bbox_norm as read-only!
    raw_overlays = llm_out.get("figure_overlays")
    if isinstance(raw_overlays, list):
        by_fig = {o.get("figure_id"): o for o in out.get("figure_overlays", []) if isinstance(o, dict)}
        result = []
        seen = set()
        for raw in raw_overlays:
            if not isinstance(raw, dict):
                continue
            fid = _str_or(raw.get("figure_id"))
            if fid not in by_fig or fid in seen:
                continue
            seen.add(fid)
            item = copy.deepcopy(by_fig[fid])
            fig_meta = ir_fig_meta.get(fid, {})
            item["title"] = _concise_figure_title(
                _str_or(fig_meta.get("label"), fid),
                _str_or(fig_meta.get("caption")),
                _str_or(raw.get("title")),
            )
            base_hotspots = [h for h in (item.get("hotspots") or []) if isinstance(h, dict)]
            base_hs_by_id = {str(h.get("id")): h for h in base_hotspots if _str_or(h.get("id"))}
            has_vlm_coords = any(bool(h.get("bbox_locked")) for h in base_hotspots)
            raw_hotspots = raw.get("hotspots")
            if isinstance(raw_hotspots, list) and raw_hotspots:
                if has_vlm_coords:
                    # Keep VLM hotspots and coordinates read-only; enrich label/explanation only when ID matches.
                    llm_hs_by_id = {
                        _str_or(hs.get("id")): hs
                        for hs in raw_hotspots
                        if isinstance(hs, dict) and _str_or(hs.get("id"))
                    }
                    updated_hs: list[dict[str, Any]] = []
                    for bh in base_hotspots:
                        hid = str(bh.get("id"))
                        merged_hs = copy.deepcopy(bh)
                        incoming = llm_hs_by_id.get(hid)
                        if incoming:
                            new_label = _str_or(incoming.get("label"))
                            new_expl = _str_or(incoming.get("explanation"))
                            if new_label:
                                merged_hs["label"] = new_label
                            if new_expl:
                                merged_hs["explanation"] = new_expl
                        updated_hs.append(merged_hs)
                    item["hotspots"] = updated_hs
                else:
                    hotspots = []
                    for j, hs in enumerate(raw_hotspots[:8]):
                        if not isinstance(hs, dict):
                            continue
                        hid = _str_or(hs.get("id"))
                        template_hs = base_hs_by_id.get(hid) or {}
                        hotspots.append(_coerce_hotspot(hs, template_hs, j, fid))
                    if hotspots:
                        item["hotspots"] = hotspots
            raw_bespoke = raw.get("bespoke")
            base_bespoke = item.get("bespoke") if isinstance(item.get("bespoke"), dict) else None
            base_points = base_bespoke.get("points") if isinstance(base_bespoke, dict) else None
            if isinstance(raw_bespoke, dict) and base_bespoke and base_points:
                # Only update metadata of an IR-derived chart; never let LLM points create/overwrite a chart.
                bespoke = copy.deepcopy(base_bespoke)
                for key in ("kind", "label", "description", "expression", "x_label", "y_label"):
                    val = _str_or(raw_bespoke.get(key))
                    if val:
                        bespoke[key] = val
                if bespoke.get("kind") not in ("line", "bar", "scatter"):
                    bespoke["kind"] = "line"
                bespoke["points"] = copy.deepcopy(base_points)
                if isinstance(raw_bespoke.get("params"), list) and raw_bespoke["params"]:
                    params = []
                    for j, rp in enumerate(raw_bespoke["params"][:4]):
                        if not isinstance(rp, dict):
                            continue
                        pmin = _coerce_float(rp.get("min"), 0.0)
                        pmax = _coerce_float(rp.get("max"), 1.0)
                        if pmax <= pmin:
                            pmax = pmin + 1.0
                        params.append(
                            {
                                "id": _str_or(rp.get("id"), f"param_{j + 1}"),
                                "label": _str_or(rp.get("label"), f"Parameter {j + 1}"),
                                "min": pmin,
                                "max": pmax,
                                "step": max(0.001, _coerce_float(rp.get("step"), 0.05)),
                                "default": _coerce_float(rp.get("default"), (pmin + pmax) / 2.0),
                            }
                        )
                    if params:
                        bespoke["params"] = params
                if bespoke.get("points"):
                    item["bespoke"] = bespoke
            elif base_bespoke is None:
                # Schematic figure with no IR series: ignore LLM bespoke chart entirely.
                item.pop("bespoke", None)
            result.append(item)
        for o in out.get("figure_overlays", []):
            if isinstance(o, dict) and o.get("figure_id") not in seen:
                result.append(copy.deepcopy(o))
        out["figure_overlays"] = result

    # simulations (when LLM supplies simulations, honor them without re-appending deterministic filler!)
    raw_sims = llm_out.get("simulations")
    if isinstance(raw_sims, list):
        base_by_id = {s.get("id"): s for s in out.get("simulations", []) if isinstance(s, dict)}
        base_list = list(out.get("simulations", []))
        result = []
        seen = set()
        for i, raw in enumerate(raw_sims[:12]):
            if not isinstance(raw, dict):
                continue
            template = base_by_id.get(str(raw.get("id") or "")) or {}
            sim = _coerce_sim(raw, template, i)
            if sim["id"] in seen:
                sim["id"] = f"{sim['id']}_{i + 1}"
            seen.add(sim["id"])
            result.append(sim)
        result = _renderable_simulations(result)
        if result:
            out["simulations"] = result
        else:
            out["simulations"] = base_list

    # poe gates (merge by id; drop gates referencing nonexistent figures)
    known_fig_ids = {str(o.get("figure_id")) for o in out.get("figure_overlays", []) if isinstance(o, dict)}
    raw_poe = llm_out.get("poe_gates")
    if isinstance(raw_poe, list):
        base_by_id = {g.get("id"): g for g in out.get("poe_gates", []) if isinstance(g, dict)}
        base_list = list(out.get("poe_gates", []))
        result = []
        seen = set()
        for i, raw in enumerate(raw_poe[:12]):
            if not isinstance(raw, dict):
                continue
            template = base_by_id.get(str(raw.get("id") or "")) or (base_list[min(i, len(base_list) - 1)] if base_list else {})
            gate = copy.deepcopy(template) if isinstance(template, dict) else {}
            gate["id"] = _str_or(raw.get("id"), gate.get("id") or f"poe_{i + 1}")
            figure_id = _str_or(raw.get("figure_id"), gate.get("figure_id") or "")
            if figure_id not in known_fig_ids:
                continue
            gate["figure_id"] = figure_id
            if not _str_or(gate.get("section_id")):
                gate["section_id"] = _str_or(raw.get("section_id"), (base.get("sections") or [{}])[0].get("id", ""))
            for key in ("section_id", "prompt", "reveal"):
                val = _str_or(raw.get(key))
                if val:
                    gate[key] = val
            options = _str_list(raw.get("options"))
            if len(options) >= 2:
                gate["options"] = options[:6]
            if not isinstance(gate.get("options"), list) or len(gate.get("options", [])) < 2:
                gate["options"] = ["The revealed result supports the stated trend.", "The revealed result shows the opposite pattern."]
            try:
                correct = int(raw.get("correct_index", gate.get("correct_index", 0)))
            except (TypeError, ValueError):
                correct = int(gate.get("correct_index", 0) or 0)
            gate["correct_index"] = max(0, min(len(gate["options"]) - 1, correct))
            for key in ("prompt", "reveal"):
                if not _str_or(gate.get(key)):
                    gate[key] = _first_nonempty(gate.get(key), "Predict the outcome before revealing the result.", "The result is shown in the source figure.")
            if gate["id"] in seen:
                gate["id"] = f"{gate['id']}_{i + 1}"
            seen.add(gate["id"])
            result.append(gate)
        if not result:
            for gate in base_list:
                if isinstance(gate, dict) and gate.get("id") not in seen and gate.get("figure_id") in known_fig_ids:
                    result.append(copy.deepcopy(gate))
        out["poe_gates"] = result

    # analogy cards
    raw_cards = llm_out.get("analogy_cards")
    base_cards = [c for c in out.get("analogy_cards", []) if isinstance(c, dict)]
    fallback_card = base_cards[0] if base_cards else _deterministic_analogy(ir={}, calibration={}, personal_context={}, analogies=[])
    if isinstance(raw_cards, list):
        cards: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for i, raw in enumerate(raw_cards[:4]):
            if not isinstance(raw, dict):
                continue
            fb = base_cards[min(i, len(base_cards) - 1)] if base_cards else fallback_card
            card = _normalize_analogy_card(raw, index=i, fallback=fb, ir=ir if isinstance(ir, dict) else {})
            if card["analogy_id"] in seen_ids:
                card["analogy_id"] = f"{card['analogy_id']}_{i + 1}"
            seen_ids.add(card["analogy_id"])
            cards.append(card)
        if cards:
            out["analogy_cards"] = cards

    # isomorphism radar
    raw_radar = llm_out.get("isomorphism_radar")
    if isinstance(raw_radar, dict):
        radar = copy.deepcopy(out.get("isomorphism_radar") or {})
        schema_tag = _str_or(raw_radar.get("schema_tag"))
        if schema_tag:
            radar["schema_tag"] = schema_tag
        transfer = _str_or(raw_radar.get("transfer_prompt"))
        if transfer:
            radar["transfer_prompt"] = transfer
        raw_twins = raw_radar.get("twins")
        if isinstance(raw_twins, list):
            twins = []
            for twin in raw_twins[:4]:
                if not isinstance(twin, dict):
                    continue
                domain = _str_or(twin.get("domain"))
                example = _str_or(twin.get("example"))
                structure = _str_or(twin.get("structure"))
                if domain and example and structure:
                    twins.append({"domain": domain, "example": example, "structure": structure})
            if twins:
                existing = [t for t in (radar.get("twins") or []) if isinstance(t, dict)]
                for extra in existing:
                    if len(twins) >= 2:
                        break
                    if extra.get("domain") not in {t["domain"] for t in twins}:
                        twins.append(extra)
                while len(twins) < 2:
                    twins.append({"domain": "Cross-domain analogue", "example": "A related system with a shared structure", "structure": "A recurring relation transfers across fields."})
                radar["twins"] = twins[:3]
        if not _str_or(radar.get("schema_tag")):
            radar["schema_tag"] = f"schema:{slugify((out.get('analogy_cards') or [{}])[0].get('schema_label', 'mechanism'))}"
        if not _str_or(radar.get("transfer_prompt")):
            radar["transfer_prompt"] = "Where does this pattern appear in another domain, and what technique from there could address the paper's limitation?"
        out["isomorphism_radar"] = radar

    # micro experiments (merged before sections so section assignments preserve LLM IDs!)
    raw_micro = llm_out.get("micro_experiments")
    if isinstance(raw_micro, list):
        base_micro = [m for m in out.get("micro_experiments", []) if isinstance(m, dict)]
        result = []
        seen = set()
        for i, raw in enumerate(raw_micro[:8]):
            if not isinstance(raw, dict):
                continue
            template = base_micro[min(i, len(base_micro) - 1)] if base_micro else {}
            item = copy.deepcopy(template) if template else {"id": f"me_{i + 1}", "title": "Break an assumption", "prompt": "Change a parameter and observe the result.", "what_to_watch": "Watch how the outcome responds."}
            # Never inherit binding or preset from an unrelated template entry.
            item.pop("sim_id", None)
            item.pop("param_id", None)
            item.pop("preset", None)
            for key in ("id", "title", "prompt", "what_to_watch", "sim_id", "param_id"):
                val = _str_or(raw.get(key))
                if val:
                    item[key] = val
            if not _str_or(item.get("id")):
                item["id"] = f"me_{i + 1}"
            if item["id"] in seen:
                item["id"] = f"{item['id']}_{i + 1}"
            seen.add(item["id"])
            if isinstance(raw.get("preset"), dict):
                item["preset"] = copy.deepcopy(raw["preset"])
            result.append(item)
        if result:
            for item in result:
                _bind_micro_experiment(item, out.get("simulations"))
            out["micro_experiments"] = result

    # glossary (base symbols first, then validated IR-grounded LLM overrides/additions)
    raw_glossary = llm_out.get("glossary")
    if isinstance(raw_glossary, list):
        merged: list[dict[str, str]] = []
        base_by_sym = {g.get("symbol"): g for g in out.get("glossary", []) if isinstance(g, dict)}
        seen_syms: set[str] = set()
        for sym, entry in base_by_sym.items():
            merged.append(copy.deepcopy(entry))
            seen_syms.add(str(sym))
        allowed_symbols = _allowed_glossary_symbols(out.get("glossary"), ir)
        for raw in raw_glossary[:60]:
            if not isinstance(raw, dict):
                continue
            raw_symbol = _str_or(raw.get("symbol"))
            if not raw_symbol:
                continue
            symbol = None
            for key in _glossary_symbol_keys(raw_symbol):
                if key in allowed_symbols:
                    symbol = allowed_symbols[key]
                    break
            if not symbol:
                continue
            name = _str_or(raw.get("name"), symbol)
            meaning = _str_or(raw.get("meaning"), f"Symbol used in the paper's equations.")
            if meaning.lower() == name.lower():
                meaning = "Symbol used in the paper's equations."
            entry = {
                "symbol": symbol,
                "name": name,
                "meaning": meaning,
                "dimension": _str_or(raw.get("dimension"), "unspecified"),
            }
            if symbol in seen_syms:
                for idx, existing in enumerate(merged):
                    if existing.get("symbol") == symbol:
                        merged[idx] = entry
                        break
            else:
                seen_syms.add(symbol)
                merged.append(entry)
        out["glossary"] = merged

    # quiz (merged before sections; backfill base quiz ONLY if LLM returned < 3 quiz cards!)
    raw_quiz = llm_out.get("quiz")
    if isinstance(raw_quiz, list):
        base_quiz = [q for q in out.get("quiz", []) if isinstance(q, dict)]
        result = []
        seen_ids: set[str] = set()
        seen_concepts: set[str] = set()
        for i, raw in enumerate(raw_quiz[:12]):
            if not isinstance(raw, dict):
                continue
            template = base_quiz[min(i, len(base_quiz) - 1)] if base_quiz else {}
            item = copy.deepcopy(template) if template else {}
            question = _str_or(raw.get("question"), item.get("question") or "")
            options = _str_list(raw.get("options"))
            if not options:
                options = _str_list(item.get("options"))
            if not question or len(options) < 2:
                continue
            try:
                correct = int(raw.get("correct_index", item.get("correct_index", 0)))
            except (TypeError, ValueError):
                correct = 0
            correct = max(0, min(len(options[:6]) - 1, correct))
            qid = _str_or(raw.get("id"), item.get("id") or f"quiz_{i + 1}")
            if qid in seen_ids:
                qid = f"{qid}_{i + 1}"
            seen_ids.add(qid)
            concept = _str_or(raw.get("concept_id"), item.get("concept_id") or f"concept:quiz-{i + 1}")
            seen_concepts.add(concept)
            tier = _str_or(raw.get("tier"), item.get("tier") or "first_principles")
            if tier not in DEPTH_TIERS:
                tier = "first_principles"
            result.append(
                {
                    "id": qid,
                    "concept_id": concept,
                    "question": question,
                    "options": options[:6],
                    "correct_index": correct,
                    "explanation": _str_or(raw.get("explanation"), item.get("explanation") or "Review the linked prerequisite concept."),
                    "tier": tier,
                }
            )
        if len(result) < 3:
            for base_q in base_quiz:
                if base_q.get("concept_id") not in seen_concepts:
                    result.append(copy.deepcopy(base_q))
                    seen_concepts.add(base_q.get("concept_id"))
        if result:
            out["quiz"] = result

    # source refs
    raw_refs = llm_out.get("source_refs")
    if isinstance(raw_refs, list):
        base_refs = [r for r in out.get("source_refs", []) if isinstance(r, dict)]
        base_by_id = {r.get("id"): r for r in base_refs}
        result = []
        seen_ids: set[str] = set()
        for i, raw in enumerate(raw_refs[:80]):
            if not isinstance(raw, dict):
                continue
            rid = _str_or(raw.get("id"), f"ref_{i + 1}")
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
            template = base_by_id.get(rid) or {}
            text = _str_or(raw.get("text"), template.get("text") or "")
            if not text:
                continue
            ref_label = _str_or(raw.get("label"), template.get("label") or f"[{i + 1}]")
            ref_text = _clean_reference_text(text, ref_label)
            if not ref_text:
                ref_text = _clean_reference_text(template.get("text") or "", ref_label)
            if not ref_text:
                continue
            result.append(
                {
                    "id": rid,
                    "label": ref_label,
                    "text": ref_text,
                }
            )
        for ref in base_refs:
            if ref.get("id") not in seen_ids:
                result.append(copy.deepcopy(ref))
        out["source_refs"] = result

    # sections (merged AFTER micro_experiments/quiz/figures/equations so merged LLM IDs are known!)
    raw_sections = llm_out.get("sections")
    if isinstance(raw_sections, list):
        llm_secs = [s for s in raw_sections if isinstance(s, dict)]
        if llm_secs:
            base_by_id = {s.get("id"): s for s in base.get("sections", [])}
            known_figs = {str(f.get("figure_id")) for f in out.get("figure_overlays", []) if isinstance(f, dict)}
            known_eqs = {str(e.get("equation_id")) for e in out.get("equation_dissections", []) if isinstance(e, dict)}
            known_me = {str(m.get("id")) for m in out.get("micro_experiments", []) if isinstance(m, dict)}
            known_quiz = {str(q.get("id")) for q in out.get("quiz", []) if isinstance(q, dict)}
            new_sections: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for i, raw_sec in enumerate(llm_secs[:40]):
                template = base_by_id.get(str(raw_sec.get("id") or "")) or base["sections"][min(i, len(base["sections"]) - 1)]
                sec = copy.deepcopy(template)
                candidate_id = _str_or(raw_sec.get("id"))
                if candidate_id and candidate_id not in seen_ids:
                    sec["id"] = candidate_id
                elif sec.get("id") in seen_ids:
                    sec["id"] = f"{sec.get('id')}_{i + 1}"
                seen_ids.add(str(sec["id"]))
                for field in ("title", "tier_focus", "body_md"):
                    val = _str_or(raw_sec.get(field))
                    if val:
                        sec[field] = val
                if sec.get("tier_focus") not in DEPTH_TIERS:
                    sec["tier_focus"] = template.get("tier_focus", "first_principles")
                # Honor explicit empty lists [] when present in raw_sec!
                for field, allowed in (
                    ("figure_ids", known_figs),
                    ("equation_ids", known_eqs),
                    ("micro_experiment_ids", known_me),
                    ("quiz_ids", known_quiz),
                ):
                    if field in raw_sec and isinstance(raw_sec.get(field), list):
                        sec[field] = list(dict.fromkeys(str(x) for x in raw_sec[field] if str(x) in allowed))
                    else:
                        sec[field] = [str(x) for x in (template.get(field) or []) if str(x) in allowed]
                if "source_refs" in raw_sec and isinstance(raw_sec.get("source_refs"), list):
                    sec["source_refs"] = _str_list(raw_sec.get("source_refs"))
                if "poe_id" in raw_sec:
                    poe_id = raw_sec.get("poe_id")
                    if isinstance(poe_id, str) and poe_id.strip():
                        sec["poe_id"] = poe_id.strip()
                    elif poe_id is None:
                        sec.pop("poe_id", None)
                new_sections.append(sec)
            out["sections"] = new_sections

    out = _reconcile_blueprint(out, base)
    out["_merged"] = True
    return out, True


def _reconcile_blueprint(out: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    """Ensure every figure/equation/micro/quiz/POE is referenced consistently."""
    sections = [s for s in out.get("sections", []) if isinstance(s, dict)]
    if not sections:
        sections = copy.deepcopy(base.get("sections") or [])
    out["sections"] = sections
    first_id = str(sections[0].get("id"))
    section_ids = {str(s.get("id")) for s in sections}

    known_figs = [str(o.get("figure_id")) for o in out.get("figure_overlays", []) if isinstance(o, dict)]
    known_eqs = [str(d.get("equation_id")) for d in out.get("equation_dissections", []) if isinstance(d, dict)]
    known_me = [str(m.get("id")) for m in out.get("micro_experiments", []) if isinstance(m, dict)]
    known_quiz = [str(q.get("id")) for q in out.get("quiz", []) if isinstance(q, dict)]
    known_poe = {str(g.get("id")): g for g in out.get("poe_gates", []) if isinstance(g, dict)}

    def choose_section(patterns: tuple[str, ...], *, fallback_last: bool = False) -> dict[str, Any]:
        for pattern in patterns:
            regex = re.compile(pattern, re.IGNORECASE)
            for sec in sections:
                hay = f"{sec.get('id', '')} {sec.get('title', '')}"
                if regex.search(hay):
                    return sec
        return sections[-1] if fallback_last and sections else sections[0]

    fig_slots = [
        choose_section((r"mechanism|core", r"method|architect|overview", r"overview")),
        choose_section((r"method|architect|model", r"mechanism|core", r"overview")),
        choose_section((r"method|architect|model", r"evidence|result", r"mechanism|core")),
        choose_section((r"evidence|result|eval|experiment", r"method", r"mechanism")),
    ]
    eq_slot = choose_section((r"equation|formal|math", r"mechanism|core", r"method"))
    me_slot = choose_section((r"mechanism|core", r"method", r"limitations"))
    quiz_slot = choose_section((r"connections|limitations|scope|evidence|result",), fallback_last=True)

    def ensure_ref(field: str, known: list[str], slot_fn: Any) -> None:
        known_set = set(known)
        # Single-owner canonical placement: deduplicate across all sections, keeping first owner.
        claimed: set[str] = set()
        for s in sections:
            deduped: list[str] = []
            for x in _as_list(s.get(field)):
                sx = str(x)
                if sx in known_set and sx not in claimed:
                    deduped.append(sx)
                    claimed.add(sx)
            s[field] = deduped
        for index, item in enumerate(known):
            if item not in claimed:
                target = slot_fn(index)
                target.setdefault(field, []).append(item)
                claimed.add(item)

    ensure_ref("figure_ids", known_figs, lambda i: fig_slots[min(i, len(fig_slots) - 1)])
    ensure_ref("equation_ids", known_eqs, lambda _i: eq_slot)
    ensure_ref("micro_experiment_ids", known_me, lambda _i: me_slot)
    ensure_ref("quiz_ids", known_quiz, lambda _i: quiz_slot)

    # POE gates: valid figure + valid section; relocate to a section that lists the figure.
    valid_gates: list[dict[str, Any]] = []
    known_fig_set = set(known_figs)
    for gate_id, gate in known_poe.items():
        fid = str(gate.get("figure_id") or "")
        if fid not in known_fig_set:
            continue
        current = next((s for s in sections if str(s.get("id")) == str(gate.get("section_id"))), None)
        if current is None or fid not in _as_list(current.get("figure_ids")):
            moved = next((s for s in sections if fid in _as_list(s.get("figure_ids"))), None)
            if moved is not None:
                current = moved
        if current is None:
            continue
        gate["section_id"] = str(current.get("id"))
        valid_gates.append(gate)
    out["poe_gates"] = valid_gates
    gates_by_sec: dict[str, list[str]] = {}
    for gate in valid_gates:
        gates_by_sec.setdefault(str(gate.get("section_id")), []).append(str(gate.get("id")))
    for s in sections:
        ids = gates_by_sec.get(str(s.get("id")))
        if ids:
            s["poe_id"] = ids[0]
        else:
            s.pop("poe_id", None)

    # source refs sections filter
    known_ref_ids = {str(r.get("id")) for r in out.get("source_refs", []) if isinstance(r, dict)}
    if known_ref_ids:
        for s in sections:
            if _as_list(s.get("source_refs")):
                s["source_refs"] = [str(x) for x in _as_list(s.get("source_refs")) if str(x) in known_ref_ids]

    # sanity minimums
    if not out.get("analogy_cards"):
        out["analogy_cards"] = copy.deepcopy(base.get("analogy_cards") or [])
    if not out.get("simulations"):
        out["simulations"] = copy.deepcopy(base.get("simulations") or [])
    if not out.get("micro_experiments"):
        out["micro_experiments"] = copy.deepcopy(base.get("micro_experiments") or [])
    if not out.get("quiz"):
        out["quiz"] = copy.deepcopy(base.get("quiz") or [])
    if not isinstance(out.get("tiers"), dict):
        out["tiers"] = copy.deepcopy(base.get("tiers") or {})
    for tier in DEPTH_TIERS:
        if tier not in out["tiers"] or not isinstance(out["tiers"][tier], dict):
            out["tiers"][tier] = copy.deepcopy(base.get("tiers", {}).get(tier, {"summary": "", "sections": []}))
    if not isinstance(out.get("isomorphism_radar"), dict) or not out["isomorphism_radar"].get("twins"):
        out["isomorphism_radar"] = copy.deepcopy(base.get("isomorphism_radar") or {})
    return out


async def _llm_json(
    llm: Any,
    prompt: str,
    *,
    cache: Any = None,
    paper_id: str | None = None,
    cache_tag: str,
    system: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"system": system}
    if timeout is not None:
        kwargs["timeout"] = timeout
    if cache is not None and paper_id and hasattr(llm, "cached_json"):
        try:
            return await llm.cached_json(
                prompt,
                cache=cache,
                paper_id=paper_id,
                cache_tag=cache_tag,
                cache_extra={"paper_id": paper_id, "prompt_version": cache_tag},
                **kwargs,
            )
        except TypeError:
            kwargs.pop("timeout", None)
            return await llm.cached_json(
                prompt,
                cache=cache,
                paper_id=paper_id,
                cache_tag=cache_tag,
                cache_extra={"paper_id": paper_id, "prompt_version": cache_tag},
                **kwargs,
            )
    if hasattr(llm, "complete_json"):
        try:
            return await llm.complete_json(prompt, **kwargs)
        except TypeError:
            kwargs.pop("timeout", None)
            return await llm.complete_json(prompt, **kwargs)
    if hasattr(llm, "cached_json"):
        return await llm.cached_json(prompt, cache=cache, paper_id=paper_id, cache_tag=cache_tag, **kwargs)
    raise PaperModelError("provider_invalid", "paper LLM exposes no JSON completion method")


async def build_blueprint(
    ir: dict[str, Any],
    calibration: Any,
    personal_context: Any,
    analogies: Any,
    llm: Any,
    *,
    cache: Any = None,
    paper_id: str | None = None,
) -> dict[str, Any]:
    """Build a blueprint via the LLM, merged over the deterministic scaffold."""
    data = normalize_ir(ir or {})
    base = deterministic_blueprint(data, calibration, personal_context, analogies)
    if llm is None:
        base["_blueprint_source"] = "deterministic_fallback"
        base["_merged"] = True
        return base
    condensed = _condense_ir(data, max_chars=40000)
    diagnostics = _extract_calibration_diagnostics(calibration)
    diag_block = ""
    if any(diagnostics.values()):
        diag_block = (
            "\n\nCALIBRATION DIAGNOSTICS (adapt subtly; skip/condense mastered concepts, gently address gaps/misconceptions, never quote raw private text verbatim):\n"
            + json.dumps(diagnostics, ensure_ascii=False, default=str)
        )
    prompt = (
        _BLUEPRINT_INSTRUCTIONS
        + "\n\nCALIBRATION VECTOR:\n"
        + json.dumps(_calibration_vector(calibration), ensure_ascii=False, default=str)
        + diag_block
        + "\n\nPERSONAL CONTEXT (private context only for tone/analogy selection; never copy private notes verbatim):\n"
        + json.dumps(_prompt_personal_context(personal_context), ensure_ascii=False, default=str)
        + "\n\nANALOGY CANDIDATES:\n"
        + json.dumps(_prompt_analogies(analogies), ensure_ascii=False, default=str)
        + "\n\nCONDENSED PAPER IR (the ONLY source of facts and numbers):\n"
        + json.dumps(condensed, ensure_ascii=False, default=str)
        + "\n\nProduce the complete blueprint JSON now. Use only numbers, figures and claims present in the condensed IR above."
    )
    try:
        llm_out = await _llm_json(
            llm,
            prompt,
            cache=cache,
            paper_id=paper_id,
            cache_tag=f"blueprint-{PROMPT_VERSIONS['blueprint']}",
            system="You are a rigorous scientific explainer compiler. Output strict JSON only. Never invent numbers or claims.",
            timeout=150.0,
        )
    except PaperModelError as exc:
        if exc.code in _MODEL_FATAL_CODES:
            raise
        fallback = copy.deepcopy(base)
        fallback["_blueprint_source"] = "deterministic_fallback"
        fallback["_merged"] = True
        fallback["_warnings"] = [f"LLM blueprint failed ({exc.code}); deterministic blueprint used."]
        return fallback
    if isinstance(llm_out, dict):
        if isinstance(llm_out.get("blueprint"), dict):
            llm_out = llm_out["blueprint"]
        elif "tiers" not in llm_out and any(k in llm_out for k in DEPTH_TIERS):
            llm_out = {
                "tiers": {k: llm_out[k] for k in DEPTH_TIERS if k in llm_out}
            }
        elif "explainer" in llm_out and isinstance(llm_out["explainer"], dict):
            llm_out = llm_out["explainer"]
    merged, recognized = _merge_blueprint(base, llm_out, ir=data)
    if not recognized:
        fallback = copy.deepcopy(base)
        fallback["_blueprint_source"] = "deterministic_fallback"
        fallback["_merged"] = True
        fallback["_warnings"] = ["LLM returned invalid blueprint structure; deterministic blueprint used."]
        return fallback
    core_keys = (
        "tiers", "sections", "equation_dissections", "figure_overlays",
        "simulations", "poe_gates", "analogy_cards", "micro_experiments", "quiz",
    )
    present_core = [k for k in core_keys if isinstance(llm_out, dict) and llm_out.get(k)]
    has_secs = isinstance(llm_out, dict) and isinstance(llm_out.get("sections"), list) and bool(llm_out.get("sections"))
    merged["_blueprint_source"] = "llm" if (has_secs and len(present_core) >= 3) else "partial_fallback"
    return merged


async def repair_blueprint(
    blueprint: dict[str, Any],
    ungrounded: list[str] | None,
    ir: dict[str, Any],
    llm: Any,
    *,
    cache: Any = None,
    paper_id: str | None = None,
) -> dict[str, Any]:
    """Rewrite/remove ungrounded numeric claims using only the IR."""
    data = _grounding_ir(normalize_ir(ir or {}))
    current = copy.deepcopy(blueprint if isinstance(blueprint, dict) else {})
    ungrounded_now = ungrounded_numbers(blueprint_text(current), data)
    tokens = sorted(set(str(t) for t in (ungrounded or []) if str(t).strip()) | set(ungrounded_now))
    if not tokens:
        return current
    if llm is not None:
        allowed = sorted(collect_ir_numbers(data))
        condensed = _condense_ir(data, max_chars=30000)
        prompt = (
            "You are repairing numeric grounding errors in an explainer blueprint JSON.\n"
            "The blueprint below contains numeric tokens that do NOT appear in the paper IR: "
            + ", ".join(tokens)
            + "\nRewrite ONLY the offending sentences so every numeric value is one that appears in the IR, "
            "or remove the numeric claim entirely and describe the result qualitatively. "
            "Keep the same JSON schema and all IDs unchanged. Never invent numbers, statistics, p-values, "
            "sample sizes, years or claims. Return the complete repaired blueprint JSON only.\n\n"
            "IR NUMBERS THAT ARE ALLOWED: "
            + json.dumps(allowed, ensure_ascii=False)
            + "\n\nCONDENSED IR:\n"
            + json.dumps(condensed, ensure_ascii=False, default=str)
            + "\n\nCURRENT BLUEPRINT:\n"
            + json.dumps(current, ensure_ascii=False, default=str)
        )
        try:
            llm_out = await _llm_json(
                llm,
                prompt,
                cache=cache,
                paper_id=paper_id,
                cache_tag=f"repair-{PROMPT_VERSIONS['repair']}",
                system="You repair numeric grounding defects. Output strict JSON only using only IR numbers.",
                timeout=120.0,
            )
            if isinstance(llm_out, dict) and (set(llm_out.keys()) & {
                "title", "subtitle", "one_sentence", "tiers", "sections", "equation_dissections",
                "figure_overlays", "simulations", "poe_gates", "analogy_cards", "isomorphism_radar",
                "micro_experiments", "glossary", "quiz", "source_refs",
            }):
                merged, recognized = _merge_blueprint(current, llm_out, ir=data)
                if recognized:
                    current = merged
        except PaperModelError as exc:
            if exc.code in _MODEL_FATAL_CODES:
                logger.info("papers: repair LLM auth/config error (%s); using deterministic grounding cleanup", exc.code)
        except Exception:  # noqa: BLE001 - deterministic cleanup always available
            logger.debug("papers: repair LLM call failed; using deterministic cleanup", exc_info=True)
    # Deterministic guarantee: neutralize any remaining ungrounded numbers.
    current = _replace_ungrounded_in_obj(current, data)
    remaining = ungrounded_numbers(blueprint_text(current), data)
    if remaining:
        # Second pass with aggressive digit normalization outside IDs.
        current = _replace_ungrounded_in_obj(current, data)
    return current


# ────────────────────────────────────────────────────────────────────────────
# HTML markdown / table sanitization / artifact compilation
# ────────────────────────────────────────────────────────────────────────────

_MATH_TOKEN_RE = re.compile(
    r"(?<!\\)\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]|\\\(([\s\S]+?)\\\)|(?<!\\)\$([^$\n]+?)\$"
)
_BARE_LATEX_RE = re.compile(
    r"\\(?:alpha|beta|gamma|delta|epsilon|varepsilon|theta|lambda|mu|sigma|tau|phi|psi|omega|Delta|Sigma|Omega|sqrt|frac|mathrm|text)"
    r"(?:\{[^}]*\})*"
    r"(?:_\{[^}]*\}|_[A-Za-z0-9]|\^\{[^}]*\}|\^[A-Za-z0-9])*"
    r"(?:\s*=\s*[-+]?(?:10\^\{[^}]+\}|\d+(?:\.\d+)?))?"
)
_LATEX_COMMAND_NAME_RE = re.compile(r"\\[A-Za-z]+")
_SCRIPT_BRACE_TRIGGER_RE = re.compile(
    r"(?:[A-Za-z][A-Za-z0-9_]*|[0-9]+(?:\.[0-9]+)?)\s*[_^]\s*\{"
)
_MATH_IDENT_RE = re.compile(r"[^\W\d_]+")
_MATH_NUMBER_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?")
_MATH_OPERATOR_COMMANDS = frozenset(
    {
        "cdot", "times", "div", "pm", "mp", "in", "notin", "approx", "sim",
        "leq", "le", "geq", "ge", "neq", "ne", "equiv", "to", "rightarrow",
        "leftarrow", "leftrightarrow", "mapsto", "subset", "subseteq", "cup",
        "cap", "propto", "ll", "gg",
    }
)
_MATH_PREFIX_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_^{}+-*/=")


def _match_balanced_group(text: str, start: int, open_ch: str = "{", close_ch: str = "}") -> int:
    if start >= len(text) or text[start] != open_ch:
        return -1
    depth = 0
    i = start
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return -1


def _consume_math_script(text: str, pos: int) -> int:
    if pos >= len(text) or text[pos] not in "_^":
        return pos
    i = pos + 1
    while i < len(text) and text[i] == " ":
        i += 1
    if i >= len(text):
        return pos
    if text[i] == "{":
        end = _match_balanced_group(text, i, "{", "}")
        return end if end > i else pos
    if text[i] == "\\":
        end = _consume_latex_command(text, i)
        return end if end > i else pos
    if text[i] in "+-" and i + 1 < len(text) and text[i + 1].isalnum():
        return i + 2
    if text[i].isalnum():
        return i + 1
    return pos


def _consume_latex_command(text: str, pos: int) -> int:
    match = _LATEX_COMMAND_NAME_RE.match(text, pos)
    if match:
        end = match.end()
    elif pos + 1 < len(text) and text[pos] == "\\" and not text[pos + 1].isspace():
        end = pos + 2
    else:
        return pos
    if end < len(text) and text[end] == "*":
        end += 1
    while end < len(text):
        ch = text[end]
        if ch == "{":
            nxt = _match_balanced_group(text, end, "{", "}")
            if nxt <= end:
                break
            end = nxt
        elif ch == "[":
            nxt = _match_balanced_group(text, end, "[", "]")
            if nxt <= end:
                break
            end = nxt
        elif ch in "_^":
            nxt = _consume_math_script(text, end)
            if nxt <= end:
                break
            end = nxt
        elif ch == "(":
            nxt = _match_balanced_group(text, end, "(", ")")
            if nxt <= end:
                break
            end = nxt
        else:
            break
    return end


_MATH_KNOWN_WORDS = frozenset(
    {
        "sin", "cos", "tan", "cot", "sec", "csc", "log", "ln", "exp", "min",
        "max", "argmax", "argmin", "mean", "sum", "sqrt", "abs", "softmax",
        "sigmoid", "tanh", "relu", "gelu", "attention", "multihead", "layernorm",
        "concat", "ffn", "norm", "where", "otherwise",
    }
)
_MATH_PROSE_STOPWORDS = frozenset(
    {
        "is", "are", "was", "were", "be", "to", "of", "in", "on", "at", "for",
        "and", "or", "the", "an", "we", "it", "as", "by", "with", "that", "this",
        "if", "then", "else", "when", "while", "which", "who", "do", "does", "did",
        "can", "could", "may", "might", "will", "would", "should", "has", "have",
        "had", "into", "onto", "over", "under", "about", "above", "below", "between",
        "through", "during", "before", "after", "within", "without", "along", "across",
    }
)


def _strip_math_markup_for_words(content: str) -> str:
    out: list[str] = []
    i = 0
    n = len(content)
    while i < n:
        ch = content[i]
        if ch == "\\":
            nxt = _consume_latex_command(content, i)
            if nxt > i:
                i = nxt
                continue
        if ch in "_^":
            nxt = _consume_math_script(content, i)
            if nxt > i:
                i = nxt
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _group_looks_math(content: str, open_ch: str = "(") -> bool:
    if not content:
        return False
    has_markup = bool(re.search(r"\\[A-Za-z]+|[_^]\s*\{|[_^][A-Za-z0-9]", content))
    if not has_markup:
        # Plain parenthesized math lists/tuples only; brackets/braces stay prose/citations.
        if open_ch != "(":
            return False
        if not re.search(r"[,;]|[+\-*/=<>]", content):
            return False
        if not re.fullmatch(r"[\sA-Za-z0-9.,;:+\-*/=<>^_()\[\]{}%|!]+", content):
            return False
    stripped = _strip_math_markup_for_words(content)
    if not stripped.strip():
        return len(content) <= 120
    for word in re.findall(r"[A-Za-z]{3,}", stripped):
        if word.lower() not in _MATH_KNOWN_WORDS:
            return False
    for word in re.findall(r"\b[A-Za-z]{2}\b", stripped):
        if word.lower() in _MATH_PROSE_STOPWORDS:
            return False
    if len(content) > 120:
        compact = re.sub(r"\s+", "", stripped)
        if not compact:
            return True
        # Allow long groups only when what remains after markup is pure math symbols.
        if not re.fullmatch(r"[A-Za-z0-9+\-*/=<>.,;:!|^_(){}\[\]%]*", compact):
            return False
        if len(re.findall(r"[A-Za-z]{2,}", compact)) > 4:
            return False
    return True


def _looks_like_math_atom_start(text: str, pos: int) -> bool:
    if pos >= len(text):
        return False
    ch = text[pos]
    if ch == "\\":
        return bool(_LATEX_COMMAND_NAME_RE.match(text, pos)) or (
            pos + 1 < len(text) and text[pos + 1] in "{}[]|"
        )
    if ch in "([{":
        return True
    if ch.isdigit():
        return True
    if ch.isalpha():
        match = _MATH_IDENT_RE.match(text, pos)
        word = match.group(0) if match else ch
        if len(word) == 1:
            return True
        end = match.end() if match else pos + 1
        return end < len(text) and text[end] in "_^"
    return False


def _math_operator_length(text: str, pos: int) -> int:
    if pos >= len(text):
        return 0
    ch = text[pos]
    if ch == "\\":
        match = _LATEX_COMMAND_NAME_RE.match(text, pos)
        if match and match.group(0)[1:] in _MATH_OPERATOR_COMMANDS:
            return match.end() - pos
        return 0
    if ch in "=+-*/<>":
        return 1
    return 0


def _consume_math_atom(text: str, pos: int) -> int:
    if pos >= len(text):
        return pos
    ch = text[pos]
    if ch == "\\":
        return _consume_latex_command(text, pos)
    if ch in "([{":
        close_ch = {"(": ")", "[": "]", "{": "}"}[ch]
        nxt = _match_balanced_group(text, pos, ch, close_ch)
        return nxt if nxt > pos else pos
    if ch.isdigit():
        match = _MATH_NUMBER_RE.match(text, pos)
        if not match:
            return pos
        end = match.end()
        while end < len(text) and text[end] in "_^":
            nxt = _consume_math_script(text, end)
            if nxt <= end:
                break
            end = nxt
        return end
    if ch.isalpha():
        match = _MATH_IDENT_RE.match(text, pos)
        if not match:
            return pos
        end = match.end()
        while end < len(text) and text[end] in "_^":
            nxt = _consume_math_script(text, end)
            if nxt <= end:
                break
            end = nxt
        return end
    return pos


def _parse_math_expression(text: str, start: int, limit: int) -> int:
    pos = start
    consumed = False
    last_was_operator = False
    while pos < limit:
        ch = text[pos]
        if ch.isspace():
            j = pos
            while j < limit and text[j].isspace():
                j += 1
            if j >= limit:
                break
            op_len = _math_operator_length(text, j)
            if op_len:
                k = j + op_len
                while k < limit and text[k].isspace():
                    k += 1
                if k < limit and _looks_like_math_atom_start(text, k):
                    pos = k
                    last_was_operator = True
                    continue
                break
            if last_was_operator and _looks_like_math_atom_start(text, j):
                pos = j
                last_was_operator = False
                continue
            break
        if ch == "\\":
            match = _LATEX_COMMAND_NAME_RE.match(text, pos)
            if match and match.group(0)[1:] in _MATH_OPERATOR_COMMANDS:
                k = match.end()
                while k < limit and text[k].isspace():
                    k += 1
                if k < limit and _looks_like_math_atom_start(text, k):
                    pos = k
                    last_was_operator = True
                    continue
                break
            nxt = _consume_latex_command(text, pos)
            if nxt <= pos:
                break
            pos = nxt
            consumed = True
            last_was_operator = False
            continue
        op_len = _math_operator_length(text, pos)
        if op_len:
            k = pos + op_len
            while k < limit and text[k].isspace():
                k += 1
            if k < limit and _looks_like_math_atom_start(text, k):
                pos = k
                last_was_operator = True
                continue
            break
        if ch == ",":
            if (
                pos + 1 < limit
                and not text[pos + 1].isspace()
                and _looks_like_math_atom_start(text, pos + 1)
            ):
                pos += 1
                last_was_operator = False
                continue
            break
        if ch.isalnum() or ch in "([{":
            nxt = _consume_math_atom(text, pos)
            if nxt <= pos:
                break
            pos = nxt
            consumed = True
            last_was_operator = False
            continue
        if ch == "." and text.startswith("...", pos):
            pos += 3
            continue
        break
    return pos if consumed else start


def _bare_math_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    n = len(text)
    code_spans = [(m.start(), m.end()) for m in re.finditer(r"`[^`\n]+`", text)]
    i = 0

    def in_code(pos: int) -> int:
        for start, end in code_spans:
            if start <= pos < end:
                return end
        return 0

    while i < n:
        skip = in_code(i)
        if skip:
            i = skip
            continue
        ch = text[i]
        start = -1
        if ch == "\\" and _LATEX_COMMAND_NAME_RE.match(text, i):
            start = i
        elif ch in "([{":
            close_ch = {"(": ")", "[": "]", "{": "}"}[ch]
            nxt = _match_balanced_group(text, i, ch, close_ch)
            if nxt > i and _group_looks_math(text[i + 1 : nxt - 1], ch):
                spans.append((i, nxt))
                i = nxt
                continue
        elif (i == 0 or not (text[i - 1].isalnum() or text[i - 1] in "_\\")) and _SCRIPT_BRACE_TRIGGER_RE.match(text, i):
            start = i
        if start < 0:
            i += 1
            continue
        expanded = start
        while expanded > 0 and not text[expanded - 1].isspace():
            prev_ch = text[expanded - 1]
            if prev_ch in _MATH_PREFIX_CHARS:
                expanded -= 1
            else:
                break
        end = _parse_math_expression(text, expanded, n)
        if end <= start:
            i += 1
            continue
        # Trim trailing spaces/commas that may have slipped in.
        while end > start and text[end - 1] in " ,;":
            end -= 1
        if end > start:
            spans.append((expanded, end))
            i = end
        else:
            i += 1
    spans.sort()
    merged: list[tuple[int, int]] = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def _e(value: Any) -> str:
    return _html.escape("" if value is None else str(value), quote=True)


def _math_span(latex: str, *, display: bool) -> str:
    cls = "math math-display" if display else "math math-inline"
    return (
        f'<span class="{cls}" data-display="{"true" if display else "false"}" '
        f'data-math="{_e(latex)}">{_e(latex)}</span>'
    )


_TABLE_MATH_PURE_RE = re.compile(r"^[A-Za-z0-9\u0370-\u03ff\s\\{}_^()\[\]+\-*/=.,;:|%<>!~']+$")


def _looks_like_pure_math_cell(stripped: str) -> bool:
    if not stripped or len(stripped) > 200 or not _TABLE_MATH_PURE_RE.match(stripped):
        return False
    # Ignore braced scripts/command arguments when checking for prose words.
    tmp = re.sub(r"\{[^{}]*\}", " ", stripped)
    tmp = re.sub(r"\\[A-Za-z]+", " ", tmp)
    for word in re.findall(r"[^\W\d_]+", tmp):
        if len(word) <= 2:
            continue
        if word.lower() not in _MATH_KNOWN_WORDS:
            return False
    return True


def _render_inline_math_or_text(value: Any) -> str:
    """Render short LaTeX/script notation (table cells, symbols) as KaTeX placeholders."""
    text = str(value or "")
    if not text:
        return ""
    stripped = text.strip()
    if not stripped:
        return _e(text)
    has_cmd = bool(re.search(r"\\[A-Za-z]+", stripped))
    has_script = bool(re.search(r"[_^]\s*\{", stripped))
    if (has_cmd or has_script) and _looks_like_pure_math_cell(stripped):
        lead = text[: len(text) - len(text.lstrip())]
        trail = text[len(text.rstrip()) :]
        return lead + _math_span(stripped, display=False) + trail
    if has_cmd or has_script:
        spans = _bare_math_spans(text)
        if spans:
            out: list[str] = []
            last = 0
            for start, end in spans:
                out.append(_e(text[last:start]))
                out.append(_math_span(text[start:end].strip(), display=False))
                last = end
            out.append(_e(text[last:]))
            return "".join(out)
    return _e(text)


def render_markdown(text: Any) -> str:
    """Render a safe markdown subset; all HTML is escaped before transforms."""
    raw = str(text or "").replace("\x00", "")
    if not raw.strip():
        return ""
    placeholders: list[tuple[bool, str]] = []

    def stash(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            display, latex = True, match.group(1)
        elif match.group(2) is not None:
            display, latex = True, match.group(2)
        elif match.group(3) is not None:
            display, latex = False, match.group(3)
        else:
            display, latex = False, match.group(4) or ""
        latex = latex.strip()
        token = f"\x00MATH{len(placeholders)}\x00"
        placeholders.append((display, latex))
        return token

    def stash_bare(match: re.Match[str]) -> str:
        latex = match.group(0).strip()
        token = f"\x00MATH{len(placeholders)}\x00"
        placeholders.append((False, latex))
        return token

    raw = _MATH_TOKEN_RE.sub(stash, raw)
    # Also stash bare inline LaTeX/math snippets so they render via KaTeX instead of leaking.
    bare_spans = _bare_math_spans(raw)
    if bare_spans:
        rebuilt: list[str] = []
        last = 0
        for start, end in bare_spans:
            rebuilt.append(raw[last:start])
            latex = raw[start:end].strip()
            token = f"\x00MATH{len(placeholders)}\x00"
            placeholders.append((False, latex))
            rebuilt.append(token)
            last = end
        rebuilt.append(raw[last:])
        raw = "".join(rebuilt)
    escaped = _html.escape(raw, quote=False)

    def inline(segment: str) -> str:
        s = segment
        # Protect inline code spans before underscore/asterisk emphasis transforms.
        code_slots: list[str] = []

        def stash_code(m: re.Match[str]) -> str:
            token = f"\x00CODE{len(code_slots)}\x00"
            inner = m.group(1)
            if re.search(r"\\[A-Za-z]+|[_^]\s*\{", inner):
                code_slots.append(_math_span(_html.unescape(inner).strip(), display=False))
            else:
                code_slots.append(f"<code>{inner}</code>")
            return token

        s = re.sub(r"`([^`]+)`", stash_code, s)
        s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"(?<![A-Za-z0-9_])__([^_\n]+)__(?![A-Za-z0-9_])", r"<strong>\1</strong>", s)
        s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", s)
        # Never turn underscores inside identifiers (d_k, d_model, head_i, W_1, P_drop, warmup_steps) into <em>.
        s = re.sub(
            r"(?<![A-Za-z0-9_\\])_(?!\s)([^_\n]+?)(?<!\s)_(?![A-Za-z0-9_])",
            r"<em>\1</em>",
            s,
        )
        for idx, code_html in enumerate(code_slots):
            s = s.replace(f"\x00CODE{idx}\x00", code_html)
        return s

    lines = escaped.split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith("```"):
            i += 1
            code_lines: list[str] = []
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            out.append("<pre><code>" + "\n".join(code_lines) + "</code></pre>")
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            level = min(6, max(3, len(heading.group(1)) + 1))
            out.append(f"<h{level}>{inline(heading.group(2))}</h{level}>")
            i += 1
            continue
        if re.match(r"^([-*_])\1{2,}\s*$", stripped):
            out.append("<hr>")
            i += 1
            continue
        if stripped.startswith(">"):
            quote_lines = []
            while i < n and lines[i].strip().startswith(">"):
                quote_lines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            out.append("<blockquote><p>" + inline(" ".join(quote_lines)) + "</p></blockquote>")
            continue
        if re.match(r"^[-*+]\s+", stripped):
            items = []
            while i < n and re.match(r"^\s*[-*+]\s+", lines[i]):
                items.append(re.sub(r"^\s*[-*+]\s+", "", lines[i]))
                i += 1
            out.append("<ul>" + "".join(f"<li>{inline(item)}</li>" for item in items) + "</ul>")
            continue
        if re.match(r"^\d+[.)]\s+", stripped):
            items = []
            while i < n and re.match(r"^\s*\d+[.)]\s+", lines[i]):
                items.append(re.sub(r"^\s*\d+[.)]\s+", "", lines[i]))
                i += 1
            out.append("<ol>" + "".join(f"<li>{inline(item)}</li>" for item in items) + "</ol>")
            continue
        para_lines = [stripped]
        i += 1
        while i < n:
            nxt = lines[i]
            ns = nxt.strip()
            if not ns or ns.startswith("```") or re.match(r"^#{1,6}\s+", ns) or ns.startswith(">") or re.match(r"^[-*+]\s+", ns) or re.match(r"^\d+[.)]\s+", ns) or re.match(r"^([-*_])\1{2,}\s*$", ns):
                break
            para_lines.append(ns)
            i += 1
        out.append("<p>" + inline(" ".join(para_lines)) + "</p>")
    html = "\n".join(out)
    for idx, (display, latex) in enumerate(placeholders):
        html = html.replace(f"\x00MATH{idx}\x00", _math_span(latex, display=display))
    return html


class _TableSanitizer:
    """Allowlisted table HTML sanitizer preserving inline emphasis + spans."""

    TABLE_TAGS = {"table", "caption", "thead", "tbody", "tfoot", "tr", "th", "td", "colgroup", "col"}
    INLINE_TAGS = {"b", "strong", "u", "sup", "sub", "em", "i", "br", "small"}
    VOID_TAGS = {"br", "col"}

    def __init__(self) -> None:
        self.parts: list[str] = []
        self.stack: list[str] = []

    def sanitize(self, fragment: str) -> str:
        from html.parser import HTMLParser

        sanitizer = self

        class _Parser(HTMLParser):
            def __init__(self) -> None:
                super().__init__(convert_charrefs=True)

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                sanitizer._start(tag, attrs)

            def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                sanitizer._start(tag, attrs, self_closing=True)

            def handle_endtag(self, tag: str) -> None:
                sanitizer._end(tag)

            def handle_data(self, data: str) -> None:
                sanitizer.parts.append(sanitizer._render_data(data))

            def handle_comment(self, data: str) -> None:  # drop comments
                return

            def handle_decl(self, decl: str) -> None:
                return

            def handle_pi(self, data: str) -> None:
                return

        parser = _Parser()
        try:
            parser.feed(str(fragment or ""))
            parser.close()
        except Exception:  # noqa: BLE001 - best effort on malformed markup
            pass
        while self.stack:
            self.parts.append(f"</{self.stack.pop()}>")
        return "".join(self.parts)

    def _render_data(self, data: str) -> str:
        return _render_inline_math_or_text(data)

    def _start(self, tag: str, attrs: list[tuple[str, str | None]], *, self_closing: bool = False) -> None:
        tag = tag.lower()
        if tag not in self.TABLE_TAGS and tag not in self.INLINE_TAGS:
            return
        parts = [f"<{tag}"]
        has_scope = False
        for name, value in attrs:
            attr = name.lower()
            val = "" if value is None else str(value)
            if tag in ("td", "th"):
                if attr in ("colspan", "rowspan"):
                    try:
                        num = int(val.strip())
                    except ValueError:
                        continue
                    if 1 <= num <= 100:
                        parts.append(f' {attr}="{num}"')
                elif attr == "scope" and val.lower() in ("row", "col", "rowgroup", "colgroup"):
                    parts.append(f' scope="{val.lower()}"')
                    has_scope = True
            elif tag == "col" and attr == "span":
                try:
                    num = int(val.strip())
                except ValueError:
                    continue
                if 1 <= num <= 100:
                    parts.append(f' span="{num}"')
        if tag == "th" and not has_scope:
            parts.append(' scope="col"' if "thead" in self.stack else ' scope="row"')
        if tag in self.VOID_TAGS or self_closing:
            parts.append(">")
            self.parts.append("".join(parts))
            return
        parts.append(">")
        self.parts.append("".join(parts))
        self.stack.append(tag)

    def _end(self, tag: str) -> None:
        tag = tag.lower()
        if tag not in self.TABLE_TAGS and tag not in self.INLINE_TAGS:
            return
        if tag in self.VOID_TAGS:
            return
        if tag in self.stack:
            while self.stack:
                top = self.stack.pop()
                self.parts.append(f"</{top}>")
                if top == tag:
                    break


def sanitize_table_html(fragment: str) -> str:
    cleaned = _TableSanitizer().sanitize(fragment)
    if "<table" not in cleaned.lower():
        if cleaned.strip():
            cleaned = f'<table class="paper-table"><tbody>{cleaned}</tbody></table>'
        else:
            cleaned = ""
    return cleaned


def _row_has_numeric_token(row_html: str) -> bool:
    text = strip_html(row_html).replace("\u00a0", " ")
    if not text:
        return False
    return bool(re.search(r"(?:^|\s)[-+]?\d+(?:[.,]\d+)*(?=\s|$|[%)\],])", text))


def _count_table_data_rows(html_safe: str) -> int:
    rows = re.findall(r"(?is)<tr\b[^>]*>.*?</tr>", html_safe)
    if not rows:
        return 0
    if re.search(r"(?is)<thead\b", html_safe):
        thead_m = re.search(r"(?is)<thead\b[^>]*>.*?</thead>", html_safe)
        if thead_m:
            return max(0, len(rows) - len(re.findall(r"(?is)<tr\b", thead_m.group(0))))
    header_count = 0
    remaining_header_rows = 0
    first_row_spans = bool(re.search(r"(?is)rowspan|colspan", rows[0]))
    for j, row in enumerate(rows[:4]):
        has_th = bool(re.search(r"(?is)<th\b", row))
        has_numeric = _row_has_numeric_token(row)
        is_header = False
        if j == 0:
            is_header = has_th or not has_numeric
        elif remaining_header_rows > 0:
            is_header = True
        elif has_th and not has_numeric and first_row_spans:
            is_header = True
        if not is_header:
            break
        header_count += 1
        max_span = 1
        for cell in re.finditer(r"(?is)<t[hd]\b[^>]*>", row):
            match = re.search(r"(?is)rowspan\s*=\s*['\"]?(\d+)", cell.group(0))
            if match:
                try:
                    max_span = max(max_span, int(match.group(1)))
                except ValueError:
                    pass
        remaining_header_rows = max(remaining_header_rows - 1, max_span - 1)
    return max(0, len(rows) - header_count)


def _embed_crop(
    paths: Any, crop_relpath: str, paper_id: str | None = None
) -> tuple[str | None, str | None]:
    rel = str(crop_relpath or "").strip()
    if not rel:
        return None, None
    try:
        clean_rel = rel.lstrip("/")
        pid = clean_id(str(paper_id), "paper") if paper_id else ""
        # IR crop paths are relative to the paper directory ("crops/fig_1.png").
        if pid and not clean_rel.startswith(pid + "/"):
            crop_path = paths.managed_path(f"{pid}/{clean_rel}")
            if not crop_path.exists():
                crop_path = paths.managed_path(clean_rel)
        else:
            crop_path = paths.managed_path(clean_rel)
    except Exception:
        return None, f"figure crop path rejected ({rel})"
    if not crop_path.exists():
        return None, f"figure crop missing ({rel})"
    try:
        from PIL import Image

        with Image.open(crop_path) as im:
            im.load()
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                rgb = bg
            else:
                rgb = im.convert("RGB")
            max_width = 1400
            if rgb.width > max_width:
                ratio = max_width / float(rgb.width)
                new_h = max(1, int(round(rgb.height * ratio)))
                rgb = rgb.resize((max_width, new_h), Image.LANCZOS)
            buf = io.BytesIO()
            mime = "image/webp"
            try:
                rgb.save(buf, format="WEBP", quality=82, method=4)
            except Exception:
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=82, optimize=True)
                mime = "image/jpeg"
            encoded = base64.b64encode(buf.getvalue()).decode("ascii")
            return f"data:{mime};base64,{encoded}", None
    except ImportError:
        return None, "Pillow unavailable; figure crop skipped"
    except Exception as exc:  # noqa: BLE001
        return None, f"figure crop could not be embedded: {type(exc).__name__}"


def _load_vendor(vendor_dir: Path | None) -> dict[str, str]:
    root = Path(vendor_dir) if vendor_dir is not None else Path(__file__).resolve().parent / "vendor"
    out: dict[str, Any] = {"warnings": []}

    def read(rel: str, *, required: bool = True) -> str:
        path = root / rel
        try:
            text = path.read_text(encoding="utf-8")
            out[rel] = text
            return text
        except OSError:
            if required:
                out["warnings"].append(f"vendor file missing: {rel}")
            return ""

    katex_css_raw = read("katex/katex.min.css")
    katex_js = read("katex/katex.min.js")
    # Inline KaTeX fonts as data URIs, dropping woff/ttf references.
    fonts_dir = root / "katex" / "fonts"
    font_cache: dict[str, str] = {}

    def font_uri(name: str) -> str:
        if name not in font_cache:
            try:
                data = (fonts_dir / name).read_bytes()
                font_cache[name] = "data:font/woff2;base64," + base64.b64encode(data).decode("ascii")
            except OSError:
                font_cache[name] = ""
        return font_cache[name]

    def replace_src(match: re.Match[str]) -> str:
        block = match.group(0)
        fm = re.search(r"url\(fonts/([^)]+\.woff2)\)", block)
        if not fm:
            return ""
        uri = font_uri(fm.group(1))
        if not uri:
            return ""
        return f'src:url({uri}) format("woff2")'

    if katex_css_raw:
        katex_css = re.sub(r"src:[^;}]+", replace_src, katex_css_raw)
        # Drop any dangling url(fonts/...) fallback if upstream format changed.
        katex_css = re.sub(r"url\(fonts/[^)]+\)\s*format\([^)]*\)", "none", katex_css)
        katex_css = re.sub(r"url\(fonts/[^)]+\)", "none", katex_css)
    else:
        katex_css = ""
    out["katex_css"] = katex_css
    out["katex_js"] = _clean_vendor_js(katex_js)
    chart_js = read("chart.umd.min.js", required=False) or read("chart.umd.js", required=False)
    out["chart_js"] = _clean_vendor_js(chart_js)
    out["dagre_js"] = _clean_vendor_js(read("dagre.min.js"))
    out["panzoom_js"] = _clean_vendor_js(read("panzoom.min.js"))
    # rough.js is intentionally omitted from compiled artifacts (~28 KB unused dead weight).
    if not katex_js or not katex_css_raw:
        out["warnings"].append("KaTeX assets unavailable; math falls back to plain text")
    return out


_VENDOR_COMMENT_URL_RE = re.compile(r"https?://(?!www\.w3\.org/)[^\s\"'`)<>]+")


def _clean_vendor_js(js: str) -> str:
    if not js:
        return ""
    cleaned = re.sub(r"//#\s*sourceMappingURL=\S*", "", js)
    # Only strip non-w3 URLs inside JS block/line comments so JS string literals are never corrupted.
    cleaned = re.sub(
        r"/\*[\s\S]*?\*/",
        lambda m: _VENDOR_COMMENT_URL_RE.sub("", m.group(0)),
        cleaned,
    )
    cleaned = re.sub(
        r"(?m)(^[ \t]*//[^\n]*)",
        lambda m: _VENDOR_COMMENT_URL_RE.sub("", m.group(1)),
        cleaned,
    )
    return cleaned


def _strip_script_breakout(js: str) -> str:
    return js.replace("</script", "<\\/script").replace("<!--", "<\\!--")


def _json_for_script(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _display_safe(text: Any, ir: dict[str, Any]) -> str:
    return _text(text)


def _tier_sections_html(raw: Any) -> str:
    parts: list[str] = []
    for item in _as_list(raw):
        if isinstance(item, str) and item.strip():
            parts.append(render_markdown(item))
        elif isinstance(item, dict):
            title = _str_or(item.get("title") or item.get("heading"))
            body = item.get("body") or item.get("body_md") or item.get("text") or item.get("summary")
            inner = ""
            if title:
                inner += f"<h4>{_e(title)}</h4>"
            if isinstance(body, str) and body.strip():
                inner += render_markdown(body)
            elif isinstance(body, list):
                inner += "<ul>" + "".join(f"<li>{_e(x)}</li>" for x in body if isinstance(x, (str, int, float))) + "</ul>"
            if inner:
                parts.append(f'<div class="tier-note">{inner}</div>')
    return "".join(parts)


def compile_explainer(
    ir: dict[str, Any],
    calibration: Any,
    blueprint: dict[str, Any],
    analogies: Any,
    paths: Any,
    *,
    paper_id: str,
    explainer_id: str,
    vendor_dir: str | Path | None = None,
    strip_personal: bool = False,
    personal_context: Any = None,
) -> dict[str, Any]:
    """Compile a single-file offline HTML explainer artifact."""
    data = normalize_ir(ir or {})
    pid = clean_id(str(paper_id), "paper")
    eid = clean_id(str(explainer_id), "explainer")
    warnings: list[str] = []
    meta = _as_dict(data.get("metadata"))

    # Only merge once: blueprints returned by build_blueprint() are already merged.
    base = deterministic_blueprint(data, calibration, personal_context, analogies)
    bp_source = ""
    if isinstance(blueprint, dict):
        bp_source = _str_or(blueprint.get("_blueprint_source"))
    if isinstance(blueprint, dict) and blueprint.get("_merged"):
        bp = copy.deepcopy(blueprint)
        recognized = True
    else:
        candidate = blueprint if isinstance(blueprint, dict) else base
        bp, recognized = _merge_blueprint(base, candidate, ir=data)
        if not recognized:
            bp = copy.deepcopy(base)
            bp_source = "deterministic_fallback"
            warnings.append("blueprint was unusable; deterministic blueprint used")
    if bp_source:
        bp["_blueprint_source"] = bp_source

    derived_pc = personal_context if personal_context is not None else {}
    merged_pc = dict(_as_dict(derived_pc))
    if not merged_pc.get("anchor_domains"):
        merged_pc["anchor_domains"] = _as_list(_calibration_vector(calibration).get("anchor_domains"))
    if strip_personal:
        bp = sanitize_blueprint(bp, merged_pc, calibration=calibration)
        # re-normalize analogy cards from sanitized values where still present
        refreshed = []
        for i, card in enumerate(bp.get("analogy_cards", [])):
            if not isinstance(card, dict):
                continue
            refreshed.append(_normalize_analogy_card(card, index=i, fallback=card, ir=data))
        if refreshed:
            bp["analogy_cards"] = refreshed
        bp = sanitize_blueprint(bp, merged_pc, calibration=calibration)
    # Keep readable prose intact (never silently mangle numbers to "a stated value" or "0"); report warnings instead.
    leftover_ungrounded = ungrounded_numbers(blueprint_text(bp), _grounding_ir(data))
    if leftover_ungrounded:
        warnings.append(
            f"ungrounded numeric token(s) in blueprint: {', '.join(leftover_ungrounded[:10])}"
        )

    # ── Load vendor assets ───────────────────────────────────────────────
    vendor = _load_vendor(Path(vendor_dir) if vendor_dir is not None else None)
    warnings.extend(vendor.get("warnings", []))

    # ── Calibration summary & diagnostics ────────────────────────────────
    vec = _calibration_vector(calibration)
    depth_tier = _default_tier(calibration)
    active_tier = depth_tier if depth_tier in DEPTH_TIERS else "first_principles"
    goal = str(vec.get("goal") or "").strip()
    anchors = _anchor_domains(personal_context, calibration)
    diagnostics = _extract_calibration_diagnostics(calibration) if not strip_personal else {
        "skip_concepts": [],
        "ioed_flags": [],
        "misconceptions": [],
        "dag_mastery": {},
        "feynman_text": "",
    }
    mastered_concepts: set[str] = {c.lower() for c in diagnostics["skip_concepts"]}
    for cid, score in diagnostics["dag_mastery"].items():
        if score >= 0.85:
            mastered_concepts.add(str(cid).lower())

    # ── Map IR entities ──────────────────────────────────────────────────
    ir_figs = {str(f.get("id")): f for f in _as_list(data.get("figures")) if isinstance(f, dict)}
    ir_eqs = {str(e.get("id")): e for e in _as_list(data.get("equations")) if isinstance(e, dict)}
    ir_tables = [t for t in _as_list(data.get("tables")) if isinstance(t, dict)]
    ir_refs = {
        str(r.get("id")): r for r in _as_list(data.get("references")) if isinstance(r, dict)
    }
    overlays = {
        str(o.get("figure_id")): o for o in _as_list(bp.get("figure_overlays")) if isinstance(o, dict)
    }
    dissections = {
        str(d.get("equation_id")): d for d in _as_list(bp.get("equation_dissections")) if isinstance(d, dict)
    }
    poe_by_id = {str(g.get("id")): g for g in _as_list(bp.get("poe_gates")) if isinstance(g, dict)}
    poe_by_section: dict[str, list[str]] = {}
    for gate in _as_list(bp.get("poe_gates")):
        if isinstance(gate, dict) and isinstance(gate.get("section_id"), str):
            poe_by_section.setdefault(str(gate.get("section_id")), []).append(str(gate.get("id")))
    micro_by_id = {str(m.get("id")): m for m in _as_list(bp.get("micro_experiments")) if isinstance(m, dict)}
    quiz_by_id = {str(q.get("id")): q for q in _as_list(bp.get("quiz")) if isinstance(q, dict)}
    source_refs = [r for r in _as_list(bp.get("source_refs")) if isinstance(r, dict)]

    sections_bp = [s for s in _as_list(bp.get("sections")) if isinstance(s, dict)]
    if not sections_bp:
        sections_bp = copy.deepcopy(base["sections"])
    section_ids = [str(s.get("id")) for s in sections_bp]
    tables_by_section: dict[str, list[dict[str, Any]]] = {sid: [] for sid in section_ids}
    for idx, tbl in enumerate(ir_tables):
        sid = str(tbl.get("section_id") or "")
        if sid not in tables_by_section:
            sid = next(
                (
                    preferred
                    for preferred in ("evidence", "results", "method", "mechanism")
                    if preferred in tables_by_section
                ),
                section_ids[idx % len(section_ids)] if section_ids else "",
            )
        if sid in tables_by_section:
            tables_by_section[sid].append(tbl)

    # DOM id helper with uniqueness
    used_dom_ids: set[str] = set()

    def dom_id(prefix: str, raw: Any) -> str:
        base_id = f"{prefix}-{slugify(str(raw or 'item'), max_len=48)}"
        candidate_id = base_id
        n = 2
        while candidate_id in used_dom_ids:
            candidate_id = f"{base_id}-{n}"
            n += 1
        used_dom_ids.add(candidate_id)
        return candidate_id

    # ── Static HTML build ────────────────────────────────────────────────
    parts: list[str] = []
    personal_flag = "false" if strip_personal else "true"
    personal_meta = "stripped" if strip_personal else "included"
    title = _str_or(bp.get("title"), _str_or(meta.get("title"), "Research paper explainer"))
    subtitle = _str_or(bp.get("subtitle"), "Interactive research explainer")
    authors = _str_list(meta.get("authors"))
    one_sentence = _str_or(bp.get("one_sentence"), "")

    parts.append("<!doctype html>")
    parts.append('<html lang="en">')
    parts.append("<head>")
    parts.append('<meta charset="utf-8">')
    parts.append('<meta name="viewport" content="width=device-width, initial-scale=1">')
    parts.append(
        f'<meta http-equiv="Content-Security-Policy" content="{ARTIFACT_CSP}">'
    )
    parts.append(f'<meta name="papers-personal" content="{personal_meta}">')
    parts.append(f'<meta name="papers-paper-id" content="{_e(pid)}">')
    parts.append(f'<meta name="papers-explainer-id" content="{_e(eid)}">')
    parts.append(f"<title>{_e(title)} — Potaeto Explainer</title>")
    parts.append(f"<style>{vendor.get('katex_css', '')}</style>")
    parts.append(f"<style>{_APP_CSS}</style>")
    parts.append("</head>")
    parts.append(
        f'<body data-personal="{personal_flag}" data-tier="{active_tier}" data-protocol="{BRIDGE_PROTOCOL}">'
    )
    parts.append('<div class="read-progress" id="read-progress" aria-hidden="true"></div>')
    parts.append('<a class="skip-link" href="#main">Skip to content</a>')

    # Single unified depth-tier switcher (controls the #zoom-ladder panels directly)
    tier_buttons = []
    for tier in DEPTH_TIERS:
        selected = tier == active_tier
        tier_buttons.append(
            f'<button type="button" class="tier-btn tier-tab" role="tab" id="tab-{tier}" '
            f'aria-controls="panel-{tier}" aria-selected="{"true" if selected else "false"}" '
            f'tabindex="{"0" if selected else "-1"}" data-tier-btn data-tier="{tier}">'
            f"{_TIER_LABELS[tier]}</button>"
        )
    cal_chips = []
    if not strip_personal:
        if goal:
            goal_label = _GOAL_LABELS.get(goal, goal)
            cal_chips.append(f'<span class="chip">Goal: {_e(goal_label)}</span>')
        for domain, label in anchors:
            label_text = _text(label or domain)
            if label_text:
                cal_chips.append(f'<span class="chip chip-personal">Anchor: {_e(label_text)}</span>')
    cal_chips.append('<span class="chip chip-muted">Offline</span>')
    parts.append('<header class="topbar" role="banner">')
    parts.append('<div class="topbar-main">')
    parts.append('<div class="topbar-identity">')
    parts.append(f'<p class="eyebrow">{_e(subtitle)}</p>')
    parts.append(f'<h1 class="paper-title">{_e(title)}</h1>')
    if authors:
        parts.append(f'<p class="byline">{_e(", ".join(authors))}</p>')
    parts.append('<div class="calibration-summary" aria-label="Calibration summary">' + "".join(cal_chips) + "</div>")
    parts.append("</div>")
    parts.append('<div class="topbar-controls">')
    parts.append(
        '<div class="tier-picker tier-tabs" role="tablist" aria-label="Depth tier selector">'
        + "".join(tier_buttons)
        + "</div>"
    )
    parts.append(
        '<button type="button" class="theme-toggle no-print" id="theme-toggle" '
        'aria-label="Toggle light or dark theme" title="Toggle theme">Theme</button>'
    )
    parts.append("</div>")
    parts.append("</div>")
    parts.append("</header>")

    # Stepper navigation ("Jump to" sits outside overflow-x container so it never overlaps pills!)
    parts.append('<nav class="stepper" aria-label="Explainer navigation">')
    parts.append('<span class="stepper-label">Jump to</span>')
    parts.append('<div class="stepper-track" role="list">')
    for idx, sec in enumerate(sections_bp):
        sid = str(sec.get("id"))
        anchor = "#sec-" + slugify(sid, max_len=48)
        parts.append(
            f'<a class="step-link" role="listitem" href="{_e(anchor)}" data-step-section="{_e(sid)}">'
            f'{_e(_str_or(sec.get("title"), "Section"))}</a>'
        )
    parts.append('<a class="step-link step-sandbox" role="listitem" href="#sandbox">Interactive Lab</a>')
    parts.append("</div>")
    parts.append('<div class="stepper-tools no-print">')
    parts.append(
        '<select class="embedded-tier-select" id="embedded-tier-select" aria-label="Depth tier">'
        + "".join(
            f'<option value="{tier}"{" selected" if tier == active_tier else ""}>{_TIER_LABELS[tier]}</option>'
            for tier in DEPTH_TIERS
        )
        + "</select>"
    )
    parts.append(
        '<button type="button" class="theme-toggle theme-toggle-compact" id="theme-toggle-compact" '
        'aria-label="Toggle light or dark theme" title="Toggle theme">◐</button>'
    )
    parts.append("</div>")
    parts.append("</nav>")

    parts.append('<main id="main">')

    # Hero
    parts.append('<section class="hero prose-col" aria-label="Paper overview">')
    if one_sentence:
        parts.append(f'<div class="one-sentence">{render_markdown(one_sentence)}</div>')
    meta_chips = []
    for key, label in (("year", "Year"), ("venue", "Venue"), ("doi", "DOI"), ("arxiv_id", "arXiv")):
        val = _str_or(meta.get(key))
        if val:
            meta_chips.append(f'<span class="chip meta-chip"><strong>{label}:</strong> {_e(val)}</span>')
    if meta_chips:
        parts.append('<div class="meta-row">' + "".join(meta_chips) + "</div>")
    parts.append("</section>")

    # Calibration diagnostics callouts (personal artifact only)
    if not strip_personal and (diagnostics["ioed_flags"] or diagnostics["misconceptions"] or diagnostics["skip_concepts"]):
        parts.append('<aside class="diagnostics-callout prose-col" aria-label="Study focus notes">')
        if diagnostics["ioed_flags"] or diagnostics["misconceptions"]:
            notes = diagnostics["ioed_flags"] + diagnostics["misconceptions"]
            parts.append('<div class="diag-group"><p class="diag-heading">Worth double-checking</p><ul>')
            for note in notes[:6]:
                parts.append(f"<li>{_e(note)}</li>")
            parts.append("</ul></div>")
        if diagnostics["skip_concepts"]:
            parts.append(
                '<p class="diag-mastered"><strong>Mastered concepts tucked away:</strong> '
                + _e(", ".join(diagnostics["skip_concepts"][:8]))
                + "</p>"
            )
        parts.append("</aside>")

    # Depth-tier summary (controlled by the single topbar switcher — no duplicate tab row!)
    section_title_by_id = {str(s.get("id")): _str_or(s.get("title"), str(s.get("id"))) for s in sections_bp}
    section_dom_lookup = {str(s.get("id")): "sec-" + slugify(str(s.get("id")), max_len=48) for s in sections_bp}
    tier_hints = {
        "eli12": "Plain-language intuition and big-picture flow. Technical sections stay available below.",
        "first_principles": "Core mechanisms, equations, and derivations highlighted below.",
        "practitioner": "Architecture details, hyperparameters, and empirical evidence highlighted below.",
        "critic": "Assumptions, scope boundaries, ablations, and failure modes highlighted below.",
    }
    parts.append('<section class="ladder-section prose-col" id="zoom-ladder" aria-label="Depth tier summary">')
    for tier in DEPTH_TIERS:
        tier_data = _as_dict(_as_dict(bp.get("tiers")).get(tier))
        hidden_attr = "" if tier == active_tier else " hidden"
        parts.append(
            f'<div class="ladder-panel" role="tabpanel" id="panel-{tier}" '
            f'aria-labelledby="tab-{tier}" data-tier-panel="{tier}"{hidden_attr}>'
        )
        parts.append(f'<p class="tier-active-hint"><span class="tier-active-label">{_TIER_LABELS[tier]}</span> — {_e(tier_hints[tier])}</p>')
        parts.append(f'<div class="ladder-summary">{render_markdown(_str_or(tier_data.get("summary")))}</div>')
        raw_tier_secs = _as_list(tier_data.get("sections"))
        slug_links: list[str] = []
        rich_items: list[Any] = []
        for item in raw_tier_secs:
            if isinstance(item, str) and item.strip():
                key = item.strip()
                if key in section_title_by_id:
                    slug_links.append(
                        f'<a class="tier-jump-chip" href="#{_e(section_dom_lookup[key])}">{_e(section_title_by_id[key])}</a>'
                    )
                else:
                    slug_match = next((sid for sid in section_title_by_id if slugify(sid) == slugify(key)), None)
                    if slug_match:
                        slug_links.append(
                            f'<a class="tier-jump-chip" href="#{_e(section_dom_lookup[slug_match])}">{_e(section_title_by_id[slug_match])}</a>'
                        )
                    else:
                        rich_items.append(item)
            else:
                rich_items.append(item)
        if slug_links:
            parts.append('<div class="tier-jump-links" aria-label="Recommended sections">' + "".join(slug_links) + "</div>")
        extra = _tier_sections_html(rich_items)
        if extra:
            parts.append(extra)
        parts.append("</div>")
    parts.append("</section>")

    rendered_figures: set[str] = set()
    rendered_equations: set[str] = set()
    rendered_micro: set[str] = set()
    rendered_quiz: set[str] = set()
    rendered_poe: set[str] = set()
    glossary = [g for g in _as_list(bp.get("glossary")) if isinstance(g, dict)]
    glossary_map = {str(g.get("symbol")): g for g in glossary if str(g.get("symbol") or "")}
    glossary_names: dict[str, str] = {}
    for g in glossary:
        symbol = str(g.get("symbol") or "")
        name = str(g.get("name") or "").strip().lower()
        if symbol and name:
            glossary_names.setdefault(name, symbol)

    def resolve_glossary_symbol(term: Any) -> str | None:
        raw_term = str(term or "").strip()
        if not raw_term:
            return None
        if raw_term in glossary_map:
            return raw_term
        stripped = raw_term.rstrip("_")
        if stripped in glossary_map:
            return stripped
        return glossary_names.get(raw_term.lower())

    poe_by_figure: dict[str, list[str]] = {}
    for gate in _as_list(bp.get("poe_gates")):
        if isinstance(gate, dict) and isinstance(gate.get("figure_id"), str) and gate.get("id"):
            poe_by_figure.setdefault(str(gate.get("figure_id")), []).append(str(gate.get("id")))

    def render_figure(fid: str) -> None:
        if fid in rendered_figures or fid not in ir_figs:
            return
        rendered_figures.add(fid)
        fig = ir_figs[fid]
        overlay = overlays.get(fid, {})
        label = _str_or(fig.get("label"), "Figure")
        caption = _str_or(fig.get("caption"))
        analysis = _as_dict(fig.get("analysis"))
        trend = _str_or(analysis.get("trend_summary"))
        uncertainty = _str_or(analysis.get("uncertainty_notes"))
        fig_node = dom_id("fig", fid)
        # Render any POE gate associated with this figure BEFORE the figure itself!
        fig_gates = [gid for gid in poe_by_figure.get(fid, []) if gid not in rendered_poe]
        for gid in fig_gates:
            render_poe(gid)
        gated_attr = f' data-poe-gated="true" data-gated-by="{_e(fig_gates[0])}"' if fig_gates else ""
        bespoke = overlay.get("bespoke") if isinstance(overlay.get("bespoke"), dict) and overlay.get("bespoke", {}).get("points") else None
        grid_cls = "figure-grid" if bespoke else "figure-grid figure-grid-single"
        parts.append(
            f'<figure class="figure-panel wide-col" id="{fig_node}" data-node-id="{_e(fid)}" data-figure-id="{_e(fid)}"{gated_attr}>'
        )
        parts.append("<figcaption>")
        parts.append(f'<h3 class="figure-title">{_e(_concise_figure_title(label, caption, _str_or(overlay.get("title"))))}</h3>')
        if caption:
            parts.append(f'<div class="figure-caption">{render_markdown(caption)}</div>')
        parts.append("</figcaption>")
        parts.append(f'<div class="figure-reveal-body" data-figure-body-for="{_e(fid)}">')
        parts.append(f'<div class="{grid_cls}">')
        # Left: original cropped figure with opt-in zoom/pan stage + numbered circular CSS hotspot pins
        parts.append('<div class="figure-left">')
        parts.append('<div class="figure-toolbar no-print" role="group" aria-label="Figure zoom controls">')
        parts.append(f'<button type="button" class="btn btn-small btn-secondary" data-zoom="toggle" data-zoom-target="{fig_node}" aria-pressed="false">Inspect / Zoom</button>')
        parts.append(f'<button type="button" class="btn btn-small btn-secondary" data-zoom="out" data-zoom-target="{fig_node}" aria-label="Zoom out">−</button>')
        parts.append(f'<button type="button" class="btn btn-small btn-secondary" data-zoom="in" data-zoom-target="{fig_node}" aria-label="Zoom in">+</button>')
        parts.append(f'<button type="button" class="btn btn-small btn-secondary" data-zoom="reset" data-zoom-target="{fig_node}" aria-label="Reset zoom">Reset</button>')
        parts.append("</div>")
        crop_uri, crop_warn = _embed_crop(
            paths, str(fig.get("crop_relpath") or ""), paper_id=paper_id
        )
        if crop_warn:
            warnings.append(crop_warn)
        parts.append(f'<div class="figure-pan" data-pan-target="{fig_node}" data-zoom-active="false">')
        parts.append('<div class="figure-pan-stage" data-pan-stage>')
        if crop_uri:
            parts.append(
                f'<img class="figure-img" src="{crop_uri}" alt="{_e(label + (": " + caption if caption else ""))}" '
                'decoding="async" loading="lazy">'
            )
        else:
            parts.append(
                f'<div class="figure-placeholder" role="img" aria-label="{_e(label)}">'
                "Source figure crop unavailable; use the caption and walkthrough notes.</div>"
            )
        hotspots = [h for h in _as_list(overlay.get("hotspots")) if isinstance(h, dict)]
        if hotspots:
            parts.append(f'<div class="hotspot-pins" role="group" aria-label="Hotspots for {_e(label)}">')
            for h_idx, hs in enumerate(hotspots):
                hs_id = _str_or(hs.get("id"), f"{fid}_hs_{h_idx + 1}")
                try:
                    hx = max(0.0, min(1.0, float(hs.get("x", 0.1))))
                    hy = max(0.0, min(1.0, float(hs.get("y", 0.1))))
                    hw = max(0.02, min(1.0 - hx, float(hs.get("w", 0.25))))
                    hh = max(0.02, min(1.0 - hy, float(hs.get("h", 0.2))))
                except (TypeError, ValueError):
                    hx, hy, hw, hh = 0.1, 0.1, 0.25, 0.2
                cx = round(min(96.0, max(4.0, (hx + hw / 2.0) * 100.0)), 2)
                cy = round(min(96.0, max(4.0, (hy + hh / 2.0) * 100.0)), 2)
                hs_label = _str_or(hs.get("label"), f"Region {h_idx + 1}")
                parts.append(
                    f'<button type="button" class="hotspot hotspot-pin" data-hotspot="{_e(hs_id)}" '
                    f'data-figure-id="{_e(fid)}" data-pin="{h_idx + 1}" style="left:{cx}%;top:{cy}%" '
                    f'aria-label="{_e(f"{h_idx + 1}: {hs_label}")}" title="{_e(hs_label)}"></button>'
                )
            parts.append("</div>")
        parts.append("</div>")  # figure-pan-stage
        parts.append("</div>")  # figure-pan
        if hotspots:
            parts.append('<div class="hotspot-explanations" aria-live="polite">')
            parts.append('<div class="hotspot-chip-row">')
            for h_idx, hs in enumerate(hotspots):
                hs_id = _str_or(hs.get("id"), f"{fid}_hs_{h_idx + 1}")
                hs_label = _str_or(hs.get("label"), f"Region {h_idx + 1}")
                parts.append(
                    f'<button type="button" class="hotspot-chip" data-hotspot-target="{_e(hs_id)}" '
                    f'data-figure-id="{_e(fid)}"><span class="pin-num" data-pin="{h_idx + 1}" aria-hidden="true"></span> {_e(hs_label)}</button>'
                )
            parts.append("</div>")
            for h_idx, hs in enumerate(hotspots):
                hs_id = _str_or(hs.get("id"), f"{fid}_hs_{h_idx + 1}")
                hs_expl = _str_or(hs.get("explanation"), "")
                parts.append(
                    f'<div class="hotspot-desc" data-hotspot-desc="{_e(hs_id)}" data-figure-id="{_e(fid)}" hidden>{render_markdown(hs_expl)}</div>'
                )
            parts.append("</div>")
        if not bespoke and (trend or uncertainty):
            parts.append('<div class="figure-walkthrough">')
            if trend and trend.lower() not in (caption or "").lower():
                parts.append(f'<p class="figure-trend"><strong>Key takeaway:</strong> {_e(trend)}</p>')
            if uncertainty:
                parts.append(f'<p class="figure-uncertainty">{_e(uncertainty)}</p>')
            parts.append("</div>")
        parts.append("</div>")  # figure-left

        # Right: interactive chart ONLY when backed by real numeric series data!
        if bespoke:
            parts.append('<div class="figure-right">')
            parts.append(
                f'<div class="bespoke-panel" data-bespoke-for="{_e(fid)}" data-node-id="{_e(fid)}_bespoke">'
            )
            bespoke_label = _str_or(bespoke.get("label"), "Illustrative model")
            parts.append(f'<span class="badge model-badge">{_e(bespoke_label)}</span>')
            bespoke_desc = _str_or(bespoke.get("description"), "")
            if bespoke_desc:
                parts.append(f'<div class="bespoke-desc">{render_markdown(bespoke_desc)}</div>')
            parts.append(
                f'<div class="bespoke-canvas-wrap"><canvas class="bespoke-canvas" data-figure-canvas="{_e(fid)}" '
                f'aria-label="{_e(bespoke_label + " for " + label)}" role="img"></canvas></div>'
            )
            bespoke_params = [p for p in _as_list(bespoke.get("params")) if isinstance(p, dict)]
            if bespoke_params:
                parts.append('<div class="bespoke-controls">')
                for param in bespoke_params:
                    param_id = _str_or(param.get("id"), "param")
                    plabel = _str_or(param.get("label"), "Parameter")
                    pmin = _coerce_float(param.get("min"), 0.0)
                    pmax = _coerce_float(param.get("max"), 1.0)
                    if pmax <= pmin:
                        pmax = pmin + 1.0
                    pstep = max(0.001, _coerce_float(param.get("step"), 0.05))
                    pdefault = _coerce_float(param.get("default"), (pmin + pmax) / 2.0)
                    pdefault = min(max(pdefault, pmin), pmax)
                    parts.append(
                        f'<label class="slider-label">{_e(plabel)} '
                        f'<input type="range" class="range-input" data-bespoke-param="{_e(fid)}:{_e(param_id)}" '
                        f'min="{pmin}" max="{pmax}" step="{pstep}" value="{pdefault}" aria-label="{_e(plabel)}">'
                        "</label>"
                    )
                parts.append("</div>")
            parts.append("</div>")
            parts.append("</div>")  # figure-right
        parts.append("</div>")  # figure-grid
        parts.append("</div>")  # figure-reveal-body
        parts.append("</figure>")

    def render_equation(eq_id: str) -> None:
        if eq_id in rendered_equations or eq_id not in ir_eqs:
            return
        rendered_equations.add(eq_id)
        eq = ir_eqs[eq_id]
        diss = dissections.get(eq_id, {})
        raw_latex = _str_or(eq.get("raw_latex"))
        diss_title = _str_or(diss.get("title"), f"Equation {_str_or(eq.get('label'), '')}".strip())
        node = dom_id("eq", eq_id)
        parts.append(f'<article class="equation-card" id="{node}" data-node-id="{_e(eq_id)}" data-equation-id="{_e(eq_id)}">')
        parts.append(f'<h3 class="equation-title">{_e(diss_title)}</h3>')
        if raw_latex:
            parts.append(
                f'<div class="eq-render" data-latex="{_e(raw_latex)}" data-display="true" role="math">'
                f"{_e(raw_latex)}</div>"
            )
        term_notes = _as_dict(diss.get("term_notes"))
        units = _as_dict(diss.get("units"))
        eq_terms = [str(t) for t in _as_list(eq.get("terms"))]
        valid_notes: dict[str, str] = {}
        for raw_term, note in term_notes.items():
            if raw_latex and not _symbol_in_latex(str(raw_term), raw_latex):
                continue
            canonical = resolve_glossary_symbol(raw_term)
            if canonical and canonical not in valid_notes and isinstance(note, str) and note.strip():
                cleaned_note = re.sub(
                    r"\s*\(dimension:\s*[^)]*\)\s*$", "", note.strip(), flags=re.IGNORECASE
                ).strip()
                valid_notes[canonical] = cleaned_note or note.strip()
        valid_units: dict[str, str] = {}
        for raw_term, dim in units.items():
            if raw_latex and not _symbol_in_latex(str(raw_term), raw_latex):
                continue
            canonical = resolve_glossary_symbol(raw_term)
            if canonical and canonical not in valid_units and isinstance(dim, str) and dim.strip():
                valid_units[canonical] = dim.strip()
        term_keys: list[str] = []
        for term in list(valid_notes.keys()) + list(valid_units.keys()) + [
            t for t in eq_terms if not raw_latex or _symbol_in_latex(t, raw_latex)
        ]:
            canonical = resolve_glossary_symbol(term)
            if canonical and canonical not in term_keys:
                term_keys.append(canonical)
        if term_keys:
            parts.append('<div class="term-chips" role="group" aria-label="Linked equation terms">')
            for term in term_keys[:12]:
                parts.append(
                    f'<button type="button" class="term-chip" data-term="{_e(term)}">{_render_inline_math_or_text(term)}</button>'
                )
            parts.append("</div>")
        steps = [s for s in _as_list(diss.get("steps")) if isinstance(s, str) and s.strip()]
        rendered_steps: list[str] = []
        for step in steps:
            stext = _strip_step_prefix(step)
            if not stext:
                continue
            if re.match(r"^(Read the stated expression|Identify the linked terms)\s*:", stext, re.I):
                continue
            prefix = re.match(r"^([^\s:]{1,24}):\s", stext)
            if prefix and (prefix.group(1) in term_notes or prefix.group(1) in units):
                continue
            rendered_steps.append(stext)
        if rendered_steps:
            parts.append('<ol class="derivation-steps">')
            for step in rendered_steps:
                parts.append(f"<li>{render_markdown(step)}</li>")
            parts.append("</ol>")
        if valid_notes or valid_units:
            parts.append('<dl class="term-defs">')
            for term, note in valid_notes.items():
                dim = valid_units.get(term)
                dim_html = f' <span class="dimension-badge">[{_e(dim)}]</span>' if isinstance(dim, str) and dim else ""
                parts.append(
                    f'<dt data-term="{_e(term)}">{_render_inline_math_or_text(term)}</dt><dd>{render_markdown(note)}{dim_html}</dd>'
                )
            for term, dim in valid_units.items():
                if term not in valid_notes and isinstance(dim, str) and dim:
                    parts.append(f'<dt data-term="{_e(term)}">{_render_inline_math_or_text(term)}</dt><dd><span class="dimension-badge">[{_e(dim)}]</span></dd>')
            parts.append("</dl>")
        parts.append("</article>")

    def render_table(tbl: dict[str, Any]) -> None:
        tid = str(tbl.get("id") or "table")
        label = _str_or(tbl.get("label"), "Table")
        caption = _str_or(tbl.get("caption"))
        html_safe = sanitize_table_html(str(tbl.get("html") or ""))
        data_row_count = _count_table_data_rows(html_safe)
        cap_low = f"{caption} {tbl.get('units') or ''}".lower()
        dir_attr = ""
        if "higher is better" in cap_low or "larger is better" in cap_low:
            dir_attr = ' data-higher-is-better="true"'
        elif "lower is better" in cap_low or "smaller is better" in cap_low:
            dir_attr = ' data-higher-is-better="false"'
        node = dom_id("table", tid)
        parts.append(
            f'<div class="paper-table-block wide-col" id="{node}" data-node-id="{_e(tid)}" data-table-id="{_e(tid)}"{dir_attr}>'
        )
        parts.append(f'<h3 class="table-title">{_e(label)}</h3>')
        if caption:
            parts.append(f'<div class="table-caption">{render_markdown(caption)}</div>')
        units = _str_or(tbl.get("units"))
        if units:
            parts.append(f'<p class="table-units"><strong>Units:</strong> {_e(units)}</p>')
        # Only render Filter/Sort chrome when the table has >= 5 data rows.
        if data_row_count >= 5:
            parts.append('<div class="table-controls no-print">')
            parts.append('<label class="table-filter-label">Filter <input type="search" class="table-filter" placeholder="Filter rows" aria-label="Filter table rows"></label>')
            parts.append('<label class="table-sort-label">Sort <select class="table-sort" aria-label="Sort table"><option value="">Original order</option></select></label>')
            parts.append('<button type="button" class="btn btn-small btn-secondary table-sort-dir" data-sort-dir="asc" aria-label="Toggle sort direction" hidden>↑</button>')
            parts.append("</div>")
        if html_safe:
            parts.append(
                f'<div class="table-scroll" tabindex="0" role="region" aria-label="{_e(label)}">'
                + html_safe
                + "</div>"
            )
            parts.append('<p class="table-hint" data-table-hint hidden></p>')
        else:
            parts.append('<p class="table-empty">No table markup was extracted for this table.</p>')
        footnotes = _str_list(tbl.get("footnotes"))
        if footnotes:
            parts.append('<ul class="table-footnotes">' + "".join(f"<li>{_e(n)}</li>" for n in footnotes) + "</ul>")
        parts.append("</div>")

    def render_micro(me_id: str) -> None:
        if me_id in rendered_micro or me_id not in micro_by_id:
            return
        rendered_micro.add(me_id)
        exp = micro_by_id[me_id]
        title = _str_or(exp.get("title"), "Micro-experiment")
        prompt = _str_or(exp.get("prompt"), "")
        watch = _str_or(exp.get("what_to_watch"), "")
        node = dom_id("micro", me_id)
        bound = _find_sim_param(
            bp.get("simulations"),
            _str_or(exp.get("sim_id")),
            _str_or(exp.get("param_id")),
        )
        if bound is None:
            # Unbound micro-experiments are honest read-only inspection prompts (no placebo controls).
            parts.append(
                f'<article class="micro-card micro-card-inspect" id="{node}" data-node-id="{_e(me_id)}" '
                f'data-experiment-id="{_e(me_id)}" data-micro-mode="inspect">'
            )
            parts.append(f'<h4>{_e(_read_only_micro_prompt(title) or title)}</h4>')
            parts.append('<span class="badge model-badge">Read-only prompt</span>')
            read_only_prompt = _read_only_micro_prompt(prompt)
            if read_only_prompt:
                parts.append(f'<div class="micro-prompt">{render_markdown(read_only_prompt)}</div>')
            if watch:
                parts.append(
                    f'<div class="micro-watch"><strong>What to watch:</strong> {render_markdown(watch)}</div>'
                )
            parts.append("</article>")
            return
        bound_sim, bound_param = bound
        bound_sim_id = str(bound_sim.get("id") or "")
        bound_param_id = str(bound_param.get("id") or "")
        param_label = _str_or(bound_param.get("label"), bound_param_id)
        pmin = _coerce_float(bound_param.get("min"), 0.0)
        pmax = _coerce_float(bound_param.get("max"), 1.0)
        if pmax <= pmin:
            pmax = pmin + 1.0
        pstep = max(0.001, _coerce_float(bound_param.get("step"), 0.05))
        pvalue = min(max(_coerce_float(bound_param.get("default"), (pmin + pmax) / 2.0), pmin), pmax)
        preset_obj = exp.get("preset") if isinstance(exp.get("preset"), dict) else {}
        preset_val: float | None = None
        if bound_param_id in preset_obj and isinstance(preset_obj[bound_param_id], (int, float)) and not isinstance(preset_obj[bound_param_id], bool):
            preset_val = float(preset_obj[bound_param_id])
        if preset_val is None:
            for pv in preset_obj.values():
                if isinstance(pv, (int, float)) and not isinstance(pv, bool):
                    preset_val = float(pv)
                    break
        if preset_val is None:
            preset_val = pvalue
        preset_value = min(max(preset_val, pmin), pmax)
        preset_json = _json_for_script(preset_obj)
        integer_step = pstep >= 1.0 and abs(pstep - round(pstep)) < 1e-9
        initial_text = str(int(round(pvalue))) if integer_step else f"{pvalue:.2f}"
        parts.append(
            f'<article class="micro-card" id="{node}" data-node-id="{_e(me_id)}" '
            f'data-experiment-id="{_e(me_id)}" data-micro-mode="interactive" '
            f'data-micro-sim="{_e(bound_sim_id)}" data-micro-param-id="{_e(bound_param_id)}">'
        )
        parts.append(f'<h4>{_e(title)}</h4>')
        if prompt:
            parts.append(f'<div class="micro-prompt">{render_markdown(prompt)}</div>')
        parts.append('<div class="micro-controls">')
        parts.append(
            f'<label class="slider-label">{_e(param_label)} '
            f'<input type="range" class="range-input micro-slider" min="{pmin:g}" max="{pmax:g}" '
            f'step="{pstep:g}" value="{pvalue:g}" data-micro-param="{_e(param_label)}" '
            f'data-micro-target="{_e(bound_sim_id)}:{_e(bound_param_id)}" '
            f'aria-label="{_e(param_label + " for " + title)}"></label>'
        )
        parts.append(
            f'<button type="button" class="btn btn-small micro-preset" data-preset="{_e(preset_json)}" '
            f'data-preset-value="{preset_value:g}">Apply preset</button>'
        )
        parts.append(
            f'<output class="micro-output" data-micro-output aria-live="polite">'
            f"{_e(param_label)}: {initial_text}</output>"
        )
        parts.append("</div>")
        parts.append(
            f'<div class="micro-meter" data-bound-sim="{_e(bound_sim_id)}" aria-hidden="true">'
            '<span class="micro-meter-fill"></span>'
            '<span class="micro-meter-baseline"></span>'
            "</div>"
        )
        if watch:
            parts.append(
                f'<div class="micro-watch"><strong>What to watch:</strong> {render_markdown(watch)}</div>'
            )
        parts.append('<p class="micro-status" data-micro-status aria-live="polite"></p>')
        parts.append("</article>")

    def render_poe(gate_id: str) -> None:
        if gate_id in rendered_poe or gate_id not in poe_by_id:
            return
        gate = poe_by_id[gate_id]
        if str(gate.get("figure_id")) not in ir_figs:
            return
        rendered_poe.add(gate_id)
        node = dom_id("poe", gate_id)
        prompt = _str_or(gate.get("prompt"), "Predict the result before revealing it.")
        options = _str_list(gate.get("options"))
        if len(options) < 2:
            options = [prompt, "The figure shows the opposite pattern."]
        reveal = _str_or(gate.get("reveal"), "The result is shown in the source figure.")
        radio_name = f"poe-opt-{slugify(gate_id)}"
        parts.append(f'<div class="poe-gate" id="{node}" data-node-id="{_e(gate_id)}" data-gate-id="{_e(gate_id)}" data-figure-id="{_e(gate.get("figure_id"))}">')
        parts.append('<h4 class="poe-title">Predict–Observe–Explain</h4>')
        parts.append(f'<div class="poe-prompt">{render_markdown(prompt)}</div>')
        parts.append('<fieldset class="poe-options"><legend>Choose your prediction</legend>')
        for idx, opt in enumerate(options[:6]):
            parts.append(
                f'<label class="option-label"><input type="radio" name="{_e(radio_name)}" value="{idx}" data-poe-option> '
                f'<span>{_e(opt)}</span></label>'
            )
        parts.append("</fieldset>")
        parts.append(
            '<label class="select-label">Confidence '
            '<select data-poe-confidence aria-label="Prediction confidence">'
            '<option value="">Choose confidence</option>'
            '<option value="guess">Guess</option>'
            '<option value="somewhat_sure">Somewhat sure</option>'
            '<option value="certain">Certain</option>'
            "</select></label>"
        )
        parts.append('<div class="poe-actions">')
        parts.append('<button type="button" class="btn" data-poe-reveal disabled>Reveal result</button>')
        parts.append('<button type="button" class="btn btn-secondary btn-small" data-poe-skip>Skip &amp; view figure</button>')
        parts.append('<button type="button" class="btn btn-secondary btn-small" data-poe-reset hidden>Reset / Retry</button>')
        parts.append("</div>")
        parts.append(
            '<div class="poe-reveal" data-poe-reveal-box hidden>'
            '<p class="poe-feedback" data-poe-feedback aria-live="polite"></p>'
            f'<div class="poe-reveal-text">{render_markdown(reveal)}</div>'
            "</div>"
        )
        parts.append("</div>")

    def render_quiz(quiz_id: str) -> None:
        if quiz_id in rendered_quiz or quiz_id not in quiz_by_id:
            return
        rendered_quiz.add(quiz_id)
        item = quiz_by_id[quiz_id]
        options = _str_list(item.get("options"))
        if len(options) < 2:
            return
        question = _str_or(item.get("question"), "Check your understanding.")
        explanation = _str_or(item.get("explanation"), "")
        radio_name = f"quiz-opt-{slugify(quiz_id)}"
        node = dom_id("quiz", quiz_id)
        concept_id = str(item.get("concept_id") or "")
        is_mastered = concept_id.lower() in mastered_concepts
        if is_mastered:
            parts.append('<details class="drawer mastered-quiz"><summary>Already mastered — optional review</summary>')
        parts.append(
            f'<div class="quiz-card" id="{node}" data-node-id="{_e(quiz_id)}" data-quiz-id="{_e(quiz_id)}" '
            f'data-concept-id="{_e(concept_id)}">'
        )
        parts.append(f'<div class="quiz-question">{render_markdown(question)}</div>')
        parts.append('<fieldset class="quiz-options"><legend>Select an answer</legend>')
        for idx, opt in enumerate(options[:6]):
            parts.append(
                f'<label class="option-label"><input type="radio" name="{_e(radio_name)}" value="{idx}" data-quiz-option> '
                f'<span>{_e(opt)}</span></label>'
            )
        parts.append("</fieldset>")
        parts.append(
            '<label class="select-label">How sure are you? '
            '<select data-quiz-certainty aria-label="Answer certainty">'
            '<option value="guess">Guess</option>'
            '<option value="somewhat_sure">Somewhat sure</option>'
            '<option value="certain">Certain</option>'
            "</select></label>"
        )
        parts.append('<div class="quiz-actions">')
        parts.append('<button type="button" class="btn" data-quiz-check disabled>Check answer</button>')
        parts.append('<button type="button" class="btn btn-secondary btn-small" data-quiz-reset hidden>Reset / Retry</button>')
        parts.append("</div>")
        parts.append(
            '<div class="quiz-explanation" data-quiz-explanation-box hidden>'
            '<p class="quiz-feedback" data-quiz-feedback aria-live="polite"></p>'
            f'<div class="quiz-explanation-text">{render_markdown(explanation)}</div>'
            "</div>"
        )
        parts.append("</div>")
        if is_mastered:
            parts.append("</details>")

    # Sections
    for sec in sections_bp:
        sid = str(sec.get("id"))
        dom_sec_id = dom_id("sec", sid)
        title_sec = _str_or(sec.get("title"), "Section")
        tier_focus = sec.get("tier_focus") if sec.get("tier_focus") in DEPTH_TIERS else active_tier
        tier_match_cls = " is-tier-match" if tier_focus == active_tier else ""
        parts.append(
            f'<section class="paper-section{tier_match_cls}" id="{dom_sec_id}" data-node-id="{_e(sid)}" '
            f'data-section-id="{_e(sid)}" data-tier-focus="{_e(tier_focus)}">'
        )
        parts.append(
            f'<div class="section-head prose-col"><h2>{_e(title_sec)}</h2>'
            f'<span class="badge tier-badge">{_TIER_LABELS[tier_focus]}</span></div>'
        )
        parts.append(f'<div class="section-body prose-col">{render_markdown(_str_or(sec.get("body_md")))}</div>')

        sec_figs = [str(fid) for fid in _as_list(sec.get("figure_ids")) if str(fid) in ir_figs]
        # When 3+ qualitative/diagram figures sit in one section, keep #1 visible and tuck trailing figures cleanly.
        qual_figs = [
            fid for fid in sec_figs
            if not (isinstance((overlays.get(fid) or {}).get("bespoke"), dict) and (overlays.get(fid) or {}).get("bespoke", {}).get("points"))
        ]
        if len(sec_figs) >= 3 and len(qual_figs) >= 2:
            render_figure(sec_figs[0])
            trailing = sec_figs[1:]
            labels = ", ".join(_str_or(ir_figs[f].get("label"), f) for f in trailing)
            parts.append(f'<details class="drawer figure-drawer wide-col"><summary>More figures in this section: {_e(labels)}</summary>')
            for fid in trailing:
                render_figure(fid)
            parts.append("</details>")
        else:
            for fid in sec_figs:
                render_figure(fid)
        for eq_id in _as_list(sec.get("equation_ids")):
            render_equation(str(eq_id))
        for tbl in tables_by_section.get(sid, []):
            render_table(tbl)
        # Remaining section POE gates whose figure was not rendered above
        poe_ids = poe_by_section.get(sid, [])
        if not poe_ids and isinstance(sec.get("poe_id"), str):
            poe_ids = [str(sec.get("poe_id"))]
        for gate_id in poe_ids:
            render_poe(gate_id)
        for me_id in _as_list(sec.get("micro_experiment_ids")):
            render_micro(str(me_id))
        for qid in _as_list(sec.get("quiz_ids")):
            render_quiz(str(qid))
        src_ids = [str(x) for x in _as_list(sec.get("source_refs"))]
        if src_ids:
            ref_labels = []
            for rid in src_ids[:12]:
                ref = next((r for r in source_refs if str(r.get("id")) == rid), None)
                if ref:
                    ref_labels.append(_str_or(ref.get("label"), rid))
                elif rid in ir_refs:
                    ref_labels.append(_str_or(ir_refs[rid].get("label"), rid))
            if ref_labels:
                parts.append(
                    '<p class="section-citations prose-col"><strong>Citations:</strong> ' + _e(", ".join(ref_labels)) + "</p>"
                )
        parts.append('<div class="section-actions prose-col no-print">')
        parts.append(
            f'<button type="button" class="btn btn-secondary btn-small explain-selection-btn" data-section-id="{_e(sid)}">Explain selection</button>'
        )
        parts.append(
            f'<button type="button" class="btn btn-secondary btn-small confusion-btn" data-section-id="{_e(sid)}">Still confused</button>'
        )
        parts.append(f'<span class="action-status" data-action-status="{_e(sid)}" aria-live="polite"></span>')
        parts.append("</div>")
        parts.append("</section>")

    # Any figures/equations not attached to a section (defensive)
    unattached_figs = [fid for fid in ir_figs if fid not in rendered_figures]
    unattached_eqs = [eid for eid in ir_eqs if eid not in rendered_equations]
    unattached_micro = [mid for mid in micro_by_id if mid not in rendered_micro]
    unattached_quiz = [qid for qid in quiz_by_id if qid not in rendered_quiz]
    if unattached_figs or unattached_eqs or unattached_micro or unattached_quiz:
        parts.append('<section class="paper-section additional-material" data-node-id="additional-material"><h2>Additional paper material</h2>')
        for fid in unattached_figs:
            render_figure(fid)
        for eid in unattached_eqs:
            render_equation(eid)
        for mid in unattached_micro:
            render_micro(mid)
        for qid in unattached_quiz:
            render_quiz(qid)
        parts.append("</section>")

    # Interactive Lab (formerly Open Sandbox)
    parts.append('<section class="sandbox" id="sandbox" aria-labelledby="sandbox-title">')
    parts.append('<h2 id="sandbox-title" class="prose-col">Interactive Lab</h2>')

    # Simulations
    sims = _renderable_simulations(bp.get("simulations"))
    if sims:
        parts.append('<section class="sandbox-section simulations-panel" id="simulations" aria-labelledby="sims-title">')
        parts.append('<h3 id="sims-title">Interactive Models</h3>')
        for sim in sims:
            sim_id = str(sim.get("id") or "sim")
            kind = str(sim.get("kind") or "slider_plot")
            if kind not in ("slider_plot", "dag", "matrix"):
                kind = "slider_plot"
            parts.append(
                f'<div class="sim-card" data-sim-id="{_e(sim_id)}" data-sim-kind="{_e(kind)}" data-node-id="{_e(sim_id)}">'
            )
            parts.append('<div class="sim-head">')
            parts.append(f'<h4>{_e(_str_or(sim.get("title"), "Interactive model"))}</h4>')
            parts.append(f'<span class="badge model-badge">{_e(_str_or(sim.get("label"), "Illustrative model"))}</span>')
            parts.append("</div>")
            desc = _str_or(sim.get("description"))
            if desc:
                parts.append(f'<div class="sim-desc">{render_markdown(desc)}</div>')
            formula = _str_or(sim.get("formula"))
            if formula:
                parts.append(f'<div class="sim-formula">{_math_span(formula, display=False)}</div>')
            params = [p for p in _as_list(sim.get("params")) if isinstance(p, dict)]
            if params:
                parts.append('<div class="sim-controls">')
                for param in params:
                    param_id = _str_or(param.get("id"), "param")
                    plabel = _str_or(param.get("label"), "Parameter")
                    pmin = _coerce_float(param.get("min"), 0.0)
                    pmax = _coerce_float(param.get("max"), 1.0)
                    if pmax <= pmin:
                        pmax = pmin + 1.0
                    pstep = max(0.001, _coerce_float(param.get("step"), 0.05))
                    pdefault = _coerce_float(param.get("default"), (pmin + pmax) / 2.0)
                    pdefault = min(max(pdefault, pmin), pmax)
                    parts.append(
                        f'<label class="slider-label">{_e(plabel)} '
                        f'<input type="range" class="range-input sim-slider" data-sim-param="{_e(sim_id)}:{_e(param_id)}" '
                        f'min="{pmin}" max="{pmax}" step="{pstep}" value="{pdefault}" aria-label="{_e(plabel)}"> '
                        f'<output class="slider-output" data-sim-output="{_e(sim_id)}:{_e(param_id)}"></output></label>'
                    )
                parts.append("</div>")
            parts.append(
                f'<div class="sim-stage"><canvas class="sim-canvas" data-sim-canvas="{_e(sim_id)}" '
                f'aria-label="{_e(_str_or(sim.get("title"), "Interactive model"))}" role="img"></canvas>'
                f'<div class="sim-svg" data-sim-svg="{_e(sim_id)}" hidden></div></div>'
            )
            parts.append("</div>")
        parts.append("</section>")

    # Analogy cards (card #1 open, additional cards tucked cleanly in a drawer on long papers)
    cards = [c for c in _as_list(bp.get("analogy_cards")) if isinstance(c, dict)]
    parts.append('<section class="sandbox-section analogies-panel wide-col" id="analogies" aria-labelledby="analogies-title">')
    parts.append('<h3 id="analogies-title">Cross-Domain Analogies</h3>')

    def render_analogy_card(idx: int, card: dict[str, Any]) -> None:
        aid = _str_or(card.get("analogy_id"), f"analogy_{idx + 1}")
        parts.append(
            f'<article class="analogy-card" data-analogy-id="{_e(aid)}" data-node-id="{_e(aid)}" '
            f'data-schema-label="{_e(card.get("schema_label") or "")}">'
        )
        parts.append('<header class="analogy-head">')
        parts.append(f'<h4>{_e(_str_or(card.get("title"), "Analogy"))}</h4>')
        parts.append(f'<span class="badge schema-badge">{_e(_str_or(card.get("schema_label"), "schema"))}</span>')
        parts.append("</header>")
        source_domain = _str_or(card.get("source_domain"))
        target_domain = _str_or(card.get("target_domain"))
        if source_domain or target_domain:
            parts.append(
                '<p class="analogy-domains">'
                + (f'<span class="chip">Anchor domain: {_e(source_domain)}</span> ' if source_domain else "")
                + (f'<span class="chip">Paper domain: {_e(target_domain)}</span>' if target_domain else "")
                + "</p>"
            )
        summary = _str_or(card.get("schema_summary"))
        if summary:
            parts.append(f'<div class="analogy-summary">{render_markdown(summary)}</div>')
        parts.append('<div class="mapping-wrap"><table class="mapping-table"><thead><tr>'
                     '<th scope="col">Anchor Role</th><th scope="col">Paper Mechanism</th><th scope="col">Shared Invariant</th>'
                     '</tr></thead><tbody>')
        for row in _as_list(card.get("structural_mapping")):
            if not isinstance(row, dict):
                continue
            parts.append(
                f'<tr><td data-label="Anchor Role">{_render_inline_math_or_text(row.get("source_role") or "")}</td>'
                f'<td data-label="Paper Mechanism">{_render_inline_math_or_text(row.get("paper_mechanism") or "")}</td>'
                f'<td data-label="Shared Invariant">{_render_inline_math_or_text(row.get("shared_invariant") or "")}</td></tr>'
            )
        parts.append("</tbody></table></div>")
        parts.append('<div class="disanalogies"><h5>Where This Analogy Breaks</h5><ul>')
        for d in _str_list(card.get("disanalogies")):
            parts.append(f"<li>{_e(d)}</li>")
        parts.append("</ul></div>")
        parts.append('<div class="escape-hatch"><h5>Formal Escape Hatch</h5>')
        parts.append(f'<div class="escape-text">{render_markdown(_str_or(card.get("formal_escape_hatch")))}</div>')
        parts.append("</div>")
        if _str_or(card.get("transfer_prompt")):
            parts.append(f'<p class="transfer-note"><em>{_e(card.get("transfer_prompt"))}</em></p>')
        parts.append('<div class="analogy-feedback no-print" role="group" aria-label="Analogy feedback">')
        parts.append(f'<button type="button" class="btn btn-small btn-secondary feedback-btn" data-verdict="clicked" data-analogy-id="{_e(aid)}">Explains it!</button>')
        parts.append(f'<button type="button" class="btn btn-small btn-secondary feedback-btn" data-verdict="flopped" data-analogy-id="{_e(aid)}">Didn\'t land</button>')
        parts.append('<span class="feedback-status" aria-live="polite"></span>')
        parts.append("</div>")
        parts.append("</article>")

    if cards:
        render_analogy_card(0, cards[0])
        if len(cards) > 1:
            parts.append('<details class="drawer"><summary>More analogies</summary>')
            for idx, card in enumerate(cards[1:], start=1):
                render_analogy_card(idx, card)
            parts.append("</details>")
    parts.append("</section>")

    # Isomorphism radar
    radar = _as_dict(bp.get("isomorphism_radar"))
    parts.append('<section class="sandbox-section radar-panel" id="isomorphism-radar" aria-labelledby="radar-title" data-node-id="isomorphism-radar">')
    parts.append('<h3 id="radar-title">Isomorphism Radar</h3>')
    schema_tag = _str_or(radar.get("schema_tag"), "schema:mechanism")
    parts.append(f'<p class="schema-tag">Abstract schema: <span class="badge schema-badge">{_e(schema_tag)}</span></p>')
    parts.append('<div class="radar-twins">')
    for twin in _as_list(radar.get("twins")):
        if not isinstance(twin, dict):
            continue
        parts.append('<article class="twin-card">')
        parts.append(f'<h4>{_e(twin.get("domain") or "Domain")}</h4>')
        parts.append(f'<p class="twin-example">{_render_inline_math_or_text(twin.get("example") or "")}</p>')
        parts.append(f'<p class="twin-structure">{_render_inline_math_or_text(twin.get("structure") or "")}</p>')
        parts.append("</article>")
    parts.append("</div>")
    transfer_prompt = _str_or(radar.get("transfer_prompt"), "Where does this pattern appear in another domain?")
    parts.append(f'<label class="transfer-label" for="transfer-insight">{_e(transfer_prompt)}</label>')
    parts.append('<textarea id="transfer-insight" class="transfer-input" rows="3" placeholder="Write a transfer insight..."></textarea>')
    parts.append('<div class="radar-actions no-print">')
    parts.append('<button type="button" class="btn" id="save-insight-btn" data-schema-tag="' + _e(schema_tag) + '">Save insight</button>')
    parts.append('<span id="save-insight-status" class="action-status" aria-live="polite"></span>')
    parts.append("</div>")
    parts.append("</section>")

    # Glossary (collapsed drawer; pill buttons show ONLY symbol, never full definition!)
    if glossary:
        parts.append('<section class="sandbox-section glossary-panel prose-col" id="glossary" aria-labelledby="glossary-title">')
        parts.append('<details class="drawer"><summary id="glossary-title">Symbol glossary</summary>')
        parts.append('<ul class="glossary-list">')
        for entry in glossary:
            symbol = _str_or(entry.get("symbol"))
            name = _str_or(entry.get("name"), symbol)
            meaning = _str_or(entry.get("meaning"))
            dimension = _str_or(entry.get("dimension"), "unspecified")
            parts.append('<li class="glossary-row">')
            parts.append(
                f'<button type="button" class="glossary-item" data-term="{_e(symbol)}" aria-label="{_e(symbol)}">'
                f'<span class="glossary-symbol">{_render_inline_math_or_text(symbol)}</span></button>'
            )
            label_part = f'<strong class="glossary-name-text">{_e(name)}</strong> — ' if name and name != symbol else ""
            parts.append(
                f'<span class="glossary-meaning">{label_part}{_e(meaning)} '
                f'<span class="glossary-dim">[{_e(dimension)}]</span></span>'
            )
            parts.append("</li>")
        parts.append("</ul>")
        parts.append("</details>")
        parts.append("</section>")

    # Source references (unordered list removes "23. [16]" double numbering; collapsed drawer!)
    if source_refs:
        parts.append('<section class="sandbox-section refs-panel prose-col" id="source-refs" aria-labelledby="refs-title">')
        parts.append('<details class="drawer"><summary id="refs-title">Full bibliography</summary>')
        parts.append('<ul class="refs-list">')
        for ref in source_refs:
            label = _str_or(ref.get("label"), "")
            text = _clean_reference_text(_str_or(ref.get("text"), ""), label)
            parts.append(
                f'<li class="ref-item" data-node-id="{_e(ref.get("id") or "")}">'
                f'{f"<strong>{_e(label)}</strong> " if label else ""}{_e(text)}</li>'
            )
        parts.append("</ul>")
        parts.append("</details>")
        parts.append("</section>")

    parts.append("</section>")  # sandbox
    parts.append("</main>")
    parts.append('<footer class="artifact-footer prose-col">')
    parts.append("<p>Potaeto Research Explainer · Offline single-file artifact · All content grounded in the paper IR.</p>")
    parts.append("</footer>")

    # Glossary popover (local inspection + explicit "Ask AI" trigger)
    parts.append(
        '<div id="term-popover" class="term-popover" role="dialog" aria-label="Term definition" hidden>'
        '<button type="button" class="popover-close" data-close-popover aria-label="Close definition">×</button>'
        '<p class="popover-symbol" data-popover-symbol></p>'
        '<p class="popover-meaning" data-popover-meaning></p>'
        '<p class="popover-dimension" data-popover-dimension></p>'
        '<div class="popover-actions no-print">'
        '<button type="button" class="btn btn-small popover-ask-ai" data-popover-ask-ai>Ask AI</button>'
        "</div>"
        "</div>"
    )

    # Embedded model JSON for JS interactivity.
    model_payload = {
        "paper_id": pid,
        "explainer_id": eid,
        "title": title,
        "sections": [{"id": str(s.get("id")), "title": _str_or(s.get("title"), "Section")} for s in sections_bp],
        "tiers": list(DEPTH_TIERS),
        "blueprint": bp,
        "calibration": {
            "depth_tier": active_tier,
            "goal": goal if not strip_personal else "",
        },
    }
    parts.append(
        '<script type="application/json" id="papers-model">'
        + _json_for_script(model_payload)
        + "</script>"
    )

    # Scripts: vendored first (rough.js omitted), then app script.
    vendor_scripts = [
        vendor.get("katex_js", ""),
        vendor.get("chart_js", ""),
        vendor.get("dagre_js", ""),
        vendor.get("panzoom_js", ""),
    ]
    for script in vendor_scripts:
        if script.strip():
            parts.append("<script>" + _strip_script_breakout(script) + "</script>")
    fallback_script = (
        "if(typeof window.katex==='undefined'){window.katex={renderToString:function(tex){"
        "var d=document.createElement('code');d.textContent=String(tex);return d.outerHTML;}};}"
    )
    parts.append("<script>" + fallback_script + "</script>")
    parts.append("<script>" + _strip_script_breakout(_APP_JS) + "</script>")
    parts.append("</body>")
    parts.append("</html>")

    html_out = "\n".join(parts)
    return {
        "html": html_out,
        "blueprint": bp,
        "size_bytes": len(html_out.encode("utf-8")),
        "warnings": warnings,
    }


# ────────────────────────────────────────────────────────────────────────────
# compile_with_qa
# ────────────────────────────────────────────────────────────────────────────


async def compile_with_qa(
    ir: dict[str, Any],
    calibration: Any,
    personal_context: Any,
    analogies: Any,
    llm: Any,
    paths: Any,
    *,
    paper_id: str,
    explainer_id: str,
    cache: Any = None,
    vendor_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Build blueprint, compile personal + public artifacts, enforce fast QA."""
    from app.modules.papers.qa import run_fast_qa

    data = normalize_ir(ir or {})
    warnings: list[str] = []
    blueprint = await build_blueprint(
        data, calibration, personal_context, analogies, llm, cache=cache, paper_id=paper_id
    )
    blueprint_source = _str_or(
        blueprint.get("_blueprint_source") if isinstance(blueprint, dict) else "",
        "deterministic_fallback" if llm is None else "llm",
    )
    if isinstance(blueprint, dict) and blueprint.get("_warnings"):
        warnings.extend(str(w) for w in blueprint.pop("_warnings") if w)
    det_blueprint = deterministic_blueprint(data, calibration, personal_context, analogies)
    det_blueprint["_blueprint_source"] = "deterministic_fallback"
    det_blueprint["_merged"] = True

    async def _ensure_ok(
        bp_current: dict[str, Any],
        *,
        strip: bool,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        nonlocal warnings
        current = copy.deepcopy(bp_current)
        compiled: dict[str, Any] = {}
        report: dict[str, Any] = {}
        for attempt in range(3):
            compiled = compile_explainer(
                data,
                calibration,
                current,
                analogies,
                paths,
                paper_id=paper_id,
                explainer_id=explainer_id,
                vendor_dir=vendor_dir,
                strip_personal=strip,
                personal_context=personal_context,
            )
            if compiled.get("warnings"):
                warnings.extend(w for w in compiled["warnings"] if w)
            qa_bp = sanitize_blueprint(current, personal_context, calibration=calibration) if strip else current
            report = run_fast_qa(compiled["html"], data, blueprint=qa_bp)
            if report.get("ok"):
                return current, compiled, report
            if attempt >= 2:
                break
            errors = [str(e) for e in report.get("errors", [])]
            ungrounded = report.get("ungrounded_numbers", []) or []
            grounding_issue = bool(ungrounded) or any("numeric" in e.lower() or "ground" in e.lower() for e in errors)
            structural_issue = any(
                not ("numeric" in e.lower() or "ground" in e.lower()) for e in errors
            ) or bool(report.get("ungrounded_numbers"))
            if grounding_issue:
                try:
                    current = await repair_blueprint(
                        current,
                        ungrounded,
                        data,
                        llm,
                        cache=cache,
                        paper_id=paper_id,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("papers: blueprint repair failed (%s); deterministic cleanup", type(exc).__name__)
                    current = _replace_ungrounded_in_obj(current, data)
                if strip:
                    current = sanitize_blueprint(current, personal_context, calibration=calibration)
            if structural_issue and not grounding_issue:
                current = copy.deepcopy(det_blueprint)
                if strip:
                    current = sanitize_blueprint(current, personal_context, calibration=calibration)
                # compile loop continues; next failure may fall to grounding repair
                continue
        return current, compiled, report

    final_blueprint, personal_artifact, personal_qa = await _ensure_ok(blueprint, strip=False)
    public_blueprint = sanitize_blueprint(final_blueprint, personal_context, calibration=calibration)
    _pub_current, public_artifact, public_qa = await _ensure_ok(public_blueprint, strip=True)

    combined = dict(personal_qa)
    combined["blueprint_source"] = blueprint_source
    combined["public_ok"] = bool(public_qa.get("ok"))
    combined["public_errors"] = list(public_qa.get("errors", []))
    if not public_qa.get("ok"):
        combined["ok"] = False
        combined["errors"] = list(personal_qa.get("errors", [])) + [
            f"public variant: {err}" for err in public_qa.get("errors", [])
        ]
    return {
        "html": personal_artifact["html"],
        "public_html": public_artifact["html"],
        "blueprint": final_blueprint,
        "blueprint_source": blueprint_source,
        "qa_report": combined,
        "warnings": list(dict.fromkeys(warnings)),
    }


__all__ = [
    "blueprint_text",
    "build_blueprint",
    "compile_explainer",
    "compile_with_qa",
    "deterministic_blueprint",
    "repair_blueprint",
    "render_markdown",
    "sanitize_blueprint",
    "sanitize_table_html",
]


# ────────────────────────────────────────────────────────────────────────────
# Static assets: application CSS and JS (inlined verbatim)
# ────────────────────────────────────────────────────────────────────────────

_APP_CSS = r"""
:root{
  --bg:#faf8f5; --surface:#ffffff; --surface-2:#f3efe8; --text:#1e1d1a; --muted:#59564f;
  --border:#e2ddd3; --accent:#0b5e8f; --accent-ink:#ffffff; --accent-2:#b84b00; --accent-2-ink:#ffffff;
  --ok:#007a59; --warn:#a15d00; --sky:#e7f2f8; --purple:#efe8f5; --purple-ink:#4e3068;
  --fig-bg:#f5f2ec; --shadow:0 2px 12px rgba(30,29,26,.08);
  --radius:8px; --prose-w:68ch; --wide-w:1080px;
  --font-serif:"Iowan Old Style","Palatino Linotype",Palatino,Georgia,"Times New Roman",serif;
  --font-sans:system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
  --font-mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  color-scheme: light dark;
}
@media (prefers-color-scheme: dark){
  :root:not([data-theme="light"]){
    --bg:#141619; --surface:#1c1f24; --surface-2:#242930; --text:#eceae3; --muted:#aaa89f;
    --border:#31363f; --accent:#56B4E9; --accent-ink:#0b1922; --accent-2:#E69F00; --accent-2-ink:#1a1200;
    --ok:#33c497; --warn:#E69F00; --sky:#1b3140; --purple:#2d2338; --purple-ink:#dec9f0;
    --fig-bg:#1a1d22; --shadow:0 4px 18px rgba(0,0,0,.42);
  }
}
:root[data-theme="dark"]{
  --bg:#141619; --surface:#1c1f24; --surface-2:#242930; --text:#eceae3; --muted:#aaa89f;
  --border:#31363f; --accent:#56B4E9; --accent-ink:#0b1922; --accent-2:#E69F00; --accent-2-ink:#1a1200;
  --ok:#33c497; --warn:#E69F00; --sky:#1b3140; --purple:#2d2338; --purple-ink:#dec9f0;
  --fig-bg:#1a1d22; --shadow:0 4px 18px rgba(0,0,0,.42);
  color-scheme:dark;
}
:root[data-theme="light"]{color-scheme:light;}
*{box-sizing:border-box;}
html{scroll-behavior:smooth;}
body{margin:0;background:var(--bg);color:var(--text);font:16px/1.65 var(--font-sans);overflow-wrap:break-word;}
@media (min-width:720px){body{font-size:17px;line-height:1.68;}}
body.reduced-motion,body.reduced-motion *{scroll-behavior:auto !important;animation-duration:.001ms !important;transition-duration:.001ms !important;}
[hidden]{display:none !important;}
img,svg,canvas{max-width:100%;}
a{color:var(--accent);text-underline-offset:2px;}
button,input,select,textarea{font:inherit;color:inherit;}
button{cursor:pointer;}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px;border-radius:4px;}
.prose-col{width:100%;max-width:var(--prose-w);margin-inline:auto;}
.wide-col{width:100%;max-width:var(--wide-w);margin-inline:auto;}
.skip-link{position:absolute;left:-9999px;top:0;background:var(--accent);color:var(--accent-ink);padding:8px 12px;z-index:100;}
.skip-link:focus{left:8px;top:8px;}

/* Thin top reading progress bar */
.read-progress{position:fixed;top:0;left:0;width:100%;height:3px;background:var(--accent);transform-origin:0 50%;transform:scaleX(0);z-index:40;pointer-events:none;}
@media (prefers-reduced-motion: no-preference){
  @supports (animation-timeline: scroll()){
    @keyframes papers-read-progress{from{transform:scaleX(0);}to{transform:scaleX(1);}}
    .read-progress{animation:papers-read-progress auto linear;animation-timeline:scroll();}
  }
}

/* Header & embedded mode */
.topbar{background:var(--bg);border-bottom:1px solid var(--border);}
.topbar-main{max-width:var(--wide-w);margin:0 auto;padding:24px 20px 14px;display:flex;flex-direction:column;gap:12px;}
.topbar-identity{max-width:var(--prose-w);width:100%;margin-inline:auto;display:flex;flex-direction:column;gap:6px;}
.eyebrow{margin:0;color:var(--muted);font-size:.9rem;font-weight:500;}
.paper-title{margin:0;font-family:var(--font-serif);font-size:clamp(1.55rem,3.4vw,2.35rem);line-height:1.18;letter-spacing:-.015em;}
.byline{margin:0;color:var(--muted);font-size:.92rem;}
.topbar-controls{max-width:var(--prose-w);width:100%;margin-inline:auto;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;padding-top:6px;}
.tier-picker{display:flex;flex-wrap:wrap;gap:4px;}
.tier-btn,.tier-tab{border:1px solid var(--border);background:var(--surface);color:var(--text);padding:5px 11px;border-radius:999px;font-size:.82rem;font-weight:500;white-space:nowrap;}
.tier-btn[aria-selected="true"],.tier-tab[aria-selected="true"]{background:var(--accent);border-color:var(--accent);color:var(--accent-ink);font-weight:600;}
.theme-toggle{border:1px solid var(--border);background:var(--surface);color:var(--muted);border-radius:999px;padding:4px 10px;font-size:.8rem;}
.theme-toggle:hover{color:var(--text);border-color:var(--accent);}
.theme-toggle-compact{padding:3px 8px;line-height:1.2;}
.calibration-summary,.meta-row{display:flex;flex-wrap:wrap;gap:6px;margin-top:2px;}
.chip{display:inline-flex;align-items:center;gap:4px;padding:2px 8px;border-radius:999px;border:1px solid var(--border);background:var(--surface);color:var(--muted);font-size:.76rem;}
.chip-personal{border-color:color-mix(in srgb,var(--accent) 45%,transparent);color:var(--accent);}
.chip-muted{opacity:.85;}
body.is-embedded .topbar{display:none;}
.embedded-tier-select{display:none;border:1px solid var(--border);background:var(--surface);border-radius:999px;padding:3px 8px;font-size:.78rem;}
body.is-embedded .embedded-tier-select{display:inline-block;}

/* Sticky stepper ("Jump to" outside scroll track so zero overlap!) */
.stepper{position:sticky;top:0;z-index:25;display:flex;align-items:center;gap:10px;padding:8px 16px;background:color-mix(in srgb,var(--bg) 96%,transparent);backdrop-filter:blur(6px);border-bottom:1px solid var(--border);}
.stepper-label{flex:0 0 auto;font-size:.72rem;font-weight:600;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);white-space:nowrap;}
.stepper-track{flex:1 1 auto;min-width:0;display:flex;align-items:center;gap:6px;overflow-x:auto;scrollbar-width:none;-ms-overflow-style:none;padding:2px 4px;scroll-padding-inline:24px;}
.stepper-track::-webkit-scrollbar{display:none;}
.stepper-track.more-start{-webkit-mask-image:linear-gradient(to right,transparent 0,black 24px,black 100%);mask-image:linear-gradient(to right,transparent 0,black 24px,black 100%);}
.stepper-track.more-end{-webkit-mask-image:linear-gradient(to left,transparent 0,black 24px,black 100%);mask-image:linear-gradient(to left,transparent 0,black 24px,black 100%);}
.stepper-track.more-start.more-end{-webkit-mask-image:linear-gradient(to right,transparent 0,black 24px,black calc(100% - 24px),transparent 100%);mask-image:linear-gradient(to right,transparent 0,black 24px,black calc(100% - 24px),transparent 100%);}
.stepper-tools{flex:0 0 auto;display:none;align-items:center;gap:6px;}
body.is-embedded .stepper-tools{display:flex;}
.step-link{flex:0 0 auto;white-space:nowrap;text-decoration:none;color:var(--muted);border:1px solid transparent;border-radius:999px;padding:3px 9px;font-size:.8rem;}
.step-link:hover,.step-link:focus-visible{color:var(--text);background:var(--surface-2);}
.step-link[aria-current="location"]{color:var(--accent-ink);background:var(--accent);font-weight:600;}
.step-sandbox{border-color:var(--border);color:var(--text);font-weight:500;}
.step-sandbox[aria-current="location"]{background:var(--accent-2);color:var(--accent-2-ink);border-color:var(--accent-2);}

/* Editorial canvas */
main{max-width:var(--wide-w);margin:0 auto;padding:24px 18px 48px;display:flex;flex-direction:column;gap:28px;}
.hero{padding:0 0 18px;border-bottom:1px solid var(--border);}
.one-sentence{font-family:var(--font-serif);font-size:1.15rem;line-height:1.55;margin:0 0 10px;}
.one-sentence p{margin:0;}
.diagnostics-callout{padding:12px 16px;border-left:3px solid var(--accent-2);background:var(--surface-2);border-radius:0 6px 6px 0;font-size:.92rem;}
.diag-heading{margin:0 0 4px;font-weight:600;color:var(--text);}
.diag-group ul{margin:0;padding-left:18px;}
.diag-mastered{margin:8px 0 0;color:var(--muted);font-size:.85rem;}
.ladder-section{padding:14px 16px;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);}
.tier-active-hint{margin:0 0 6px;font-size:.82rem;color:var(--muted);}
.tier-active-label{font-weight:700;color:var(--accent);}
.ladder-summary{font-size:.98rem;}
.ladder-summary p:first-child{margin-top:0;}
.ladder-summary p:last-child{margin-bottom:0;}
.tier-jump-links{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px;}
.tier-jump-chip{display:inline-block;padding:2px 9px;border-radius:999px;border:1px solid var(--border);background:var(--surface-2);font-size:.78rem;text-decoration:none;color:var(--text);}
.tier-jump-chip:hover{border-color:var(--accent);color:var(--accent);}
.tier-note{background:var(--surface-2);border-radius:6px;padding:10px 12px;margin-top:8px;font-size:.92rem;}

/* Sections (flat, hairline separated — zero box soup!) */
.paper-section{padding-top:26px;border-top:1px solid var(--border);scroll-margin-top:64px;}
.paper-section:first-of-type{border-top:none;padding-top:8px;}
.paper-section.is-tier-match .section-head{border-left:3px solid var(--accent);padding-left:10px;}
.section-head{display:flex;flex-wrap:wrap;align-items:baseline;gap:10px;margin-bottom:10px;}
.section-head h2,.sandbox h2{margin:0;font-family:var(--font-serif);font-size:clamp(1.3rem,2.4vw,1.65rem);line-height:1.25;}
.badge{display:inline-block;padding:2px 8px;border-radius:999px;font-size:.72rem;font-weight:600;border:1px solid var(--border);background:var(--surface-2);color:var(--muted);}
.model-badge{background:var(--surface-2);color:var(--muted);border-color:var(--border);font-weight:500;}
.schema-badge{background:var(--purple);color:var(--purple-ink);border-color:transparent;}
.tier-badge{background:var(--sky);color:var(--accent);border-color:color-mix(in srgb,var(--accent) 22%,transparent);}
.section-body p{margin:.85em 0;}
.section-body p:first-child{margin-top:0;}
.section-body h3,.section-body h4{font-family:var(--font-serif);margin:1.2em 0 .4em;}
.section-body blockquote{border-left:3px solid var(--accent);margin:1em 0;padding:4px 14px;color:var(--muted);}
.section-body code,.derivation-steps code{background:var(--surface-2);padding:1px 5px;border-radius:4px;font-family:var(--font-mono);font-size:.88em;}
.section-body pre{overflow-x:auto;background:var(--surface-2);padding:12px;border-radius:6px;font-family:var(--font-mono);font-size:.86em;}
.math-display{display:block;overflow-x:auto;padding:8px 4px;margin:10px 0;font-size:1.03em;}
.math-inline{display:inline;vertical-align:baseline;}
.math-rendered{font-family:inherit;}
.math-fallback{font-family:var(--font-mono);background:var(--surface-2);padding:2px 4px;border-radius:4px;font-size:.9em;}

/* Figures, opt-in panzoom stage, numbered circular CSS pins */
.figure-panel{margin:22px auto;padding:16px 0;border-top:1px solid var(--border);border-bottom:1px solid var(--border);scroll-margin-top:64px;}
.figure-panel[data-poe-gated="true"] .figure-reveal-body{filter:blur(8px);max-height:170px;overflow:hidden;opacity:.55;pointer-events:none;user-select:none;transition:filter .25s,opacity .25s,max-height .3s;}
.figure-panel[data-poe-gated="false"] .figure-reveal-body{filter:none;max-height:none;opacity:1;pointer-events:auto;}
.figure-title{margin:0 0 4px;font-family:var(--font-serif);font-size:1.08rem;}
.figure-caption{color:var(--muted);font-size:.9rem;margin-bottom:10px;}
.figure-caption p{margin:.25em 0;}
.figure-grid{display:grid;grid-template-columns:minmax(0,1.15fr) minmax(0,.85fr);gap:20px;align-items:start;}
.figure-grid-single{grid-template-columns:minmax(0,1fr);max-width:860px;margin-inline:auto;}
.figure-toolbar{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px;}
.figure-toolbar [data-zoom="toggle"][aria-pressed="true"]{background:var(--accent);color:var(--accent-ink);border-color:var(--accent);}
.figure-pan{position:relative;overflow:hidden;background:var(--fig-bg);border:1px solid var(--border);border-radius:6px;touch-action:pan-y;}
.figure-pan[data-zoom-active="true"]{touch-action:none;cursor:grab;}
.figure-pan[data-zoom-active="true"]:active{cursor:grabbing;}
.figure-pan-stage{position:relative;width:100%;transform-origin:0 0;will-change:transform;}
.figure-img{display:block;width:100%;height:auto;user-select:none;-webkit-user-drag:none;}
.figure-placeholder{padding:36px 16px;text-align:center;color:var(--muted);min-height:140px;display:flex;align-items:center;justify-content:center;font-size:.9rem;}
.hotspot-pins{position:absolute;inset:0;pointer-events:none;}
.hotspot-pin{position:absolute;transform:translate(-50%,-50%);width:26px;height:26px;padding:0;border-radius:999px;border:2px solid #fff;background:var(--accent);color:var(--accent-ink);font-size:.74rem;font-weight:700;line-height:1;display:inline-flex;align-items:center;justify-content:center;pointer-events:auto;box-shadow:0 1px 4px rgba(0,0,0,.35);}
.hotspot-pin::before{content:attr(data-pin);}
.hotspot-pin:hover,.hotspot-pin:focus-visible,.hotspot-pin.active{background:var(--accent-2);color:var(--accent-2-ink);transform:translate(-50%,-50%) scale(1.12);z-index:3;}
.hotspot-explanations{margin-top:10px;display:flex;flex-direction:column;gap:8px;}
.hotspot-chip-row{display:flex;flex-wrap:wrap;gap:6px;}
.hotspot-chip{display:inline-flex;align-items:center;gap:5px;border:1px solid var(--border);background:var(--surface);border-radius:999px;padding:3px 10px 3px 4px;font-size:.8rem;color:var(--text);}
.pin-num{display:inline-flex;align-items:center;justify-content:center;width:18px;height:18px;border-radius:999px;background:var(--accent);color:var(--accent-ink);font-size:.7rem;font-weight:700;}
.pin-num::before{content:attr(data-pin);}
.hotspot-chip.active{border-color:var(--accent-2);background:color-mix(in srgb,var(--accent-2) 12%,var(--surface));font-weight:600;}
.hotspot-chip.active .pin-num{background:var(--accent-2);color:var(--accent-2-ink);}
.hotspot-desc{margin:0;padding:8px 12px;background:var(--surface-2);border-left:3px solid var(--accent-2);border-radius:0 6px 6px 0;font-size:.9rem;}
.hotspot-desc p{margin:.2em 0;}
.figure-walkthrough{margin-top:10px;font-size:.9rem;color:var(--muted);}
.figure-trend{margin:0 0 4px;color:var(--text);}
.figure-uncertainty{margin:0;font-style:italic;}
.bespoke-panel{background:var(--surface);border:1px solid var(--border);border-radius:6px;padding:12px;display:flex;flex-direction:column;gap:8px;}
.bespoke-desc{color:var(--muted);font-size:.88rem;}
.bespoke-canvas-wrap{position:relative;height:220px;width:100%;}
.bespoke-controls,.sim-controls,.micro-controls{display:flex;flex-direction:column;gap:8px;}
.slider-label,.select-label,.table-filter-label,.table-sort-label{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:.86rem;color:var(--muted);}
.range-input{flex:1 1 130px;min-width:110px;accent-color:var(--accent);}
.slider-output{min-width:44px;font-variant-numeric:tabular-nums;color:var(--text);font-size:.84rem;}

/* Equations */
.equation-card{max-width:var(--prose-w);margin:18px auto;padding:14px 0;border-bottom:1px solid var(--border);scroll-margin-top:64px;}
.equation-title{margin:0 0 8px;font-family:var(--font-serif);font-size:1.05rem;}
.eq-render{overflow-x:auto;padding:12px 14px;background:var(--surface);border:1px solid var(--border);border-radius:6px;font-family:var(--font-mono);-webkit-mask-image:linear-gradient(to left,transparent 0,black 20px,black 100%);mask-image:linear-gradient(to left,transparent 0,black 20px,black 100%);}
.eq-render .katex-display{margin:0;text-align:left;}
.term-chips{display:flex;flex-wrap:wrap;gap:6px;margin:10px 0 8px;}
.term-chip{border:1px solid var(--border);background:var(--surface);padding:2px 9px;border-radius:999px;font-size:.8rem;font-family:var(--font-mono);color:var(--text);}
.term-chip:hover{border-color:var(--accent);}
.term-active,.term-hover{outline:2px solid var(--accent-2);outline-offset:1px;background:color-mix(in srgb,var(--accent-2) 16%,var(--surface));}
.derivation-steps{margin:8px 0;padding-left:20px;font-size:.94rem;}
.derivation-steps li{margin:5px 0;}
.derivation-steps li p{display:inline;margin:0;}
.term-defs{display:grid;grid-template-columns:minmax(56px,max-content) 1fr;gap:4px 12px;margin:8px 0 0;align-items:baseline;font-size:.9rem;}
.term-defs dt{font-weight:600;font-family:var(--font-mono);color:var(--accent);}
.term-defs dd{margin:0;min-width:0;}
.term-defs dd p{display:inline;margin:0;}
.dimension-badge{color:var(--muted);font-size:.78rem;}

/* Tables with container queries, sticky headers, and scroll cues */
.paper-table-block{margin:20px auto;padding:12px 0;scroll-margin-top:64px;}
.table-title{margin:0 0 4px;font-family:var(--font-serif);font-size:1.05rem;}
.table-caption{color:var(--muted);font-size:.88rem;margin-bottom:6px;}
.table-caption p{margin:.2em 0;}
.table-units{margin:4px 0 8px;font-size:.84rem;color:var(--muted);}
.table-controls{display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin-bottom:8px;}
.table-controls input,.table-controls select{background:var(--surface);border:1px solid var(--border);border-radius:6px;padding:4px 8px;font-size:.84rem;}
.table-scroll{position:relative;container-type:inline-size;overflow:auto;max-inline-size:100%;max-block-size:min(500px,75vh);background:var(--surface);border:1px solid var(--border);border-radius:6px;}
.table-scroll table{border-collapse:separate;border-spacing:0;width:100%;min-width:480px;font-size:.88rem;}
.table-scroll th,.table-scroll td{border-bottom:1px solid var(--border);padding:7px 10px;text-align:left;vertical-align:top;line-height:1.35;}
.table-scroll thead th,.table-scroll thead td{position:sticky;inset-block-start:0;z-index:2;background:var(--surface-2);font-weight:600;}
.table-scroll tbody th[scope="row"],.table-scroll tbody th:first-child,.table-scroll tbody td:first-child{position:sticky;inset-inline-start:0;z-index:1;background:var(--surface);}
.table-scroll thead th:first-child{z-index:3;}
.table-scroll.more-end{box-shadow:inset -16px 0 14px -14px rgba(0,0,0,.22);}
.table-hint{font-size:.78rem;color:var(--muted);margin:5px 0 0;}
.table-sort-label.is-disabled{opacity:.55;}
.table-footnotes{font-size:.82rem;color:var(--muted);margin:8px 0 0;padding-left:18px;}
@container (width < 460px){
  .table-scroll table[data-stackable="true"]{min-width:0;}
  .table-scroll table[data-stackable="true"],
  .table-scroll table[data-stackable="true"] thead,
  .table-scroll table[data-stackable="true"] tbody,
  .table-scroll table[data-stackable="true"] tr,
  .table-scroll table[data-stackable="true"] th,
  .table-scroll table[data-stackable="true"] td{display:block;width:100%;}
  .table-scroll table[data-stackable="true"] thead{display:none;}
  .table-scroll table[data-stackable="true"] tr{border-bottom:2px solid var(--border);padding:8px 10px;}
  .table-scroll table[data-stackable="true"] td,
  .table-scroll table[data-stackable="true"] tbody th{position:static;border-bottom:none;padding:2px 0;background:transparent;}
  .table-scroll table[data-stackable="true"] td:first-child,
  .table-scroll table[data-stackable="true"] tbody th:first-child{font-weight:600;padding-bottom:4px;}
  .table-scroll table[data-stackable="true"] td:not(:first-child)::before{content:attr(data-label) ": ";font-weight:600;color:var(--muted);}
}

/* Micro-experiments, POE gates, Quiz */
.micro-card,.poe-gate,.quiz-card{max-width:var(--prose-w);margin:16px auto;padding:14px 16px;border-radius:var(--radius);scroll-margin-top:64px;}
.micro-card{border-left:3px solid var(--accent-2);background:var(--surface-2);}
.micro-card h4,.poe-title{margin:0 0 6px;font-family:var(--font-serif);font-size:1rem;}
.micro-prompt{margin-bottom:8px;font-size:.92rem;}
.micro-prompt p{margin:.2em 0;}
.micro-output{font-size:.86rem;font-variant-numeric:tabular-nums;color:var(--text);}
.micro-watch{font-size:.9rem;margin:8px 0 0;color:var(--muted);}
.micro-watch p{display:inline;margin:0;}
.micro-meter{position:relative;height:6px;border-radius:999px;background:var(--surface);border:1px solid var(--border);margin:6px 0;overflow:hidden;}
.micro-meter-fill{display:block;height:100%;width:50%;background:var(--accent);}
.micro-meter-baseline{position:absolute;top:-2px;bottom:-2px;left:50%;width:2px;background:var(--text);opacity:.55;}
.micro-status,.action-status,.feedback-status{font-size:.82rem;color:var(--ok);min-height:1em;}
.action-status[data-status="error"]{color:var(--accent-2);}
.poe-gate{border:1px solid color-mix(in srgb,var(--accent) 40%,var(--border));background:var(--surface);}
.poe-prompt,.quiz-question{font-size:.96rem;margin-bottom:6px;}
.poe-prompt p,.quiz-question p{margin:.2em 0;}
.quiz-question{font-weight:600;}
.poe-options,.quiz-options{border:none;border-top:1px solid var(--border);padding:8px 0 4px;margin:8px 0;}
.poe-options legend,.quiz-options legend{font-weight:500;font-size:.82rem;color:var(--muted);padding-right:8px;}
.option-label{display:flex;gap:8px;align-items:flex-start;padding:4px 0;cursor:pointer;font-size:.92rem;}
.poe-actions,.quiz-actions{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:8px;}
.poe-reveal{margin-top:10px;padding:10px 12px;border-left:3px solid var(--ok);background:var(--surface-2);border-radius:0 6px 6px 0;font-size:.92rem;}
.poe-feedback,.quiz-feedback{font-weight:700;margin:0 0 4px;}
.quiz-card{background:var(--surface);border:1px solid var(--border);}
.quiz-explanation{margin-top:10px;padding:10px 12px;border-left:3px solid var(--accent);background:var(--surface-2);border-radius:0 6px 6px 0;font-size:.92rem;}
.quiz-card.correct{border-color:var(--ok);}
.quiz-card.incorrect{border-color:var(--accent-2);}

/* Buttons & section actions */
.btn{display:inline-flex;align-items:center;gap:5px;border:1px solid var(--accent);background:var(--accent);color:var(--accent-ink);padding:5px 12px;border-radius:6px;font-weight:600;font-size:.88rem;}
.btn:disabled{opacity:.48;cursor:not-allowed;}
.btn-secondary{background:var(--surface);color:var(--text);border-color:var(--border);font-weight:500;}
.btn-secondary:hover:not(:disabled){border-color:var(--accent);color:var(--accent);}
.btn-small{padding:3px 9px;font-size:.8rem;}
.section-actions{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:16px;padding-top:10px;}
.section-citations{font-size:.82rem;color:var(--muted);margin-top:10px;}

/* Drawers (<details>) */
.drawer{border-top:1px solid var(--border);border-bottom:1px solid var(--border);padding:8px 0;margin:10px auto;}
.drawer > summary{cursor:pointer;font-weight:600;font-size:.92rem;color:var(--text);list-style:none;display:flex;align-items:center;gap:8px;padding:4px 0;}
.drawer > summary::-webkit-details-marker{display:none;}
.drawer > summary::before{content:"▸";color:var(--muted);transition:transform .15s;display:inline-block;font-size:.85rem;}
.drawer[open] > summary::before{transform:rotate(90deg);}
.mastered-quiz{max-width:var(--prose-w);}
.mastered-quiz > summary{font-weight:500;color:var(--muted);font-size:.86rem;}
.figure-drawer{padding:10px 0;}

/* Interactive Lab (sandbox) */
.sandbox{display:flex;flex-direction:column;gap:24px;padding-top:26px;border-top:2px solid var(--border);scroll-margin-top:64px;}
.sandbox-section h3{margin:0 0 10px;font-family:var(--font-serif);font-size:1.25rem;}
.simulations-panel,.analogies-panel{width:100%;max-width:var(--wide-w);margin-inline:auto;}
.sim-card{margin:14px 0;padding:14px 16px;border:1px solid var(--border);border-radius:var(--radius);background:var(--surface);}
.sim-head{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;}
.sim-head h4{margin:0;font-family:var(--font-serif);font-size:1.05rem;}
.sim-desc{font-size:.9rem;color:var(--muted);margin:4px 0;}
.sim-desc p{margin:.2em 0;}
.sim-formula{margin:4px 0 8px;font-size:.92rem;}
.sim-stage{position:relative;min-height:240px;margin-top:8px;background:var(--bg);border:1px solid var(--border);border-radius:6px;padding:8px;}
.sim-stage canvas{width:100%;height:240px;display:block;}
.sim-svg{width:100%;overflow-x:auto;-webkit-overflow-scrolling:touch;}
.sim-svg svg{display:block;margin:0 auto;max-width:none;height:auto;}
.dag-node{cursor:pointer;}
.dag-node rect{fill:var(--surface);stroke:var(--accent);stroke-width:1.4;}
.dag-node text{fill:var(--text);font-size:11px;font-family:var(--font-sans);}
.dag-node.selected rect,.dag-node:focus rect{fill:var(--sky);stroke:var(--accent-2);stroke-width:2;}
.dag-edge{stroke:var(--muted);stroke-width:1.4;}
.matrix-wrap{max-width:520px;margin:8px auto;}
.matrix-grid{display:grid;gap:4px;}
.matrix-cell{border:1px solid var(--border);border-radius:4px;padding:8px 4px;text-align:center;font-size:.76rem;min-width:0;line-height:1.2;font-variant-numeric:tabular-nums;}
.matrix-cell-empty{background:transparent;border-style:dashed;color:var(--muted);}
.matrix-row-hdr,.matrix-col-hdr{font-size:.74rem;color:var(--muted);display:flex;align-items:center;justify-content:center;padding:2px 4px;text-align:center;font-weight:600;}
.matrix-grid-mask .matrix-cell{padding:4px 2px;min-height:26px;font-size:.72rem;}
.matrix-legend{font-size:.78rem;color:var(--muted);text-align:center;margin:8px auto 0;max-width:520px;}

/* Analogy cards + mobile stacked mapping pairs */
.analogy-card{margin:14px 0;padding:16px;border:1px solid var(--border);border-radius:var(--radius);background:var(--surface);scroll-margin-top:64px;}
.analogy-head{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;}
.analogy-head h4{margin:0;font-family:var(--font-serif);font-size:1.06rem;}
.analogy-domains{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0;}
.analogy-summary{margin:6px 0 10px;font-size:.94rem;}
.mapping-wrap{overflow-x:auto;}
.mapping-table{width:100%;border-collapse:collapse;background:var(--bg);border-radius:6px;font-size:.88rem;}
.mapping-table th,.mapping-table td{border:1px solid var(--border);padding:7px 9px;text-align:left;vertical-align:top;}
.mapping-table thead th{background:var(--surface-2);font-weight:600;}
@media (max-width:640px){
  .mapping-table,.mapping-table thead,.mapping-table tbody,.mapping-table tr,.mapping-table td{display:block;width:100%;}
  .mapping-table thead{display:none;}
  .mapping-table tr{border:1px solid var(--border);border-radius:6px;background:var(--bg);padding:8px 10px;margin-bottom:8px;}
  .mapping-table td{border:none;padding:3px 0;}
  .mapping-table td::before{content:attr(data-label);display:block;font-size:.72rem;font-weight:600;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);}
}
.disanalogies,.escape-hatch{margin-top:10px;padding:10px 12px;border-radius:6px;background:var(--bg);border:1px solid var(--border);font-size:.9rem;}
.disanalogies h5,.escape-hatch h5{margin:0 0 4px;font-size:.86rem;font-weight:600;}
.disanalogies ul{margin:0;padding-left:18px;}
.escape-hatch{border-left:3px solid var(--accent-2);}
.transfer-note{font-size:.86rem;color:var(--muted);margin:8px 0 4px;}
.analogy-feedback{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:10px;}
.analogy-feedback button[aria-pressed="true"]{background:var(--accent);color:var(--accent-ink);border-color:var(--accent);}

/* Isomorphism radar, Glossary, References */
.radar-twins{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px;margin:10px 0;}
.twin-card{padding:10px 12px;border:1px solid var(--border);border-radius:6px;background:var(--surface);}
.twin-card h4{margin:0 0 4px;font-size:.95rem;}
.twin-example{font-weight:500;font-size:.88rem;margin:0 0 3px;}
.twin-structure{font-size:.84rem;color:var(--muted);margin:0;}
.transfer-label{display:block;font-weight:400;font-size:.92rem;margin:10px 0 6px;color:var(--text);}
.transfer-input{width:100%;border:1px solid var(--border);border-radius:6px;padding:8px 10px;background:var(--surface);resize:vertical;}
.radar-actions{display:flex;gap:10px;align-items:center;margin-top:8px;flex-wrap:wrap;}
.glossary-list{list-style:none;margin:8px 0 0;padding:0;display:flex;flex-direction:column;gap:8px;}
.glossary-row{display:flex;flex-wrap:wrap;gap:8px;align-items:baseline;border-bottom:1px solid var(--border);padding-bottom:6px;font-size:.9rem;}
.glossary-item{border:1px solid var(--border);background:var(--surface);border-radius:6px;padding:2px 8px;font-weight:700;font-family:var(--font-mono);font-size:.84rem;color:var(--accent);}
.glossary-symbol{white-space:nowrap;}
.glossary-meaning{flex:1 1 200px;min-width:0;}
.glossary-dim{color:var(--muted);font-size:.78rem;}
.refs-list{list-style:none;margin:8px 0 0;padding:0;font-size:.86rem;color:var(--muted);}
.ref-item{margin:6px 0;padding-left:0;}
.ref-item strong{color:var(--text);}

/* Popover */
.term-popover{position:fixed;z-index:60;width:min(320px,calc(100vw - 24px));background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:12px 14px;box-shadow:var(--shadow);}
.popover-close{position:absolute;top:4px;right:6px;border:none;background:transparent;font-size:1.15rem;color:var(--muted);}
.popover-symbol{font-weight:700;font-family:var(--font-mono);margin:0 18px 4px 0;font-size:.92rem;color:var(--accent);}
.popover-meaning{margin:0 0 4px;font-size:.88rem;}
.popover-dimension{margin:0 0 8px;font-size:.78rem;color:var(--muted);}
.popover-actions{display:flex;gap:8px;align-items:center;}
.term-link{cursor:pointer;border-bottom:1px dotted var(--accent);text-decoration:none;}
.node-highlight{outline:2px solid var(--accent-2);outline-offset:4px;border-radius:var(--radius);}
.artifact-footer{padding:0 18px 32px;color:var(--muted);font-size:.8rem;}

@media (max-width:860px){
  .figure-grid{grid-template-columns:1fr;}
  .term-defs{grid-template-columns:minmax(54px,max-content) 1fr;gap:4px 8px;}
}
@media (max-width:480px){
  .topbar-main,main,.stepper{padding-left:14px;padding-right:14px;}
  .topbar-main{padding-top:16px;padding-bottom:10px;}
  .stepper-label{font-size:.66rem;}
}
@media (prefers-reduced-motion: reduce){
  html{scroll-behavior:auto;}
  *,*::before,*::after{animation-duration:.001ms !important;animation-iteration-count:1 !important;transition-duration:.001ms !important;}
}
@media print{
  :root,body{--bg:#fff;--surface:#fff;--surface-2:#fff;--text:#000;--muted:#333;--border:#999;background:#fff !important;color:#000 !important;}
  .no-print,.read-progress,.stepper,.topbar,.section-actions,.analogy-feedback,.radar-actions,.table-controls{display:none !important;}
  body{font-size:11pt;}
  .ladder-panel,.ladder-panel[hidden]{display:block !important;}
  .figure-panel[data-poe-gated="true"] .figure-reveal-body{filter:none !important;max-height:none !important;opacity:1 !important;}
  .figure-grid{grid-template-columns:1fr;}
  details.drawer > *:not(summary){display:block !important;}
  input[type="range"]{display:none !important;}
}
"""


_APP_JS = r"""
(function(){
"use strict";
var PROTOCOL = "papers.v1";
var TIERS = ["eli12","first_principles","practitioner","critic"];
var MODEL = {};
try {
  var node = document.getElementById("papers-model");
  if (node) { MODEL = JSON.parse(node.textContent || "{}"); }
} catch (err) { MODEL = {}; }
var BP = (MODEL && MODEL.blueprint) || {};
var THEME_REFRESHERS = [];
var LAST_POPOVER_TERM = null;
var ACTIVE_SCROLL_SECTION = "";
var SCROLL_SYNC_TIMER = null;

function byId(list, key, value) {
  list = list || [];
  for (var i = 0; i < list.length; i++) {
    if (list[i] && String(list[i][key]) === String(value)) { return list[i]; }
  }
  return null;
}
function post(type, payload) {
  try {
    if (window.parent && window.parent !== window) {
      window.parent.postMessage({protocol: PROTOCOL, type: type, payload: payload || {}}, "*");
    }
  } catch (err) {}
}
function currentTier() {
  var attr = document.body.getAttribute("data-tier") || "";
  return TIERS.indexOf(attr) >= 0 ? attr : "first_principles";
}
function setTier(tier, fromUser) {
  tier = String(tier || "").toLowerCase();
  if (tier === "frontier_critic" || tier === "critic_frontier") { tier = "critic"; }
  if (tier === "eli_12" || tier === "eli-12" || tier === "eli12") { tier = "eli12"; }
  if (TIERS.indexOf(tier) < 0) { tier = "first_principles"; }
  document.body.setAttribute("data-tier", tier);
  var buttons = document.querySelectorAll("[data-tier-btn]");
  for (var i = 0; i < buttons.length; i++) {
    var b = buttons[i];
    var active = b.getAttribute("data-tier") === tier;
    b.setAttribute("aria-selected", active ? "true" : "false");
    b.setAttribute("tabindex", active ? "0" : "-1");
  }
  var sel = document.getElementById("embedded-tier-select");
  if (sel && sel.value !== tier) { sel.value = tier; }
  var panels = document.querySelectorAll("[data-tier-panel]");
  for (var j = 0; j < panels.length; j++) {
    var p = panels[j];
    var show = p.getAttribute("data-tier-panel") === tier;
    if (show) { p.removeAttribute("hidden"); } else { p.setAttribute("hidden", ""); }
  }
  var sections = document.querySelectorAll(".paper-section[data-tier-focus]");
  for (var k = 0; k < sections.length; k++) {
    var match = sections[k].getAttribute("data-tier-focus") === tier;
    sections[k].classList.toggle("is-tier-match", match);
  }
  if (fromUser) { post("TIER_CHANGE", {depthTier: tier, tier: tier}); }
}
function effectiveTheme() {
  var explicit = document.documentElement.getAttribute("data-theme");
  if (explicit === "dark" || explicit === "light") { return explicit; }
  try {
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  } catch (err) { return "light"; }
}
function setTheme(theme) {
  theme = String(theme || "").toLowerCase();
  if (theme === "dark" || theme === "light") {
    document.documentElement.setAttribute("data-theme", theme);
  } else if (theme === "auto" || theme === "") {
    document.documentElement.removeAttribute("data-theme");
  }
  for (var i = 0; i < THEME_REFRESHERS.length; i++) {
    try { THEME_REFRESHERS[i](); } catch (err) {}
  }
}
function clearHighlights() {
  var all = document.querySelectorAll(".node-highlight");
  for (var i = 0; i < all.length; i++) { all[i].classList.remove("node-highlight"); }
}
function highlightNode(nodeId) {
  if (!nodeId) { return; }
  clearHighlights();
  var candidates = document.querySelectorAll("[data-node-id]");
  var first = null;
  for (var i = 0; i < candidates.length; i++) {
    if (String(candidates[i].getAttribute("data-node-id")) === String(nodeId)) {
      candidates[i].classList.add("node-highlight");
      if (!first) { first = candidates[i]; }
    }
  }
  if (!first) {
    var terms = document.querySelectorAll("[data-term]");
    for (var j = 0; j < terms.length; j++) {
      if (String(terms[j].getAttribute("data-term")) === String(nodeId)) {
        terms[j].classList.add("term-active");
        if (!first) { first = terms[j]; }
      }
    }
  }
  if (first && first.scrollIntoView) {
    try { first.scrollIntoView({block: "center", behavior: "smooth"}); } catch (err) {}
  }
}
function applySavedState(saved) {
  if (!saved || typeof saved !== "object") { return; }
  if (typeof saved.insightDraft === "string") {
    var input = document.getElementById("transfer-insight");
    if (input) { input.value = saved.insightDraft; }
  }
  if (saved.poeAnswers && typeof saved.poeAnswers === "object") {
    Object.keys(saved.poeAnswers).forEach(function(gateId) {
      var ans = saved.poeAnswers[gateId];
      var gateEl = document.querySelector('.poe-gate[data-gate-id="' + String(gateId).replace(/"/g, '\\"') + '"]');
      if (!gateEl) { return; }
      if (ans && ans.skipped) { unlockPoeFigure(gateEl); return; }
      if (ans && typeof ans.optionIndex === "number") {
        var radio = gateEl.querySelector('[data-poe-option][value="' + String(ans.optionIndex) + '"]');
        if (radio) { radio.checked = true; }
        var conf = gateEl.querySelector("[data-poe-confidence]");
        if (conf && ans.confidence) { conf.value = String(ans.confidence); }
        var btn = gateEl.querySelector("[data-poe-reveal]");
        if (btn) { btn.removeAttribute("disabled"); btn.click(); }
      }
    });
  }
  if (saved.quizAnswers && typeof saved.quizAnswers === "object") {
    Object.keys(saved.quizAnswers).forEach(function(qid) {
      var ans = saved.quizAnswers[qid];
      var card = document.querySelector('.quiz-card[data-quiz-id="' + String(qid).replace(/"/g, '\\"') + '"]');
      if (!card || !ans || typeof ans.optionIndex !== "number") { return; }
      var radio = card.querySelector('[data-quiz-option][value="' + String(ans.optionIndex) + '"]');
      if (radio) { radio.checked = true; }
      var btn = card.querySelector("[data-quiz-check]");
      if (btn) { btn.removeAttribute("disabled"); btn.click(); }
    });
  }
}
window.addEventListener("message", function(ev) {
  if (!ev || ev.source !== window.parent) { return; }
  var data = ev.data;
  if (typeof data === "string") {
    try { data = JSON.parse(data); } catch (err) { return; }
  }
  if (!data || typeof data !== "object") { return; }
  if (data.protocol !== PROTOCOL) { return; }
  var type = data.type;
  var payload = (data.payload && typeof data.payload === "object") ? data.payload : data;
  if (type === "INIT_STATE") {
    if (typeof payload.embedded === "boolean") {
      document.body.classList.toggle("is-embedded", payload.embedded);
    }
    if (typeof payload.reducedMotion === "boolean") {
      document.body.classList.toggle("reduced-motion", payload.reducedMotion);
    }
    if (payload.theme) { setTheme(payload.theme); }
    if (payload.depthTier || payload.tier) { setTier(payload.depthTier || payload.tier, false); }
    if (payload.savedState) { applySavedState(payload.savedState); }
  } else if (type === "SET_ZOOM_TIER") {
    setTier(payload.depthTier || payload.tier || payload.depth_tier, false);
  } else if (type === "SET_THEME") {
    if (payload.theme !== undefined) { setTheme(payload.theme); }
  } else if (type === "INSIGHT_STATUS") {
    var status = document.getElementById("save-insight-status");
    if (status) {
      var msg = payload.message || (payload.ok ? "Insight saved." : "Could not save insight.");
      status.textContent = String(msg);
      status.setAttribute("data-status", payload.ok ? "ok" : "error");
    }
  } else if (type === "HIGHLIGHT_NODE") {
    highlightNode(payload.node_id || payload.nodeId || payload.id);
  }
});

function safeKatex(tex, displayMode) {
  if (window.katex && typeof window.katex.renderToString === "function") {
    return window.katex.renderToString(tex, {displayMode: !!displayMode, throwOnError: true, strict: "ignore"});
  }
  return null;
}
function renderMath() {
  var nodes = document.querySelectorAll(".math[data-math]");
  for (var i = 0; i < nodes.length; i++) {
    var el = nodes[i];
    var tex = el.getAttribute("data-math") || "";
    var display = el.getAttribute("data-display") === "true";
    try {
      var rendered = safeKatex(tex, display);
      if (rendered !== null) {
        el.innerHTML = rendered;
        el.classList.add("math-rendered");
      }
    } catch (err) {
      el.textContent = tex;
      el.classList.add("math-fallback");
    }
  }
  var eqs = document.querySelectorAll(".eq-render[data-latex]");
  for (var j = 0; j < eqs.length; j++) {
    var eq = eqs[j];
    var latex = eq.getAttribute("data-latex") || "";
    try {
      var out = safeKatex(latex, true);
      if (out !== null) { eq.innerHTML = out; }
    } catch (err2) {
      eq.textContent = latex;
      eq.classList.add("math-fallback");
    }
  }
}

function escapeRegExp(s) { return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }
function glossaryEntry(term) {
  var list = (BP && BP.glossary) || [];
  for (var i = 0; i < list.length; i++) {
    var g = list[i] || {};
    if (String(g.symbol) === String(term)) { return g; }
    if (String(g.name) === String(term)) { return g; }
  }
  return null;
}
function linkGlossaryTerms() {
  var list = (BP && BP.glossary) || [];
  var terms = [];
  for (var i = 0; i < list.length; i++) {
    var g = list[i] || {};
    var symbol = String(g.symbol || "");
    var name = String(g.name || "");
    if (symbol.length >= 2) { terms.push(symbol); }
    if (name.length >= 5 && name !== symbol) { terms.push(name); }
  }
  terms = terms.filter(function(t, idx, arr){ return arr.indexOf(t) === idx; });
  terms.sort(function(a, b){ return b.length - a.length; });
  if (!terms.length) { return; }
  var alt = terms.map(escapeRegExp).join("|");
  var rx;
  try {
    // Unicode letter/digit boundary so Greek symbols (α, β, ε, θ, σ, Δ) match cleanly.
    rx = new RegExp("(^|[^\\p{L}\\p{N}_])(" + alt + ")(?=[^\\p{L}\\p{N}_]|$)", "gu");
  } catch (err) {
    rx = new RegExp("(^|[^A-Za-z0-9_])(" + alt + ")(?=[^A-Za-z0-9_]|$)", "g");
  }
  var bodies = document.querySelectorAll(".section-body, .derivation-steps");
  for (var e = 0; e < bodies.length; e++) {
    var walker = document.createTreeWalker(bodies[e], NodeFilter.SHOW_TEXT, {
      acceptNode: function(node) {
        var parent = node.parentNode;
        if (!parent) { return NodeFilter.FILTER_REJECT; }
        var tag = (parent.nodeName || "").toLowerCase();
        if (tag === "code" || tag === "pre" || tag === "script" || tag === "style") { return NodeFilter.FILTER_REJECT; }
        if (parent.classList && (parent.classList.contains("math") || parent.classList.contains("term-link") || (parent.closest && parent.closest(".katex")))) { return NodeFilter.FILTER_REJECT; }
        return NodeFilter.FILTER_ACCEPT;
      }
    });
    var nodes = [];
    var current;
    while ((current = walker.nextNode())) {
      if (current.nodeValue && rx.test(current.nodeValue)) { nodes.push(current); }
      rx.lastIndex = 0;
    }
    for (var n = 0; n < nodes.length; n++) {
      var textNode = nodes[n];
      var text = textNode.nodeValue;
      var frag = document.createDocumentFragment();
      var last = 0;
      var m;
      rx.lastIndex = 0;
      while ((m = rx.exec(text)) !== null) {
        var prefix = m[1] || "";
        var matchTerm = m[2];
        var startIdx = m.index + prefix.length;
        if (startIdx > last) { frag.appendChild(document.createTextNode(text.slice(last, startIdx))); }
        var span = document.createElement("span");
        span.className = "term-link";
        span.setAttribute("data-term", matchTerm);
        span.setAttribute("tabindex", "0");
        span.setAttribute("role", "button");
        span.textContent = matchTerm;
        frag.appendChild(span);
        last = startIdx + matchTerm.length;
      }
      if (last < text.length) { frag.appendChild(document.createTextNode(text.slice(last))); }
      if (textNode.parentNode) { textNode.parentNode.replaceChild(frag, textNode); }
    }
  }
}
function showTermPopover(term, anchor) {
  var pop = document.getElementById("term-popover");
  if (!pop) { return; }
  var entry = glossaryEntry(term) || {symbol: term, name: "", meaning: "No definition is available for this term.", dimension: ""};
  var secEl = anchor && anchor.closest ? anchor.closest("[data-section-id]") : null;
  LAST_POPOVER_TERM = {
    term: String(term),
    title: String(entry.name || term),
    text: String(entry.meaning || ""),
    dimension: entry.dimension ? String(entry.dimension) : "",
    sectionId: secEl ? String(secEl.getAttribute("data-section-id") || "") : ""
  };
  var symEl = pop.querySelector("[data-popover-symbol]");
  var meanEl = pop.querySelector("[data-popover-meaning]");
  var dimEl = pop.querySelector("[data-popover-dimension]");
  if (symEl) {
    var symText = String(entry.symbol || term);
    var symName = String(entry.name || "");
    var suffix = symName && symName !== symText ? " — " + symName : "";
    var symRendered = null;
    if (/\\|[_^]\s*\{/.test(symText)) {
      try { symRendered = safeKatex(symText, false); } catch (errSym) { symRendered = null; }
    }
    if (symRendered !== null) {
      symEl.innerHTML = symRendered;
      if (suffix) {
        var symNameEl = document.createElement("span");
        symNameEl.className = "popover-name";
        symNameEl.textContent = suffix;
        symEl.appendChild(symNameEl);
      }
    } else {
      symEl.textContent = symText + suffix;
    }
  }
  if (meanEl) { meanEl.textContent = String(entry.meaning || ""); }
  if (dimEl) { dimEl.textContent = entry.dimension && entry.dimension !== "unspecified" ? "Dimension: " + String(entry.dimension) : ""; }
  var allTerms = document.querySelectorAll("[data-term]");
  for (var i = 0; i < allTerms.length; i++) {
    if (String(allTerms[i].getAttribute("data-term")) === String(term)) { allTerms[i].classList.add("term-active"); }
    else { allTerms[i].classList.remove("term-active"); }
  }
  pop.style.visibility = "hidden";
  pop.style.left = "12px";
  pop.style.top = "12px";
  pop.removeAttribute("hidden");
  // Measure actual rendered dimensions so popover flips cleanly above/below viewport edges.
  var popW = pop.offsetWidth || 280;
  var popH = pop.offsetHeight || 160;
  var rect = anchor && anchor.getBoundingClientRect ? anchor.getBoundingClientRect() : {left: 20, bottom: 80, top: 60, width: 0};
  var left = Math.max(12, Math.min(window.innerWidth - popW - 12, rect.left));
  var top = rect.bottom + 8;
  if (top + popH + 12 > window.innerHeight) {
    var above = rect.top - popH - 8;
    top = above >= 12 ? above : Math.max(12, window.innerHeight - popH - 12);
  }
  pop.style.left = Math.round(left) + "px";
  pop.style.top = Math.round(top) + "px";
  pop.style.visibility = "";
  // Note: NEVER emit EXPLAIN_SELECTION automatically here; only on explicit Ask AI button click!
}
function hideTermPopover() {
  var pop = document.getElementById("term-popover");
  if (pop) { pop.setAttribute("hidden", ""); }
  LAST_POPOVER_TERM = null;
  var allTerms = document.querySelectorAll(".term-active");
  for (var i = 0; i < allTerms.length; i++) { allTerms[i].classList.remove("term-active"); }
}
function initTermLinking() {
  document.addEventListener("click", function(ev) {
    var target = ev.target;
    if (!target || !target.closest) { return; }
    var askBtn = target.closest("[data-popover-ask-ai]");
    if (askBtn && LAST_POPOVER_TERM) {
      post("EXPLAIN_SELECTION", {
        term: LAST_POPOVER_TERM.term,
        title: LAST_POPOVER_TERM.title,
        text: LAST_POPOVER_TERM.text,
        sectionId: LAST_POPOVER_TERM.sectionId,
        dimension: LAST_POPOVER_TERM.dimension,
        source: "ask_ai_term"
      });
      hideTermPopover();
      return;
    }
    var closeBtn = target.closest("[data-close-popover]");
    if (closeBtn) { hideTermPopover(); return; }
    var termEl = target.closest("[data-term]");
    if (termEl) {
      ev.preventDefault();
      showTermPopover(termEl.getAttribute("data-term"), termEl);
      return;
    }
    var pop = document.getElementById("term-popover");
    if (pop && !pop.hasAttribute("hidden") && !pop.contains(target)) { hideTermPopover(); }
  });
  document.addEventListener("mouseover", function(ev) {
    var target = ev.target;
    var termEl = target && target.closest ? target.closest("[data-term]") : null;
    if (!termEl) { return; }
    var term = termEl.getAttribute("data-term");
    var all = document.querySelectorAll("[data-term]");
    for (var i = 0; i < all.length; i++) {
      if (String(all[i].getAttribute("data-term")) === String(term)) { all[i].classList.add("term-hover"); }
    }
  });
  document.addEventListener("mouseout", function(ev) {
    var target = ev.target;
    var termEl = target && target.closest ? target.closest("[data-term]") : null;
    if (!termEl) { return; }
    var all = document.querySelectorAll(".term-hover");
    for (var i = 0; i < all.length; i++) { all[i].classList.remove("term-hover"); }
  });
  document.addEventListener("keydown", function(ev) {
    if (ev.key === "Escape") { hideTermPopover(); return; }
    var target = ev.target;
    if (!target || !target.hasAttribute) { return; }
    if ((ev.key === "Enter" || ev.key === " ") && target.hasAttribute("data-term")) {
      ev.preventDefault();
      showTermPopover(target.getAttribute("data-term"), target);
    }
  });
  window.addEventListener("scroll", function() {
    var pop = document.getElementById("term-popover");
    if (pop && !pop.hasAttribute("hidden")) { hideTermPopover(); }
  }, {passive: true});
}

function activateHotspot(hotspotId, figId) {
  var panel = figId ? document.querySelector('.figure-panel[data-figure-id="' + String(figId).replace(/"/g, '\\"') + '"]') : null;
  var scope = panel || document;
  var pins = scope.querySelectorAll(".hotspot[data-hotspot]");
  for (var j = 0; j < pins.length; j++) {
    pins[j].classList.toggle("active", String(pins[j].getAttribute("data-hotspot")) === String(hotspotId));
  }
  var chips = scope.querySelectorAll("[data-hotspot-target]");
  for (var k = 0; k < chips.length; k++) {
    chips[k].classList.toggle("active", String(chips[k].getAttribute("data-hotspot-target")) === String(hotspotId));
  }
  var descs = scope.querySelectorAll("[data-hotspot-desc]");
  var descText = "";
  for (var d = 0; d < descs.length; d++) {
    var match = String(descs[d].getAttribute("data-hotspot-desc")) === String(hotspotId);
    if (match) {
      descs[d].removeAttribute("hidden");
      descText = String(descs[d].textContent || "").trim();
    } else {
      descs[d].setAttribute("hidden", "");
    }
  }
  var secEl = panel && panel.closest ? panel.closest("[data-section-id]") : null;
  var labelText = "";
  for (var c = 0; c < chips.length; c++) {
    if (String(chips[c].getAttribute("data-hotspot-target")) === String(hotspotId)) {
      labelText = String(chips[c].textContent || "").trim();
      break;
    }
  }
  if (descText) {
    post("EXPLAIN_SELECTION", {
      sectionId: secEl ? String(secEl.getAttribute("data-section-id") || "") : "figure",
      title: labelText || "Figure annotation",
      text: descText,
      source: "hotspot"
    });
  }
}
function initHotspots() {
  var pins = document.querySelectorAll(".hotspot[data-hotspot]");
  for (var i = 0; i < pins.length; i++) {
    (function(el) {
      el.addEventListener("click", function() {
        activateHotspot(el.getAttribute("data-hotspot"), el.getAttribute("data-figure-id"));
      });
    })(pins[i]);
  }
  var chips = document.querySelectorAll("[data-hotspot-target]");
  for (var j = 0; j < chips.length; j++) {
    (function(el) {
      el.addEventListener("click", function() {
        activateHotspot(el.getAttribute("data-hotspot-target"), el.getAttribute("data-figure-id"));
      });
    })(chips[j]);
  }
}

function initPanzoom() {
  var pans = document.querySelectorAll(".figure-pan");
  for (var i = 0; i < pans.length; i++) {
    (function(pan) {
      var stage = pan.querySelector("[data-pan-stage]") || pan;
      var panel = pan.closest(".figure-panel");
      if (!panel) { return; }
      var toggleBtn = panel.querySelector('[data-zoom="toggle"]');
      var state = {active: false, scale: 1, x: 0, y: 0, pz: null};

      function clampTransform(tx, ty, scale) {
        var vw = pan.clientWidth || 300;
        var vh = pan.clientHeight || 200;
        var sw = stage.offsetWidth || vw;
        var sh = stage.offsetHeight || vh;
        var scaledW = sw * scale;
        var scaledH = sh * scale;
        var x;
        var y;
        if (scaledW <= vw) {
          x = (vw - scaledW) / 2;
        } else {
          x = Math.max(vw - scaledW, Math.min(0, tx));
        }
        if (scaledH <= vh) {
          y = (vh - scaledH) / 2;
        } else {
          y = Math.max(vh - scaledH, Math.min(0, ty));
        }
        return {x: x, y: y};
      }
      function clampManual() {
        var clamped = clampTransform(state.x, state.y, state.scale);
        state.x = clamped.x;
        state.y = clamped.y;
        stage.style.transform = "translate(" + state.x + "px," + state.y + "px) scale(" + state.scale + ")";
      }
      function clampPanzoom() {
        var pz = state.pz;
        if (!pz || typeof pz.getTransform !== "function") { return; }
        var tr = pz.getTransform();
        if (!tr) { return; }
        var scale = Number(tr.scale);
        if (!isFinite(scale) || scale < 1) { scale = 1; }
        var tx = Number(tr.x);
        var ty = Number(tr.y);
        if (!isFinite(tx)) { tx = 0; }
        if (!isFinite(ty)) { ty = 0; }
        var clamped = clampTransform(tx, ty, scale);
        if (Math.abs(clamped.x - tx) > 0.01 || Math.abs(clamped.y - ty) > 0.01) {
          tr.x = clamped.x;
          tr.y = clamped.y;
          stage.style.transform = "translate(" + clamped.x + "px," + clamped.y + "px) scale(" + scale + ")";
        }
        state.scale = scale;
        state.x = clamped.x;
        state.y = clamped.y;
      }
      function enableZoom() {
        if (state.active) { return; }
        state.active = true;
        pan.setAttribute("data-zoom-active", "true");
        if (toggleBtn) { toggleBtn.setAttribute("aria-pressed", "true"); }
        if (window.panzoom && typeof window.panzoom === "function" && !state.pz) {
          try {
            state.pz = window.panzoom(stage, {
              maxZoom: 4,
              minZoom: 1,
              bounds: false,
              zoomDoubleClickSpeed: 1,
              beforeWheel: function() { return !state.active; },
              filterKey: function() { return true; }
            });
            state.pz.on("pan", clampPanzoom);
            state.pz.on("zoom", clampPanzoom);
            state.pz.on("transform", clampPanzoom);
          } catch (err) { state.pz = null; }
        }
      }
      function resetAndDisable() {
        if (state.pz) {
          try {
            state.pz.zoomAbs(0, 0, 1);
            state.pz.moveTo(0, 0);
            state.pz.dispose();
          } catch (err) {}
          state.pz = null;
        }
        state.scale = 1; state.x = 0; state.y = 0;
        stage.style.transform = "translate(0px,0px) scale(1)";
        state.active = false;
        pan.setAttribute("data-zoom-active", "false");
        if (toggleBtn) { toggleBtn.setAttribute("aria-pressed", "false"); }
      }
      var buttons = panel.querySelectorAll("[data-zoom]");
      for (var b = 0; b < buttons.length; b++) {
        (function(btn) {
          btn.addEventListener("click", function() {
            var action = btn.getAttribute("data-zoom");
            if (action === "toggle") {
              if (state.active) { resetAndDisable(); }
              else { enableZoom(); }
              return;
            }
            if (action === "reset") { resetAndDisable(); return; }
            if (action === "in") { enableZoom(); }
            if (!state.active) { return; }
            var cx = (pan.clientWidth || 300) / 2;
            var cy = (pan.clientHeight || 200) / 2;
            if (state.pz && typeof state.pz.getTransform === "function" && typeof state.pz.zoomTo === "function") {
              try {
                var tr = state.pz.getTransform();
                var curScale = tr && tr.scale ? tr.scale : 1;
                var targetScale = action === "in" ? Math.min(4, curScale * 1.35) : Math.max(1, curScale / 1.35);
                if (targetScale <= 1.02) {
                  state.pz.zoomAbs(0, 0, 1);
                  state.pz.moveTo(0, 0);
                } else {
                  state.pz.zoomTo(cx, cy, targetScale / curScale);
                }
                return;
              } catch (err) {}
            }
            state.scale = action === "in" ? Math.min(4, state.scale * 1.35) : Math.max(1, state.scale / 1.35);
            if (state.scale <= 1.02) { resetAndDisable(); return; }
            clampManual();
          });
        })(buttons[b]);
      }
    })(pans[i]);
  }
}

function paletteColor(name, fallback) {
  try {
    var val = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return val || fallback;
  } catch (err) { return fallback; }
}
function extractPoints(bespoke) {
  var raw = (bespoke && bespoke.points) || [];
  var pts = [];
  if (raw.length) {
    for (var i = 0; i < raw.length; i++) {
      var p = raw[i];
      if (p && typeof p.x === "number" && typeof p.y === "number") { pts.push({x: p.x, y: p.y}); }
    }
  }
  return pts;
}

/* Safe named math kernels (zero eval / new Function!) */
function softmaxMax(scores) {
  var m = -Infinity;
  for (var i = 0; i < scores.length; i++) { if (scores[i] > m) { m = scores[i]; } }
  var sum = 0;
  var exps = [];
  for (var j = 0; j < scores.length; j++) {
    var e = Math.exp(scores[j] - m);
    exps.push(e);
    sum += e;
  }
  var maxP = 0;
  for (var k = 0; k < exps.length; k++) {
    var p = exps[k] / sum;
    if (p > maxP) { maxP = p; }
  }
  return Math.max(0, Math.min(1, maxP));
}
function computeKernelSeries(sim, values) {
  var kernel = String((sim && sim.kernel) || "linear").toLowerCase();
  var params = (sim && sim.params) || [];
  if (kernel === "softmax_scaling") {
    var dSelected = Number(values.d_k !== undefined ? values.d_k : 64);
    if (!isFinite(dSelected) || dSelected < 1) { dSelected = 64; }
    dSelected = Math.max(1, Math.min(512, dSelected));
    var baseZ = [-1.1, -0.4, 0.2, 0.65, 1.35, -0.75, 0.1, 0.9];
    var scaled = [];
    var unscaled = [];
    var labels = [];
    var dVals = [1, 2, 4, 8, 16, 24, 32, 48, 64, 96, 128];
    var dSelRounded = Math.round(dSelected * 100) / 100;
    if (dVals.indexOf(dSelRounded) < 0) { dVals.push(dSelRounded); }
    dVals.sort(function(a, b){ return a - b; });
    for (var i = 0; i < dVals.length; i++) {
      var dk = Math.max(1, dVals[i]);
      var rel = Math.sqrt(dk / dSelected);
      var sUn = baseZ.map(function(z){ return z * rel; });
      var sSc = baseZ.map(function(z){ return (z * rel) / Math.sqrt(dk); });
      labels.push(String(dk));
      scaled.push({x: dk, y: Math.round(softmaxMax(sSc) * 1000) / 1000});
      unscaled.push({x: dk, y: Math.round(softmaxMax(sUn) * 1000) / 1000});
    }
    return {
      labels: labels,
      yMax: 1.0,
      xTitle: (sim && sim.x_label) || "Key dimension d_k",
      yTitle: (sim && sim.y_label) || "Max softmax weight",
      datasets: [
        {label: "Scaled (QK^T / sqrt(d_k))", points: scaled, colorVar: "--accent", fallback: "#0b5e8f"},
        {label: "Unscaled (QK^T)", points: unscaled, colorVar: "--accent-2", fallback: "#b84b00"}
      ]
    };
  }
  if (kernel === "inverse_split") {
    var dModel = Number(values.d_model !== undefined ? values.d_model : 512);
    if (!isFinite(dModel) || dModel < 64) { dModel = 512; }
    var hSelected = Number(values.h !== undefined ? values.h : 8);
    if (!isFinite(hSelected) || hSelected < 1) { hSelected = 8; }
    hSelected = Math.max(1, Math.min(32, Math.round(hSelected)));
    var hMax = Math.max(2, hSelected);
    var pts = [];
    var lbls = [];
    for (var h = 1; h <= hMax; h++) {
      lbls.push(String(h));
      pts.push({x: h, y: Math.round((dModel / h) * 100) / 100});
    }
    return {
      labels: lbls,
      yMax: null,
      xTitle: (sim && sim.x_label) || "Number of heads (h)",
      yTitle: (sim && sim.y_label) || "Dimension per head (d_model / h)",
      datasets: [
        {label: "d_k = d_model / h", points: pts, colorVar: "--accent", fallback: "#0b5e8f"}
      ]
    };
  }
  if (kernel === "warmup_schedule") {
    var dm = Number(values.d_model !== undefined ? values.d_model : 512);
    var warmupRaw = values.warmup_steps !== undefined ? values.warmup_steps : (values.warmup !== undefined ? values.warmup : 4000);
    var warmup = Math.max(100, Number(warmupRaw));
    var invRootD = 1 / Math.sqrt(Math.max(1, dm));
    var invWarm = Math.pow(warmup, -1.5);
    var wPts = [];
    var wLabels = [];
    var maxStep = Math.max(20000, warmup * 4);
    var steps = 40;
    for (var s = 1; s <= steps; s++) {
      var step = Math.round((s / steps) * maxStep);
      var lr = invRootD * Math.min(1 / Math.sqrt(step), step * invWarm);
      var wLabel = (step / 1000).toFixed(1) + "k";
      if (wLabels.length && wLabels[wLabels.length - 1] === wLabel) { wLabel = String(step); }
      wLabels.push(wLabel);
      wPts.push({x: step, y: Math.round(lr * 1000000) / 1000000});
    }
    return {
      labels: wLabels,
      yMax: null,
      xTitle: (sim && sim.x_label) || "Training step",
      yTitle: (sim && sim.y_label) || "Learning rate",
      datasets: [
        {label: "LR schedule", points: wPts, colorVar: "--accent", fallback: "#0b5e8f"}
      ]
    };
  }
  // Explicit linear scaling reading ALL params cleanly.
  var basePts = extractPoints(sim);
  if (!basePts.length) { basePts = [{x: 0, y: 0}, {x: 1, y: 1}]; }
  var gain = 1;
  var offset = 0;
  for (var idx = 0; idx < params.length; idx++) {
    var pr = params[idx] || {};
    var pid = String(pr.id || "");
    if (!pid || typeof values[pid] !== "number") { continue; }
    if (pid === "offset" || pid === "bias") { offset += values[pid]; }
    else if (pid === "gain" || pid === "slope" || pid === "residual_scale" || pid === "plain_slope" || pid === "coupling" || pid === "intervention") {
      gain *= values[pid];
    } else {
      var defVal = Number(pr.default);
      gain *= (isFinite(defVal) && Math.abs(defVal) > 1e-6) ? (values[pid] / defVal) : values[pid];
    }
  }
  var outPts = basePts.map(function(pt){ return {x: pt.x, y: Math.max(0, pt.y * gain + offset)}; });
  return {
    labels: outPts.map(function(pt){ return String(Math.round(pt.x * 100) / 100); }),
    yMax: null,
    xTitle: (sim && sim.x_label) || "",
    yTitle: (sim && sim.y_label) || "",
    datasets: [
      {label: "Illustrative curve", points: outPts, colorVar: "--accent", fallback: "#0b5e8f"}
    ]
  };
}
function drawFallbackMultiChart(canvas, spec, kind) {
  if (!canvas || !canvas.getContext) { return; }
  var dpr = window.devicePixelRatio || 1;
  var W = Math.max(240, canvas.clientWidth || 360);
  var H = Math.max(180, canvas.clientHeight || 240);
  canvas.width = Math.floor(W * dpr);
  canvas.height = Math.floor(H * dpr);
  var ctx = canvas.getContext("2d");
  if (!ctx) { return; }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, W, H);
  var pad = {l: 48, r: 16, t: 16, b: 36};
  var plotW = W - pad.l - pad.r;
  var plotH = H - pad.t - pad.b;
  var maxY = spec.yMax || 0.0001;
  var dsList = spec.datasets || [];
  if (!spec.yMax) {
    for (var d = 0; d < dsList.length; d++) {
      var pts = dsList[d].points || [];
      for (var i = 0; i < pts.length; i++) { if (pts[i].y > maxY) { maxY = pts[i].y; } }
    }
  }
  var border = paletteColor("--border", "#ccc");
  var muted = paletteColor("--muted", "#555");
  ctx.strokeStyle = border;
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(pad.l, pad.t);
  ctx.lineTo(pad.l, pad.t + plotH);
  ctx.lineTo(pad.l + plotW, pad.t + plotH);
  ctx.stroke();
  ctx.fillStyle = muted;
  ctx.font = "11px sans-serif";
  if (spec.xTitle) { ctx.textAlign = "center"; ctx.fillText(spec.xTitle, pad.l + plotW / 2, H - 8); }
  if (spec.yTitle) { ctx.save(); ctx.translate(12, pad.t + plotH / 2); ctx.rotate(-Math.PI / 2); ctx.textAlign = "center"; ctx.fillText(spec.yTitle, 0, 0); ctx.restore(); }
  for (var s = 0; s < dsList.length; s++) {
    var ds = dsList[s];
    var color = paletteColor(ds.colorVar, ds.fallback);
    var pArr = ds.points || [];
    ctx.strokeStyle = color; ctx.fillStyle = color; ctx.lineWidth = 2;
    ctx.beginPath();
    for (var k = 0; k < pArr.length; k++) {
      var x = pad.l + (pArr.length > 1 ? k / (pArr.length - 1) : 0.5) * plotW;
      var y = pad.t + plotH - (Math.max(0, pArr[k].y) / maxY) * plotH;
      if (kind === "bar") {
        var bw = Math.max(4, plotW / pArr.length * 0.55);
        ctx.fillRect(x - bw / 2, y, bw, pad.t + plotH - y);
      } else if (kind === "scatter") {
        ctx.beginPath(); ctx.arc(x, y, 4, 0, Math.PI * 2); ctx.fill();
      } else {
        if (k === 0) { ctx.moveTo(x, y); } else { ctx.lineTo(x, y); }
      }
    }
    if (kind !== "bar" && kind !== "scatter") { ctx.stroke(); }
  }
}
function makeChart(canvas, kind, spec) {
  if (!window.Chart || !canvas) { return null; }
  try {
    var ctx = canvas.getContext("2d");
    if (!ctx) { return null; }
    var type = kind === "bar" ? "bar" : (kind === "scatter" ? "scatter" : "line");
    var dsList = spec.datasets || [];
    var datasets = dsList.map(function(ds) {
      var color = paletteColor(ds.colorVar, ds.fallback);
      if (type === "scatter") {
        return {label: ds.label, data: ds.points.map(function(p){ return {x: p.x, y: p.y}; }), backgroundColor: color, borderColor: color, pointRadius: 4};
      }
      return {
        label: ds.label,
        data: ds.points.map(function(p){ return p.y; }),
        backgroundColor: type === "bar" ? color : color + "22",
        borderColor: color,
        borderWidth: 2,
        tension: 0.2,
        fill: dsList.length === 1 && type === "line",
        pointRadius: type === "bar" ? 0 : 2
      };
    });
    var muted = paletteColor("--muted", "#59564f");
    var border = paletteColor("--border", "#e2ddd3");
    var yScale = {
      beginAtZero: true,
      ticks: {maxTicksLimit: 5, color: muted},
      grid: {color: border},
      title: {display: !!spec.yTitle, text: spec.yTitle || "", color: muted}
    };
    if (spec.yMax) { yScale.max = spec.yMax; }
    return new window.Chart(ctx, {
      type: type,
      data: type === "scatter" ? {datasets: datasets} : {labels: spec.labels, datasets: datasets},
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        plugins: {legend: {display: dsList.length > 1, labels: {color: muted, boxWidth: 12}}},
        scales: {
          x: {ticks: {maxTicksLimit: 6, color: muted}, grid: {color: border}, title: {display: !!spec.xTitle, text: spec.xTitle || "", color: muted}},
          y: yScale
        }
      }
    });
  } catch (err) { return null; }
}
function updateChartOrFallback(chart, canvas, spec, kind) {
  if (chart) {
    try {
      var muted = paletteColor("--muted", "#59564f");
      var border = paletteColor("--border", "#e2ddd3");
      var dsList = spec.datasets || [];
      if (kind !== "scatter") { chart.data.labels = spec.labels; }
      for (var i = 0; i < dsList.length && i < chart.data.datasets.length; i++) {
        var color = paletteColor(dsList[i].colorVar, dsList[i].fallback);
        chart.data.datasets[i].borderColor = color;
        chart.data.datasets[i].backgroundColor = kind === "bar" || kind === "scatter" ? color : color + "22";
        chart.data.datasets[i].data = kind === "scatter"
          ? dsList[i].points.map(function(p){ return {x: p.x, y: p.y}; })
          : dsList[i].points.map(function(p){ return p.y; });
      }
      if (chart.options && chart.options.scales) {
        chart.options.scales.x.ticks.color = muted;
        chart.options.scales.x.grid.color = border;
        chart.options.scales.x.title.color = muted;
        chart.options.scales.y.ticks.color = muted;
        chart.options.scales.y.grid.color = border;
        chart.options.scales.y.title.color = muted;
      }
      if (chart.options && chart.options.plugins && chart.options.plugins.legend && chart.options.plugins.legend.labels) {
        chart.options.plugins.legend.labels.color = muted;
      }
      chart.update("none");
      return;
    } catch (err) {}
  }
  drawFallbackMultiChart(canvas, spec, kind);
}
function initBespoke() {
  var panels = document.querySelectorAll("[data-bespoke-for]");
  for (var i = 0; i < panels.length; i++) {
    (function(panel) {
      var fid = panel.getAttribute("data-bespoke-for");
      var overlay = byId(BP.figure_overlays || [], "figure_id", fid);
      var bespoke = (overlay && overlay.bespoke) || {};
      var kind = bespoke.kind || "line";
      var params = bespoke.params || [];
      var canvas = panel.querySelector("[data-figure-canvas]");
      var values = {};
      for (var p = 0; p < params.length; p++) { values[params[p].id] = Number(params[p].default); }
      function currentSpec() { return computeKernelSeries(bespoke, values); }
      var chart = makeChart(canvas, kind, currentSpec());
      if (!chart) { drawFallbackMultiChart(canvas, currentSpec(), kind); }
      function refresh() { updateChartOrFallback(chart, canvas, currentSpec(), kind); }
      THEME_REFRESHERS.push(refresh);
      var inputs = panel.querySelectorAll("[data-bespoke-param]");
      for (var q = 0; q < inputs.length; q++) {
        (function(input) {
          var parts = String(input.getAttribute("data-bespoke-param") || "").split(":");
          var paramId = parts[1];
          input.addEventListener("input", function() {
            values[paramId] = Number(input.value);
            refresh();
          });
        })(inputs[q]);
      }
    })(panels[i]);
  }
}

function ensureSVG(container, width, height) {
  if (!container) { return null; }
  var svg = container.querySelector("svg");
  if (!svg) {
    svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("role", "img");
    container.appendChild(svg);
  }
  svg.setAttribute("viewBox", "0 0 " + width + " " + height);
  // Render at intrinsic pixel size so mobile scrolls instead of shrinking text below readability.
  svg.setAttribute("width", String(width));
  svg.setAttribute("height", String(height));
  while (svg.firstChild) { svg.removeChild(svg.firstChild); }
  return svg;
}
function wrapLabel(label, maxChars) {
  var text = String(label || "");
  if (text.length <= maxChars) { return [text]; }
  var words = text.split(/\s+/);
  var line1 = "";
  var line2 = "";
  for (var i = 0; i < words.length; i++) {
    if (!line1 || (line1.length + 1 + words[i].length <= maxChars)) {
      line1 = line1 ? line1 + " " + words[i] : words[i];
    } else if (!line2 || (line2.length + 1 + words[i].length <= maxChars)) {
      line2 = line2 ? line2 + " " + words[i] : words[i];
    } else {
      line2 = line2.slice(0, Math.max(0, maxChars - 1)) + "…";
      break;
    }
  }
  return line2 ? [line1, line2] : [line1];
}
function renderDag(container, sim, values) {
  var safeSimId = String((sim && sim.id) || "dag").replace(/[^A-Za-z0-9_-]/g, "_");
  var arrowId = "dag-arrow-" + safeSimId;
  var nodes = (sim.points || []).map(function(p, i){ return {id: String(p.id || ("n" + i)), label: String(p.label || p.id || ("Node " + (i + 1)))}; });
  var edges = (sim.edges || []).map(function(e){ return {from: String(e.from || e.src || ""), to: String(e.to || e.dst || "")}; }).filter(function(e){ return e.from && e.to; });
  if (!edges.length && nodes.length > 1) {
    for (var z = 0; z < nodes.length - 1; z++) { edges.push({from: nodes[z].id, to: nodes[z + 1].id}); }
  }
  var nodeW = 196, nodeH = 44;
  var positions = {};
  var laidOut = false;
  if (window.dagre && nodes.length) {
    try {
      var g = new window.dagre.graphlib.Graph();
      g.setGraph({rankdir: "TB", nodesep: 24, ranksep: 44, marginx: 24, marginy: 24});
      g.setDefaultEdgeLabel(function(){ return {}; });
      for (var n = 0; n < nodes.length; n++) {
        g.setNode(nodes[n].id, {width: nodeW, height: nodeH, label: nodes[n].label});
      }
      for (var e = 0; e < edges.length; e++) { g.setEdge(edges[e].from, edges[e].to, {}); }
      window.dagre.layout(g);
      for (var m = 0; m < nodes.length; m++) {
        var pos = g.node(nodes[m].id);
        if (pos) { positions[nodes[m].id] = {x: pos.x, y: pos.y}; }
      }
      laidOut = Object.keys(positions).length === nodes.length;
    } catch (err) { laidOut = false; }
  }
  if (!laidOut) {
    for (var q = 0; q < nodes.length; q++) {
      positions[nodes[q].id] = {x: nodeW / 2 + 24, y: nodeH / 2 + 24 + q * (nodeH + 34)};
    }
  }
  // Compute tight bounding box across all node rects so no node is clipped.
  var minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  Object.keys(positions).forEach(function(id) {
    var p = positions[id];
    minX = Math.min(minX, p.x - nodeW / 2);
    maxX = Math.max(maxX, p.x + nodeW / 2);
    minY = Math.min(minY, p.y - nodeH / 2);
    maxY = Math.max(maxY, p.y + nodeH / 2);
  });
  if (!isFinite(minX)) { minX = 0; minY = 0; maxX = 320; maxY = 160; }
  var pad = 20;
  var shiftX = pad - minX;
  var shiftY = pad - minY;
  var W = Math.max(260, Math.ceil(maxX - minX + pad * 2));
  var H = Math.max(120, Math.ceil(maxY - minY + pad * 2));
  var svg = ensureSVG(container, W, H);
  if (!svg) { return; }
  svg.setAttribute("aria-label", sim.title || "Mechanism map");
  var mutedColor = paletteColor("--muted", "#59564f");
  var defs = document.createElementNS("http://www.w3.org/2000/svg", "defs");
  var marker = document.createElementNS("http://www.w3.org/2000/svg", "marker");
  marker.setAttribute("id", arrowId);
  marker.setAttribute("viewBox", "0 0 10 10");
  marker.setAttribute("refX", "9");
  marker.setAttribute("refY", "5");
  marker.setAttribute("markerWidth", "7");
  marker.setAttribute("markerHeight", "7");
  marker.setAttribute("orient", "auto-start-reverse");
  var arrow = document.createElementNS("http://www.w3.org/2000/svg", "path");
  arrow.setAttribute("d", "M 0 0 L 10 5 L 0 10 z");
  arrow.setAttribute("fill", mutedColor);
  marker.appendChild(arrow);
  defs.appendChild(marker);
  svg.appendChild(defs);
  var coupling = 1;
  if (values && typeof values.intervention === "number") { coupling = values.intervention; }
  for (var ed = 0; ed < edges.length; ed++) {
    var a = positions[edges[ed].from], b = positions[edges[ed].to];
    if (!a || !b) { continue; }
    var line = document.createElementNS("http://www.w3.org/2000/svg", "line");
    line.setAttribute("x1", a.x + shiftX); line.setAttribute("y1", a.y + shiftY + nodeH / 2);
    line.setAttribute("x2", b.x + shiftX); line.setAttribute("y2", b.y + shiftY - nodeH / 2);
    line.setAttribute("class", "dag-edge");
    line.setAttribute("stroke", mutedColor);
    line.setAttribute("marker-end", "url(#" + arrowId + ")");
    line.setAttribute("stroke-dasharray", coupling < 0.5 ? "5 4" : "0");
    line.setAttribute("opacity", coupling < 0.25 ? "0.25" : "0.9");
    svg.appendChild(line);
  }
  for (var k = 0; k < nodes.length; k++) {
    var nd = nodes[k];
    var p = positions[nd.id];
    if (!p) { continue; }
    var px = p.x + shiftX;
    var py = p.y + shiftY;
    var grp = document.createElementNS("http://www.w3.org/2000/svg", "g");
    grp.setAttribute("class", "dag-node");
    grp.setAttribute("tabindex", "0");
    grp.setAttribute("role", "button");
    grp.setAttribute("aria-label", nd.label);
    grp.setAttribute("data-node-id", nd.id);
    var rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
    rect.setAttribute("x", px - nodeW / 2); rect.setAttribute("y", py - nodeH / 2);
    rect.setAttribute("width", String(nodeW)); rect.setAttribute("height", String(nodeH)); rect.setAttribute("rx", "6");
    grp.appendChild(rect);
    var lines = wrapLabel(nd.label, 24);
    var text = document.createElementNS("http://www.w3.org/2000/svg", "text");
    text.setAttribute("x", px);
    text.setAttribute("y", lines.length === 2 ? py - 3 : py + 4);
    text.setAttribute("text-anchor", "middle");
    for (var li = 0; li < lines.length; li++) {
      var ts = document.createElementNS("http://www.w3.org/2000/svg", "tspan");
      ts.setAttribute("x", px);
      if (li > 0) { ts.setAttribute("dy", "13"); }
      ts.textContent = lines[li];
      text.appendChild(ts);
    }
    grp.appendChild(text);
    grp.addEventListener("click", function() {
      var all = svg.querySelectorAll(".dag-node");
      for (var x = 0; x < all.length; x++) { all[x].classList.remove("selected"); }
      this.classList.add("selected");
      var nodeLabel = this.getAttribute("aria-label") || "Mechanism node";
      post("EXPLAIN_SELECTION", {
        sectionId: String(sim.id || "sim_dag"),
        title: nodeLabel,
        text: String(sim.description || "Concept in the mechanism and prerequisite map."),
        source: "dag_node"
      });
    });
    grp.addEventListener("keydown", function(ev) {
      if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); this.dispatchEvent(new MouseEvent("click")); }
    });
    svg.appendChild(grp);
  }
}
function simMatrixParam(sim) {
  var params = (sim && sim.params) || [];
  for (var i = 0; i < params.length; i++) {
    var p = params[i] || {};
    var id = String(p.id || "");
    if (id && id !== "coupling") { return p; }
  }
  return null;
}
function isCausalMaskSim(sim) {
  var hay = String((sim && sim.title) || "") + " " + String((sim && (sim.expression || sim.formula)) || "");
  return /causal|mask/i.test(hay) && !!simMatrixParam(sim);
}
function matrixSrgbLinear(v) {
  var c = Math.max(0, Math.min(255, Number(v) || 0)) / 255;
  return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
}
function matrixLuminance(rgb) {
  return 0.2126 * matrixSrgbLinear(rgb[0]) + 0.7152 * matrixSrgbLinear(rgb[1]) + 0.0722 * matrixSrgbLinear(rgb[2]);
}
function matrixContrastRatio(a, b) {
  var la = matrixLuminance(a), lb = matrixLuminance(b);
  var hi = Math.max(la, lb), lo = Math.min(la, lb);
  return (hi + 0.05) / (lo + 0.05);
}
function matrixBlend(bg, fg, alpha) {
  return [
    bg[0] + (fg[0] - bg[0]) * alpha,
    bg[1] + (fg[1] - bg[1]) * alpha,
    bg[2] + (fg[2] - bg[2]) * alpha
  ];
}
function matrixInkFor(rgb) {
  var brandDark = [11, 25, 34];
  var white = [255, 255, 255];
  var black = [0, 0, 0];
  if (matrixContrastRatio(rgb, brandDark) >= 4.5) { return "#0b1922"; }
  if (matrixContrastRatio(rgb, white) >= 4.5) { return "#ffffff"; }
  return matrixContrastRatio(rgb, black) >= matrixContrastRatio(rgb, white) ? "#000000" : "#ffffff";
}
function matrixCellStyle(dark, intensity, negative) {
  var surface = dark ? [28, 31, 36] : [255, 255, 255];
  var accent = negative
    ? (dark ? [230, 159, 0] : [184, 75, 0])
    : (dark ? [86, 180, 233] : [11, 94, 143]);
  var alpha = negative ? 0.14 : (0.14 + Math.max(0, Math.min(1, Number(intensity) || 0)) * 0.72);
  var blended = matrixBlend(surface, accent, alpha);
  var rgb = [Math.round(blended[0]), Math.round(blended[1]), Math.round(blended[2])];
  return {
    background: "rgb(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + ")",
    color: matrixInkFor(rgb)
  };
}
function renderCausalMask(container, sim, values, param) {
  container.removeAttribute("hidden");
  while (container.firstChild) { container.removeChild(container.firstChild); }
  var wrap = document.createElement("div");
  wrap.className = "matrix-wrap";
  var grid = document.createElement("div");
  grid.className = "matrix-grid matrix-grid-mask";
  var rawVal = values && values[param.id] !== undefined ? Number(values[param.id]) : Number(param.default || 6);
  var n = Math.max(2, Math.min(12, Math.round(isFinite(rawVal) ? rawVal : 6)));
  grid.style.gridTemplateColumns = "auto repeat(" + n + ", minmax(0, 1fr))";
  grid.setAttribute("role", "img");
  grid.setAttribute("aria-label", "Causal mask for sequence length " + n);
  var dark = effectiveTheme() === "dark";
  var corner = document.createElement("div");
  corner.className = "matrix-col-hdr";
  corner.textContent = "i\\j";
  grid.appendChild(corner);
  for (var ch = 0; ch < n; ch++) {
    var colHdr = document.createElement("div");
    colHdr.className = "matrix-col-hdr";
    colHdr.textContent = "k" + (ch + 1);
    grid.appendChild(colHdr);
  }
  for (var r = 0; r < n; r++) {
    var rowHdr = document.createElement("div");
    rowHdr.className = "matrix-row-hdr";
    rowHdr.textContent = "q" + (r + 1);
    grid.appendChild(rowHdr);
    for (var c = 0; c < n; c++) {
      var allowed = c <= r;
      var cell = document.createElement("div");
      cell.className = "matrix-cell " + (allowed ? "mask-allowed" : "mask-blocked");
      cell.textContent = allowed ? "0" : "−∞";
      cell.title = "query " + (r + 1) + ", key " + (c + 1) + (allowed ? " — allowed (0)" : " — masked (−∞)");
      if (allowed) {
        var maskIntensity = Math.max(0, Math.min(1, 1 - (r - c) / Math.max(1, n)));
        var allowedStyle = matrixCellStyle(dark, maskIntensity, false);
        cell.style.background = allowedStyle.background;
        cell.style.color = allowedStyle.color;
      } else {
        var blockedStyle = matrixCellStyle(dark, 0, true);
        cell.style.background = blockedStyle.background;
        cell.style.color = blockedStyle.color;
      }
      grid.appendChild(cell);
    }
  }
  wrap.appendChild(grid);
  var legend = document.createElement("p");
  legend.className = "matrix-legend";
  legend.textContent = "Rows are query positions i; columns are key positions j. Upper triangle is masked to −∞ before softmax.";
  wrap.appendChild(legend);
  container.appendChild(wrap);
}
function renderMatrix(container, sim, values) {
  container.removeAttribute("hidden");
  var maskParam = simMatrixParam(sim);
  if (maskParam && isCausalMaskSim(sim)) {
    renderCausalMask(container, sim, values, maskParam);
    return;
  }
  while (container.firstChild) { container.removeChild(container.firstChild); }
  var coupling = 1;
  if (values && typeof values.coupling === "number") { coupling = values.coupling; }
  var pts = sim.points || [];
  var maxRow = 0, maxCol = 0;
  var lookup = {};
  var rowLabels = {};
  var colLabels = {};
  for (var q = 0; q < pts.length; q++) {
    var p = pts[q] || {};
    var ri = Number(p.row);
    var ci = Number(p.col);
    if (!isFinite(ri)) { ri = 0; }
    if (!isFinite(ci)) { ci = q; }
    ri = Math.max(0, Math.min(11, Math.round(ri)));
    ci = Math.max(0, Math.min(11, Math.round(ci)));
    maxRow = Math.max(maxRow, ri);
    maxCol = Math.max(maxCol, ci);
    lookup[ri + ":" + ci] = p;
    if (p.row_label) { rowLabels[ri] = String(p.row_label); }
    if (p.col_label) { colLabels[ci] = String(p.col_label); }
    if (p.label) {
      var m = String(p.label).match(/^(.+?)\s+to\s+(.+)$/i);
      if (m) {
        if (!rowLabels[ri]) { rowLabels[ri] = m[1]; }
        if (!colLabels[ci]) { colLabels[ci] = m[2]; }
      }
    }
  }
  var nRows = maxRow + 1;
  var nCols = maxCol + 1;
  var dark = effectiveTheme() === "dark";
  var wrap = document.createElement("div");
  wrap.className = "matrix-wrap";
  var grid = document.createElement("div");
  grid.className = "matrix-grid";
  grid.style.gridTemplateColumns = "minmax(58px,auto) repeat(" + nCols + ", minmax(0, 1fr))";
  grid.setAttribute("role", "img");
  grid.setAttribute("aria-label", String(sim.title || "Interaction matrix"));
  var corner = document.createElement("div");
  corner.className = "matrix-col-hdr";
  corner.textContent = "";
  grid.appendChild(corner);
  for (var ch = 0; ch < nCols; ch++) {
    var colHdr = document.createElement("div");
    colHdr.className = "matrix-col-hdr";
    colHdr.textContent = colLabels[ch] || ("C" + (ch + 1));
    grid.appendChild(colHdr);
  }
  for (var r = 0; r < nRows; r++) {
    var rowHdr = document.createElement("div");
    rowHdr.className = "matrix-row-hdr";
    rowHdr.textContent = rowLabels[r] || ("R" + (r + 1));
    grid.appendChild(rowHdr);
    for (var c = 0; c < nCols; c++) {
      var cellData = lookup[r + ":" + c];
      var cell = document.createElement("div");
      if (!cellData) {
        cell.className = "matrix-cell matrix-cell-empty";
        cell.textContent = "—";
      } else {
        var val = Math.max(0, Math.min(1.5, Number(cellData.value || 0) * coupling));
        var norm = Math.min(1, val / 1.2);
        cell.className = "matrix-cell";
        cell.textContent = String(Math.round(val * 100) / 100);
        cell.title = String(cellData.label || ("row " + (r + 1) + ", column " + (c + 1))) + ": " + cell.textContent;
        var cellStyle = matrixCellStyle(dark, norm, false);
        cell.style.background = cellStyle.background;
        cell.style.color = cellStyle.color;
      }
      grid.appendChild(cell);
    }
  }
  wrap.appendChild(grid);
  container.appendChild(wrap);
}
function simParamKey(simId, rawParam) {
  var text = String(rawParam || "");
  var prefix = String(simId || "") + ":";
  if (text.indexOf(prefix) === 0) { return text.slice(prefix.length); }
  var lastColon = text.lastIndexOf(":");
  return lastColon >= 0 ? text.slice(lastColon + 1) : text;
}
function initSimulations() {
  var cards = document.querySelectorAll(".sim-card");
  for (var i = 0; i < cards.length; i++) {
    (function(card) {
      var simId = card.getAttribute("data-sim-id");
      var kind = card.getAttribute("data-sim-kind") || "slider_plot";
      var sim = byId(BP.simulations || [], "id", simId) || {};
      var inputs = card.querySelectorAll(".sim-slider");
      var values = {};
      for (var p = 0; p < inputs.length; p++) {
        var key = simParamKey(simId, inputs[p].getAttribute("data-sim-param"));
        values[key] = Number(inputs[p].value);
        var outEl = card.querySelector('[data-sim-output="' + String(simId).replace(/"/g, '\\"') + ":" + String(key).replace(/"/g, '\\"') + '"]');
        if (outEl) { outEl.textContent = String(Math.round(Number(inputs[p].value) * 100) / 100); }
      }
      var canvas = card.querySelector("[data-sim-canvas]");
      var svgBox = card.querySelector("[data-sim-svg]");
      var chart = null;
      if (kind === "slider_plot") {
        if (svgBox) { svgBox.setAttribute("hidden", ""); }
        if (canvas) { canvas.removeAttribute("hidden"); }
        var initSpec = computeKernelSeries(sim, values);
        chart = makeChart(canvas, "line", initSpec);
        if (!chart) { drawFallbackMultiChart(canvas, initSpec, "line"); }
      } else {
        if (canvas) { canvas.setAttribute("hidden", ""); }
        if (svgBox) { svgBox.removeAttribute("hidden"); }
        if (kind === "dag") { renderDag(svgBox, sim, values); }
        else { renderMatrix(svgBox, sim, values); }
      }
      function refresh() {
        if (kind === "slider_plot") {
          updateChartOrFallback(chart, canvas, computeKernelSeries(sim, values), "line");
        } else if (kind === "dag") {
          renderDag(svgBox, sim, values);
        } else {
          renderMatrix(svgBox, sim, values);
        }
      }
      THEME_REFRESHERS.push(refresh);
      for (var q = 0; q < inputs.length; q++) {
        (function(input) {
          var key = simParamKey(simId, input.getAttribute("data-sim-param"));
          input.addEventListener("input", function() {
            values[key] = Number(input.value);
            var outEl = card.querySelector('[data-sim-output="' + String(simId).replace(/"/g, '\\"') + ":" + String(key).replace(/"/g, '\\"') + '"]');
            if (outEl) { outEl.textContent = String(Math.round(Number(input.value) * 100) / 100); }
            refresh();
          });
        })(inputs[q]);
      }
    })(cards[i]);
  }
}

function initMicroExperiments() {
  var cards = document.querySelectorAll(".micro-card[data-experiment-id]");
  for (var i = 0; i < cards.length; i++) {
    (function(card) {
      var slider = card.querySelector(".micro-slider");
      if (!slider) { return; }
      var expId = card.getAttribute("data-experiment-id");
      var presetBtn = card.querySelector(".micro-preset");
      var output = card.querySelector("[data-micro-output]");
      var status = card.querySelector("[data-micro-status]");
      var meterFill = card.querySelector(".micro-meter-fill");
      var meterBase = card.querySelector(".micro-meter-baseline");
      var paramLabel = String(slider.getAttribute("data-micro-param") || "Mechanism strength");
      var minV = Number(slider.min || 0);
      var maxV = Number(slider.max || 1);
      var stepV = Number(slider.step || 0.05);
      var integerStep = isFinite(stepV) && stepV >= 1 && Math.abs(stepV - Math.round(stepV)) < 1e-9;
      var emitTimer = null;
      var targetKey = slider.getAttribute("data-micro-target") || "";
      var targetInput = null;
      if (targetKey) {
        var simInputs = document.querySelectorAll(".sim-slider[data-sim-param]");
        for (var s = 0; s < simInputs.length; s++) {
          if (simInputs[s].getAttribute("data-sim-param") === targetKey) { targetInput = simInputs[s]; break; }
        }
      }
      function clampValue(val) {
        var num = Number(val);
        if (!isFinite(num)) { num = minV; }
        return Math.max(minV, Math.min(maxV, num));
      }
      function syncTarget(num) {
        if (!targetInput) { return; }
        var clamped = clampValue(num);
        if (Number(targetInput.value) !== clamped) {
          targetInput.value = String(clamped);
          try {
            targetInput.dispatchEvent(new Event("input", {bubbles: true}));
          } catch (err) {
            var ev;
            try {
              ev = document.createEvent("Event");
              ev.initEvent("input", true, true);
              targetInput.dispatchEvent(ev);
            } catch (err2) {}
          }
        }
      }
      function formatValue(val) {
        var num = Number(val);
        if (!isFinite(num)) { num = 0; }
        return integerStep ? String(Math.round(num)) : (Math.round(num * 100) / 100).toFixed(2);
      }
      function percentFor(val) {
        if (!(maxV > minV)) { return 0; }
        return Math.max(0, Math.min(100, ((Number(val) - minV) / (maxV - minV)) * 100));
      }
      function renderDisplay(val) {
        var num = Number(val);
        if (!isFinite(num)) { num = minV; }
        if (output) { output.textContent = paramLabel + ": " + formatValue(num); }
        if (meterFill) { meterFill.style.width = percentFor(num).toFixed(1) + "%"; }
      }
      if (meterBase) { meterBase.style.left = percentFor(slider ? Number(slider.value) : minV).toFixed(1) + "%"; }
      renderDisplay(slider ? Number(slider.value) : minV);
      function emit(num, isPreset) {
        if (emitTimer) { clearTimeout(emitTimer); emitTimer = null; }
        post("MICRO_EXP_RESULT", {
          experiment_id: expId,
          preset: !!isPreset,
          value: num,
          observation: paramLabel + " = " + formatValue(num),
          tier: currentTier()
        });
      }
      function scheduleEmit(num, isPreset) {
        if (emitTimer) { clearTimeout(emitTimer); }
        emitTimer = setTimeout(function(){ emit(num, isPreset); }, 250);
      }
      function applyLocal(val, isPreset) {
        var num = clampValue(val);
        if (slider && Number(slider.value) !== num) { slider.value = String(num); }
        syncTarget(num);
        renderDisplay(num);
        if (status) {
          status.textContent = isPreset ? "Preset applied. Compare with default." : "";
        }
      }
      slider.addEventListener("input", function() { applyLocal(Number(slider.value), false); });
      // Emit MICRO_EXP_RESULT ONLY on change/pointer release (debounced, never per tick!).
      slider.addEventListener("change", function() { scheduleEmit(Number(slider.value), false); });
      slider.addEventListener("pointerup", function() { scheduleEmit(Number(slider.value), false); });
      if (presetBtn) {
        presetBtn.addEventListener("click", function() {
          var firstVal = null;
          var presetAttr = presetBtn.getAttribute("data-preset-value");
          if (presetAttr !== null && presetAttr !== "") {
            firstVal = Number(presetAttr);
          } else {
            var preset = {};
            try { preset = JSON.parse(presetBtn.getAttribute("data-preset") || "{}"); } catch (err) { preset = {}; }
            for (var k in preset) {
              if (Object.prototype.hasOwnProperty.call(preset, k) && typeof preset[k] === "number") { firstVal = preset[k]; break; }
            }
          }
          var val = clampValue(firstVal !== null && isFinite(firstVal) ? firstVal : minV);
          applyLocal(val, true);
          emit(val, true);
        });
      }
    })(cards[i]);
  }
}

function unlockPoeFigure(gateEl) {
  var fid = gateEl && gateEl.getAttribute("data-figure-id");
  if (!fid) { return; }
  var fig = document.querySelector('.figure-panel[data-figure-id="' + String(fid).replace(/"/g, '\\"') + '"]');
  if (fig) { fig.setAttribute("data-poe-gated", "false"); }
}
function initPoe() {
  var gates = document.querySelectorAll(".poe-gate[data-gate-id]");
  for (var i = 0; i < gates.length; i++) {
    (function(gateEl) {
      var gateId = gateEl.getAttribute("data-gate-id");
      var gate = byId(BP.poe_gates || [], "id", gateId) || {};
      var button = gateEl.querySelector("[data-poe-reveal]");
      var skipBtn = gateEl.querySelector("[data-poe-skip]");
      var resetBtn = gateEl.querySelector("[data-poe-reset]");
      var revealBox = gateEl.querySelector("[data-poe-reveal-box]");
      var feedback = gateEl.querySelector("[data-poe-feedback]");
      var confSel = gateEl.querySelector("[data-poe-confidence]");
      var fieldset = gateEl.querySelector(".poe-options");
      var radios = gateEl.querySelectorAll("[data-poe-option]");
      function selectedOption() {
        for (var r = 0; r < radios.length; r++) { if (radios[r].checked) { return Number(radios[r].value); } }
        return null;
      }
      function refresh() {
        var ok = selectedOption() !== null && confSel && confSel.value;
        if (button) { if (ok) { button.removeAttribute("disabled"); } else { button.setAttribute("disabled", ""); } }
      }
      for (var r = 0; r < radios.length; r++) { radios[r].addEventListener("change", refresh); }
      if (confSel) { confSel.addEventListener("change", refresh); }
      if (button) {
        button.addEventListener("click", function() {
          var selected = selectedOption();
          var confidence = confSel ? confSel.value : "";
          if (selected === null || !confidence) { return; }
          var correct = selected === Number(gate.correct_index || 0);
          if (feedback) {
            feedback.textContent = correct
              ? "Your prediction matched the revealed result."
              : "Your prediction differed from the revealed result.";
          }
          if (revealBox) { revealBox.removeAttribute("hidden"); }
          if (resetBtn) { resetBtn.removeAttribute("hidden"); }
          if (skipBtn) { skipBtn.setAttribute("hidden", ""); }
          button.setAttribute("disabled", "");
          if (fieldset) { fieldset.disabled = true; }
          if (confSel) { confSel.disabled = true; }
          for (var k = 0; k < radios.length; k++) { radios[k].disabled = true; }
          unlockPoeFigure(gateEl);
          post("POE_ANSWER", {gate_id: gateId, option_index: selected, correct: correct, confidence: confidence});
        });
      }
      if (skipBtn) {
        skipBtn.addEventListener("click", function() {
          unlockPoeFigure(gateEl);
          skipBtn.setAttribute("hidden", "");
          if (resetBtn) { resetBtn.removeAttribute("hidden"); }
        });
      }
      if (resetBtn) {
        resetBtn.addEventListener("click", function() {
          for (var k = 0; k < radios.length; k++) { radios[k].checked = false; radios[k].disabled = false; }
          if (fieldset) { fieldset.disabled = false; }
          if (confSel) { confSel.value = ""; confSel.disabled = false; }
          if (revealBox) { revealBox.setAttribute("hidden", ""); }
          if (feedback) { feedback.textContent = ""; }
          if (skipBtn) { skipBtn.removeAttribute("hidden"); }
          resetBtn.setAttribute("hidden", "");
          refresh();
        });
      }
    })(gates[i]);
  }
}

function initQuiz() {
  var cards = document.querySelectorAll(".quiz-card[data-quiz-id]");
  for (var i = 0; i < cards.length; i++) {
    (function(card) {
      var quizId = card.getAttribute("data-quiz-id");
      var quiz = byId(BP.quiz || [], "id", quizId) || {};
      var radios = card.querySelectorAll("[data-quiz-option]");
      var certainty = card.querySelector("[data-quiz-certainty]");
      var button = card.querySelector("[data-quiz-check]");
      var resetBtn = card.querySelector("[data-quiz-reset]");
      var box = card.querySelector("[data-quiz-explanation-box]");
      var feedback = card.querySelector("[data-quiz-feedback]");
      function selectedOption() {
        for (var r = 0; r < radios.length; r++) { if (radios[r].checked) { return Number(radios[r].value); } }
        return null;
      }
      function refresh() {
        if (!button) { return; }
        if (selectedOption() !== null) { button.removeAttribute("disabled"); }
        else { button.setAttribute("disabled", ""); }
      }
      for (var r = 0; r < radios.length; r++) { radios[r].addEventListener("change", refresh); }
      if (button) {
        button.addEventListener("click", function() {
          var selected = selectedOption();
          if (selected === null) { return; }
          var confidence = certainty ? certainty.value : "guess";
          var correct = selected === Number(quiz.correct_index || 0);
          card.classList.remove("correct", "incorrect");
          card.classList.add(correct ? "correct" : "incorrect");
          if (feedback) { feedback.textContent = correct ? "Correct — here is why." : "Not quite — here is the explanation."; }
          if (box) { box.removeAttribute("hidden"); }
          if (resetBtn) { resetBtn.removeAttribute("hidden"); }
          button.setAttribute("disabled", "");
          for (var x = 0; x < radios.length; x++) { radios[x].disabled = true; }
          post("QUIZ_ANSWER", {
            concept_id: card.getAttribute("data-concept-id") || quiz.concept_id || "",
            correct: correct,
            confidence: confidence,
            option_index: selected
          });
        });
      }
      if (resetBtn) {
        resetBtn.addEventListener("click", function() {
          card.classList.remove("correct", "incorrect");
          for (var x = 0; x < radios.length; x++) { radios[x].checked = false; radios[x].disabled = false; }
          if (box) { box.setAttribute("hidden", ""); }
          if (feedback) { feedback.textContent = ""; }
          resetBtn.setAttribute("hidden", "");
          refresh();
        });
      }
    })(cards[i]);
  }
}

function initAnalogyFeedback() {
  var buttons = document.querySelectorAll(".analogy-feedback button[data-verdict]");
  for (var i = 0; i < buttons.length; i++) {
    (function(btn) {
      btn.addEventListener("click", function() {
        var row = btn.closest(".analogy-feedback");
        var card = btn.closest(".analogy-card");
        var aid = btn.getAttribute("data-analogy-id") || (card && card.getAttribute("data-analogy-id")) || "";
        var verdict = btn.getAttribute("data-verdict") || "clicked";
        var cardModel = byId(BP.analogy_cards || [], "analogy_id", aid) || {};
        if (row) {
          var siblings = row.querySelectorAll("button[data-verdict]");
          for (var s = 0; s < siblings.length; s++) { siblings[s].setAttribute("aria-pressed", siblings[s] === btn ? "true" : "false"); }
          var status = row.querySelector(".feedback-status");
          if (status) { status.textContent = verdict === "clicked" ? "Feedback saved." : "Noted — didn't land."; }
        }
        post("ANALOGY_FEEDBACK", {
          analogy_id: aid,
          verdict: verdict,
          schema_label: cardModel.schema_label || (card && card.getAttribute("data-schema-label")) || "",
          schema_summary: cardModel.schema_summary || "",
          source_domain: cardModel.source_domain || ""
        });
      });
    })(buttons[i]);
  }
}

function initActions() {
  var confusion = document.querySelectorAll(".confusion-btn");
  for (var i = 0; i < confusion.length; i++) {
    (function(btn) {
      btn.addEventListener("click", function() {
        if (btn.disabled) { return; }
        var sid = btn.getAttribute("data-section-id") || "";
        var status = document.querySelector('[data-action-status="' + String(sid).replace(/"/g, '\\"') + '"]');
        if (status) { status.textContent = "Marked for review."; }
        btn.textContent = "Flagged for review";
        btn.disabled = true;
        post("CONFUSION_SIGNAL", {section_id: sid, sectionId: sid, tier: currentTier()});
      });
    })(confusion[i]);
  }
  var explain = document.querySelectorAll(".explain-selection-btn");
  for (var j = 0; j < explain.length; j++) {
    (function(btn) {
      btn.addEventListener("click", function() {
        var sid = btn.getAttribute("data-section-id") || "";
        var selected = "";
        try { selected = String(window.getSelection ? window.getSelection().toString() : "").trim().slice(0, 600); } catch (err) { selected = ""; }
        var sec = document.querySelector('.paper-section[data-section-id="' + String(sid).replace(/"/g, '\\"') + '"]');
        var heading = sec ? sec.querySelector("h2") : null;
        var sectionTitle = heading ? String(heading.textContent || "").trim() : "Section";
        var status = document.querySelector('[data-action-status="' + String(sid).replace(/"/g, '\\"') + '"]');
        if (status) { status.textContent = selected ? "Selection sent." : "Section requested."; }
        post("EXPLAIN_SELECTION", {
          sectionId: sid,
          title: selected ? "Selected passage" : sectionTitle,
          text: selected || "Explain the key ideas and scope of this section.",
          source: "section_button"
        });
      });
    })(explain[j]);
  }
  var saveBtn = document.getElementById("save-insight-btn");
  if (saveBtn) {
    saveBtn.addEventListener("click", function() {
      var input = document.getElementById("transfer-insight");
      var status = document.getElementById("save-insight-status");
      var text = input ? String(input.value || "").trim() : "";
      if (!text) {
        if (status) { status.textContent = "Write an insight before saving."; status.setAttribute("data-status", "error"); }
        return;
      }
      if (status) { status.textContent = "Saving insight…"; status.setAttribute("data-status", "pending"); }
      post("SAVE_INSIGHT", {
        text: text.slice(0, 2000),
        schema_tag: saveBtn.getAttribute("data-schema-tag") || "",
        sectionId: "isomorphism-radar"
      });
    });
  }
}

function parsePlainNumber(text) {
  var t = String(text == null ? "" : text).replace(/\u00a0/g, " ").trim();
  if (!t) { return null; }
  if (/^[-–—]$/.test(t) || /^n\/?a$/i.test(t)) { return null; }
  if (!/^[-+]?(?:(?:\d{1,3}(?:,\d{3})+)|(?:\d+))(?:\.\d+)?%?$/.test(t)) { return null; }
  var num = Number(t.replace(/[,%]/g, ""));
  return isFinite(num) ? num : null;
}
function rowHasNumericToken(tr) {
  var cells = tr ? tr.querySelectorAll("th,td") : [];
  for (var i = 0; i < cells.length; i++) {
    var t = String(cells[i].textContent || "").replace(/\u00a0/g, " ").trim();
    if (!t) { continue; }
    if (parsePlainNumber(t) !== null) { return true; }
    if (/(^|\s)[-+]?\d+(?:[.,]\d+)*(?=\s|$|[%)\],])/.test(t)) { return true; }
  }
  return false;
}
function rowIsAllBold(tr) {
  if (!tr) { return false; }
  var cells = tr.querySelectorAll("th,td");
  if (!cells.length) { return false; }
  for (var i = 0; i < cells.length; i++) {
    if (!cells[i].querySelector("b,strong") && cells[i].nodeName.toLowerCase() !== "th") { return false; }
  }
  return true;
}
function tableOwnRows(root) {
  var out = [];
  var trs = root.querySelectorAll("tr");
  for (var i = 0; i < trs.length; i++) {
    var parentTable = trs[i].closest ? trs[i].closest("table") : root;
    if (parentTable === root) { out.push(trs[i]); }
  }
  return out;
}
function tableCellLabel(cell) {
  if (!cell) { return ""; }
  var clone = cell.cloneNode(true);
  var brs = clone.querySelectorAll("br");
  for (var i = 0; i < brs.length; i++) {
    var spacer = document.createTextNode(" ");
    if (brs[i].parentNode) { brs[i].parentNode.replaceChild(spacer, brs[i]); }
  }
  return String(clone.textContent || "").replace(/\s+/g, " ").trim();
}
function headerColumnLabels(table) {
  var headRows = table.tHead ? Array.prototype.slice.call(table.tHead.querySelectorAll("tr")) : [];
  var grid = [];
  var occupied = [];
  for (var r = 0; r < headRows.length; r++) {
    if (!grid[r]) { grid[r] = []; }
    if (!occupied[r]) { occupied[r] = []; }
    var col = 0;
    var cells = headRows[r].children;
    for (var c = 0; c < cells.length; c++) {
      while (occupied[r][col]) { col++; }
      var cell = cells[c];
      var rs = Math.max(1, parseInt(cell.getAttribute("rowspan") || "1", 10) || 1);
      var cs = Math.max(1, parseInt(cell.getAttribute("colspan") || "1", 10) || 1);
      var label = tableCellLabel(cell);
      for (var rr = 0; rr < rs; rr++) {
        if (!grid[r + rr]) { grid[r + rr] = []; }
        if (!occupied[r + rr]) { occupied[r + rr] = []; }
        for (var cc = 0; cc < cs; cc++) {
          grid[r + rr][col + cc] = label;
          if (rr > 0) { occupied[r + rr][col + cc] = true; }
        }
      }
      col += cs;
    }
  }
  var maxCols = 0;
  for (var g = 0; g < grid.length; g++) { if (grid[g].length > maxCols) { maxCols = grid[g].length; } }
  var labels = [];
  for (var k = 0; k < maxCols; k++) {
    var parts = [];
    for (var gr = 0; gr < grid.length; gr++) {
      var val = String((grid[gr] && grid[gr][k]) || "").trim();
      if (val && parts.indexOf(val) < 0) { parts.push(val); }
    }
    labels.push(parts.join(" / ") || ("Column " + (k + 1)));
  }
  return labels;
}
function rowCellAtColumn(row, idx) {
  if (!row) { return null; }
  var cells = row.children;
  var col = 0;
  for (var i = 0; i < cells.length; i++) {
    var cs = Math.max(1, parseInt(cells[i].getAttribute("colspan") || "1", 10) || 1);
    if (idx >= col && idx < col + cs) { return cells[i]; }
    col += cs;
  }
  return null;
}
function disableTableSort(sortSel, reason) {
  if (!sortSel) { return; }
  sortSel.disabled = true;
  sortSel.title = reason;
  var labelWrap = sortSel.closest ? sortSel.closest(".table-sort-label") : null;
  if (labelWrap) { labelWrap.classList.add("is-disabled"); }
}
function initTables() {
  var wraps = document.querySelectorAll(".paper-table-block");
  for (var w = 0; w < wraps.length; w++) {
    (function(wrap) {
      var table = wrap.querySelector("table");
      if (!table) { return; }
      var scrollWrap = wrap.querySelector(".table-scroll");
      var filter = wrap.querySelector(".table-filter");
      var sortSel = wrap.querySelector(".table-sort");
      var sortDirBtn = wrap.querySelector(".table-sort-dir");
      var hint = wrap.querySelector("[data-table-hint]");
      var hibAttr = wrap.getAttribute("data-higher-is-better");
      var hasDirection = hibAttr === "true" || hibAttr === "false";
      var higherIsBetter = hibAttr === "true";

      if (!table.tHead) {
        var allRows = tableOwnRows(table);
        var headerCount = 0;
        var remainingHeaderRows = 0;
        for (var j = 0; j < allRows.length && j < 4; j++) {
          var tr = allRows[j];
          var hasTh = !!tr.querySelector("th");
          var isHeader = false;
          if (j === 0) {
            isHeader = hasTh || rowIsAllBold(tr) || !rowHasNumericToken(tr);
          } else if (remainingHeaderRows > 0) {
            isHeader = true;
          } else if (hasTh && !rowHasNumericToken(tr) && allRows[0].querySelector("[rowspan],[colspan]")) {
            isHeader = true;
          }
          if (!isHeader) { break; }
          headerCount++;
          var maxSpan = 1;
          var spanCells = tr.querySelectorAll("th,td");
          for (var s = 0; s < spanCells.length; s++) {
            var rs = parseInt(spanCells[s].getAttribute("rowspan") || "1", 10);
            if (isFinite(rs) && rs > maxSpan) { maxSpan = rs; }
          }
          remainingHeaderRows = Math.max(remainingHeaderRows - 1, maxSpan - 1);
        }
        if (headerCount > 0) {
          var thead = document.createElement("thead");
          for (var hi = 0; hi < headerCount; hi++) { thead.appendChild(allRows[hi]); }
          table.insertBefore(thead, table.firstChild);
        }
      }

      var headerRows = table.tHead ? Array.prototype.slice.call(table.tHead.querySelectorAll("tr")) : [];
      var tbody = table.tBodies && table.tBodies.length ? table.tBodies[0] : table;
      var rows = [];
      var bodyTrs = table.querySelectorAll("tbody tr");
      for (var b = 0; b < bodyTrs.length; b++) {
        if ((bodyTrs[b].closest ? bodyTrs[b].closest("table") : table) === table) { rows.push(bodyTrs[b]); }
      }
      if (!rows.length) {
        var direct = tableOwnRows(table);
        for (var d = 0; d < direct.length; d++) {
          if (!table.tHead || !table.tHead.contains(direct[d])) { rows.push(direct[d]); }
        }
      }
      var originalRows = rows.slice();
      var tableHasSpans = !!table.querySelector("[rowspan],[colspan]");
      var dataHasRowspan = false;
      var dataHasSpans = false;
      for (var sp = 0; sp < rows.length; sp++) {
        if (rows[sp].querySelector("[rowspan]")) { dataHasRowspan = true; }
        if (rows[sp].querySelector("[rowspan],[colspan]")) { dataHasSpans = true; }
      }

      // Compute delta column only for flat tables with explicit baseline row; neutral color unless direction known.
      var baselineIdx = -1;
      for (var br = 0; br < rows.length; br++) {
        var firstCell = String((rows[br].children[0] && rows[br].children[0].textContent) || "").replace(/\s+/g, " ").trim();
        if (/^(base|baseline|control|vanilla|reference)$/i.test(firstCell) || /\bbaseline\b/i.test(firstCell)) {
          baselineIdx = br;
          break;
        }
      }
      if (!tableHasSpans && headerRows.length && baselineIdx >= 0 && rows.length > 1) {
        var refCells = rows[baselineIdx].children;
        var metricCol = -1;
        var baseVal = null;
        for (var c = 1; c < refCells.length; c++) {
          var val = parsePlainNumber(refCells[c].textContent);
          if (val === null) { continue; }
          var hasOther = false;
          for (var rr = 0; rr < rows.length; rr++) {
            if (rr === baselineIdx) { continue; }
            if (rows[rr].children[c] && parsePlainNumber(rows[rr].children[c].textContent) !== null) {
              hasOther = true;
              break;
            }
          }
          if (hasOther) { metricCol = c; baseVal = val; break; }
        }
        if (metricCol >= 0 && baseVal !== null) {
          for (var hr = 0; hr < headerRows.length; hr++) {
            var th = document.createElement("th");
            th.setAttribute("scope", "col");
            th.textContent = "Δ vs baseline";
            headerRows[hr].appendChild(th);
          }
          for (var q = 0; q < rows.length; q++) {
            var srcCell = rows[q].children[metricCol];
            var cellVal = srcCell ? parsePlainNumber(srcCell.textContent) : null;
            var td = document.createElement("td");
            if (cellVal === null) {
              td.textContent = "—";
            } else {
              var delta = cellVal - baseVal;
              var rounded = Math.round(delta * 1000) / 1000;
              td.textContent = (rounded > 0 ? "+" : "") + String(rounded);
              if (hasDirection && delta !== 0) {
                var good = higherIsBetter ? (delta > 0) : (delta < 0);
                td.style.color = paletteColor(good ? "--ok" : "--accent-2", good ? "#007a59" : "#b84b00");
              }
            }
            rows[q].appendChild(td);
          }
          if (hint) {
            hint.textContent = "Δ column is computed against the baseline row using the first numeric metric column.";
            hint.removeAttribute("hidden");
          }
        }
      }

      // Label cells for stacked mobile layout when data rows are flat and logical columns <= 4.
      var labels = headerColumnLabels(table);
      if (!dataHasSpans && labels.length > 1 && labels.length <= 4) {
        table.setAttribute("data-stackable", "true");
        for (var lr = 0; lr < rows.length; lr++) {
          var rCells = rows[lr].children;
          for (var lc = 0; lc < rCells.length && lc < labels.length; lc++) {
            rCells[lc].setAttribute("data-label", labels[lc]);
          }
        }
      }

      // Horizontal scroll edge cue on table-scroll container.
      if (scrollWrap) {
        function updateCue() {
          scrollWrap.classList.toggle("more-end", scrollWrap.scrollWidth - scrollWrap.clientWidth - scrollWrap.scrollLeft > 2);
        }
        updateCue();
        scrollWrap.addEventListener("scroll", updateCue, {passive: true});
        window.addEventListener("resize", updateCue, {passive: true});
      }

      if (filter) {
        filter.addEventListener("input", function() {
          var query = String(filter.value || "").toLowerCase();
          for (var r = 0; r < rows.length; r++) {
            var txt = String(rows[r].textContent || "").toLowerCase();
            rows[r].style.display = !query || txt.indexOf(query) >= 0 ? "" : "none";
          }
        });
      }

      if (sortSel) {
        if (dataHasRowspan || !headerRows.length || rows.length < 2) {
          disableTableSort(sortSel, dataHasRowspan ? "Sorting is unavailable for rows with grouped cells." : "Sorting requires labeled header rows and data rows.");
        } else {
          for (var h = 0; h < labels.length; h++) {
            var opt = document.createElement("option");
            opt.value = String(h);
            opt.textContent = labels[h];
            sortSel.appendChild(opt);
          }
          function applySort() {
            if (sortSel.value === "") {
              if (sortDirBtn) { sortDirBtn.setAttribute("hidden", ""); }
              rows = originalRows.slice();
              for (var r0 = 0; r0 < originalRows.length; r0++) { tbody.appendChild(originalRows[r0]); }
              return;
            }
            if (sortDirBtn) { sortDirBtn.removeAttribute("hidden"); }
            var idx = Number(sortSel.value);
            var dir = sortDirBtn && sortDirBtn.getAttribute("data-sort-dir") === "desc" ? -1 : 1;
            rows.sort(function(a, b) {
              var ac = rowCellAtColumn(a, idx);
              var bc = rowCellAtColumn(b, idx);
              var at = ac ? String(ac.textContent || "").trim() : "";
              var bt = bc ? String(bc.textContent || "").trim() : "";
              var an = parsePlainNumber(at);
              var bn = parsePlainNumber(bt);
              var cmp = (an !== null && bn !== null) ? (an - bn) : at.localeCompare(bt);
              return cmp * dir;
            });
            for (var r = 0; r < rows.length; r++) { tbody.appendChild(rows[r]); }
          }
          sortSel.addEventListener("change", applySort);
          if (sortDirBtn) {
            sortDirBtn.addEventListener("click", function() {
              var cur = sortDirBtn.getAttribute("data-sort-dir") === "desc" ? "asc" : "desc";
              sortDirBtn.setAttribute("data-sort-dir", cur);
              sortDirBtn.textContent = cur === "desc" ? "↓" : "↑";
              applySort();
            });
          }
        }
      }
    })(wraps[w]);
  }
}

function initTierControls() {
  var buttons = document.querySelectorAll("[data-tier-btn]");
  for (var i = 0; i < buttons.length; i++) {
    (function(btn) {
      btn.addEventListener("click", function() {
        setTier(btn.getAttribute("data-tier"), true);
      });
    })(buttons[i]);
  }
  var sel = document.getElementById("embedded-tier-select");
  if (sel) {
    sel.addEventListener("change", function() { setTier(sel.value, true); });
  }
  var tabs = document.querySelectorAll(".tier-tab");
  for (var j = 0; j < tabs.length; j++) {
    (function(tab) {
      tab.addEventListener("keydown", function(ev) {
        if (ev.key !== "ArrowRight" && ev.key !== "ArrowLeft") { return; }
        ev.preventDefault();
        var idx = TIERS.indexOf(currentTier());
        var delta = ev.key === "ArrowRight" ? 1 : -1;
        var next = TIERS[(idx + delta + TIERS.length) % TIERS.length];
        setTier(next, true);
        var nextTab = document.getElementById("tab-" + next);
        if (nextTab) { nextTab.focus(); }
      });
    })(tabs[j]);
  }
  function toggleTheme() {
    setTheme(effectiveTheme() === "dark" ? "light" : "dark");
  }
  var tBtn = document.getElementById("theme-toggle");
  var tBtnC = document.getElementById("theme-toggle-compact");
  if (tBtn) { tBtn.addEventListener("click", toggleTheme); }
  if (tBtnC) { tBtnC.addEventListener("click", toggleTheme); }
}

function initScrollWayfinding() {
  // Progress bar fallback for browsers without CSS scroll-driven animations.
  var progress = document.getElementById("read-progress");
  if (progress && !(window.CSS && CSS.supports && CSS.supports("animation-timeline", "scroll()"))) {
    window.addEventListener("scroll", function() {
      var scrollable = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
      var pct = Math.max(0, Math.min(1, window.scrollY / scrollable));
      progress.style.transform = "scaleX(" + pct.toFixed(4) + ")";
    }, {passive: true});
  }
  // Horizontal fade hints on stepper track.
  var track = document.querySelector(".stepper-track");
  if (track) {
    function updateTrackFades() {
      track.classList.toggle("more-start", track.scrollLeft > 4);
      track.classList.toggle("more-end", track.scrollWidth - track.clientWidth - track.scrollLeft > 4);
    }
    updateTrackFades();
    track.addEventListener("scroll", updateTrackFades, {passive: true});
    window.addEventListener("resize", updateTrackFades, {passive: true});
  }
  // IntersectionObserver active-section highlight + throttled SCROLL_SYNC.
  if (typeof window.IntersectionObserver !== "function") { return; }
  var sections = document.querySelectorAll(".paper-section[data-section-id], #sandbox");
  if (!sections.length) { return; }
  var stepLinks = document.querySelectorAll(".step-link");
  function markActive(sid) {
    for (var i = 0; i < stepLinks.length; i++) {
      var link = stepLinks[i];
      var match = sid === "sandbox"
        ? link.getAttribute("href") === "#sandbox"
        : link.getAttribute("data-step-section") === sid;
      if (match) {
        link.setAttribute("aria-current", "location");
        if (track && link.offsetLeft < track.scrollLeft) { track.scrollLeft = link.offsetLeft - 12; }
        else if (track && link.offsetLeft + link.offsetWidth > track.scrollLeft + track.clientWidth) {
          track.scrollLeft = link.offsetLeft + link.offsetWidth - track.clientWidth + 12;
        }
      } else {
        link.removeAttribute("aria-current");
      }
    }
  }
  var io = new IntersectionObserver(function(entries) {
    var best = null;
    for (var i = 0; i < entries.length; i++) {
      if (entries[i].isIntersecting) {
        if (!best || entries[i].intersectionRatio > best.intersectionRatio) { best = entries[i]; }
      }
    }
    if (!best) { return; }
    var target = best.target;
    var sid = target.getAttribute("data-section-id") || target.id || "";
    if (!sid || sid === ACTIVE_SCROLL_SECTION) { return; }
    ACTIVE_SCROLL_SECTION = sid;
    markActive(sid);
    if (SCROLL_SYNC_TIMER) { clearTimeout(SCROLL_SYNC_TIMER); }
    SCROLL_SYNC_TIMER = setTimeout(function() {
      var heading = target.querySelector("h2");
      post("SCROLL_SYNC", {
        sectionId: sid,
        section_id: sid,
        title: heading ? String(heading.textContent || "").trim() : sid,
        ratio: Math.round((best.intersectionRatio || 0) * 100) / 100
      });
    }, 300);
  }, {rootMargin: "-18% 0px -55% 0px", threshold: [0.05, 0.25, 0.5]});
  for (var s = 0; s < sections.length; s++) { io.observe(sections[s]); }
}

function boot() {
  try { renderMath(); } catch (err) {}
  try { initTermLinking(); } catch (err) {}
  try { linkGlossaryTerms(); } catch (err) {}
  try { initHotspots(); } catch (err) {}
  try { initPanzoom(); } catch (err) {}
  try { initBespoke(); } catch (err) {}
  try { initSimulations(); } catch (err) {}
  try { initMicroExperiments(); } catch (err) {}
  try { initPoe(); } catch (err) {}
  try { initQuiz(); } catch (err) {}
  try { initAnalogyFeedback(); } catch (err) {}
  try { initActions(); } catch (err) {}
  try { initTables(); } catch (err) {}
  try { initTierControls(); } catch (err) {}
  try { initScrollWayfinding(); } catch (err) {}
  setTier(currentTier(), false);
  var readyPayload = {
    title: String(MODEL.title || ""),
    sections: (MODEL.sections || []).map(function(s){ return {id: s.id, title: s.title}; }),
    tiers: MODEL.tiers || TIERS,
    paper_id: String(MODEL.paper_id || ""),
    explainer_id: String(MODEL.explainer_id || ""),
    explainerId: String(MODEL.explainer_id || "")
  };
  post("READY", readyPayload);
}
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", boot);
} else {
  boot();
}
})();
"""
