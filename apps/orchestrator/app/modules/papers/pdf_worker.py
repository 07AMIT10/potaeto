#!/usr/bin/env python3
"""Standalone bounded PDF extraction worker for the paper pipeline.

Invoked as a short-lived subprocess by :mod:`app.modules.papers.parser_pdf`. Reads a
single JSON object from stdin and writes the partial Layer-0 IR JSON to stdout.
Only stdlib + PyMuPDF are required; no application imports so the worker stays
lightweight and isolated from the core API event loop.

Page-by-page streaming: text/layout metadata is scanned first to detect
cross-page running headers/footers and scanned pages, then pages are revisited
one at a time to composite high-DPI crops (never holding all page pixmaps in
RAM). 3Tr invisible-text scans are routed to VLM OCR by flagging the page and
rendering a PNG instead of trusting the hidden OCR text.
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import statistics
import sys
from pathlib import Path
from typing import Any

try:  # PyMuPDF >= 1.24 prefers the pymupdf import name.
    import pymupdf as fitz  # type: ignore
except Exception:  # pragma: no cover - legacy shim
    try:
        import fitz  # type: ignore
    except Exception:
        sys.stderr.write(
            "PyMuPDF is not installed in this Python environment; install "
            "pymupdf to parse PDFs.\n"
        )
        sys.exit(3)

_WS_RE = re.compile(r"\s+")
_CAPTION_RE = re.compile(
    r"^(?P<kind>figure|fig\.?|table)\s*"
    r"(?P<num>(?:[SA]\d+[A-Za-z]?|\d+[A-Za-z]?|[IVXLC]{1,6}))\s*"
    r"(?P<sep>[:.\-—–])?\s*(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)
_ROMAN_RE = re.compile(
    r"^(?=[MDCLXVI])M{0,1}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})$"
)
_ARXIV_STAMP_RE = re.compile(
    r"arXiv:\s*(\d{4}\.\d{4,5})(?:v\d+)?(?:\s*\[[^\]]+\])?", re.IGNORECASE
)
_BAD_TITLE_RE = re.compile(
    r"^(arxiv:|untitled|microsoft word|unknown|research paper$|manuscript$)",
    re.IGNORECASE,
)
_CAPTION_VERBS = {
    "show",
    "shows",
    "showed",
    "present",
    "presents",
    "list",
    "lists",
    "summarize",
    "summarizes",
    "report",
    "reports",
    "demonstrate",
    "demonstrates",
    "illustrate",
    "illustrates",
    "compare",
    "compares",
    "provide",
    "provides",
    "give",
    "gives",
    "is",
    "are",
    "was",
    "were",
    "describes",
    "describe",
    "depicts",
    "depict",
    "plots",
    "plot",
}
_INLINE_FIG_REF_RE = re.compile(
    r"^\([^)]{1,40}\)\s*(?P<verb>[A-Za-z]+)\b"
)
_EQ_NUMBERED_RE = re.compile(r"^(?P<body>.{1,185}?)\s*\((?P<num>\d{1,3}[a-z]?)\)\s*$")
_EQ_ONLY_NUM_RE = re.compile(r"^\((?P<num>\d{1,3}[a-z]?)\)$")
_MATH_MARKERS = set("=^_\\∑∫√≤≥≈∝→←↔×·±∂∇∞αβγδεζηθικλμνξπρστυφχψωΓΔΘΛΞΠΣΦΨΩ")
_PANEL_RE = re.compile(r"^\(([a-hA-H])\)$")
_NUMBER_RE = re.compile(r"\d+")
_TERM_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


def _normalize_ws(text: Any) -> str:
    return _WS_RE.sub(" ", str(text or "")).strip()


def _norm_bbox(bbox: Any) -> list[float]:
    try:
        return [round(float(v), 3) for v in list(bbox)[:4]]
    except (TypeError, ValueError):
        return [0.0, 0.0, 0.0, 0.0]


def _bbox_area(bbox: Any) -> float:
    x0, y0, x1, y1 = bbox[:4]
    return max(0.0, float(x1) - float(x0)) * max(0.0, float(y1) - float(y0))


def _union_bboxes(bboxes: list[list[float]]) -> list[float]:
    if not bboxes:
        return [0.0, 0.0, 0.0, 0.0]
    return [
        round(min(b[0] for b in bboxes), 3),
        round(min(b[1] for b in bboxes), 3),
        round(max(b[2] for b in bboxes), 3),
        round(max(b[3] for b in bboxes), 3),
    ]


def _pad_bbox(
    bbox: list[float], pad: float, width: float, height: float
) -> list[float]:
    return [
        max(0.0, bbox[0] - pad),
        max(0.0, bbox[1] - pad),
        min(width, bbox[2] + pad),
        min(height, bbox[3] + pad),
    ]


def _join_lines(texts: list[str]) -> str:
    out = ""
    for raw in texts:
        text = raw.strip()
        if not text:
            continue
        if not out:
            out = text
        elif out.endswith("-") and text[:1].islower():
            out = out[:-1] + text
        else:
            out = out + " " + text
    return _normalize_ws(out)


def _is_bold_span(span: dict[str, Any]) -> bool:
    font = str(span.get("font") or "").lower()
    flags = int(span.get("flags") or 0)
    return "bold" in font or "black" in font or bool(flags & 16)


def _extract_lines(page: Any) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    try:
        data = page.get_text("dict")
    except Exception:
        return lines
    for block_index, block in enumerate(data.get("blocks", []) or []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []) or []:
            texts: list[str] = []
            sizes: list[float] = []
            bold = False
            for span in line.get("spans", []) or []:
                text = str(span.get("text") or "")
                if not text:
                    continue
                texts.append(text)
                sizes.append(float(span.get("size") or 0.0))
                bold = bold or _is_bold_span(span)
            text = "".join(texts).strip()
            if not text:
                continue
            bbox = line.get("bbox") or block.get("bbox") or (0, 0, 0, 0)
            direction = line.get("dir") or (1.0, 0.0)
            try:
                dx, dy = float(direction[0]), float(direction[1])
            except (TypeError, ValueError, IndexError):
                dx, dy = 1.0, 0.0
            lines.append(
                {
                    "block": block_index,
                    "text": text,
                    "bbox": [float(v) for v in bbox[:4]],
                    "size": max(sizes) if sizes else 0.0,
                    "bold": bold,
                    "dir": (dx, dy),
                }
            )
    return lines


def _detect_scan(page: Any, lines: list[dict[str, Any]]) -> dict[str, Any]:
    invisible = 0
    traced = 0
    try:
        for trace in page.get_texttrace() or []:
            chars = trace.get("chars") or []
            count = len(chars)
            if not count:
                continue
            traced += count
            try:
                render_type = int(trace.get("type") or 0)
            except (TypeError, ValueError):
                render_type = 0
            if render_type == 3:
                invisible += count
    except Exception:
        pass
    tr3_ratio = (invisible / traced) if traced else 0.0

    width = float(page.rect.width or 0.0)
    height = float(page.rect.height or 0.0)
    page_area = max(1.0, width * height)
    max_image_cov = 0.0
    sum_image_cov = 0.0
    any_image = False
    try:
        for info in page.get_image_info() or []:
            bbox = info.get("bbox") or ()
            if len(bbox) < 4:
                continue
            x0 = max(0.0, min(float(bbox[0]), float(bbox[2])))
            x1 = min(width, max(float(bbox[0]), float(bbox[2])))
            y0 = max(0.0, min(float(bbox[1]), float(bbox[3])))
            y1 = min(height, max(float(bbox[1]), float(bbox[3])))
            area = max(0.0, x1 - x0) * max(0.0, y1 - y0)
            if area <= 0:
                continue
            cov = area / page_area
            if cov >= 0.02:
                any_image = True
            max_image_cov = max(max_image_cov, cov)
            sum_image_cov = min(1.5, sum_image_cov + cov)
    except Exception:
        pass

    text_chars = len(re.sub(r"\s+", "", " ".join(line["text"] for line in lines)))
    if tr3_ratio >= 0.5:
        visible_chars = int(text_chars * (1.0 - tr3_ratio))
    else:
        visible_chars = text_chars
    full_page_image = max_image_cov >= 0.55 or sum_image_cov >= 0.62

    scanned = False
    reason = ""
    if invisible >= 20 and tr3_ratio >= 0.25:
        scanned = True
        reason = "tr3_invisible_text"
    elif full_page_image and visible_chars < 250:
        scanned = True
        reason = "full_page_image_low_text"
    elif not lines and any_image:
        scanned = True
        reason = "image_only_page"
    return {
        "scanned": scanned,
        "reason": reason,
        "tr3_ratio": round(tr3_ratio, 3),
        "full_page_image_ratio": round(max_image_cov, 3),
        "visible_chars": visible_chars,
    }


def _line_band(bbox: list[float], height: float) -> str:
    y0, y1 = float(bbox[1]), float(bbox[3])
    if y1 <= height * 0.13:
        return "top"
    if y0 >= height * 0.87:
        return "bottom"
    return ""


def _band_text_key(text: str) -> str:
    cleaned = _normalize_ws(text).lower()
    cleaned = _NUMBER_RE.sub("#", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip(" #-|·.")


def _match_caption(text: str) -> dict[str, str] | None:
    raw = _normalize_ws(text)
    if not raw or len(raw) > 1200:
        return None
    match = _CAPTION_RE.match(raw)
    if not match:
        return None
    kind_raw = match.group("kind").lower()
    kind = "figure" if kind_raw.startswith("fig") else "table"
    num = match.group("num")
    # Reject lowercase English words like "in" / "is" mistaken for Roman numerals.
    if num.isalpha() and not _ROMAN_RE.fullmatch(num):
        return None
    sep = match.group("sep") or ""
    rest = match.group("rest").strip()
    if not sep:
        if len(raw) > 320:
            return None
        verb = re.match(r"([A-Za-z]+)", rest)
        if verb and verb.group(1).lower() in _CAPTION_VERBS:
            return None
        inline_ref = _INLINE_FIG_REF_RE.match(rest)
        if inline_ref and inline_ref.group("verb").lower() in _CAPTION_VERBS:
            return None
    label = f"{'Figure' if kind == 'figure' else 'Table'} {num}"
    return {
        "kind": kind,
        "num": num,
        "label": label,
        "caption": rest or raw,
    }


def _strip_grouped_punctuation(text: str) -> str:
    """Remove commas/semicolons inside (), {}, [] so ``F(x, {Wi})`` is not flagged as prose."""
    out: list[str] = []
    depth = 0
    for ch in text:
        if ch in "({[":
            depth += 1
        elif ch in ")}]":
            depth = max(0, depth - 1)
        if depth > 0 and ch in ",;":
            out.append(" ")
        else:
            out.append(ch)
    return "".join(out)


def _match_equation(text: str) -> dict[str, Any] | None:
    raw = _normalize_ws(text)
    if not raw or len(raw) > 240:
        return None
    if _CAPTION_RE.match(raw):
        return None
    match = _EQ_NUMBERED_RE.match(raw)
    if match:
        body = match.group("body").strip().rstrip(".,;")
        if "=" in body or any(ch in body for ch in _MATH_MARKERS):
            return {"body": body, "num": match.group("num")}
    compact = raw.strip()
    if len(compact) <= 120 and "=" in compact:
        if re.match(r"^(figure|fig\.|table)\b", compact, re.IGNORECASE):
            return None
        if re.search(r"\.\s", compact):
            return None
        ungrouped = _strip_grouped_punctuation(compact.rstrip("."))
        words = _TERM_RE.findall(ungrouped)
        if len(words) > 8:
            return None
        alpha_words = re.findall(r"[A-Za-z]{2,}", ungrouped)
        if len(alpha_words) > 4:
            return None
        lhs = compact.split("=", 1)[0].strip()
        mathish = any(ch in compact for ch in "^_\\∑∫√≤≥≈∝→+−-")
        simple_lhs = bool(
            re.fullmatch(r"[\(\[\{]?[A-Za-z\\][A-Za-z0-9_\\{}^' ]{0,30}[\)\]\}]?", lhs)
        )
        if mathish or simple_lhs:
            return {"body": compact.rstrip(".,;"), "num": None}
    return None


def _is_math_continuation_line(text: str) -> bool:
    raw = _normalize_ws(text)
    if not raw or len(raw) > 120:
        return False
    if _CAPTION_RE.match(raw) or _ARXIV_STAMP_RE.search(raw):
        return False
    if re.match(
        r"^(where|with|here|note|this|these|that|we|in|for|from|and|the|figure|fig\.|table|section)\b",
        raw,
        re.IGNORECASE,
    ):
        return False
    if re.search(r"\.\s+[A-Z]", raw):
        return False
    alpha_words = re.findall(r"[A-Za-z]{3,}", _strip_grouped_punctuation(raw))
    if len(alpha_words) > 4:
        return False
    return bool(any(ch in raw for ch in "=+-×·∑∫√≤≥≈∝→^_\\{}()[]"))


def _latex_terms(raw: str) -> list[str]:
    terms: list[str] = []
    for token in _TERM_RE.findall(str(raw or "")):
        if len(token) == 1 and token.lower() not in ("x", "y", "z", "e", "n"):
            continue
        if token not in terms:
            terms.append(token)
    return terms[:24]


def _rows_to_html(rows: list[list[Any]], *, header_first: bool = False) -> str:
    parts = ["<table>"]
    emitted = 0
    for row in rows or []:
        if not isinstance(row, (list, tuple)):
            continue
        cells = [
            html.escape(_normalize_ws(cell) if cell is not None else "")
            for cell in row
        ]
        if not any(cells):
            continue
        tag = "th" if (header_first and emitted == 0) else "td"
        parts.append("<tr>" + "".join(f"<{tag}>{c}</{tag}>" for c in cells) + "</tr>")
        emitted += 1
    parts.append("</table>")
    html_text = "".join(parts)
    return html_text if emitted > 0 else ""


def _table_rows_look_valid(rows: list[list[Any]]) -> bool:
    """Reject degenerate or sparse false-positive hits from ``find_tables()``."""
    non_empty_rows = [
        [("" if c is None else _normalize_ws(c)) for c in row]
        for row in rows or []
        if isinstance(row, (list, tuple)) and any(_normalize_ws(c or "") for c in row)
    ]
    if len(non_empty_rows) < 2:
        return False
    max_cols = max(len(r) for r in non_empty_rows)
    if max_cols < 2:
        return False
    active_cols = [
        col
        for col in range(max_cols)
        if any(col < len(r) and r[col] for r in non_empty_rows)
    ]
    if len(active_cols) < 2:
        return False
    total_cells = len(non_empty_rows) * len(active_cols)
    filled = [
        r[col]
        for r in non_empty_rows
        for col in active_cols
        if col < len(r) and r[col]
    ]
    if len(filled) < 4:
        return False
    if total_cells > 0 and (len(filled) / total_cells) < 0.35 and len(filled) < 6:
        return False
    avg_len = sum(len(c) for c in filled) / max(1, len(filled))
    if avg_len > 90 and len(non_empty_rows) <= 3 and len(active_cols) <= 2:
        return False
    return True


def _extract_booktabs_table_html(
    page: Any, region_bbox: list[float], cap_bbox: list[float]
) -> str:
    """Whitespace-column clustering fallback for borderless booktabs tables."""
    try:
        clip = fitz.Rect(region_bbox) & page.rect
        if clip.is_empty or clip.width < 20 or clip.height < 12:
            return ""
        words = page.get_text("words", clip=clip) or []
    except Exception:
        return ""
    if len(words) < 4:
        return ""
    # Filter out words belonging to the caption itself.
    filtered: list[tuple[float, float, float, float, str]] = []
    for w in words:
        if len(w) < 5:
            continue
        x0, y0, x1, y1, text = float(w[0]), float(w[1]), float(w[2]), float(w[3]), str(w[4]).strip()
        if not text:
            continue
        cy = (y0 + y1) / 2.0
        if cap_bbox[1] - 1.0 <= cy <= cap_bbox[3] + 1.0 and x1 >= cap_bbox[0] - 2.0 and x0 <= cap_bbox[2] + 2.0:
            continue
        filtered.append((x0, y0, x1, y1, text))
    if len(filtered) < 4:
        return ""
    # Cluster words into visual rows by vertical center.
    filtered.sort(key=lambda item: ((item[1] + item[3]) / 2.0, item[0]))
    rows: list[list[tuple[float, float, float, float, str]]] = []
    for item in filtered:
        cy = (item[1] + item[3]) / 2.0
        if not rows:
            rows.append([item])
            continue
        prev_cy = sum((w[1] + w[3]) / 2.0 for w in rows[-1]) / len(rows[-1])
        if abs(cy - prev_cy) <= 4.5:
            rows[-1].append(item)
        else:
            rows.append([item])
    if len(rows) < 2:
        return ""
    # Drop trailing full-width prose footnotes separated from the grid.
    while len(rows) >= 2 and len(rows[-1]) > 10:
        rows.pop()
    min_x = int(math.floor(min(w[0] for r in rows for w in r)))
    max_x = int(math.ceil(max(w[2] for r in rows for w in r)))
    span = max_x - min_x + 1
    if span < 30 or span > 1200:
        return ""
    occ = [0] * span
    for r in rows:
        seen_bins: set[int] = set()
        for w in r:
            b0 = max(0, int(math.floor(w[0])) - min_x)
            b1 = min(span - 1, int(math.ceil(w[2])) - min_x)
            for b in range(b0, b1 + 1):
                seen_bins.add(b)
        for b in seen_bins:
            occ[b] += 1
    # Gutters: >= 4pt runs occupied in at most 15% of rows (usually 0%).
    threshold = max(0, int(math.floor(0.15 * len(rows))))
    gutters: list[tuple[int, int]] = []
    in_gutter = False
    g_start = 0
    for i, count in enumerate(occ):
        if count <= threshold:
            if not in_gutter:
                g_start = i
                in_gutter = True
        else:
            if in_gutter and (i - g_start) >= 4:
                gutters.append((g_start, i))
            in_gutter = False
    # Convert internal gutters to column split positions.
    splits = [min_x + (a + b) / 2.0 for a, b in gutters if a > 2 and b < span - 2]
    if not splits:
        return ""
    grid_rows: list[list[str]] = []
    for r in rows:
        cols = ["" for _ in range(len(splits) + 1)]
        for w in sorted(r, key=lambda item: item[0]):
            cx = (w[0] + w[2]) / 2.0
            col_idx = 0
            while col_idx < len(splits) and cx > splits[col_idx]:
                col_idx += 1
            cols[col_idx] = (cols[col_idx] + " " + w[4]).strip() if cols[col_idx] else w[4]
        if any(cols):
            grid_rows.append(cols)
    if len(grid_rows) < 2:
        return ""
    active_cols = [c for c in range(len(splits) + 1) if any(r[c] for r in grid_rows)]
    if len(active_cols) < 2:
        return ""
    compacted = [[r[c] for c in active_cols] for r in grid_rows]
    return _rows_to_html(compacted, header_first=True)


def _cluster_rects(rects: list[list[float]], gap: float = 14.0) -> list[list[float]]:
    """Merge nearby graphic rectangles into atomic diagram/plot clusters."""
    if not rects:
        return []
    clusters = [list(r) for r in rects]
    merged = True
    while merged:
        merged = False
        next_clusters: list[list[float]] = []
        used = [False] * len(clusters)
        for i in range(len(clusters)):
            if used[i]:
                continue
            cur = clusters[i]
            used[i] = True
            changed = True
            while changed:
                changed = False
                for j in range(len(clusters)):
                    if used[j]:
                        continue
                    other = clusters[j]
                    dx = max(0.0, max(cur[0], other[0]) - min(cur[2], other[2]))
                    dy = max(0.0, max(cur[1], other[1]) - min(cur[3], other[3]))
                    if dx <= gap and dy <= gap:
                        cur = _union_bboxes([cur, other])
                        used[j] = True
                        changed = True
                        merged = True
            next_clusters.append(cur)
        clusters = next_clusters
    return clusters


def _clamp_bbox_away_from_captions(
    bbox: list[float],
    target_cap: list[float],
    all_captions: list[dict[str, Any]],
) -> list[float]:
    """Ensure a figure bbox never bleeds into its own or sibling captions."""
    x0, y0, x1, y1 = [float(v) for v in bbox[:4]]
    fig_cy = (y0 + y1) / 2.0
    for cap in all_captions:
        cb = cap["bbox"]
        # Check horizontal overlap.
        if min(x1, cb[2]) - max(x0, cb[0]) <= 6.0:
            continue
        cap_cy = (cb[1] + cb[3]) / 2.0
        if cap["bbox"] == target_cap or not (cb[3] < y0 - 1.0 or cb[1] > y1 + 1.0):
            if cap_cy >= fig_cy:
                y1 = min(y1, cb[1] - 2.0)
            else:
                y0 = max(y0, cb[3] + 2.0)
    if y1 <= y0 + 4.0:
        return [float(v) for v in bbox[:4]]
    return [x0, y0, x1, y1]


def _is_vertical_margin_stamp(line: dict[str, Any], width: float) -> bool:
    dx, dy = line.get("dir") or (1.0, 0.0)
    is_vertical = abs(dy) > 0.7 and abs(dx) < 0.3
    x0, _y0, x1, _y1 = line["bbox"]
    in_margin = x1 <= width * 0.12 or x0 >= width * 0.88
    text = _normalize_ws(line.get("text") or "")
    if is_vertical and (in_margin or _ARXIV_STAMP_RE.search(text)):
        return True
    if _ARXIV_STAMP_RE.search(text) and in_margin:
        return True
    return False


def _detect_column_gutter(
    blocks: list[dict[str, Any]], width: float
) -> float | None:
    """Detect a 2-column vertical gutter near the page center, if present."""
    candidates = [
        b["bbox"]
        for b in blocks
        if b.get("type") not in ("caption", "footnote")
        and (b["bbox"][2] - b["bbox"][0]) < width * 0.56
    ]
    if len(candidates) < 6:
        return None
    best_mid: float | None = None
    best_score = -1
    for step in range(42, 59, 2):
        mid = width * (step / 100.0)
        left = sum(1 for b in candidates if b[2] <= mid + 6.0)
        right = sum(1 for b in candidates if b[0] >= mid - 6.0)
        straddle = sum(1 for b in candidates if b[0] < mid - 12.0 and b[2] > mid + 12.0)
        if left < 3 or right < 3 or straddle > 1:
            continue
        score = min(left, right) - straddle * 5
        if score > best_score:
            best_score = score
            best_mid = mid
    return best_mid


def _assign_column(bbox: list[float], width: float, gutter: float | None) -> str:
    if gutter is None:
        return "full"
    x0, _y0, x1, _y1 = bbox
    w = x1 - x0
    if w >= width * 0.56 or (x0 < gutter - 18.0 and x1 > gutter + 18.0):
        return "full"
    cx = (x0 + x1) / 2.0
    return "left" if cx < gutter else "right"


def _sort_blocks_reading_order(
    blocks: list[dict[str, Any]], width: float, gutter: float | None
) -> list[dict[str, Any]]:
    """Sort blocks column-by-column inside horizontal bands split by full-width items."""
    for block in blocks:
        block["column"] = _assign_column(block["bbox"], width, gutter)
    if gutter is None:
        return sorted(blocks, key=lambda b: (round(b["bbox"][1], 1), round(b["bbox"][0], 1)))

    full_blocks = sorted(
        [b for b in blocks if b["column"] == "full"],
        key=lambda b: (b["bbox"][1], b["bbox"][0]),
    )
    col_blocks = [b for b in blocks if b["column"] != "full"]
    ordered: list[dict[str, Any]] = []
    emitted: set[int] = set()
    prev_y = -1e9
    for fb in full_blocks:
        band_y = fb["bbox"][1]
        band_left = sorted(
            [
                b
                for b in col_blocks
                if id(b) not in emitted and b["column"] == "left" and prev_y <= b["bbox"][1] < band_y
            ],
            key=lambda b: (b["bbox"][1], b["bbox"][0]),
        )
        band_right = sorted(
            [
                b
                for b in col_blocks
                if id(b) not in emitted and b["column"] == "right" and prev_y <= b["bbox"][1] < band_y
            ],
            key=lambda b: (b["bbox"][1], b["bbox"][0]),
        )
        for b in band_left + band_right:
            ordered.append(b)
            emitted.add(id(b))
        ordered.append(fb)
        prev_y = fb["bbox"][1]
    rem_left = sorted(
        [b for b in col_blocks if id(b) not in emitted and b["column"] == "left"],
        key=lambda b: (b["bbox"][1], b["bbox"][0]),
    )
    rem_right = sorted(
        [b for b in col_blocks if id(b) not in emitted and b["column"] == "right"],
        key=lambda b: (b["bbox"][1], b["bbox"][0]),
    )
    ordered.extend(rem_left)
    ordered.extend(rem_right)
    return ordered


def _bbox_gap(a: list[float], b: list[float]) -> float:
    dx = max(0.0, max(a[0], b[0]) - min(a[2], b[2]))
    dy = max(0.0, max(a[1], b[1]) - min(a[3], b[3]))
    return math.hypot(dx, dy)


def _overlap_fraction(inner: list[float], outer: list[float]) -> float:
    area = _bbox_area(inner)
    if area <= 0:
        return 0.0
    x0 = max(inner[0], outer[0])
    y0 = max(inner[1], outer[1])
    x1 = min(inner[2], outer[2])
    y1 = min(inner[3], outer[3])
    inter = max(0.0, x1 - x0) * max(0.0, y1 - y0)
    return inter / area


class PaperExtractor:
    def __init__(self, doc: Any, payload: dict[str, Any]) -> None:
        self.doc = doc
        self.paper_id = str(payload.get("paper_id") or "")
        self.out_dir = Path(str(payload["out_dir"]))
        self.crops_dir = self.out_dir / "crops"
        self.pages_dir = self.out_dir / "pages"
        self.crops_dir.mkdir(parents=True, exist_ok=True)
        self.pages_dir.mkdir(parents=True, exist_ok=True)
        self.dpi = int(payload.get("dpi") or 260)
        self.dpi = max(200, min(300, self.dpi))
        self.page_dpi = int(payload.get("page_dpi") or 200)
        self.page_dpi = max(120, min(220, self.page_dpi))
        self.max_pages = max(1, int(payload.get("max_pages") or 500))
        self.max_figures = max(4, int(payload.get("max_figures") or 32))
        self.render_pages = bool(payload.get("render_pages", True))
        self.warnings: list[str] = []
        self.scanned_pages: list[int] = []
        self.blocks: list[dict[str, Any]] = []
        self.sections: list[dict[str, Any]] = []
        self.figures: list[dict[str, Any]] = []
        self.tables: list[dict[str, Any]] = []
        self.equations: list[dict[str, Any]] = []
        self.pages: list[dict[str, Any]] = []
        self.repeating_keys: set[tuple[str, str]] = set()
        self._block_count = 0
        self._section_count = 0
        self._figure_count = 0
        self._table_count = 0
        self._equation_count = 0
        self._eq_cap_warned = False
        self._current_section: dict[str, Any] | None = None
        self.body_size = 10.0
        self._fig_cap_warned = False
        self.detected_arxiv_id = ""

    # ── helpers ──────────────────────────────────────────────────────

    def _next_block_id(self) -> str:
        self._block_count += 1
        return f"blk_{self._block_count:04d}"

    def _new_section(self, title: str, level: int, page: int) -> dict[str, Any]:
        self._section_count += 1
        section = {
            "id": f"sec_{self._section_count:03d}",
            "title": _normalize_ws(title) or f"Section {self._section_count}",
            "level": max(1, min(4, int(level or 1))),
            "page": page,
            "blocks": [],
        }
        self.sections.append(section)
        self._current_section = section
        return section

    def _ensure_section(self, page: int) -> dict[str, Any]:
        if self._current_section is None:
            self._new_section("Front Matter", 1, page)
        return self._current_section  # type: ignore[return-value]

    def _add_block(self, block: dict[str, Any]) -> dict[str, Any]:
        block["id"] = self._next_block_id()
        section = self._ensure_section(int(block["page"]))
        block["section_id"] = section["id"]
        section["blocks"].append(block["id"])
        self.blocks.append(block)
        return block

    def _make_block(
        self, block_type: str, text: str, bbox: list[float], page: int, lines: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return {
            "type": block_type,
            "text": _normalize_ws(text),
            "page": page,
            "bbox": _norm_bbox(bbox),
            "font_size": round(max((l.get("size") or 0.0) for l in lines), 2)
            if lines
            else 0.0,
            "bold": bool(lines) and all(bool(l.get("bold")) for l in lines[:2]),
            "line_count": len(lines),
        }

    def _render_crop(
        self,
        page: Any,
        bbox: list[float],
        path: Path,
        width: float,
        height: float,
        *,
        pad: float = 0.0,
    ) -> bool:
        padded = _pad_bbox(bbox, pad, width, height) if pad > 0 else [
            max(0.0, bbox[0]),
            max(0.0, bbox[1]),
            min(width, bbox[2]),
            min(height, bbox[3]),
        ]
        if padded[2] - padded[0] < 2.0 or padded[3] - padded[1] < 2.0:
            return False
        try:
            clip = fitz.Rect(padded) & page.rect
            if clip.is_empty or clip.width < 1.0 or clip.height < 1.0:
                return False
            pix = page.get_pixmap(clip=clip, dpi=self.dpi, alpha=False)
            path.parent.mkdir(parents=True, exist_ok=True)
            pix.save(str(path))
            return path.exists() and path.stat().st_size > 0
        except Exception as exc:  # noqa: BLE001 - crop failure degrades
            self.warnings.append(
                f"crop render failed on page {page.number + 1}: "
                f"{type(exc).__name__}: {exc}"
            )
            return False

    # ── pass 1: page text metadata, scan + header/footer candidates ──

    def scan_pages(self) -> list[dict[str, Any]]:
        total = int(self.doc.page_count)
        limit = min(total, self.max_pages)
        if total > limit:
            self.warnings.append(
                f"PDF has {total} pages; parsing truncated to {limit} pages"
            )
        page_infos: list[dict[str, Any]] = []
        sizes: list[float] = []
        band_pages: dict[tuple[str, str], set[int]] = {}
        for index in range(limit):
            page = self.doc.load_page(index)
            page_number = index + 1
            width = float(page.rect.width or 0.0)
            height = float(page.rect.height or 0.0)
            lines = _extract_lines(page)
            detection = _detect_scan(page, lines)
            page_infos.append(
                {
                    "page": page_number,
                    "width": width,
                    "height": height,
                    "lines": lines,
                    **detection,
                }
            )
            for line in lines:
                if len(line["text"]) >= 12 and line["size"] > 0:
                    sizes.append(float(line["size"]))
                if detection["scanned"]:
                    continue
                band = _line_band(line["bbox"], height)
                if not band:
                    continue
                key_text = _band_text_key(line["text"])
                if not key_text:
                    continue
                band_pages.setdefault((band, key_text), set()).add(page_number)
        if sizes:
            self.body_size = max(6.0, min(18.0, float(statistics.median(sizes))))
        non_scanned = sum(1 for info in page_infos if not info["scanned"])
        if non_scanned >= 2:
            threshold = max(2, int(math.ceil(0.4 * non_scanned)))
            for key, pages in band_pages.items():
                if len(pages) >= threshold:
                    self.repeating_keys.add(key)
        return page_infos

    # ── pass 2: block/heading/equation/caption extraction ────────────

    def _classify_block(
        self, text: str, lines: list[dict[str, Any]]
    ) -> tuple[str, int]:
        stripped = _normalize_ws(text)
        if not stripped:
            return "paragraph", 1
        max_size = max((l.get("size") or 0.0) for l in lines) if lines else 0.0
        bold = bool(lines) and all(bool(l.get("bold")) for l in lines[:2])
        line_count = len(lines)
        if len(stripped) > 140 or line_count > 3:
            return "paragraph", 1
        if _ARXIV_STAMP_RE.search(stripped) or re.match(
            r"^(preprint\.|published as a conference|under review|submitted to)",
            stripped,
            re.IGNORECASE,
        ):
            return "paragraph", 1
        numbered = re.match(r"^(\d+(?:\.\d+)*)\.?\s+(\S.*)$", stripped)
        keyword = re.match(
            r"^(abstract|introduction|background|related work|method|methods|"
            r"methodology|approach|experiments?|evaluation|results?|discussion|"
            r"conclusions?|references|bibliography|acknowledg(?:e)?ments?|appendix|"
            r"limitations?|future work)\b",
            stripped,
            re.IGNORECASE,
        )
        if numbered:
            num = numbered.group(1)
            title_part = numbered.group(2)
            if (
                len(title_part) <= 100
                and (max_size >= self.body_size * 1.05 or bold or len(stripped) <= 80)
                and not title_part.endswith(".")
            ):
                level = min(4, num.count(".") + 1)
                return "heading", level
        if keyword:
            first = keyword.group(1).lower()
            word_count = len(stripped.split())
            strong_size = max_size >= self.body_size * 1.1
            if (
                word_count <= 9
                and len(stripped) <= 80
                and (
                    strong_size
                    or bold
                    or word_count <= 3
                    or stripped.lower().rstrip(":.") == first
                )
            ):
                return "heading", 1
        if (
            max_size >= self.body_size * 1.22
            and len(stripped) <= 120
            and not stripped.endswith((".", ",", ";"))
        ):
            return "heading", 1 if max_size >= self.body_size * 1.45 else 2
        if (
            bold
            and len(stripped) <= 60
            and not stripped.endswith((".", ",", ";"))
            and max_size >= self.body_size * 0.95
            and line_count == 1
        ):
            return "heading", 2
        return "paragraph", 1

    def _process_text_page(
        self, info: dict[str, Any], page: Any
    ) -> dict[str, Any]:
        page_number = int(info["page"])
        width = float(info["width"])
        height = float(info["height"])
        page_area = max(1.0, width * height)

        kept_by_block: dict[int, list[dict[str, Any]]] = {}
        removed = 0
        for line in info["lines"]:
            stamp_match = _ARXIV_STAMP_RE.search(line["text"])
            if stamp_match and not self.detected_arxiv_id:
                self.detected_arxiv_id = stamp_match.group(1)
            if _is_vertical_margin_stamp(line, width):
                removed += 1
                continue
            band = _line_band(line["bbox"], height)
            if band:
                key_text = _band_text_key(line["text"])
                if (band, key_text) in self.repeating_keys:
                    removed += 1
                    continue
            kept_by_block.setdefault(int(line["block"]), []).append(line)

        # Merge standalone baseline-aligned right-side equation tags "(1)" onto
        # their math line when PyMuPDF places the number in a separate block/line.
        flat_kept: list[dict[str, Any]] = [
            l for lines in kept_by_block.values() for l in lines
        ]
        orphan_tags: list[dict[str, Any]] = [
            l for l in flat_kept if _EQ_ONLY_NUM_RE.fullmatch(_normalize_ws(l["text"]))
        ]
        merged_tag_ids: set[int] = set()
        for tag_line in orphan_tags:
            t_cy = (tag_line["bbox"][1] + tag_line["bbox"][3]) / 2.0
            best_target: dict[str, Any] | None = None
            best_gap: float | None = None
            for cand in flat_kept:
                if cand is tag_line or id(cand) in merged_tag_ids:
                    continue
                if _EQ_ONLY_NUM_RE.fullmatch(_normalize_ws(cand["text"])):
                    continue
                if cand["bbox"][0] >= tag_line["bbox"][0]:
                    continue
                c_cy = (cand["bbox"][1] + cand["bbox"][3]) / 2.0
                if abs(c_cy - t_cy) > 8.0:
                    continue
                ct = _normalize_ws(cand["text"])
                if "=" not in ct and not any(ch in ct for ch in _MATH_MARKERS):
                    continue
                gap = tag_line["bbox"][0] - cand["bbox"][2]
                if gap < -2.0 or gap > width * 0.55:
                    continue
                if best_gap is None or gap < best_gap:
                    best_gap = gap
                    best_target = cand
            if best_target is not None:
                best_target["text"] = f"{best_target['text']}  {_normalize_ws(tag_line['text'])}"
                best_target["bbox"] = _union_bboxes([best_target["bbox"], tag_line["bbox"]])
                merged_tag_ids.add(id(tag_line))

        page_blocks: list[dict[str, Any]] = []
        page_captions: list[dict[str, Any]] = []

        for _block_index, raw_lines in kept_by_block.items():
            lines = [l for l in raw_lines if id(l) not in merged_tag_ids]
            if not lines:
                continue
            lines.sort(key=lambda l: (round(l["bbox"][1], 1), round(l["bbox"][0], 1)))
            full_text = _join_lines([l["text"] for l in lines])
            caption = _match_caption(full_text)
            if caption:
                bbox = _union_bboxes([l["bbox"] for l in lines])
                block = self._make_block("caption", full_text, bbox, page_number, lines)
                block["caption_kind"] = caption["kind"]
                block["caption_label"] = caption["label"]
                block["caption_text"] = caption["caption"]
                page_captions.append({**caption, "bbox": bbox, "block": block})
                page_blocks.append(block)
                continue
            block_bbox = _union_bboxes([l["bbox"] for l in lines])
            block_max_size = max((l.get("size") or 0.0) for l in lines)
            if (
                block_bbox[1] >= height * 0.80
                and block_max_size > 0
                and block_max_size <= self.body_size * 0.88
                and not _match_equation(full_text)
            ):
                page_blocks.append(
                    self._make_block("footnote", full_text, block_bbox, page_number, lines)
                )
                continue
            pending: list[dict[str, Any]] = []

            def flush_pending() -> None:
                if not pending:
                    return
                text = _join_lines([l["text"] for l in pending])
                if text:
                    bbox = _union_bboxes([l["bbox"] for l in pending])
                    block_type, level = self._classify_block(text, pending)
                    block = self._make_block(
                        block_type, text, bbox, page_number, list(pending)
                    )
                    if block_type == "heading":
                        block["level"] = level
                    page_blocks.append(block)
                pending.clear()

            line_idx = 0
            while line_idx < len(lines):
                line = lines[line_idx]
                eq = _match_equation(line["text"])
                if eq is not None and not eq.get("num"):
                    line_bbox = line.get("bbox") or [0.0, 0.0, 0.0, 0.0]
                    cx = (float(line_bbox[0]) + float(line_bbox[2])) / 2.0
                    centered = abs(cx - width / 2.0) <= width * 0.14
                    body = str(eq.get("body") or "").strip()
                    ungrouped_body = _strip_grouped_punctuation(body)
                    alpha_words = re.findall(r"[A-Za-z]{2,}", ungrouped_body)
                    prose_like = (
                        len(alpha_words) > 3
                        or bool(
                            re.match(
                                r"^(where|with|and|the|in|for|is|are|we|this|that)\b",
                                body.lower(),
                            )
                        )
                        or body.endswith(".")
                        or bool(re.search(r"[,;]\s", ungrouped_body))
                    )
                    math_rich = len(alpha_words) <= 2 and any(
                        ch in body for ch in "^_\\∑∫√≤≥≈∝→"
                    )
                    if prose_like or not (centered or math_rich):
                        eq = None
                if eq is not None and self._equation_count >= 180:
                    if not self._eq_cap_warned:
                        self.warnings.append(
                            "equation extraction truncated at 180 equations"
                        )
                        self._eq_cap_warned = True
                    eq = None
                if eq is None:
                    pending.append(line)
                    line_idx += 1
                    continue
                flush_pending()
                eq_lines = [line]
                eq_bbox = [float(v) for v in line["bbox"]]
                # Grow multiline equations vertically across adjacent math lines.
                next_idx = line_idx + 1
                while next_idx < len(lines):
                    nxt = lines[next_idx]
                    gap = nxt["bbox"][1] - eq_bbox[3]
                    if -4.0 <= gap <= 14.0 and _is_math_continuation_line(nxt["text"]):
                        eq_lines.append(nxt)
                        eq_bbox = _union_bboxes([eq_bbox, nxt["bbox"]])
                        next_idx += 1
                    else:
                        break
                line_idx = next_idx
                self._equation_count += 1
                eq_id = f"eq_{self._equation_count}"
                label = (
                    f"({eq['num']})"
                    if eq.get("num")
                    else f"({self._equation_count})"
                )
                crop_rel = ""
                crop_path = self.crops_dir / f"{eq_id}.png"
                padded_eq = [
                    max(0.0, eq_bbox[0] - 10.0),
                    max(0.0, eq_bbox[1] - 6.0),
                    min(width, eq_bbox[2] + 10.0),
                    min(height, eq_bbox[3] + 6.0),
                ]
                if self._render_crop(page, padded_eq, crop_path, width, height, pad=0.0):
                    crop_rel = f"crops/{eq_id}.png"
                raw_eq_text = " ".join(_normalize_ws(l["text"]) for l in eq_lines)
                body = (
                    _normalize_ws(eq["body"])
                    if len(eq_lines) == 1
                    else _normalize_ws(re.sub(r"\s*\(\d{1,3}[a-z]?\)\s*$", "", raw_eq_text)).rstrip(".,;")
                )
                equation = {
                    "id": eq_id,
                    "label": label,
                    "display_number": str(eq.get("num") or self._equation_count),
                    "page": page_number,
                    "bbox": _norm_bbox(eq_bbox),
                    "raw_latex": body,
                    "latex": body,
                    "context": "",
                    "terms": _latex_terms(body),
                    "crop_relpath": crop_rel,
                    "source_route": "pdf",
                    "verification": {},
                }
                self.equations.append(equation)
                block = self._make_block(
                    "equation",
                    raw_eq_text,
                    eq_bbox,
                    page_number,
                    eq_lines,
                )
                block["equation_id"] = eq_id
                page_blocks.append(block)

            flush_pending()

        # Column-aware reading order sorting before assigning contexts/sections.
        gutter = _detect_column_gutter(page_blocks, width)
        page_blocks = _sort_blocks_reading_order(page_blocks, width, gutter)

        # Assign prose context for each equation from the same column (skipping captions/footnotes).
        for index, block in enumerate(page_blocks):
            eq_id = block.get("equation_id")
            if not eq_id:
                continue
            eq_col = block.get("column", "full")
            context = ""
            for col_pass in ("same", "any"):
                for offset in (-1, 1, -2, 2, -3, 3):
                    j = index + offset
                    if j < 0 or j >= len(page_blocks):
                        continue
                    candidate = page_blocks[j]
                    if candidate.get("type") not in ("paragraph", "heading"):
                        continue
                    if col_pass == "same" and candidate.get("column") not in (eq_col, "full"):
                        continue
                    if len(candidate.get("text", "")) > 12:
                        context = candidate["text"][:500]
                        break
                if context:
                    break
            for eq in self.equations:
                if eq["id"] == eq_id:
                    eq["context"] = context
                    break

        # ── tables via PyMuPDF table finder (tightened) ─────────────
        found_tables: list[dict[str, Any]] = []
        try:
            table_finder = page.find_tables()
            table_objs = getattr(table_finder, "tables", []) or []
            for table_obj in table_objs:
                try:
                    bbox = [float(v) for v in table_obj.bbox]
                except Exception:
                    continue
                if _bbox_area(bbox) < 300:
                    continue
                if _bbox_area(bbox) > 0.94 * page_area:
                    continue
                try:
                    rows = table_obj.extract() or []
                except Exception:
                    rows = []
                if not _table_rows_look_valid(rows):
                    continue
                found_tables.append(
                    {"bbox": bbox, "html": _rows_to_html(rows), "assigned": None}
                )
        except Exception:
            found_tables = []

        table_captions = [c for c in page_captions if c["kind"] == "table"]
        figure_captions = [c for c in page_captions if c["kind"] == "figure"]

        # Collect drawings/images, excluding full-page borders and thin decorative rules.
        graphic_rects: list[list[float]] = []
        try:
            for drawing in page.get_drawings() or []:
                rect = drawing.get("rect")
                if rect is None:
                    continue
                bbox = [float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)]
                w = bbox[2] - bbox[0]
                h = bbox[3] - bbox[1]
                area = _bbox_area(bbox)
                if area < 1.0 or area > 0.90 * page_area:
                    continue
                if w > 0.90 * width and h > 0.90 * height:
                    continue
                if bbox[3] < height * 0.06 or bbox[1] > height * 0.94:
                    continue
                # Filter thin decorative horizontal/vertical rules (e.g. booktabs/header rules).
                if (h < 2.0 and w > 0.22 * width) or (w < 2.0 and h > 0.25 * height):
                    continue
                graphic_rects.append(bbox)
        except Exception:
            pass
        try:
            for image_info in page.get_image_info() or []:
                bbox_raw = image_info.get("bbox") or ()
                if len(bbox_raw) < 4:
                    continue
                bbox = [float(v) for v in bbox_raw[:4]]
                w = bbox[2] - bbox[0]
                h = bbox[3] - bbox[1]
                area = _bbox_area(bbox)
                if area < 25 or area > 0.90 * page_area:
                    continue
                if w > 0.90 * width and h > 0.90 * height:
                    continue
                graphic_rects.append(bbox)
        except Exception:
            pass

        # Assign found tables to nearest table caption.
        for table_entry in found_tables:
            if not table_captions:
                break
            best = None
            best_dist = None
            for cap in table_captions:
                dist = _bbox_gap(table_entry["bbox"], cap["bbox"])
                if best_dist is None or dist < best_dist:
                    best = cap
                    best_dist = dist
            if best is not None and (best_dist or 0.0) <= height * 0.55:
                table_entry["assigned"] = best
                best.setdefault("tables", []).append(table_entry)

        # Exclude table geometry from figure graphics.
        table_bboxes = [t["bbox"] for t in found_tables]

        def is_table_graphic(bbox: list[float]) -> bool:
            return any(_overlap_fraction(bbox, tb) > 0.35 for tb in table_bboxes)

        used_graphics: set[int] = set()
        for cap in table_captions:
            assigned = cap.get("tables") or []
            if assigned:
                bbox = _union_bboxes([t["bbox"] for t in assigned])
                table_html = next((t["html"] for t in assigned if t["html"]), "")
            else:
                # Fallback: drawings near caption or nearby text blocks.
                nearby = []
                for bbox in graphic_rects:
                    if _bbox_gap(bbox, cap["bbox"]) <= height * 0.25:
                        nearby.append(bbox)
                if nearby:
                    bbox = _union_bboxes(nearby)
                else:
                    below = [
                        b
                        for b in page_blocks
                        if b.get("type") == "paragraph"
                        and b["bbox"][1] >= cap["bbox"][3] - 2
                        and b["bbox"][1] <= cap["bbox"][3] + height * 0.35
                    ]
                    if below:
                        bbox = _union_bboxes([b["bbox"] for b in below])
                    else:
                        if cap["bbox"][1] > height * 0.5:
                            bbox = [
                                36.0,
                                max(0.0, cap["bbox"][1] - height * 0.3),
                                width - 36.0,
                                cap["bbox"][1] - 2.0,
                            ]
                        else:
                            bbox = [
                                36.0,
                                cap["bbox"][3] + 2.0,
                                width - 36.0,
                                min(height, cap["bbox"][3] + height * 0.3),
                            ]
                # Try whitespace-column clustering for borderless booktabs tables first.
                table_html = _extract_booktabs_table_html(page, bbox, cap["bbox"])
                if not table_html:
                    rows = []
                    for b in page_blocks:
                        if b.get("type") != "paragraph":
                            continue
                        cb = b["bbox"]
                        if cb[0] >= bbox[0] - 10 and cb[2] <= bbox[2] + 10 and cb[1] >= bbox[1] - 10 and cb[3] <= bbox[3] + 10:
                            rows.append([_normalize_ws(b.get("text") or "")])
                    table_html = _rows_to_html(rows)
            if self._table_count >= 64:
                break
            self._table_count += 1
            table_id = f"tbl_{self._table_count}"
            bbox = _pad_bbox(bbox, 2.0, width, height)
            crop_rel = ""
            crop_path = self.crops_dir / f"{table_id}.png"
            if self._render_crop(page, bbox, crop_path, width, height, pad=0.0):
                crop_rel = f"crops/{table_id}.png"
            caption_text = cap["caption"]
            units_match = re.search(
                r"\(?\s*units?\s*[:=]\s*([^)]+)\)?", caption_text, re.IGNORECASE
            )
            units = _normalize_ws(units_match.group(1)) if units_match else ""
            table = {
                "id": table_id,
                "label": cap["label"],
                "caption": caption_text,
                "page": page_number,
                "bbox": _norm_bbox(bbox),
                "crop_relpath": crop_rel,
                "html": table_html,
                "units": units,
                "footnotes": [],
                "analysis": {},
                "source": "pdf",
            }
            self.tables.append(table)
            cap["block"]["table_id"] = table_id

        # ── figures ─────────────────────────────────────────────────
        if figure_captions:
            # Cluster nearby graphic rects before assigning atomically to captions.
            non_table_rects = [
                r for r in graphic_rects if not is_table_graphic(r)
            ]
            graphic_clusters = _cluster_rects(non_table_rects, gap=14.0)
            assignments: dict[int, list[list[float]]] = {
                idx: [] for idx in range(len(figure_captions))
            }
            for cluster in graphic_clusters:
                if _bbox_area(cluster) < 120.0:
                    continue
                best_idx = None
                best_dist = None
                for idx, cap in enumerate(figure_captions):
                    dist = _bbox_gap(cluster, cap["bbox"])
                    if best_dist is None or dist < best_dist:
                        best_dist = dist
                        best_idx = idx
                if best_idx is not None and (best_dist or 0.0) <= height * 0.55:
                    assignments[best_idx].append(cluster)
            for idx, cap in enumerate(figure_captions):
                if self._figure_count >= self.max_figures:
                    if not self._fig_cap_warned:
                        self.warnings.append(
                            f"figure extraction truncated at {self.max_figures} figures"
                        )
                        self._fig_cap_warned = True
                    break
                assigned = assignments.get(idx) or []
                if assigned:
                    bbox = _union_bboxes(assigned)
                else:
                    cap_bbox = cap["bbox"]
                    if cap_bbox[1] > height * 0.45:
                        bbox = [
                            24.0,
                            max(0.0, cap_bbox[1] - height * 0.4),
                            width - 24.0,
                            max(cap_bbox[1] - 2.0, cap_bbox[1] - 10.0),
                        ]
                    else:
                        bbox = [
                            24.0,
                            cap_bbox[3] + 2.0,
                            width - 24.0,
                            min(height, cap_bbox[3] + height * 0.4),
                        ]
                bbox = _clamp_bbox_away_from_captions(bbox, cap["bbox"], page_captions)
                bbox = self._expand_figure_header_text(bbox, page_blocks, page_captions, height)
                bbox = _pad_bbox(bbox, 4.0, width, height)
                bbox = _clamp_bbox_away_from_captions(bbox, cap["bbox"], page_captions)
                self._figure_count += 1
                fig_id = f"fig_{self._figure_count}"
                crop_rel = ""
                crop_path = self.crops_dir / f"{fig_id}.png"
                if self._render_crop(page, bbox, crop_path, width, height, pad=0.0):
                    crop_rel = f"crops/{fig_id}.png"

                panels = self._detect_panels(
                    page,
                    info,
                    bbox,
                    fig_id,
                    width,
                    height,
                    graphic_rects=assigned or graphic_clusters,
                )
                figure = {
                    "id": fig_id,
                    "label": cap["label"],
                    "caption": cap["caption"],
                    "page": page_number,
                    "bbox": _norm_bbox(bbox),
                    "crop_relpath": crop_rel,
                    "panels": panels,
                    "hotspots": [],
                    "analysis": {},
                    "source": "pdf",
                }
                self.figures.append(figure)
                cap["block"]["figure_id"] = fig_id

        # ── sections and blocks ─────────────────────────────────────
        for block in page_blocks:
            block_type = block.get("type")
            if block_type == "heading":
                self._new_section(
                    block.get("text") or "Section",
                    int(block.get("level") or 1),
                    page_number,
                )
                self._add_block(block)
            else:
                self._add_block(block)

        return {
            "page": page_number,
            "width": round(width, 2),
            "height": round(height, 2),
            "scanned": False,
            "block_count": len(page_blocks),
            "removed_header_footer": removed,
        }

    def _expand_figure_header_text(
        self,
        bbox: list[float],
        page_blocks: list[dict[str, Any]],
        page_captions: list[dict[str, Any]],
        height: float,
    ) -> list[float]:
        """Include short non-caption diagram headers sitting directly above a graphic."""
        x0, y0, x1, y1 = [float(v) for v in bbox[:4]]
        max_reach = max(28.0, height * 0.05)
        cap_bottoms = [
            float(c["bbox"][3])
            for c in page_captions
            if c["bbox"][3] <= y0 + 2.0 and min(x1, c["bbox"][2]) - max(x0, c["bbox"][0]) > 6.0
        ]
        ceiling = max(cap_bottoms) + 2.0 if cap_bottoms else max(0.0, y0 - max_reach)
        ceiling = max(ceiling, y0 - max_reach)
        candidates: list[dict[str, Any]] = []
        for b in page_blocks:
            if b.get("type") in ("caption", "equation", "footnote"):
                continue
            bb = b.get("bbox") or [0, 0, 0, 0]
            if bb[3] > y0 + 4.0 or bb[1] < ceiling:
                continue
            if min(x1 + 20.0, bb[2]) - max(x0 - 20.0, bb[0]) <= 0.0:
                continue
            candidates.append(b)
        candidates.sort(key=lambda b: -float(b["bbox"][3]))
        cur_top = y0
        for b in candidates:
            text = _normalize_ws(b.get("text") or "")
            bb = b["bbox"]
            if cur_top - float(bb[3]) > 22.0:
                break
            is_prose = (
                len(text) > 65
                or int(b.get("line_count") or 1) >= 3
                or text.endswith(".")
            )
            is_section_heading = bool(
                re.match(r"^\d+(?:\.\d+)*\.?\s+\S", text)
                or re.match(
                    r"^(abstract|introduction|background|related work|method|methods|"
                    r"experiments?|evaluation|results?|discussion|conclusions?|references|appendix)\b",
                    text,
                    re.IGNORECASE,
                )
            )
            if is_prose or is_section_heading or _CAPTION_RE.match(text):
                break
            x0 = min(x0, float(bb[0]))
            y0 = min(y0, float(bb[1]))
            x1 = max(x1, float(bb[2]))
            cur_top = y0
        return [x0, y0, x1, y1]

    def _detect_panels(
        self,
        page: Any,
        info: dict[str, Any],
        figure_bbox: list[float],
        fig_id: str,
        width: float,
        height: float,
        *,
        graphic_rects: list[list[float]] | None = None,
    ) -> list[dict[str, Any]]:
        labels: list[tuple[str, list[float]]] = []
        for line in info["lines"]:
            match = _PANEL_RE.match(_normalize_ws(line["text"]))
            if not match:
                continue
            bbox = line["bbox"]
            cx = (bbox[0] + bbox[2]) / 2.0
            cy = (bbox[1] + bbox[3]) / 2.0
            if (
                figure_bbox[0] <= cx <= figure_bbox[2]
                and figure_bbox[1] <= cy <= figure_bbox[3]
            ):
                labels.append((match.group(1).lower(), bbox))
        unique: dict[str, list[float]] = {}
        for letter, bbox in labels:
            unique.setdefault(letter, bbox)
        if len(unique) < 2:
            return []
        ordered = sorted(unique.items(), key=lambda item: item[0])
        if len(ordered) > 6:
            ordered = ordered[:6]
        x0, y0, x1, y1 = figure_bbox
        fig_h = max(1.0, y1 - y0)

        def _snap_split_x(low_x: float, high_x: float) -> float:
            mid = (low_x + high_x) / 2.0
            if not graphic_rects:
                return mid
            # Snap to an unoccupied horizontal gap between graphic rects inside (low_x, high_x).
            lo = int(math.floor(max(x0, low_x)))
            hi = int(math.ceil(min(x1, high_x)))
            if hi - lo < 4:
                return mid
            spans = [
                (r[0], r[2])
                for r in graphic_rects
                if min(r[3], y1) - max(r[1], y0) > 4.0 and r[2] > low_x and r[0] < high_x
            ]
            if not spans:
                return mid
            best_pos = mid
            best_gap = -1
            cur = lo
            in_gap = False
            g_start = lo
            while cur <= hi:
                occupied = any(a <= cur <= b for a, b in spans)
                if not occupied and not in_gap:
                    g_start = cur
                    in_gap = True
                elif occupied and in_gap:
                    g_len = cur - g_start
                    if g_len > best_gap:
                        best_gap = g_len
                        best_pos = (g_start + cur) / 2.0
                    in_gap = False
                cur += 1
            if in_gap and (hi - g_start) > best_gap:
                best_pos = (g_start + hi) / 2.0
            return best_pos

        # Group panel labels into visual rows (supports 1D horizontal, 1D vertical, and 2D grids).
        row_tol = max(24.0, fig_h * 0.22)
        by_y = sorted(ordered, key=lambda item: (item[1][1] + item[1][3]) / 2.0)
        rows: list[list[tuple[str, list[float]]]] = []
        for item in by_y:
            cy = (item[1][1] + item[1][3]) / 2.0
            if not rows:
                rows.append([item])
                continue
            prev_cy = sum((b[1] + b[3]) / 2.0 for _, b in rows[-1]) / len(rows[-1])
            if abs(cy - prev_cy) <= row_tol:
                rows[-1].append(item)
            else:
                rows.append([item])

        row_bounds: list[tuple[float, float]] = []
        if len(rows) == 1:
            row_bounds = [(y0, y1)]
        else:
            row_cys = [
                sum((b[1] + b[3]) / 2.0 for _, b in r) / len(r) for r in rows
            ]
            labels_bottom_aligned = (row_cys[-1] - y0) > fig_h * 0.72
            edges = [y0]
            for r_idx in range(len(rows) - 1):
                if labels_bottom_aligned:
                    split_y = max(b[3] for _, b in rows[r_idx]) + 3.0
                else:
                    split_y = (row_cys[r_idx] + row_cys[r_idx + 1]) / 2.0
                edges.append(max(y0 + 8.0, min(y1 - 8.0, split_y)))
            edges.append(y1)
            row_bounds = [(edges[i], edges[i + 1]) for i in range(len(rows))]

        panels: list[dict[str, Any]] = []
        for r_idx, row_items in enumerate(rows):
            py0, py1 = row_bounds[r_idx]
            row_sorted = sorted(row_items, key=lambda item: (item[1][0] + item[1][2]) / 2.0)
            col_cxs = [(b[0] + b[2]) / 2.0 for _, b in row_sorted]
            x_edges = [x0]
            for c_idx in range(len(row_sorted) - 1):
                x_edges.append(_snap_split_x(col_cxs[c_idx], col_cxs[c_idx + 1]))
            x_edges.append(x1)
            for c_idx, (letter, _lb) in enumerate(row_sorted):
                pb = [x_edges[c_idx] + 2.0, py0 + 2.0, x_edges[c_idx + 1] - 2.0, py1 - 2.0]
                if pb[2] - pb[0] < 8 or pb[3] - pb[1] < 8:
                    continue
                crop_rel = ""
                crop_path = self.crops_dir / f"{fig_id}_{letter}.png"
                if self._render_crop(page, pb, crop_path, width, height, pad=0.0):
                    crop_rel = f"crops/{fig_id}_{letter}.png"
                panels.append(
                    {
                        "label": f"({letter})",
                        "bbox": _norm_bbox(pb),
                        "crop_relpath": crop_rel,
                        "analysis": {},
                    }
                )
        panels.sort(key=lambda p: p["label"])
        return panels if len(panels) >= 2 else []

    # ── main ─────────────────────────────────────────────────────────

    def run(self) -> dict[str, Any]:
        page_infos = self.scan_pages()
        for info in page_infos:
            page = self.doc.load_page(int(info["page"]) - 1)
            if info["scanned"]:
                page_number = int(info["page"])
                self.scanned_pages.append(page_number)
                page_dict: dict[str, Any] = {
                    "page": page_number,
                    "width": round(float(info["width"]), 2),
                    "height": round(float(info["height"]), 2),
                    "scanned": True,
                    "scan_reason": info.get("reason") or "",
                    "block_count": 0,
                }
                if self.render_pages:
                    try:
                        pix = page.get_pixmap(dpi=self.page_dpi, alpha=False)
                        out = self.pages_dir / f"page-{page_number:03d}.png"
                        pix.save(str(out))
                        if out.exists():
                            page_dict["page_relpath"] = (
                                f"pages/page-{page_number:03d}.png"
                            )
                    except Exception as exc:  # noqa: BLE001
                        self.warnings.append(
                            f"failed to render scanned page {page_number}: "
                            f"{type(exc).__name__}: {exc}"
                        )
                self.pages.append(page_dict)
            else:
                self.pages.append(self._process_text_page(info, page))

        # References from a References/Bibliography section (supports numbered & author-year).
        references: list[dict[str, Any]] = []
        ref_blocks = [
            b
            for b in self.blocks
            if b.get("type") != "heading"
            and any(
                s.get("id") == b.get("section_id")
                and ("reference" in str(s.get("title") or "").lower() or "bibliography" in str(s.get("title") or "").lower())
                for s in self.sections
            )
        ]
        if ref_blocks:
            joined_chunks: list[tuple[str, str]] = []
            bracket_start_re = re.compile(r"^\[(\d{1,3})\]\s*")
            num_dot_re = re.compile(r"^(\d{1,3})\.\s+(?=[A-Z])")
            author_year_re = re.compile(r"^[A-Z][A-Za-z'’\-]+,\s+[A-Z]")
            has_numbered = any(
                bracket_start_re.match(_normalize_ws(b.get("text") or ""))
                or num_dot_re.match(_normalize_ws(b.get("text") or ""))
                for b in ref_blocks
            )
            cur_label = ""
            cur_text = ""
            prev_x0: float | None = None
            for b in ref_blocks:
                raw_text = _normalize_ws(b.get("text") or "")
                if not raw_text:
                    continue
                bx0 = float((b.get("bbox") or [0.0])[0])
                if has_numbered:
                    # Split only at entry-starting markers (not inline citations like "[41]").
                    split_pieces = re.split(
                        r"(?:(?<=^)|(?<=[.!?]\s))(?=\[\d{1,3}\]\s+[A-Z])",
                        raw_text,
                    )
                    for piece in split_pieces:
                        piece = piece.strip()
                        if not piece:
                            continue
                        m_br = bracket_start_re.match(piece)
                        m_nd = num_dot_re.match(piece) if not m_br else None
                        if m_br:
                            if cur_text:
                                joined_chunks.append((cur_label, cur_text))
                            cur_label = f"[{m_br.group(1)}]"
                            cur_text = piece
                        elif m_nd:
                            if cur_text:
                                joined_chunks.append((cur_label, cur_text))
                            cur_label = f"[{m_nd.group(1)}]"
                            cur_text = piece
                        else:
                            if cur_text:
                                cur_text = _join_lines([cur_text, piece])
                            else:
                                cur_label = ""
                                cur_text = piece
                else:
                    hanging_start = prev_x0 is not None and bx0 < prev_x0 - 4.0
                    is_new = bool(author_year_re.match(raw_text)) or hanging_start
                    if is_new and cur_text:
                        joined_chunks.append((cur_label, cur_text))
                        cur_label = ""
                        cur_text = raw_text
                    elif cur_text:
                        cur_text = _join_lines([cur_text, raw_text])
                    else:
                        cur_text = raw_text
                    if prev_x0 is None or bx0 < prev_x0:
                        prev_x0 = bx0
            if cur_text:
                joined_chunks.append((cur_label, cur_text))
            for index, (label, chunk) in enumerate(joined_chunks[:300]):
                references.append(
                    {
                        "id": f"ref_{index + 1}",
                        "label": label or f"[{index + 1}]",
                        "raw": chunk[:2000],
                    }
                )

        if not self.sections:
            self._new_section("Paper", 1, 1)
        # Ensure the default section holds blocks when no headings were found.
        if self.sections and not any(s.get("blocks") for s in self.sections):
            self.sections[0]["blocks"] = [b["id"] for b in self.blocks]
            for block in self.blocks:
                block["section_id"] = self.sections[0]["id"]

        # Metadata from PDF info dict (best effort).
        info = {}
        try:
            info = self.doc.metadata or {}
        except Exception:
            info = {}
        title = _normalize_ws(info.get("title") or "")
        if not title or _BAD_TITLE_RE.search(title) or _ARXIV_STAMP_RE.search(title):
            # Multi-line title heuristic matching acquire.py (skipping stamps/preprint notes).
            usable_lines: list[tuple[float, float, str]] = []
            if page_infos:
                for line in page_infos[0].get("lines") or []:
                    if _is_vertical_margin_stamp(line, float(page_infos[0]["width"])):
                        continue
                    text = _normalize_ws(line.get("text") or "")
                    low = text.lower()
                    if (
                        not text
                        or _ARXIV_STAMP_RE.search(text)
                        or _BAD_TITLE_RE.search(text)
                        or low.startswith("published as")
                        or low.startswith("preprint")
                    ):
                        continue
                    usable_lines.append(
                        (
                            round(float(line["bbox"][1]), 1),
                            float(line.get("size") or 0.0),
                            text,
                        )
                    )
            if usable_lines:
                max_size = max(size for _y, size, _t in usable_lines)
                candidates = sorted(
                    [(y, size, text) for y, size, text in usable_lines if size >= max_size * 0.92],
                    key=lambda item: (item[0], -item[1]),
                )
                chosen: list[str] = []
                last_y: float | None = None
                for y, _size, text in candidates[:3]:
                    if last_y is not None and y - last_y > 42.0:
                        break
                    if 4 <= len(text) <= 320 and not _BAD_TITLE_RE.search(text) and not _ARXIV_STAMP_RE.search(text):
                        chosen.append(text)
                        last_y = y
                    if len(chosen) >= 2 and sum(len(c) for c in chosen) > 90:
                        break
                if chosen:
                    title = " ".join(chosen)[:320]
            if not title or _BAD_TITLE_RE.search(title) or _ARXIV_STAMP_RE.search(title):
                title = ""
        authors = [
            _normalize_ws(part)
            for part in re.split(r"[;,]+", str(info.get("author") or ""))
            if _normalize_ws(part)
        ]
        # Never treat PDF creationDate/modDate as authoritative publication year.
        pdf_date_year = ""
        date_text = str(info.get("creationDate") or info.get("modDate") or "")
        year_match = re.search(r"(19|20)\d{2}", date_text)
        if year_match:
            pdf_date_year = year_match.group(0)
        doi = ""
        first_pages_text = " ".join(
            str(b.get("text") or "") for b in self.blocks if b.get("page") in (1, 2)
        )
        doi_match = re.search(r"10\.\d{4,9}/[^\s\"<>]+", first_pages_text)
        if doi_match:
            doi = doi_match.group(0).rstrip(".,;)]}>'\"")
        metadata = {
            "title": title,
            "authors": authors,
            "abstract": "",
            "year": "",
            "year_source": "pdf_date" if pdf_date_year else "",
            "pdf_date_year": pdf_date_year,
            "venue": "",
            "doi": doi,
            "arxiv_id": self.detected_arxiv_id,
            "pdf_sha256": "",
            "source_kind": "pdf",
            "source_ref": "",
            "categories": [],
        }
        processed_pages = len(self.pages)
        if processed_pages and len(self.scanned_pages) == processed_pages:
            quality_tier = "scanned"
        elif self.scanned_pages:
            quality_tier = "hybrid"
        else:
            quality_tier = "born_digital"
        source = {
            "kind": "pdf",
            "parser": "pdf_worker",
            "page_count": processed_pages,
            "scanned_pages": sorted(set(self.scanned_pages)),
            "quality_tier": quality_tier,
            "warnings": list(self.warnings),
        }
        return {
            "schema_version": 1,
            "paper_id": self.paper_id,
            "metadata": metadata,
            "source": source,
            "pages": self.pages,
            "sections": self.sections,
            "blocks": self.blocks,
            "figures": self.figures,
            "tables": self.tables,
            "equations": self.equations,
            "references": references,
            "warnings": list(self.warnings),
        }


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw or "{}")
        pdf_path = payload.get("pdf_path")
        out_dir = payload.get("out_dir")
        if not pdf_path or not out_dir:
            sys.stderr.write("pdf_worker requires pdf_path and out_dir\n")
            return 2
        if not os.path.exists(str(pdf_path)):
            sys.stderr.write("pdf file not found\n")
            return 2
        try:
            doc = fitz.open(str(pdf_path))
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write(f"could not open PDF: {type(exc).__name__}: {exc}\n")
            return 1
        try:
            if getattr(doc, "needs_pass", False):
                sys.stderr.write("PDF is encrypted and requires a password\n")
                return 1
            extractor = PaperExtractor(doc, payload)
            result = extractor.run()
        finally:
            try:
                doc.close()
            except Exception:
                pass
        sys.stdout.write(json.dumps(result, ensure_ascii=False))
        sys.stdout.flush()
        return 0
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        import traceback

        traceback.print_exc(file=sys.stderr)
        sys.stderr.write(f"pdf_worker failed: {type(exc).__name__}: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
