"""Structured source parsers (arXiv HTML / LaTeXML, JATS XML) and merging.

Source-first ingestion: when arXiv HTML5 or PMC JATS XML exists, its native
text, sections, LaTeX equations and tables are preferred; the PDF parse still
supplies composited figure/table/equation crops and scanned-page metadata.
"""

from __future__ import annotations

import copy
import html as html_lib
import re
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Any, Iterable

_WS_RE = re.compile(r"\s+")
_LABEL_NUM_PAT = r"(?:[SA]\d+[A-Za-z]?|\d+[A-Za-z]?|[IVXLC]{1,6})"
_ROMAN_RE = re.compile(
    r"^(?=[MDCLXVI])M{0,1}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})$"
)
_LABEL_RE = re.compile(
    rf"^\s*(?P<kind>figure|fig\.?|table|equation|eq\.?)\s*"
    rf"(?P<num>{_LABEL_NUM_PAT})?\s*[:.\-—]?\s*",
    re.IGNORECASE,
)
_CAPTION_PREFIX_RE = re.compile(
    rf"^\s*(?P<kind>figure|fig\.?|table)\s*(?P<num>{_LABEL_NUM_PAT})\s*[:.\-—–]?\s*",
    re.IGNORECASE,
)
_CAPTION_NUM_CASE_RE = re.compile(
    r"^\s*(?:figure|fig\.?|table)\s*(?P<num>[SA]\d+[A-Za-z]?|\d+[A-Za-z]?|[IVXLC]{1,6})\s*(?P<sep>[:.\-—–])?",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")
_DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"<>]+", re.IGNORECASE)
_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}


def _roman_to_int(token: str) -> int | None:
    if not token or not _ROMAN_RE.fullmatch(token):
        return None
    values = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
    total = 0
    prev = 0
    for ch in reversed(token):
        val = values[ch]
        if val < prev:
            total -= val
        else:
            total += val
            prev = val
    return total if 1 <= total <= 3999 else None


def _clean_equation_latex(latex: str) -> str:
    """Remove duplicate ``\\displaystyle`` and clean leading ``\\text{where}~`` spacing."""
    text = _normalize_ws(latex)
    if not text:
        return ""
    text = re.sub(r"\\displaystyle\b\s*", "", text)
    text = re.sub(
        r"^\s*(?:\\(?:text|mathrm)\{\s*where\s*\}|where)\s*(?:~|\\[,;:!]|\\q?quad|\s)+",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"(?<!\\)~+", " ", text)
    return _normalize_ws(text)


def _wrap_inline_math(raw: str) -> str:
    tex = _normalize_ws(raw)
    if not tex:
        return ""
    if (tex.startswith("$") and tex.endswith("$")) or (
        tex.startswith(r"\(") and tex.endswith(r"\)")
    ):
        return f" {tex} "
    return f" ${tex}$ "


def _disambiguate_eq_number(raw_num: str, used_nums: set[str]) -> str:
    """Preserve raw equation number on collision by appending a letter suffix."""
    if raw_num not in used_nums:
        return raw_num
    for suffix in "bcdefghijklmnopqrstuvwxyz":
        candidate = f"{raw_num}{suffix}"
        if candidate not in used_nums:
            return candidate
    idx = 2
    while f"{raw_num}-{idx}" in used_nums:
        idx += 1
    return f"{raw_num}-{idx}"


def _normalize_ws(value: Any) -> str:
    return _WS_RE.sub(" ", str(value or "")).strip()


def _strip_html_tags(value: str) -> str:
    return _normalize_ws(re.sub(r"<[^>]+>", " ", str(value or "")))


# ── tiny tolerant HTML DOM ───────────────────────────────────────────


class _Node:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag: str, attrs: dict[str, str]) -> None:
        self.tag = tag
        self.attrs = attrs
        self.children: list[_Node | str] = []

    @property
    def classes(self) -> set[str]:
        return set((self.attrs.get("class") or "").lower().split())


class _DomBuilder(HTMLParser):
    VOID = {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("root", {})
        self.stack: list[_Node] = [self.root]

    def handle_starttag(self, tag: str, attrs: Iterable[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        node = _Node(
            tag, {str(k).lower(): str(v or "") for k, v in attrs}
        )
        self.stack[-1].children.append(node)
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_startendtag(
        self, tag: str, attrs: Iterable[tuple[str, str | None]]
    ) -> None:
        tag = tag.lower()
        node = _Node(
            tag, {str(k).lower(): str(v or "") for k, v in attrs}
        )
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        for idx in range(len(self.stack) - 1, 0, -1):
            if self.stack[idx].tag == tag:
                del self.stack[idx:]
                return

    def handle_data(self, data: str) -> None:
        if data:
            self.stack[-1].children.append(data)


def _iter_nodes(node: _Node) -> Iterable[_Node]:
    yield node
    for child in node.children:
        if isinstance(child, _Node):
            yield from _iter_nodes(child)


def _find_first(node: _Node, predicate: Any) -> _Node | None:
    for item in _iter_nodes(node):
        if item is node:
            continue
        if predicate(item):
            return item
    return None


def _find_all(node: _Node, predicate: Any) -> list[_Node]:
    return [item for item in _iter_nodes(node) if item is not node and predicate(item)]


def _raw_text(node: _Node) -> str:
    parts: list[str] = []
    for child in node.children:
        if isinstance(child, str):
            parts.append(child)
        else:
            parts.append(_raw_text(child))
    return "".join(parts)


def _node_text(
    node: _Node,
    *,
    skip_classes: tuple[str, ...] = (),
    wrap_math: bool = True,
) -> str:
    parts: list[str] = []

    def rec(item: _Node | str) -> None:
        if isinstance(item, str):
            parts.append(item)
            return
        classes = item.classes
        if any(skip in classes for skip in skip_classes):
            return
        if item.tag in ("script", "style", "annotation"):
            return
        if item.tag == "math":
            is_inline = wrap_math and item.attrs.get("display") != "block"
            alt = item.attrs.get("alttext", "").strip()
            if alt:
                parts.append(_wrap_inline_math(alt) if is_inline else f" {alt} ")
                return
            ann = _find_first(
                item,
                lambda n: n.tag == "annotation"
                and ("tex" in (n.attrs.get("encoding") or "").lower()),
            )
            if ann is not None:
                raw_ann = _raw_text(ann)
                parts.append(_wrap_inline_math(raw_ann) if is_inline else f" {raw_ann} ")
                return
            raw_m = _raw_text(item)
            parts.append(_wrap_inline_math(raw_m) if is_inline else f" {raw_m} ")
            return
        if item.tag in ("img", "br", "hr"):
            parts.append(" ")
            return
        for child in item.children:
            rec(child)

    rec(node)
    return _normalize_ws("".join(parts))


_HTML_TABLE_TAGS = {
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "td",
    "th",
    "caption",
    "colgroup",
    "col",
}


def _serialize_table_html(node: _Node) -> str:
    """Serialize a table DOM node preserving formatting/significance stars."""
    parts: list[str] = []

    def walk(item: _Node | str) -> None:
        if isinstance(item, str):
            parts.append(html_lib.escape(item))
            return
        tag = item.tag
        classes = item.classes
        if tag in ("script", "style"):
            return
        if tag == "math":
            alt = item.attrs.get("alttext", "").strip()
            if not alt:
                ann = _find_first(
                    item,
                    lambda n: n.tag == "annotation"
                    and ("tex" in (n.attrs.get("encoding") or "").lower()),
                )
                alt = _raw_text(ann).strip() if ann is not None else _raw_text(item).strip()
            if alt:
                parts.append(html_lib.escape(alt))
            return
        if tag in ("br",):
            parts.append("<br>")
            return
        if tag in ("b", "bold", "strong") or (
            tag == "span" and any("bold" in c for c in classes)
        ):
            parts.append("<b>")
            for child in item.children:
                walk(child)
            parts.append("</b>")
            return
        if tag in ("i", "italic", "em") or (
            tag == "span" and any("italic" in c for c in classes)
        ):
            parts.append("<i>")
            for child in item.children:
                walk(child)
            parts.append("</i>")
            return
        if tag in ("u", "underline") or (
            tag == "span" and any("underline" in c for c in classes)
        ):
            parts.append("<u>")
            for child in item.children:
                walk(child)
            parts.append("</u>")
            return
        if tag in ("sub", "sup"):
            parts.append(f"<{tag}>")
            for child in item.children:
                walk(child)
            parts.append(f"</{tag}>")
            return
        if tag in _HTML_TABLE_TAGS:
            attrs = []
            for key in ("colspan", "rowspan", "scope", "align"):
                value = item.attrs.get(key)
                if value:
                    attrs.append(f' {key}="{html_lib.escape(str(value))}"')
            parts.append(f"<{tag}{''.join(attrs)}>")
            for child in item.children:
                walk(child)
            parts.append(f"</{tag}>")
            return
        if tag in ("graphic", "inline-graphic", "object", "image"):
            return
        for child in item.children:
            walk(child)

    walk(node)
    output = "".join(parts)
    return output


# ── arXiv HTML / LaTeXML parser ──────────────────────────────────────


def _make_block(
    block_id: str, block_type: str, text: str, *, page: int = 1, source: str = "html"
) -> dict[str, Any]:
    return {
        "id": block_id,
        "type": block_type,
        "text": _normalize_ws(text),
        "page": page,
        "source": source,
    }


def _clean_author_name(raw: str) -> str:
    text = _normalize_ws(raw)
    text = re.sub(r"\d*\s*footnotemark\s*:?\s*\d*", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+\d+\s*$", "", text)
    text = _normalize_ws(text).strip(" ,;:-")
    return text


def parse_arxiv_html(html: str | bytes, *, paper_id: str) -> dict[str, Any]:
    """Parse arXiv HTML5/LaTeXML into source-first partial IR."""
    if isinstance(html, (bytes, bytearray)):
        text_html = bytes(html).decode("utf-8", errors="replace")
    else:
        text_html = str(html or "")
    builder = _DomBuilder()
    try:
        builder.feed(text_html)
        builder.close()
    except Exception:
        # HTMLParser is tolerant; keep whatever DOM was built.
        pass
    root = builder.root
    warnings: list[str] = []

    meta_map: dict[str, list[str]] = {}
    for meta in _find_all(root, lambda n: n.tag == "meta"):
        name = (
            meta.attrs.get("name")
            or meta.attrs.get("property")
            or meta.attrs.get("http-equiv")
            or ""
        ).lower()
        content = _normalize_ws(meta.attrs.get("content") or "")
        if name and content:
            meta_map.setdefault(name, []).append(content)

    def meta_one(*names: str) -> str:
        for name in names:
            values = meta_map.get(name.lower())
            if values:
                return values[0]
        return ""

    title = meta_one("citation_title", "dc.title", "og:title")
    if not title:
        title_node = _find_first(
            root,
            lambda n: "ltx_title_document" in n.classes
            or (n.tag == "h1" and "ltx_title" in n.classes),
        )
        if title_node is not None:
            title = _node_text(title_node)
    if not title:
        title_node = _find_first(root, lambda n: n.tag == "title")
        if title_node is not None:
            title = _node_text(title_node)
    title_fallback_node: _Node | None = None
    if not title:
        first_heading = _find_first(
            root, lambda n: n.tag in ("h1", "h2") and bool(_node_text(n))
        )
        if first_heading is not None:
            title = _node_text(first_heading)
            title_fallback_node = first_heading

    authors: list[str] = []
    for value in meta_map.get("citation_author", []):
        cleaned = _clean_author_name(value)
        if cleaned and cleaned not in authors:
            authors.append(cleaned)
    if not authors:
        for node in _find_all(root, lambda n: "ltx_personname" in n.classes):
            name = _clean_author_name(
                _node_text(
                    node,
                    skip_classes=(
                        "ltx_note",
                        "ltx_note_mark",
                        "ltx_note_outer",
                        "ltx_note_content",
                        "ltx_role_footnotemark",
                    ),
                )
            )
            if name and name not in authors:
                authors.append(name)

    abstract = meta_one("citation_abstract", "dc.description")
    if not abstract:
        abstract_node = _find_first(root, lambda n: "ltx_abstract" in n.classes)
        if abstract_node is not None:
            abstract = _node_text(
                abstract_node, skip_classes=("ltx_title", "ltx_tag")
            )
            abstract = re.sub(r"^abstract\s*", "", abstract, flags=re.IGNORECASE)

    year = ""
    year_match = _YEAR_RE.search(
        meta_one("citation_publication_date", "citation_date", "citation_online_date", "dc.date")
    )
    if year_match:
        year = year_match.group(0)
    doi = meta_one("citation_doi")
    if not doi:
        doi_match = _DOI_RE.search(abstract)
        if doi_match:
            doi = doi_match.group(0).rstrip(".,;)]}>'\"")
    arxiv_id = meta_one("citation_arxiv_id", "citation_arxiv")
    categories: list[str] = []
    for value in meta_map.get("citation_category", []):
        if value and value not in categories:
            categories.append(value)

    blocks: list[dict[str, Any]] = []
    sections: list[dict[str, Any]] = []
    figures: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    equations: list[dict[str, Any]] = []
    references: list[dict[str, Any]] = []

    state: dict[str, Any] = {
        "current_section": None,
        "block_count": 0,
        "section_count": 0,
        "figure_count": 0,
        "table_count": 0,
        "equation_count": 0,
        "ref_count": 0,
        "last_context": "",
        "used_eq_numbers": set(),
        "has_ltx_structure": bool(
            _find_first(
                root,
                lambda n: any(
                    c in n.classes
                    for c in ("ltx_document", "ltx_section", "ltx_abstract", "ltx_article", "ltx_p")
                ),
            )
        ),
    }

    def add_section(title_text: str, level: int = 1) -> dict[str, Any]:
        state["section_count"] += 1
        section = {
            "id": f"sec_{state['section_count']:03d}",
            "title": _normalize_ws(title_text) or f"Section {state['section_count']}",
            "level": max(1, min(4, int(level or 1))),
            "page": 1,
            "blocks": [],
        }
        sections.append(section)
        state["current_section"] = section
        return section

    def ensure_section() -> dict[str, Any]:
        if state["current_section"] is None:
            return add_section("Paper", 1)
        return state["current_section"]

    def add_block(block_type: str, text_value: str) -> dict[str, Any] | None:
        text_clean = _normalize_ws(text_value)
        if not text_clean:
            return None
        lowered = text_clean.lower()
        if any(
            marker in lowered
            for marker in (
                "why html?",
                "back to abstract download pdf",
                "provided proper attribution is provided, google hereby grants",
                "license: arxiv.org perpetual non-exclusive license",
            )
        ):
            return None
        state["block_count"] += 1
        block = _make_block(
            f"blk_{state['block_count']:04d}", block_type, text_clean
        )
        blocks.append(block)
        ensure_section()["blocks"].append(block["id"])
        if block_type == "paragraph":
            state["last_context"] = text_clean[:500]
        return block

    def next_figure_id() -> str:
        state["figure_count"] += 1
        return f"fig_{state['figure_count']}"

    def next_table_id() -> str:
        state["table_count"] += 1
        return f"tbl_{state['table_count']}"

    def next_equation_id() -> str:
        state["equation_count"] += 1
        return f"eq_{state['equation_count']}"

    def label_from_text(text_value: str, default_kind: str) -> tuple[str, str]:
        match = _CAPTION_PREFIX_RE.match(text_value)
        if match:
            kind = "Figure" if match.group("kind").lower().startswith("fig") else "Table"
            num = match.group("num")
            if num.isalpha() and not _ROMAN_RE.fullmatch(num):
                return f"{default_kind} {state['figure_count'] if default_kind == 'Figure' else state['table_count']}", text_value.strip()
            rest = text_value[match.end() :].strip()
            return f"{kind} {num}", rest or text_value.strip()
        return f"{default_kind} {state['figure_count'] if default_kind == 'Figure' else state['table_count']}", text_value.strip()

    def handle_equation_container(node: _Node) -> None:
        if any(c in node.classes for c in ("ltx_equationgroup", "ltx_eqn_table")):
            child_eqs = [
                n
                for n in _iter_nodes(node)
                if n is not node and "ltx_equation" in n.classes
            ]
            if child_eqs:
                for child in child_eqs:
                    handle_single_equation(child)
                return
        handle_single_equation(node)

    def handle_single_equation(node: _Node) -> None:
        latex_parts: list[str] = []
        for math_node in _find_all(node, lambda n: n.tag == "math"):
            alt = math_node.attrs.get("alttext", "").strip()
            if alt:
                latex_parts.append(alt)
                continue
            ann = _find_first(
                math_node,
                lambda n: n.tag == "annotation"
                and ("tex" in (n.attrs.get("encoding") or "").lower()),
            )
            if ann is not None:
                latex_parts.append(_raw_text(ann).strip())
                continue
            raw = _raw_text(math_node).strip()
            if raw:
                latex_parts.append(raw)
        if not latex_parts:
            ann = _find_first(
                node,
                lambda n: n.tag == "annotation"
                and ("tex" in (n.attrs.get("encoding") or "").lower()),
            )
            if ann is not None:
                latex_parts.append(_raw_text(ann).strip())
        latex = _clean_equation_latex(" ".join(part for part in latex_parts if part))
        if not latex:
            return
        label_node = _find_first(
            node,
            lambda n: "ltx_tag" in n.classes
            or "ltx_eqno" in n.classes
            or "eqno" in n.classes,
        )
        label = _node_text(label_node, wrap_math=False) if label_node is not None else ""
        if not label:
            # Strip trailing equation number from raw tag text.
            raw_text = _node_text(node, wrap_math=False)
            match = re.search(r"(\(\d+[a-z]?\))\s*$", raw_text)
            if match:
                label = match.group(1)
        if not label:
            label = f"({state['equation_count'] + 1})"
        label = _normalize_ws(label)
        if not label.startswith("(") and re.fullmatch(r"\d+[a-z]?", label):
            label = f"({label})"
        raw_label = label
        match_num = re.search(r"\d+[a-z]?", label)
        num_token = match_num.group(0) if match_num else ""
        if not num_token:
            num_token = str(state["equation_count"] + 1)
            label = f"({num_token})"
            raw_label = label
        used_nums: set[str] = state["used_eq_numbers"]
        collision = num_token in used_nums
        if collision:
            num_token = _disambiguate_eq_number(num_token, used_nums)
            label = f"({num_token})"
        used_nums.add(num_token)
        eq_id = next_equation_id()
        terms: list[str] = []
        for token in re.findall(r"[A-Za-z][A-Za-z0-9_]*", latex):
            if len(token) == 1 and token.lower() not in ("x", "y", "z", "e", "n"):
                continue
            if token not in terms:
                terms.append(token)
        eq_entry: dict[str, Any] = {
            "id": eq_id,
            "label": label,
            "display_number": label.strip("()"),
            "page": 1,
            "bbox": [],
            "raw_latex": latex,
            "latex": latex,
            "context": state["last_context"],
            "terms": terms[:24],
            "crop_relpath": "",
            "source_route": "source_html",
            "verification": {},
        }
        if collision:
            eq_entry["raw_label"] = raw_label
        equations.append(eq_entry)

    def handle_figure_or_table(node: _Node, *, table_hint: bool = False) -> None:
        classes = node.classes
        caption_nodes = [
            n
            for n in _iter_nodes(node)
            if n is not node
            and (n.tag in ("figcaption", "caption") or "ltx_caption" in n.classes)
        ]
        caption_text = ""
        if caption_nodes:
            caption_text = _node_text(caption_nodes[0])
        is_table = (
            table_hint
            or "ltx_table" in classes
            or node.tag == "table"
            or bool(re.match(r"^\s*table\b", caption_text, re.IGNORECASE))
        )
        if is_table:
            state["table_count"] += 1
            table_id = f"tbl_{state['table_count']}"
            label, caption = label_from_text(caption_text, "Table")
            if not caption_text:
                # Look for a table label elsewhere in wrapper.
                label_node = _find_first(node, lambda n: "ltx_tag" in n.classes)
                if label_node is not None:
                    label = _node_text(label_node) or label
                    label = re.sub(r"[:.\s]+$", "", label)
                    if not re.match(r"(?i)^table\b", label):
                        label = f"Table {label}"
            table_node = (
                node
                if node.tag == "table"
                else _find_first(node, lambda n: n.tag == "table")
            )
            table_html = _serialize_table_html(table_node) if table_node is not None else ""
            if "<table" not in table_html.lower():
                table_html = f"<table><tr><td>{html_lib.escape(caption)}</td></tr></table>"
            footnotes: list[str] = []
            for note_node in _find_all(
                node,
                lambda n: any(
                    c in n.classes
                    for c in (
                        "ltx_footnote",
                        "ltx_note_content",
                        "ltx_table_footnote",
                        "ltx_tabular_note",
                    )
                )
                or n.tag == "tfoot",
            ):
                note_text = _node_text(note_node)
                if note_text and note_text not in footnotes:
                    footnotes.append(note_text[:500])
            if table_node is not None and not footnotes:
                seen_tbl = False
                for sub in node.children:
                    if not isinstance(sub, _Node):
                        continue
                    if sub is table_node or _find_first(sub, lambda n: n is table_node) is not None:
                        seen_tbl = True
                        continue
                    if not seen_tbl:
                        continue
                    if sub.tag in ("figcaption", "caption") or "ltx_caption" in sub.classes:
                        continue
                    if sub.tag in ("p", "div", "small", "aside"):
                        note_text = _node_text(sub)
                        if note_text and note_text not in footnotes:
                            footnotes.append(note_text[:500])
            tables.append(
                {
                    "id": table_id,
                    "label": _normalize_ws(label) or f"Table {state['table_count']}",
                    "caption": _normalize_ws(caption),
                    "page": 1,
                    "bbox": [],
                    "crop_relpath": "",
                    "html": table_html,
                    "units": "",
                    "footnotes": footnotes,
                    "analysis": {},
                    "source": "html",
                }
            )
            return
        state["figure_count"] += 1
        fig_id = f"fig_{state['figure_count']}"
        label, caption = label_from_text(caption_text, "Figure")
        figures.append(
            {
                "id": fig_id,
                "label": _normalize_ws(label) or f"Figure {state['figure_count']}",
                "caption": _normalize_ws(caption),
                "page": 1,
                "bbox": [],
                "crop_relpath": "",
                "panels": [],
                "hotspots": [],
                "analysis": {},
                "source": "html",
            }
        )

    def collect_bibliography(container: _Node) -> None:
        items = [
            n for n in _iter_nodes(container) if "ltx_bibitem" in n.classes
        ]
        if not items:
            items = [
                child
                for child in container.children
                if isinstance(child, _Node) and child.tag == "li"
            ]
        for item in items:
            if state["ref_count"] >= 400:
                break
            tag_node = _find_first(item, lambda n: "ltx_tag" in n.classes)
            raw = _node_text(item)
            if not raw:
                continue
            label = _node_text(tag_node) if tag_node is not None else ""
            if label and raw.startswith(label):
                raw = raw[len(label) :].strip()
            if not label:
                match = re.match(r"^\[(\d+[A-Za-z]?)\]", raw)
                if match:
                    label = f"[{match.group(1)}]"
            state["ref_count"] += 1
            references.append(
                {
                    "id": f"ref_{state['ref_count']}",
                    "label": _normalize_ws(label) or f"[{state['ref_count']}]",
                    "raw": raw[:2000],
                }
            )

    def heading_level(node: _Node) -> int:
        classes = node.classes
        if any("subsubsection" in c for c in classes):
            return 3
        if any("subsection" in c for c in classes):
            return 2
        if "ltx_title_section" in classes:
            return 1
        if node.tag in _HEADING_TAGS:
            return min(4, max(1, int(node.tag[1])))
        return 1

    def dispatch(child: _Node) -> None:
        tag = child.tag
        classes = child.classes
        if tag in ("script", "style", "head", "nav", "footer", "dialog", "template", "noscript", "header"):
            return
        node_id = (child.attrs.get("id") or "").lower()
        if node_id in ("infobox", "watermark-tr", "license-tr"):
            return
        if any(
            "modal" in c
            or "ltx_page_header" in c
            or "ltx_page_footer" in c
            or "arxiv-html" in c
            or "ds-site" in c
            or "infobox" in c
            for c in classes
        ):
            return
        if "ltx_title_document" in classes or tag == "title":
            return
        if title_fallback_node is not None and child is title_fallback_node:
            return
        if "ltx_authors" in classes:
            return
        if "ltx_bibliography" in classes or "ltx_biblist" in classes:
            collect_bibliography(child)
            return
        if "ltx_bibitem" in classes:
            collect_bibliography(child)
            return
        if tag in _HEADING_TAGS:
            title_text = _node_text(child)
            if title_text and title_text.strip().lower() not in (
                "report github issue",
                "menu",
                "navigation",
            ):
                add_section(title_text, heading_level(child))
            return
        if any(
            c in classes
            for c in (
                "ltx_equation",
                "ltx_equationgroup",
                "ltx_displaymath",
                "ltx_eqn_table",
            )
        ) or (tag == "math" and child.attrs.get("display") == "block"):
            handle_equation_container(child)
            return
        if tag == "figure" or "ltx_figure" in classes or "ltx_table" in classes:
            handle_figure_or_table(child)
            return
        if tag == "table":
            # Real tables live inside <figure class="ltx_table">; bare layout
            # tables (class ltx_tabular outside a figure) are skipped unless
            # they carry their own caption.
            has_caption = (
                _find_first(
                    child,
                    lambda n: n.tag == "caption" or "ltx_caption" in n.classes,
                )
                is not None
            )
            if has_caption:
                handle_figure_or_table(child, table_hint=True)
            return
        if "ltx_abstract" in classes:
            current = state.get("current_section")
            if (
                state["section_count"] == 0
                or (isinstance(current, dict) and current.get("title") in ("Paper", "Abstract") and not blocks)
            ):
                add_section("Abstract", 1)
            for sub in child.children:
                if not isinstance(sub, _Node):
                    continue
                if "ltx_title" in sub.classes or "ltx_tag" in sub.classes:
                    continue
                if sub.tag in ("p", "div") or "ltx_p" in sub.classes:
                    add_block("paragraph", _node_text(sub))
                else:
                    dispatch(sub)
            return
        if tag == "citation" or (tag == "span" and "ltx_cite" in classes):
            cite_text = _node_text(child, wrap_math=False)
            if cite_text:
                if blocks and blocks[-1].get("type") == "paragraph":
                    blocks[-1]["text"] = _normalize_ws(blocks[-1]["text"] + " " + cite_text)
                else:
                    add_block("paragraph", cite_text)
            return
        if any("ltx_tag" in c for c in classes) and tag in ("span", "td"):
            return
        if tag in ("p", "li", "blockquote") or "ltx_p" in classes:
            text_value = _node_text(child)
            if text_value:
                add_block("paragraph", text_value)
            return
        if tag in ("div", "section", "article", "main", "body", "td", "dd"):
            block_tags = {
                "p",
                "div",
                "section",
                "article",
                "figure",
                "table",
                "h1",
                "h2",
                "h3",
                "h4",
                "h5",
                "h6",
                "ul",
                "ol",
                "li",
                "dl",
            }
            has_block = any(
                desc.tag in block_tags for desc in _iter_nodes(child) if desc is not child
            )
            if not has_block:
                text_value = _node_text(child)
                if text_value:
                    add_block("paragraph", text_value)
                return
        visit(child)

    def visit(node: _Node) -> None:
        for child in node.children:
            if isinstance(child, _Node):
                dispatch(child)

    visit(root)

    if not sections:
        add_section("Paper", 1)
    if not sections[0]["blocks"] and blocks:
        sections[0]["blocks"] = [b["id"] for b in blocks]

    metadata = {
        "title": title,
        "authors": authors,
        "abstract": abstract,
        "year": year,
        "venue": "",
        "doi": doi,
        "arxiv_id": arxiv_id,
        "pdf_sha256": "",
        "source_kind": "arxiv_html",
        "source_ref": arxiv_id,
        "categories": categories,
    }
    source = {
        "kind": "arxiv_html",
        "parser": "source_arxiv_html",
        "page_count": 0,
        "scanned_pages": [],
        "quality_tier": "born_digital",
        "has_ltx_structure": bool(state["has_ltx_structure"]),
        "warnings": warnings,
    }
    if not blocks:
        warnings.append("arXiv HTML contained no extractable paragraphs")
    return {
        "schema_version": 1,
        "paper_id": paper_id,
        "metadata": metadata,
        "source": source,
        "pages": [],
        "sections": sections,
        "blocks": blocks,
        "figures": figures,
        "tables": tables,
        "equations": equations,
        "symbols": [],
        "equation_edges": [],
        "references": references,
        "warnings": warnings,
    }


# ── JATS XML parser ──────────────────────────────────────────────────


def _strip_namespaces(root: ET.Element) -> None:
    for elem in root.iter():
        if isinstance(elem.tag, str) and "}" in elem.tag:
            elem.tag = elem.tag.split("}", 1)[1]
        if elem.attrib:
            cleaned = {}
            for key, value in elem.attrib.items():
                local = key.split("}", 1)[-1]
                cleaned[local] = value
            elem.attrib.clear()
            elem.attrib.update(cleaned)


def _text_of(elem: ET.Element | None) -> str:
    if elem is None:
        return ""
    return _normalize_ws("".join(elem.itertext()))


def _first(elem: ET.Element | None, path: str) -> ET.Element | None:
    if elem is None:
        return None
    return elem.find(path)


def _all(elem: ET.Element | None, path: str) -> list[ET.Element]:
    if elem is None:
        return []
    return list(elem.findall(path))


_JATS_TABLE_TAGS = {
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "td",
    "th",
    "caption",
    "colgroup",
    "col",
}


def _jats_element_to_html(elem: ET.Element) -> str:
    parts: list[str] = []

    def walk(node: ET.Element) -> None:
        tag = node.tag
        if tag in ("script", "style", "graphic", "inline-graphic", "object"):
            return
        if tag in ("bold", "b", "strong"):
            parts.append("<b>")
            _walk_children(node)
            parts.append("</b>")
        elif tag in ("italic", "i", "em"):
            parts.append("<i>")
            _walk_children(node)
            parts.append("</i>")
        elif tag in ("underline", "u"):
            parts.append("<u>")
            _walk_children(node)
            parts.append("</u>")
        elif tag in ("sup", "sub"):
            parts.append(f"<{tag}>")
            _walk_children(node)
            parts.append(f"</{tag}>")
        elif tag == "break":
            parts.append("<br>")
        elif tag in _JATS_TABLE_TAGS:
            attrs = []
            for key in ("colspan", "rowspan", "scope", "align"):
                value = node.attrib.get(key)
                if value:
                    attrs.append(f' {key}="{html_lib.escape(str(value))}"')
            parts.append(f"<{tag}{''.join(attrs)}>")
            _walk_children(node)
            parts.append(f"</{tag}>")
        else:
            if tag in ("tex-math", "math", "mml:math"):
                pass
            _walk_children(node)

    def _walk_children(node: ET.Element) -> None:
        if node.text:
            parts.append(html_lib.escape(node.text))
        for child in node:
            walk(child)
            if child.tail:
                parts.append(html_lib.escape(child.tail))

    if elem.tag == "table":
        walk(elem)
    else:
        table = elem.find(".//table")
        if table is not None:
            walk(table)
        else:
            parts.append("<table>")
            _walk_children(elem)
            parts.append("</table>")
    output = "".join(parts)
    if "<table" not in output.lower():
        output = f"<table><tr><td>{output}</td></tr></table>"
    return output


def parse_jats_xml(xml: bytes, *, paper_id: str) -> dict[str, Any]:
    """Parse JATS XML (PMC) into source-first partial IR."""
    if isinstance(xml, str):
        raw = xml.encode("utf-8")
    else:
        raw = bytes(xml or b"")
    upper = raw.upper()
    if b"<!ENTITY" in upper or b"<!DOCTYPE" in upper and b"<!ENTITY" in upper:
        raise ValueError("JATS XML with entity declarations is not accepted")
    if not raw.strip():
        raise ValueError("JATS XML is empty")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError(f"invalid JATS XML: {exc}") from exc
    _strip_namespaces(root)

    warnings: list[str] = []
    front = root.find("front")
    article_meta = front.find("article-meta") if front is not None else root.find(".//article-meta")
    journal_meta = front.find("journal-meta") if front is not None else None

    title_elem = _first(article_meta, "title-group/article-title")
    if title_elem is None:
        title_elem = root.find(".//article-title")
    title = _text_of(title_elem)
    authors: list[str] = []
    for contrib in _all(article_meta, "contrib-group/contrib"):
        name = contrib.find("name")
        if name is not None:
            surname = _text_of(name.find("surname"))
            given = _text_of(name.find("given-names"))
            full = _normalize_ws(f"{given} {surname}".strip())
        else:
            full = _text_of(contrib.find("string-name")) or _text_of(contrib.find("collab"))
        if full and full not in authors:
            authors.append(full)
    abstracts: list[str] = []
    for abstract in _all(article_meta, "abstract"):
        text = _text_of(abstract)
        if text:
            abstracts.append(text)
    abstract = _normalize_ws(" ".join(abstracts))

    year = ""
    for pub_date in _all(article_meta, "pub-date"):
        year_text = _text_of(pub_date.find("year"))
        if not year_text:
            date_text = _text_of(pub_date.find("date"))
            match = _YEAR_RE.search(date_text)
            year_text = match.group(0) if match else ""
        match = _YEAR_RE.search(year_text)
        if match:
            year = match.group(0)
            break
    venue_elem = _first(journal_meta, "journal-title-group/journal-title")
    if venue_elem is None:
        venue_elem = root.find(".//journal-title")
    venue = _text_of(venue_elem)
    doi = ""
    arxiv_id = ""
    for article_id in _all(article_meta, "article-id"):
        id_type = (article_id.attrib.get("pub-id-type") or "").lower()
        value = _text_of(article_id)
        if id_type == "doi" and value:
            doi = value
        elif id_type in ("arxiv", "arxiv-id") and value:
            arxiv_id = value
    if not doi:
        meta_doi = article_meta.find(".//article-id[@pub-id-type='doi']") if article_meta is not None else None
        doi = _text_of(meta_doi)
    categories: list[str] = []
    for subject in _all(article_meta, "subj-group/subject") + _all(article_meta, "subject"):
        value = _text_of(subject)
        if value and value not in categories:
            categories.append(value)
    for kwd in _all(article_meta, "kwd-group/kwd"):
        value = _text_of(kwd)
        if value and value not in categories and len(categories) < 12:
            categories.append(value)

    blocks: list[dict[str, Any]] = []
    sections: list[dict[str, Any]] = []
    figures: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    equations: list[dict[str, Any]] = []
    references: list[dict[str, Any]] = []
    state: dict[str, Any] = {
        "current_section": None,
        "block_count": 0,
        "section_count": 0,
        "figure_count": 0,
        "table_count": 0,
        "equation_count": 0,
        "ref_count": 0,
        "last_context": "",
    }

    def add_section(title_text: str, level: int) -> dict[str, Any]:
        state["section_count"] += 1
        section = {
            "id": f"sec_{state['section_count']:03d}",
            "title": _normalize_ws(title_text) or f"Section {state['section_count']}",
            "level": max(1, min(4, int(level or 1))),
            "page": 1,
            "blocks": [],
        }
        sections.append(section)
        state["current_section"] = section
        return section

    def ensure_section() -> dict[str, Any]:
        if state["current_section"] is None:
            return add_section("Body", 1)
        return state["current_section"]

    def add_paragraph(text_value: str) -> None:
        text_clean = _normalize_ws(text_value)
        if not text_clean:
            return
        state["block_count"] += 1
        block = _make_block(
            f"blk_{state['block_count']:04d}", "paragraph", text_clean, source="jats"
        )
        blocks.append(block)
        ensure_section()["blocks"].append(block["id"])
        state["last_context"] = text_clean[:500]

    def handle_figure(elem: ET.Element) -> None:
        state["figure_count"] += 1
        fig_id = f"fig_{state['figure_count']}"
        label = _text_of(elem.find("label"))
        caption = _text_of(elem.find("caption"))
        if not label:
            match = _CAPTION_PREFIX_RE.match(caption)
            if match:
                label = f"Figure {match.group('num')}"
                caption = caption[match.end() :].strip() or caption
        if not label:
            label = f"Figure {state['figure_count']}"
        if not re.match(r"(?i)^figure\b", label):
            label = f"Figure {label}"
        figures.append(
            {
                "id": fig_id,
                "label": label,
                "caption": caption,
                "page": 1,
                "bbox": [],
                "crop_relpath": "",
                "panels": [],
                "hotspots": [],
                "analysis": {},
                "source": "jats",
            }
        )

    def handle_table_wrap(elem: ET.Element) -> None:
        state["table_count"] += 1
        table_id = f"tbl_{state['table_count']}"
        label = _text_of(elem.find("label"))
        caption = _text_of(elem.find("caption"))
        if not label:
            match = _CAPTION_PREFIX_RE.match(caption)
            if match:
                label = f"Table {match.group('num')}"
                caption = caption[match.end() :].strip() or caption
        if not label:
            label = f"Table {state['table_count']}"
        if not re.match(r"(?i)^table\b", label):
            label = f"Table {label}"
        table_elem = elem.find(".//table")
        html = _jats_element_to_html(table_elem if table_elem is not None else elem)
        footnotes: list[str] = []
        for foot in _all(elem, "table-wrap-foot"):
            for p in _all(foot, "p") + _all(foot, "fn"):
                text = _text_of(p)
                if text:
                    footnotes.append(text)
            if not footnotes:
                text = _text_of(foot)
                if text:
                    footnotes.append(text)
        for fn in _all(elem, ".//table-wrap-foot/fn") or []:
            text = _text_of(fn)
            if text and text not in footnotes:
                footnotes.append(text)
        units_match = re.search(
            r"\(?\s*units?\s*[:=]\s*([^)]+)\)?", caption, re.IGNORECASE
        )
        units = _normalize_ws(units_match.group(1)) if units_match else ""
        tables.append(
            {
                "id": table_id,
                "label": label,
                "caption": caption,
                "page": 1,
                "bbox": [],
                "crop_relpath": "",
                "html": html,
                "units": units,
                "footnotes": footnotes,
                "analysis": {},
                "source": "jats",
            }
        )

    def handle_formula(elem: ET.Element) -> None:
        label = _text_of(elem.find("label"))
        latex = ""
        tex = elem.find(".//tex-math")
        if tex is not None and _text_of(tex):
            latex = _text_of(tex)
        if not latex:
            for math_el in elem.iter("math"):
                alt = math_el.attrib.get("alttext")
                if alt:
                    latex = _normalize_ws(alt)
                    break
                text = _text_of(math_el)
                if text:
                    latex = text
                    break
        if not latex:
            # Fallback to plain element text minus label.
            raw = _text_of(elem)
            if label and raw.startswith(label):
                raw = raw[len(label) :].strip()
            latex = raw
        latex = _normalize_ws(latex)
        if not latex:
            return
        state["equation_count"] += 1
        eq_id = f"eq_{state['equation_count']}"
        if not label:
            label = f"({state['equation_count']})"
        elif not label.startswith("(") and re.fullmatch(r"\d+[a-z]?", label):
            label = f"({label})"
        terms: list[str] = []
        for token in re.findall(r"[A-Za-z][A-Za-z0-9_]*", latex):
            if len(token) == 1 and token.lower() not in ("x", "y", "z", "e", "n"):
                continue
            if token not in terms:
                terms.append(token)
        equations.append(
            {
                "id": eq_id,
                "label": _normalize_ws(label),
                "display_number": _normalize_ws(label).strip("()"),
                "page": 1,
                "bbox": [],
                "raw_latex": latex,
                "latex": latex,
                "context": state["last_context"],
                "terms": terms[:24],
                "crop_relpath": "",
                "source_route": "source_jats",
                "verification": {},
            }
        )

    def collect_refs(ref_list: ET.Element) -> None:
        for ref in _all(ref_list, "ref"):
            if state["ref_count"] >= 500:
                break
            label = _text_of(ref.find("label"))
            raw = _text_of(ref)
            if not raw:
                continue
            if label and raw.startswith(label):
                raw = raw[len(label) :].strip()
            state["ref_count"] += 1
            references.append(
                {
                    "id": ref.attrib.get("id") or f"ref_{state['ref_count']}",
                    "label": label or f"[{state['ref_count']}]",
                    "raw": raw[:2000],
                }
            )

    def process_container(container: ET.Element, level: int) -> None:
        for child in list(container):
            tag = child.tag
            if tag == "sec":
                title_text = _text_of(child.find("title"))
                section = add_section(title_text or f"Section {state['section_count'] + 1}", level)
                # Process non-title children under this section.
                for sub in list(child):
                    if sub.tag == "title":
                        continue
                    process_single(sub, level + 1)
                continue
            process_single(child, level)

    def process_single(child: ET.Element, level: int) -> None:
        tag = child.tag
        if tag == "p":
            add_paragraph(_text_of(child))
        elif tag in ("list",):
            for item in _all(child, "list-item"):
                add_paragraph(_text_of(item))
        elif tag == "disp-formula":
            handle_formula(child)
        elif tag == "fig":
            handle_figure(child)
        elif tag == "table-wrap":
            handle_table_wrap(child)
        elif tag == "ref-list":
            collect_refs(child)
        elif tag in ("sec",):
            process_container(_wrap_single(child), level)
        elif tag in ("boxed-text", "statement", "disp-quote", "supplementary-material"):
            process_container(child, level)
        elif tag == "floats-group":
            process_container(child, level)
        else:
            # Recurse for unknown wrappers that may hide paragraphs/formulas.
            if tag not in ("title", "label", "caption", "table", "graphic", "tex-math"):
                process_container(child, level)

    def _wrap_single(child: ET.Element) -> ET.Element:
        wrapper = ET.Element("wrapper")
        wrapper.append(child)
        return wrapper

    body = root.find("body")
    if body is not None:
        process_container(body, 1)
    floats = root.find("floats-group")
    if floats is not None:
        process_container(floats, 1)
    back = root.find("back")
    if back is not None:
        ref_list = back.find("ref-list")
        if ref_list is not None:
            collect_refs(ref_list)

    if not sections:
        add_section("Body", 1)
    if not sections[0]["blocks"] and blocks:
        sections[0]["blocks"] = [b["id"] for b in blocks]
    if not blocks and not figures and not tables and not equations:
        warnings.append("JATS XML contained no extractable body content")

    metadata = {
        "title": title,
        "authors": authors,
        "abstract": abstract,
        "year": year,
        "venue": venue,
        "doi": doi,
        "arxiv_id": arxiv_id,
        "pdf_sha256": "",
        "source_kind": "jats_xml",
        "source_ref": doi or arxiv_id,
        "categories": categories,
    }
    source = {
        "kind": "jats_xml",
        "parser": "source_jats",
        "page_count": 0,
        "scanned_pages": [],
        "quality_tier": "born_digital",
        "warnings": warnings,
    }
    return {
        "schema_version": 1,
        "paper_id": paper_id,
        "metadata": metadata,
        "source": source,
        "pages": [],
        "sections": sections,
        "blocks": blocks,
        "figures": figures,
        "tables": tables,
        "equations": equations,
        "symbols": [],
        "equation_edges": [],
        "references": references,
        "warnings": warnings,
    }


# ── merging source + PDF ─────────────────────────────────────────────


def _label_key(label: Any, kind: str | None = None) -> str:
    raw = _normalize_ws(label)
    text = raw.lower()
    supp_match = re.search(r"\b([sa]\d+[a-z]?)\b", text)
    num_match = re.search(r"(\d+[a-z]?)", text)
    roman_match = re.search(
        r"(?:figure|fig\.?|table)\s+([IVXLC]{1,6})\b", raw, re.IGNORECASE
    )
    num = ""
    if supp_match:
        num = supp_match.group(1)
    elif roman_match and _roman_to_int(roman_match.group(1)) is not None:
        num = str(_roman_to_int(roman_match.group(1)))
    elif num_match:
        num = num_match.group(1)
    if not num:
        return text
    if kind == "figure":
        return f"figure:{num}"
    if kind == "table":
        return f"table:{num}"
    if kind == "equation":
        return f"equation:{num}"
    if re.search(r"\b(figure|fig)\b", text):
        return f"figure:{num}"
    if re.search(r"\btable\b", text):
        return f"table:{num}"
    return f"other:{num}"


_EQ_TOKEN_RE = re.compile(r"[A-Za-z\\][A-Za-z0-9_\\]*")
_EQ_STOPWORDS = frozenset(
    {
        "where",
        "and",
        "the",
        "for",
        "with",
        "has",
        "have",
        "that",
        "this",
        "from",
        "are",
        "was",
        "were",
        "mean",
        "variance",
        "instead",
        "rate",
        "using",
        "such",
        "than",
        "into",
        "with",
        "over",
        "into",
    }
)


def _math_tokens(raw: Any) -> set[str]:
    tokens: set[str] = set()
    for token in _EQ_TOKEN_RE.findall(str(raw or "")):
        cleaned = token.lower().lstrip("\\").replace("\\", "")
        if not cleaned or cleaned in _EQ_STOPWORDS:
            continue
        tokens.add(cleaned)
        # Split LaTeX command names like mathrm{Attention} into core word too.
        if "{" in cleaned:
            for inner in re.findall(r"[a-z][a-z0-9_]{2,}", cleaned):
                if inner not in _EQ_STOPWORDS:
                    tokens.add(inner)
    return tokens


def _math_similarity(a: Any, b: Any) -> float:
    left = _math_tokens(a)
    right = _math_tokens(b)
    if not left or not right:
        return 0.0
    overlap = len(left & right)
    if overlap == 0:
        return 0.0
    return overlap / min(len(left), len(right))


def _looks_like_math_equation(raw: Any) -> bool:
    text = _normalize_ws(raw)
    if not text or len(text) > 600:
        return False
    has_math = bool(
        re.search(r"[=^_\\{}<>≤≥≈∝∫∑√]|\d", text)
    )
    if not has_math:
        return False
    words = re.findall(r"[A-Za-z]{2,}", text)
    # Long prose sentences with an incidental '=' are not display equations.
    if len(words) > 14 and "\\" not in text:
        return False
    if re.search(r"\b(instead of|is|are|was|were|has been|which|because)\b", text, re.IGNORECASE) and "\\" not in text:
        return False
    return True


def _dedupe_source_items(items: list[Any], kind: str) -> list[dict[str, Any]]:
    """Keep the richest entry per label key, preserving first-seen order."""
    best: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        key = _label_key(item.get("label"), kind) or str(item.get("id") or "")
        if kind == "table":
            caption = _normalize_ws(item.get("caption") or "")
            html = str(item.get("html") or "")
            weight = len(caption) + len(html)
            if not caption and len(html) < 80:
                continue
            if key not in best:
                best[key] = item
                order.append(key)
            else:
                old = best[key]
                old_weight = len(_normalize_ws(old.get("caption") or "")) + len(
                    str(old.get("html") or "")
                )
                if weight > old_weight:
                    best[key] = item
        else:
            if key not in best:
                best[key] = item
                order.append(key)
    return [best[key] for key in order]


def _merge_metadata(
    source_meta: dict[str, Any], pdf_meta: dict[str, Any]
) -> dict[str, Any]:
    merged = dict(pdf_meta or {})
    for key in (
        "title",
        "abstract",
        "year",
        "venue",
        "doi",
        "arxiv_id",
    ):
        src_value = _normalize_ws(source_meta.get(key) or "")
        if src_value:
            merged[key] = src_value
    if isinstance(source_meta.get("authors"), list) and source_meta.get("authors"):
        merged["authors"] = list(source_meta["authors"])
    if isinstance(merged.get("authors"), list):
        cleaned_authors: list[str] = []
        for raw_author in merged["authors"]:
            author = _clean_author_name(str(raw_author or ""))
            if author and author not in cleaned_authors:
                cleaned_authors.append(author)
        merged["authors"] = cleaned_authors
    for key in ("categories",):
        src_list = [
            _normalize_ws(item)
            for item in (source_meta.get(key) or [])
            if _normalize_ws(item)
        ]
        if src_list:
            merged[key] = src_list
        elif not isinstance(merged.get(key), list):
            merged[key] = []
    if pdf_meta.get("pdf_sha256"):
        merged["pdf_sha256"] = pdf_meta["pdf_sha256"]
    if source_meta.get("source_kind") and not merged.get("source_kind"):
        merged["source_kind"] = source_meta["source_kind"]
    if source_meta.get("source_ref") and not merged.get("source_ref"):
        merged["source_ref"] = source_meta["source_ref"]
    return merged


def merge_source_and_pdf(
    source_ir: dict[str, Any], pdf_ir: dict[str, Any], *, paper_id: str
) -> dict[str, Any]:
    """Merge source-first text/structure with PDF crops and page metadata."""
    source_ir = copy.deepcopy(source_ir or {})
    pdf_ir = copy.deepcopy(pdf_ir or {})
    src_meta = source_ir.get("metadata") if isinstance(source_ir.get("metadata"), dict) else {}
    pdf_meta = pdf_ir.get("metadata") if isinstance(pdf_ir.get("metadata"), dict) else {}
    metadata = _merge_metadata(src_meta, pdf_meta)

    pdf_source = pdf_ir.get("source") if isinstance(pdf_ir.get("source"), dict) else {}
    src_source = source_ir.get("source") if isinstance(source_ir.get("source"), dict) else {}
    source = dict(pdf_source)
    source["kind"] = src_source.get("kind") or pdf_source.get("kind") or "pdf"
    source["parser"] = src_source.get("parser") or pdf_source.get("parser") or "pdf_worker"
    source["source_parser"] = src_source.get("parser") or ""
    source["pdf_parser"] = pdf_source.get("parser") or ""
    source["page_count"] = pdf_source.get("page_count", 0)
    source["scanned_pages"] = sorted(set(pdf_source.get("scanned_pages") or []))
    if pdf_source.get("quality_tier"):
        source["quality_tier"] = pdf_source["quality_tier"]
    warnings: list[str] = []
    for item in (
        list(src_source.get("warnings") or [])
        + list(pdf_source.get("warnings") or [])
        + list(source_ir.get("warnings") or [])
        + list(pdf_ir.get("warnings") or [])
    ):
        text = _normalize_ws(item)
        if text and text not in warnings:
            warnings.append(text)
    source["warnings"] = warnings

    # Text and sections: validate arXiv HTML structure before replacing PDF IR.
    src_blocks = source_ir.get("blocks") if isinstance(source_ir.get("blocks"), list) else []
    pdf_blocks = pdf_ir.get("blocks") if isinstance(pdf_ir.get("blocks"), list) else []
    src_sections = source_ir.get("sections") if isinstance(source_ir.get("sections"), list) else []
    pdf_sections = pdf_ir.get("sections") if isinstance(pdf_ir.get("sections"), list) else []
    src_is_arxiv_html = src_source.get("kind") == "arxiv_html"
    has_ltx = bool(src_source.get("has_ltx_structure"))
    use_source_body = bool(src_blocks)
    if src_is_arxiv_html and pdf_blocks:
        if not has_ltx and (
            len(src_blocks) < 3
            or (len(pdf_blocks) >= 10 and len(src_blocks) < max(3, int(len(pdf_blocks) * 0.15)))
        ):
            use_source_body = False
            warnings.append("arXiv HTML lacked valid article structure; kept PDF text")
        elif has_ltx and len(pdf_blocks) >= 30 and len(src_blocks) < max(3, int(len(pdf_blocks) * 0.05)):
            use_source_body = False
            warnings.append("arXiv HTML looked truncated compared to PDF; kept PDF text")
    blocks = src_blocks if use_source_body else pdf_blocks
    sections = src_sections if (use_source_body and src_sections) else pdf_sections
    source["warnings"] = warnings

    # Figures: PDF crop geometry/crops primary, source captions preferred.
    src_figures = source_ir.get("figures") if isinstance(source_ir.get("figures"), list) else []
    pdf_figures = pdf_ir.get("figures") if isinstance(pdf_ir.get("figures"), list) else []
    pdf_fig_map: dict[str, dict[str, Any]] = {}
    for fig in pdf_figures:
        if isinstance(fig, dict):
            pdf_fig_map[_label_key(fig.get("label"), "figure")] = fig
    used_pdf_figs: set[int] = set()
    figures: list[dict[str, Any]] = []
    if src_figures:
        seen_src_fig_keys: set[str] = set()
        for src_fig in src_figures:
            if not isinstance(src_fig, dict):
                continue
            key = _label_key(src_fig.get("label"), "figure")
            if key in seen_src_fig_keys:
                continue
            seen_src_fig_keys.add(key)
            match = pdf_fig_map.get(key)
            merged_fig = dict(src_fig)
            if match is not None:
                used_pdf_figs.add(id(match))
                merged_fig = dict(match)
                src_caption = _normalize_ws(src_fig.get("caption") or "")
                pdf_caption = _normalize_ws(match.get("caption") or "")
                merged_fig["caption"] = src_caption or pdf_caption
                merged_fig["label"] = _normalize_ws(
                    src_fig.get("label") or match.get("label") or ""
                )
                if src_fig.get("crop_relpath") and not match.get("crop_relpath"):
                    merged_fig["crop_relpath"] = src_fig["crop_relpath"]
                merged_fig["source"] = "source+pdf"
            figures.append(merged_fig)
        for fig in pdf_figures:
            if isinstance(fig, dict) and id(fig) not in used_pdf_figs:
                figures.append(dict(fig))
    else:
        figures = [dict(f) for f in pdf_figures if isinstance(f, dict)]

    # Tables: PDF crop/geometry primary, rich source HTML preferred.
    src_tables_raw = source_ir.get("tables") if isinstance(source_ir.get("tables"), list) else []
    src_tables = _dedupe_source_items(src_tables_raw, "table")
    pdf_tables = pdf_ir.get("tables") if isinstance(pdf_ir.get("tables"), list) else []
    pdf_tbl_map: dict[str, dict[str, Any]] = {}
    for tbl in pdf_tables:
        if isinstance(tbl, dict):
            pdf_tbl_map[_label_key(tbl.get("label"), "table")] = tbl
    used_pdf_tables: set[int] = set()
    tables: list[dict[str, Any]] = []
    if src_tables:
        for src_tbl in src_tables:
            if not isinstance(src_tbl, dict):
                continue
            key = _label_key(src_tbl.get("label"), "table")
            match = pdf_tbl_map.get(key)
            if match is not None:
                used_pdf_tables.add(id(match))
                merged_tbl = dict(match)
                src_caption = _normalize_ws(src_tbl.get("caption") or "")
                pdf_caption = _normalize_ws(match.get("caption") or "")
                merged_tbl["caption"] = src_caption or pdf_caption
                merged_tbl["label"] = _normalize_ws(
                    src_tbl.get("label") or match.get("label") or ""
                )
                src_html = str(src_tbl.get("html") or "")
                if "<table" in src_html.lower():
                    merged_tbl["html"] = src_html
                elif not merged_tbl.get("html"):
                    merged_tbl["html"] = src_html
                footnotes: list[str] = []
                for note in list(src_tbl.get("footnotes") or []) + list(
                    match.get("footnotes") or []
                ):
                    text = _normalize_ws(note)
                    if text and text not in footnotes:
                        footnotes.append(text)
                merged_tbl["footnotes"] = footnotes
                merged_tbl["units"] = _normalize_ws(
                    src_tbl.get("units") or match.get("units") or ""
                )
                merged_tbl["source"] = "source+pdf"
                tables.append(merged_tbl)
            else:
                tables.append(dict(src_tbl))
        for tbl in pdf_tables:
            if isinstance(tbl, dict) and id(tbl) not in used_pdf_tables:
                tables.append(dict(tbl))
    else:
        tables = [dict(t) for t in pdf_tables if isinstance(t, dict)]

    # Equations: source LaTeX primary; PDF crops are attached only when the
    # two transcriptions actually describe the same equation (token overlap),
    # never by blind positional fallback (that attached wrong figures before).
    src_equations_raw = (
        source_ir.get("equations") if isinstance(source_ir.get("equations"), list) else []
    )
    src_equations = [e for e in src_equations_raw if isinstance(e, dict)]
    # Preserve raw equation labels on collision using a letter suffix instead of
    # silently renumbering to the lowest unused integer.
    if src_equations:
        used_nums: set[str] = set()
        max_num = 0
        for eq in src_equations:
            match = re.search(r"\d+", str(eq.get("label") or ""))
            if match:
                try:
                    max_num = max(max_num, int(match.group(0)))
                except ValueError:
                    pass
        for eq in src_equations:
            label = _normalize_ws(eq.get("label") or "")
            raw_label = str(eq.get("raw_label") or label)
            num = re.search(r"\d+[a-z]?", label)
            num_str = num.group(0) if num else ""
            if not num_str:
                max_num += 1
                num_str = str(max_num)
                eq["label"] = f"({num_str})"
            elif num_str in used_nums:
                eq["raw_label"] = raw_label
                num_str = _disambiguate_eq_number(num_str, used_nums)
                eq["label"] = f"({num_str})"
            used_nums.add(num_str)
            eq["display_number"] = num_str

    pdf_equations = pdf_ir.get("equations") if isinstance(pdf_ir.get("equations"), list) else []
    pdf_candidates = [
        e
        for e in pdf_equations
        if isinstance(e, dict) and e.get("crop_relpath") and _looks_like_math_equation(e.get("raw_latex"))
    ]
    used_pdf_eq: set[int] = set()
    equations: list[dict[str, Any]] = []
    if src_equations:
        for src_eq in src_equations:
            merged_eq = dict(src_eq)
            src_latex = str(src_eq.get("raw_latex") or src_eq.get("latex") or "")
            src_tokens = _math_tokens(src_latex)
            best = None
            best_score = 0.0
            best_overlap = 0
            for candidate in pdf_candidates:
                if id(candidate) in used_pdf_eq:
                    continue
                cand_tokens = _math_tokens(candidate.get("raw_latex"))
                overlap = len(src_tokens & cand_tokens)
                score = _math_similarity(src_latex, candidate.get("raw_latex"))
                label_match = _label_key(
                    candidate.get("label"), "equation"
                ) == _label_key(src_eq.get("label"), "equation")
                if label_match:
                    score += 0.05
                accept = (overlap >= 3 and score >= 0.42) or (
                    label_match and overlap >= 2 and score >= 0.6
                )
                if accept and score > best_score:
                    best_score = score
                    best_overlap = overlap
                    best = candidate
            if best is not None:
                used_pdf_eq.add(id(best))
                if best.get("crop_relpath"):
                    merged_eq["crop_relpath"] = best["crop_relpath"]
                if best.get("bbox"):
                    merged_eq["bbox"] = best["bbox"]
                if best.get("page"):
                    merged_eq["page"] = best["page"]
                if not merged_eq.get("context") and best.get("context"):
                    merged_eq["context"] = best["context"]
                merged_eq["source_route"] = "source+pdf"
            equations.append(merged_eq)
    else:
        equations = [dict(e) for e in pdf_equations if isinstance(e, dict)]

    symbols = source_ir.get("symbols") if isinstance(source_ir.get("symbols"), list) else []
    if not symbols and isinstance(pdf_ir.get("symbols"), list):
        symbols = pdf_ir["symbols"]
    eq_edges = (
        source_ir.get("equation_edges")
        if isinstance(source_ir.get("equation_edges"), list)
        else []
    )
    if not eq_edges and isinstance(pdf_ir.get("equation_edges"), list):
        eq_edges = pdf_ir["equation_edges"]
    references = (
        source_ir.get("references")
        if isinstance(source_ir.get("references"), list) and source_ir.get("references")
        else pdf_ir.get("references") if isinstance(pdf_ir.get("references"), list) else []
    )

    result = dict(pdf_ir)
    result.update(
        {
            "paper_id": paper_id,
            "metadata": metadata,
            "source": source,
            "pages": pdf_ir.get("pages") if isinstance(pdf_ir.get("pages"), list) else [],
            "sections": sections,
            "blocks": blocks,
            "figures": figures,
            "tables": tables,
            "equations": equations,
            "symbols": symbols,
            "equation_edges": eq_edges,
            "references": references,
        }
    )
    result.setdefault("rhetorical_units", [])
    result.setdefault("cited_claims", [])
    provenance = dict(result.get("provenance") or {}) if isinstance(result.get("provenance"), dict) else {}
    prov_warnings = list(provenance.get("warnings") or [])
    for warning in warnings:
        if warning not in prov_warnings:
            prov_warnings.append(warning)
    provenance["warnings"] = prov_warnings
    provenance.setdefault("parser_version", "papers-v1")
    result["provenance"] = provenance
    return result


__all__ = [
    "merge_source_and_pdf",
    "parse_arxiv_html",
    "parse_jats_xml",
]
