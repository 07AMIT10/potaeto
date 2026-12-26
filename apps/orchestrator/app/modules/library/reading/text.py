"""Extract a chapter/paragraph/byte map from EPUB, AZW3, or MOBI text.

The Kindle native reader stores its position as ``lpr``: a byte offset into the
decompressed KF8 HTML. KindleUnpack produces exactly that HTML as ``*.rawml``,
so an AZW3 map keeps byte offsets for every heading and paragraph. EPUB has no
stable byte space, so its map keeps character offsets only; the mapping layer
falls back to percent and the sidecar writer is unavailable.

Extraction is defensive. A real EPUB in the wild had one corrupt zip entry;
that must produce a warning and skip the entry, never abort the import or
silently pretend the text is complete.
"""

from __future__ import annotations

import html
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
import zlib
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import unquote
from xml.etree import ElementTree

KINDLEUNPACK_TIMEOUT_SECONDS = 240

_TEXT_FORMATS = {".epub": "epub", ".azw3": "azw3", ".mobi": "mobi"}
_HEADING_TAGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4}
_WS_RE = re.compile(r"\s+")
_NUMBER_RE = re.compile(r"^\s*(\d+)\s*[.)]\s+")
_CHAPTER_NUMBER_RE = re.compile(r"^\s*chapter\s+(\d+)\b", re.IGNORECASE)

_FRONT_MATTER_TITLES = {
    "cover",
    "title page",
    "titlepage",
    "contents",
    "table of contents",
    "dedication",
    "timeline of history",
    "copyright",
    "also by",
}
_BACK_MATTER_PREFIXES = (
    "notes",
    "index",
    "acknowledg",
    "about the author",
    "credits",
    "about the publisher",
    "bibliography",
    "references",
    "permissions",
    "illustrations",
)


def normalize_title(value: str) -> str:
    """Lowercase, strip a leading chapter number, and collapse punctuation."""
    text = _WS_RE.sub(" ", (value or "").replace("\u2019", "'")).strip().casefold()
    text = _NUMBER_RE.sub("", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return _WS_RE.sub(" ", text).strip()


def book_chapter_number(title: str) -> int | None:
    """Return the printed chapter number from a TOC title, if any."""
    match = _NUMBER_RE.match(title or "")
    if match:
        return int(match.group(1))
    match = _CHAPTER_NUMBER_RE.match(title or "")
    return int(match.group(1)) if match else None


def is_narrated_title(title: str, level: int = 1) -> bool:
    """Heuristic: audiobooks do not narrate front/back matter or part headers.

    This is deliberately conservative for the Sapiens shape (20 chapters +
    Afterword). A caller can override it later with a manual anchor list; the
    audio allocation only uses chapters marked ``narrated``.
    """
    normalized = normalize_title(title)
    if not normalized:
        return True
    if normalized in _FRONT_MATTER_TITLES:
        return False
    if normalized.startswith("part "):
        return False
    return not any(normalized.startswith(prefix) for prefix in _BACK_MATTER_PREFIXES)


@dataclass
class Paragraph:
    """One ``<p>`` block and its offset in the book's text space."""

    start_char: int
    start_byte: int | None
    text: str

    def to_json(self) -> dict[str, Any]:
        return {
            "start_char": int(self.start_char),
            "start_byte": None if self.start_byte is None else int(self.start_byte),
            "text": self.text,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Paragraph:
        return cls(
            start_char=int(data.get("start_char", 0)),
            start_byte=(
                None if data.get("start_byte") is None else int(data["start_byte"])
            ),
            text=str(data.get("text", "")),
        )


@dataclass
class TextChapter:
    """A TOC/section range plus its paragraphs."""

    chapter_no: int
    title: str
    level: int
    narrated: bool
    start_char: int
    end_char: int
    start_byte: int | None
    end_byte: int | None
    paragraphs: list[Paragraph] = field(default_factory=list)
    book_chapter_no: int | None = None

    def paragraph_at(self, position: int, *, by: str = "byte") -> Paragraph | None:
        """Last paragraph starting at or before ``position`` in this chapter."""
        if by == "byte":
            if self.start_byte is None:
                return None
            candidates = [
                paragraph
                for paragraph in self.paragraphs
                if paragraph.start_byte is not None
                and paragraph.start_byte <= position
            ]
            return candidates[-1] if candidates else None
        candidates = [
            paragraph
            for paragraph in self.paragraphs
            if paragraph.start_char <= position
        ]
        return candidates[-1] if candidates else None

    def to_json(self) -> dict[str, Any]:
        return {
            "chapter_no": int(self.chapter_no),
            "book_chapter_no": self.book_chapter_no,
            "title": self.title,
            "level": int(self.level),
            "narrated": bool(self.narrated),
            "start_char": int(self.start_char),
            "end_char": int(self.end_char),
            "start_byte": None if self.start_byte is None else int(self.start_byte),
            "end_byte": None if self.end_byte is None else int(self.end_byte),
            "paragraphs": [paragraph.to_json() for paragraph in self.paragraphs],
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> TextChapter:
        return cls(
            chapter_no=int(data.get("chapter_no", 0)),
            book_chapter_no=(
                None
                if data.get("book_chapter_no") is None
                else int(data["book_chapter_no"])
            ),
            title=str(data.get("title", "")),
            level=int(data.get("level", 1)),
            narrated=bool(data.get("narrated", True)),
            start_char=int(data.get("start_char", 0)),
            end_char=int(data.get("end_char", 0)),
            start_byte=(
                None if data.get("start_byte") is None else int(data["start_byte"])
            ),
            end_byte=None if data.get("end_byte") is None else int(data["end_byte"]),
            paragraphs=[
                Paragraph.from_json(item) for item in data.get("paragraphs", [])
            ],
        )


@dataclass
class TextMap:
    """Portable chapter/paragraph map for one text source."""

    work_id: str
    format: str
    title: str = ""
    author: str = ""
    asin: str | None = None
    total_chars: int = 0
    total_bytes: int = 0
    chapters: list[TextChapter] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    version: int = 1

    @property
    def has_bytes(self) -> bool:
        return self.total_bytes > 0 and all(
            chapter.start_byte is not None for chapter in self.chapters
        )

    @property
    def chapter_count(self) -> int:
        return len(self.chapters)

    def chapter(self, chapter_no: int) -> TextChapter | None:
        for chapter in self.chapters:
            if chapter.chapter_no == chapter_no:
                return chapter
        return None

    def to_json(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "work_id": self.work_id,
            "format": self.format,
            "title": self.title,
            "author": self.author,
            "asin": self.asin,
            "total_chars": int(self.total_chars),
            "total_bytes": int(self.total_bytes),
            "warnings": list(self.warnings),
            "chapters": [chapter.to_json() for chapter in self.chapters],
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> TextMap:
        return cls(
            work_id=str(data.get("work_id", "")),
            format=str(data.get("format", "")),
            title=str(data.get("title", "")),
            author=str(data.get("author", "")),
            asin=data.get("asin"),
            total_chars=int(data.get("total_chars", 0)),
            total_bytes=int(data.get("total_bytes", 0)),
            chapters=[
                TextChapter.from_json(item) for item in data.get("chapters", [])
            ],
            warnings=[str(item) for item in data.get("warnings", [])],
            version=int(data.get("version", 1)),
        )


@dataclass
class _Block:
    kind: str  # "heading" or "paragraph"
    level: int
    text: str
    start_char: int
    end_char: int
    start_byte: int | None = None
    end_byte: int | None = None


@dataclass
class _TocEntry:
    title: str
    href: str
    level: int
    order: int


# ---------------------------------------------------------------------------
# EPUB
# ---------------------------------------------------------------------------


class _BlockParser(HTMLParser):
    """Collect headings and paragraphs with local character offsets."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.raw: list[dict[str, Any]] = []
        self.anchors: dict[str, int] = {}
        self._active: dict[str, Any] | None = None
        self._active_tag: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        values = {key.lower(): (value or "") for key, value in attrs}
        element_id = values.get("id")
        if element_id:
            self.anchors.setdefault(element_id, len(self.raw))

        if tag in _HEADING_TAGS or tag == "p":
            if self._active is not None:
                self._close_active()
            self._active = {
                "kind": "heading" if tag in _HEADING_TAGS else "paragraph",
                "level": _HEADING_TAGS.get(tag, 0),
                "parts": [],
                "id": element_id,
            }
            self._active_tag = tag
            return

        if tag == "a" and element_id and self._active is not None:
            # An anchor inside a paragraph (usually a page marker) is enough
            # to split a chapter at the paragraph boundary.
            self.anchors.setdefault(element_id, len(self.raw))
        if tag == "br" and self._active is not None:
            self._active["parts"].append(" ")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._active is not None and tag == self._active_tag:
            self._close_active()

    def handle_data(self, data: str) -> None:
        if self._active is not None:
            self._active["parts"].append(data)

    def _close_active(self) -> None:
        if self._active is None:
            return
        text = _WS_RE.sub(" ", "".join(self._active["parts"])).strip()
        if text:
            self.raw.append(
                {
                    "kind": self._active["kind"],
                    "level": self._active["level"],
                    "text": text,
                    "id": self._active.get("id"),
                }
            )
        self._active = None
        self._active_tag = None

    def close(self) -> None:
        super().close()
        self._close_active()


@dataclass
class _EpubDoc:
    path: str
    blocks: list[_Block]
    anchors: dict[str, int]
    char_start: int = 0

    def block_for_fragment(self, fragment: str | None) -> _Block | None:
        if not self.blocks:
            return None
        if fragment:
            index = self.anchors.get(unquote(fragment))
            if index is not None and 0 <= index < len(self.blocks):
                return self.blocks[index]
        return self.blocks[0]


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _parse_xml(data: bytes) -> ElementTree.Element | None:
    try:
        return ElementTree.fromstring(data)
    except ElementTree.ParseError:
        return None


def _epub_container_path(zf: zipfile.ZipFile) -> str:
    data = zf.read("META-INF/container.xml")
    root = _parse_xml(data)
    if root is None:
        raise ValueError("EPUB container.xml is not valid XML")
    for element in root.iter():
        if _local_name(element.tag) == "rootfile":
            path = element.attrib.get("full-path")
            if path:
                return path
    raise ValueError("EPUB container.xml has no rootfile")


def _read_epub_opf(
    zf: zipfile.ZipFile, opf_path: str
) -> tuple[dict[str, Any], list[str], dict[str, dict[str, str]]]:
    data = zf.read(opf_path)
    root = _parse_xml(data)
    if root is None:
        raise ValueError("EPUB package document is not valid XML")
    metadata: dict[str, Any] = {"title": "", "author": "", "asin": None}
    manifest: dict[str, dict[str, str]] = {}
    spine: list[str] = []
    opf_dir = posixpath.dirname(opf_path)

    for element in root.iter():
        name = _local_name(element.tag)
        if name == "title" and element.text and not metadata["title"]:
            metadata["title"] = element.text.strip()
        elif name == "creator" and element.text and not metadata["author"]:
            metadata["author"] = element.text.strip()
        elif name == "identifier" and element.text and not metadata["asin"]:
            text = element.text.strip()
            if text.lower().startswith("urn:asin:"):
                metadata["asin"] = text.split(":", 2)[-1]
        elif name == "meta":
            if element.attrib.get("name", "").lower() == "asin":
                metadata["asin"] = element.attrib.get("content") or metadata["asin"]
        elif name == "item":
            item_id = element.attrib.get("id", "")
            href = element.attrib.get("href", "")
            if item_id and href:
                manifest[item_id] = {
                    "href": posixpath.normpath(posixpath.join(opf_dir, unquote(href))),
                    "media_type": element.attrib.get("media-type", ""),
                    "properties": element.attrib.get("properties", ""),
                    "id": item_id,
                }
        elif name == "itemref":
            idref = element.attrib.get("idref")
            if idref:
                spine.append(idref)

    return metadata, spine, manifest


def _parse_ncx(data: bytes, base_dir: str) -> list[_TocEntry]:
    root = _parse_xml(data)
    if root is None:
        return []
    entries: list[_TocEntry] = []

    def walk(node: ElementTree.Element, level: int) -> None:
        for child in list(node):
            if _local_name(child.tag) != "navpoint":
                continue
            label = ""
            href = ""
            for descendant in child.iter():
                name = _local_name(descendant.tag)
                if name == "text" and descendant.text and not label:
                    label = descendant.text.strip()
                elif name == "content" and descendant.attrib.get("src"):
                    href = descendant.attrib["src"].strip()
            if label and href:
                entries.append(
                    _TocEntry(
                        title=label,
                        href=posixpath.normpath(posixpath.join(base_dir, unquote(href))),
                        level=level,
                        order=len(entries),
                    )
                )
            walk(child, level + 1)

    for nav_map in root.iter():
        if _local_name(nav_map.tag) == "navmap":
            walk(nav_map, 1)
            break
    return entries


def _parse_nav_xhtml(data: bytes, base_dir: str) -> list[_TocEntry]:
    """Parse an EPUB3 ``<nav epub:type="toc">`` document."""
    root = _parse_xml(data)
    if root is None:
        return []
    entries: list[_TocEntry] = []

    def is_toc_nav(element: ElementTree.Element) -> bool:
        if _local_name(element.tag) != "nav":
            return False
        for key, value in element.attrib.items():
            if _local_name(key) == "type" and "toc" in value.lower().split():
                return True
        return False

    def walk(element: ElementTree.Element, level: int) -> None:
        for child in list(element):
            if _local_name(child.tag) == "a":
                href = child.attrib.get("href", "").strip()
                label = "".join(child.itertext()).strip()
                if href and label:
                    entries.append(
                        _TocEntry(
                            title=_WS_RE.sub(" ", label),
                            href=posixpath.normpath(
                                posixpath.join(base_dir, unquote(href))
                            ),
                            level=level,
                            order=len(entries),
                        )
                    )
            elif _local_name(child.tag) in {"ol", "ul", "li", "span", "div"}:
                walk(child, level + (1 if _local_name(child.tag) in {"ol", "ul"} else 0))

    for element in root.iter():
        if is_toc_nav(element):
            walk(element, 1)
            break
    return entries


def _read_epub_toc(
    zf: zipfile.ZipFile,
    manifest: dict[str, dict[str, str]],
    spine: list[str],
) -> list[_TocEntry]:
    for item in manifest.values():
        if "nav" in item.get("properties", "").lower().split():
            try:
                data = zf.read(item["href"])
            except (KeyError, zipfile.BadZipFile, zlib.error, OSError):
                continue
            entries = _parse_nav_xhtml(data, posixpath.dirname(item["href"]))
            if entries:
                return entries
    for item in manifest.values():
        if item.get("media_type") == "application/x-dtbncx+xml":
            try:
                data = zf.read(item["href"])
            except (KeyError, zipfile.BadZipFile, zlib.error, OSError):
                continue
            entries = _parse_ncx(data, posixpath.dirname(item["href"]))
            if entries:
                return entries
    # Last resort: the first spine item with an .ncx extension.
    for idref in spine:
        item = manifest.get(idref) or {}
        href = item.get("href", "")
        if href.lower().endswith(".ncx"):
            try:
                return _parse_ncx(
                    zf.read(href), posixpath.dirname(href)
                )
            except (KeyError, zipfile.BadZipFile, zlib.error, OSError):
                continue
    return []


def extract_epub_text(path: str | Path, *, work_id: str) -> TextMap:
    """Extract an EPUB map, warning rather than failing on a corrupt entry."""
    warnings: list[str] = []
    with zipfile.ZipFile(path) as zf:
        try:
            opf_path = _epub_container_path(zf)
        except (KeyError, zipfile.BadZipFile, zlib.error, OSError) as exc:
            raise ValueError(f"EPUB container is unreadable: {exc}") from exc
        try:
            metadata, spine, manifest = _read_epub_opf(zf, opf_path)
        except (KeyError, zipfile.BadZipFile, zlib.error, OSError) as exc:
            raise ValueError(f"EPUB package document is unreadable: {exc}") from exc
        toc = _read_epub_toc(zf, manifest, spine)

        docs: list[_EpubDoc] = []
        char_cursor = 0
        for idref in spine:
            item = manifest.get(idref)
            if item is None or item.get("media_type") not in {
                "application/xhtml+xml",
                "text/html",
            }:
                continue
            full_path = item["href"]
            try:
                raw = zf.read(full_path)
            except (zipfile.BadZipFile, zlib.error, KeyError, OSError) as exc:
                warnings.append(
                    f"epub entry {full_path} unreadable ({type(exc).__name__}); skipped"
                )
                continue
            parser = _BlockParser()
            try:
                parser.feed(raw.decode("utf-8", errors="replace"))
                parser.close()
            except Exception as exc:  # noqa: BLE001 - one bad document must not abort
                warnings.append(
                    f"epub entry {full_path} unreadable ({type(exc).__name__}); skipped"
                )
                continue
            blocks: list[_Block] = []
            for raw_block in parser.raw:
                text = raw_block["text"]
                start = char_cursor
                end = start + len(text)
                blocks.append(
                    _Block(
                        kind=raw_block["kind"],
                        level=int(raw_block["level"]),
                        text=text,
                        start_char=start,
                        end_char=end,
                    )
                )
                char_cursor = end + 1
            docs.append(
                _EpubDoc(
                    path=full_path,
                    blocks=blocks,
                    anchors=parser.anchors,
                    char_start=blocks[0].start_char if blocks else char_cursor,
                )
            )

        starts: list[tuple[int, str, int]] = []
        docs_by_path = {doc.path: doc for doc in docs}
        for entry in toc:
            doc_path, _, fragment = entry.href.partition("#")
            doc = docs_by_path.get(doc_path)
            if doc is None:
                if not any(doc.path == doc_path for doc in docs):
                    warnings.append(f"epub TOC entry {doc_path} has no readable text; skipped")
                continue
            block = doc.block_for_fragment(fragment or None)
            if block is None:
                continue
            starts.append((block.start_char, entry.title, entry.level))

        if not starts:
            # No usable TOC: one chapter per spine document, split on headings.
            for doc in docs:
                headings = [b for b in doc.blocks if b.kind == "heading"]
                if len(headings) >= 2:
                    for index, heading in enumerate(headings):
                        end = (
                            headings[index + 1].start_char
                            if index + 1 < len(headings)
                            else doc.blocks[-1].end_char
                        )
                        starts.append((heading.start_char, heading.text, heading.level))
                elif doc.blocks:
                    title = headings[0].text if headings else Path(doc.path).stem
                    starts.append((doc.blocks[0].start_char, title, 1))

        chapters = _build_chapters(
            starts,
            blocks=[
                (block, doc) for doc in docs for block in doc.blocks
            ],
            total_chars=char_cursor,
            total_bytes=0,
        )
        return TextMap(
            work_id=work_id,
            format="epub",
            title=str(metadata.get("title") or ""),
            author=str(metadata.get("author") or ""),
            asin=metadata.get("asin"),
            total_chars=char_cursor,
            total_bytes=0,
            chapters=chapters,
            warnings=warnings,
        )


# ---------------------------------------------------------------------------
# AZW3 / MOBI via KindleUnpack
# ---------------------------------------------------------------------------


def _run_kindleunpack(
    book: Path, kindleunpack: Path
) -> tuple[bytes, list[_TocEntry], dict[str, Any], list[str]]:
    if not kindleunpack.is_file():
        raise ValueError("KindleUnpack is not configured")
    output = Path(tempfile.mkdtemp(prefix="kindleunpack-"))
    try:
        try:
            process = subprocess.run(
                [sys.executable, str(kindleunpack), "-d", "-r", str(book), str(output)],
                capture_output=True,
                text=True,
                timeout=KINDLEUNPACK_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("KindleUnpack failed") from exc
        if process.returncode != 0:
            raise ValueError("KindleUnpack failed")

        rawml_candidates = sorted((output / "mobi8").glob("*.rawml"))
        if not rawml_candidates:
            rawml_candidates = sorted((output / "mobi7").glob("*.rawml"))
        if not rawml_candidates:
            raise ValueError("KindleUnpack produced no rawml text")
        data = rawml_candidates[0].read_bytes()

        toc: list[_TocEntry] = []
        metadata: dict[str, Any] = {"title": "", "author": "", "asin": None}
        warnings: list[str] = []
        ncx = output / "mobi8" / "OEBPS" / "toc.ncx"
        if not ncx.is_file():
            ncx = output / "mobi7" / "OEBPS" / "toc.ncx"
        if ncx.is_file():
            try:
                toc = _parse_ncx(ncx.read_bytes(), "Text")
            except OSError:
                warnings.append("KindleUnpack TOC unreadable; using headings")
        opf = output / "mobi8" / "OEBPS" / "content.opf"
        if not opf.is_file():
            opf = output / "mobi7" / "OEBPS" / "content.opf"
        if opf.is_file():
            try:
                text = opf.read_text("utf-8", errors="replace")
                title = re.search(r"<dc:title[^>]*>(.*?)</dc:title>", text, re.DOTALL | re.IGNORECASE)
                author = re.search(
                    r"<dc:creator[^>]*>(.*?)</dc:creator>", text, re.DOTALL | re.IGNORECASE
                )
                asin = re.search(
                    r'<meta[^>]+name="ASIN"[^>]+content="([^"]+)"', text, re.IGNORECASE
                )
                if title:
                    metadata["title"] = html.unescape(title.group(1)).strip()
                if author:
                    metadata["author"] = html.unescape(author.group(1)).strip()
                if asin:
                    metadata["asin"] = asin.group(1).strip()
            except OSError:
                pass
        return data, toc, metadata, warnings
    finally:
        shutil.rmtree(output, ignore_errors=True)


def _strip_rawml_tags(raw: bytes) -> str:
    text = re.sub(rb"<[^>]*>", b" ", raw)
    decoded = text.decode("utf-8", errors="replace")
    return _WS_RE.sub(" ", html.unescape(decoded)).strip()


def parse_rawml_blocks(data: bytes) -> list[_Block]:
    """Parse ``<h1>``-``<h4>`` and ``<p>`` starts with byte offsets."""
    matches: list[tuple[int, int, str, int, int, int]] = []
    for match in re.finditer(rb"<(h[1-4]|p)\b[^>]*>", data, re.IGNORECASE):
        tag = match.group(1).decode().lower()
        closing = re.search(
            rb"</" + re.escape(tag.encode()) + rb"\s*>", data[match.end():], re.IGNORECASE
        )
        if closing is None:
            continue
        inner_start = match.end()
        inner_end = match.end() + closing.start()
        closing_end = match.end() + closing.end()
        text = _strip_rawml_tags(data[inner_start:inner_end])
        if not text:
            continue
        kind = "paragraph" if tag == "p" else "heading"
        level = int(tag[1]) if kind == "heading" else 0
        matches.append((match.start(), closing_end, kind, level, inner_start, inner_end))
    matches.sort(key=lambda item: item[0])

    blocks: list[_Block] = []
    char_cursor = 0
    for start_byte, end_byte, kind, level, _, _ in matches:
        # Re-extract the normalized text for the block's character offset. The
        # byte range is the whole element, matching the Kindle lpr space.
        raw = data[start_byte:end_byte]
        inner = re.sub(rb"^<[^>]*>", b"", raw, count=1)
        inner = re.sub(rb"</[^>]*>$", b"", inner, count=1)
        text = _strip_rawml_tags(inner)
        if not text:
            continue
        start_char = char_cursor
        end_char = start_char + len(text)
        blocks.append(
            _Block(
                kind=kind,
                level=level,
                text=text,
                start_char=start_char,
                end_char=end_char,
                start_byte=start_byte,
                end_byte=end_byte,
            )
        )
        char_cursor = end_char + 1
    return blocks


def _match_heading(
    blocks: list[_Block], title: str, start_index: int
) -> int | None:
    """Find the first heading at/after ``start_index`` matching a TOC title."""
    normalized = normalize_title(title)
    candidates = [normalized]
    if ":" in title:
        head = normalize_title(title.split(":", 1)[0])
        if head and head != normalized:
            candidates.append(head)
    for index in range(max(0, start_index), len(blocks)):
        block = blocks[index]
        if block.kind != "heading":
            continue
        heading = normalize_title(block.text)
        for candidate in candidates:
            if not candidate:
                continue
            if heading == candidate:
                return index
            if heading.startswith(candidate) or candidate.startswith(heading):
                return index
    return None


def _build_chapters(
    starts: list[tuple[int, str, int]],
    *,
    blocks: list[tuple[_Block, Any]],
    total_chars: int,
    total_bytes: int,
) -> list[TextChapter]:
    """Turn ordered chapter starts into ranges and attach paragraphs.

    ``blocks`` is ``(block, owner)`` where ``owner`` is unused metadata kept for
    callers that need to distinguish documents. Starts are ``(offset, title,
    level)``; for AZW3 the offset is a byte offset, for EPUB a char offset.
    """
    if not starts:
        return []
    ordered = sorted(starts, key=lambda item: (item[0], item[2]))
    deduped: list[tuple[int, str, int]] = []
    for start, title, level in ordered:
        if deduped and start <= deduped[-1][0]:
            # A parent TOC entry whose page is the same as its first child.
            if start == deduped[-1][0] and level < deduped[-1][2]:
                deduped[-1] = (start, title, level)
            continue
        deduped.append((start, title, level))

    byte_space = total_bytes > 0
    bounds: list[tuple[int, int, str, int]] = []
    for index, (start, title, level) in enumerate(deduped):
        end = deduped[index + 1][0] if index + 1 < len(deduped) else (
            total_bytes if byte_space else total_chars
        )
        bounds.append((start, end, title, level))

    # Preserve any text before the first TOC heading as non-narrated front
    # matter, so an lpr on the cover still resolves.
    if bounds and bounds[0][0] > 0:
        blocks_before = [
            block
            for block, _ in blocks
            if (block.start_byte if byte_space else block.start_char) < bounds[0][0]
        ]
        if any(block.kind == "paragraph" for block in blocks_before):
            bounds.insert(0, (0, bounds[0][0], "Front Matter", 1))

    chapters: list[TextChapter] = []
    for chapter_no, (start, end, title, level) in enumerate(bounds, start=1):
        last = chapter_no == len(bounds)
        chapter_blocks = [
            block
            for block, _ in blocks
            if (block.start_byte if byte_space else block.start_char) >= start
            and (block.start_byte if byte_space else block.start_char) < end
        ]
        paragraphs = [
            Paragraph(
                start_char=block.start_char,
                start_byte=block.start_byte,
                text=block.text,
            )
            for block in chapter_blocks
            if block.kind == "paragraph"
        ]
        first_block = chapter_blocks[0] if chapter_blocks else None
        if first_block is None:
            start_char = _offset_for_bound(blocks, start, byte_space, "char", total_chars)
            start_byte = (
                _offset_for_bound(blocks, start, True, "byte", total_bytes)
                if byte_space
                else None
            )
            end_char = total_chars if last else _offset_for_bound(
                blocks, end, byte_space, "char", total_chars
            )
            end_byte = (
                (total_bytes if last else _offset_for_bound(blocks, end, True, "byte", total_bytes))
                if byte_space
                else None
            )
        else:
            start_char = first_block.start_char
            start_byte = first_block.start_byte if byte_space else None
            end_char = total_chars if last else _offset_for_bound(
                blocks, end, byte_space, "char", total_chars
            )
            end_byte = (
                (total_bytes if last else _offset_for_bound(blocks, end, True, "byte", total_bytes))
                if byte_space
                else None
            )
        chapters.append(
            TextChapter(
                chapter_no=chapter_no,
                title=title,
                level=level,
                narrated=is_narrated_title(title, level),
                start_char=int(start_char),
                end_char=int(end_char),
                start_byte=start_byte,
                end_byte=end_byte,
                paragraphs=paragraphs,
                book_chapter_no=book_chapter_number(title),
            )
        )
    return chapters


def _offset_for_bound(
    blocks: list[tuple[_Block, Any]],
    bound: int,
    byte_space: bool,
    kind: str,
    fallback: int,
) -> int:
    """Nearest block offset at/before a chapter boundary."""
    attribute = "start_byte" if byte_space and kind == "byte" else "start_char"
    values = [
        getattr(block, attribute)
        for block, _ in blocks
        if getattr(block, attribute) is not None and getattr(block, attribute) <= bound
    ]
    if values:
        return int(values[-1])
    for block, _ in blocks:
        value = getattr(block, attribute)
        if value is not None and value > bound:
            return int(value)
    return int(fallback)


def extract_rawml_text(
    data: bytes,
    *,
    work_id: str,
    toc: list[_TocEntry] | None = None,
    title: str = "",
    author: str = "",
    asin: str | None = None,
    warnings: list[str] | None = None,
) -> TextMap:
    """Build a map from rawml bytes (also used by tests and the demo)."""
    blocks = parse_rawml_blocks(data)
    headings = [block for block in blocks if block.kind == "heading"]
    starts: list[tuple[int, str, int]] = []

    if toc:
        search_index = 0
        for entry in toc:
            index = _match_heading(headings, entry.title, search_index)
            if index is None:
                # Retry from the beginning: some TOCs list a part after its
                # children or repeat a title for a page marker.
                index = _match_heading(headings, entry.title, 0)
            if index is None:
                continue
            heading = headings[index]
            start_heading = heading
            number = book_chapter_number(entry.title)
            if number is not None:
                # KF8 often puts the printed chapter number in its own heading
                # immediately before the title heading. Include it so the
                # chapter span matches the reader's lpr byte space.
                for previous in range(index - 1, max(-1, index - 4), -1):
                    candidate = headings[previous]
                    if candidate.text.strip() != str(number):
                        continue
                    if (heading.start_byte or 0) - (candidate.start_byte or 0) > 600:
                        continue
                    start_heading = candidate
                    break
            starts.append(
                (int(start_heading.start_byte or 0), entry.title, entry.level)
            )
            search_index = index + 1
    else:
        for heading in headings:
            if heading.level <= 2:
                starts.append((int(heading.start_byte or 0), heading.text, heading.level))

    chapters = _build_chapters(
        starts,
        blocks=[(block, None) for block in blocks],
        total_chars=(blocks[-1].end_char + 1) if blocks else 0,
        total_bytes=len(data),
    )
    total_chars = (blocks[-1].end_char + 1) if blocks else 0
    return TextMap(
        work_id=work_id,
        format="azw3",
        title=title,
        author=author,
        asin=asin,
        total_chars=total_chars,
        total_bytes=len(data),
        chapters=chapters,
        warnings=list(warnings or []),
    )


def extract_azw3_text(
    path: str | Path,
    *,
    work_id: str,
    kindhint: str | None = None,
    kindleunpack: str | Path | None = None,
) -> TextMap:
    """Run KindleUnpack and build a byte-offset text map."""
    if kindleunpack is None:
        from app.modules.library.reading.settings import reading_settings

        kindleunpack = reading_settings().kindleunpack
    if kindleunpack is None:
        raise ValueError(
            "AZW3/MOBI extraction is disabled (set POTAETO_KINDLEUNPACK)"
        )
    data, toc, metadata, warnings = _run_kindleunpack(
        Path(path), Path(kindleunpack)
    )
    text_map = extract_rawml_text(
        data,
        work_id=work_id,
        toc=toc,
        title=str(metadata.get("title") or ""),
        author=str(metadata.get("author") or ""),
        asin=metadata.get("asin"),
        warnings=warnings,
    )
    text_map.format = "azw3" if (kindhint or "").lower() != "mobi" else "mobi"
    return text_map


def text_format_for_path(path: str | Path) -> str | None:
    return _TEXT_FORMATS.get(Path(path).suffix.lower())


def extract_text_source(
    path: str | Path,
    *,
    work_id: str,
    kindhint: str | None = None,
) -> TextMap:
    """Dispatch by suffix. Raises ``ValueError`` for unsupported/corrupt input."""
    source = Path(path)
    fmt = text_format_for_path(source)
    if fmt is None:
        raise ValueError("unsupported text format (expected EPUB, AZW3, or MOBI)")
    if fmt == "epub":
        return extract_epub_text(source, work_id=work_id)
    return extract_azw3_text(source, work_id=work_id, kindhint=fmt)


def write_text_map(path: str | Path, text_map: TextMap) -> None:
    """Atomically write the JSON map; a reader never sees a partial file."""
    import json

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        text_map.to_json(), ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    fd, temporary = tempfile.mkstemp(
        prefix=f".{destination.name}.", dir=destination.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def read_text_map(path: str | Path) -> TextMap:
    import json

    data = json.loads(Path(path).read_text("utf-8"))
    return TextMap.from_json(data)
