"""Text extraction: EPUB, rawml/KindleUnpack, chapter spans, warnings."""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

import pytest

from app.modules.library.reading.text import (
    _TocEntry,
    extract_azw3_text,
    extract_epub_text,
    extract_rawml_text,
    extract_text_source,
    read_text_map,
    text_format_for_path,
    write_text_map,
)

FIXTURES = Path(__file__).parent / "fixtures" / "reading"
MINI_EPUB = FIXTURES / "mini.epub"
MINI_RAWML = FIXTURES / "mini.rawml"


def _corrupt_entry(source: Path, destination: Path, member: str) -> None:
    shutil.copyfile(source, destination)
    with zipfile.ZipFile(destination) as zf:
        info = zf.getinfo(member)
    header = destination.read_bytes()
    offset = info.header_offset
    name_length = int.from_bytes(header[offset + 26 : offset + 28], "little")
    extra_length = int.from_bytes(header[offset + 28 : offset + 30], "little")
    data_start = offset + 30 + name_length + extra_length
    data = bytearray(header)
    for index in range(data_start, min(data_start + 32, len(data))):
        data[index] ^= 0xFF
    destination.write_bytes(bytes(data))


def _fake_kindleunpack(tmp_path: Path) -> Path:
    script = tmp_path / "kindleunpack.py"
    script.write_text(
        """import shutil, sys
from pathlib import Path
args = sys.argv[1:]
out = Path(args[-1])
(out / "mobi8" / "OEBPS").mkdir(parents=True, exist_ok=True)
shutil.copyfile(args[-2] + ".rawml", out / "mobi8" / "book.rawml")
(out / "mobi8" / "OEBPS" / "toc.ncx").write_text(
    '''<?xml version="1.0"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/">'''
    '''<navMap>'''
    '''<navPoint id="n1"><navLabel><text>Chapter 1</text></navLabel><content src="c1"/></navPoint>'''
    '''<navPoint id="n2"><navLabel><text>Chapter 2</text></navLabel><content src="c2"/></navPoint>'''
    '''<navPoint id="n3"><navLabel><text>Chapter 3</text></navLabel><content src="c3"/></navPoint>'''
    '''</navMap></ncx>''',
    encoding="utf-8",
)
(out / "mobi8" / "OEBPS" / "content.opf").write_text(
    '''<package><metadata><dc:title>Mini</dc:title>'''
    '''<dc:creator>Example Author</dc:creator>'''
    '''<meta name="ASIN" content="B000MINI"/></metadata></package>''',
    encoding="utf-8",
)
""",
        encoding="utf-8",
    )
    return script


def test_epub_extraction_has_toc_chapters_and_paragraphs() -> None:
    text_map = extract_epub_text(MINI_EPUB, work_id="w1")
    assert text_map.title == "Mini Reading Book"
    assert text_map.author == "Example Author"
    assert text_map.format == "epub"
    assert text_map.total_bytes == 0
    assert text_map.total_chars > 0
    assert [chapter.title for chapter in text_map.chapters] == [
        "Chapter One",
        "Chapter Two",
        "Chapter Three",
    ]
    assert [chapter.chapter_no for chapter in text_map.chapters] == [1, 2, 3]
    assert all(chapter.narrated for chapter in text_map.chapters)
    assert [p.text for p in text_map.chapters[0].paragraphs] == [
        "Alpha one.",
        "Alpha two.",
    ]
    assert [p.text for p in text_map.chapters[1].paragraphs] == [
        "Beta one.",
        "Beta two.",
    ]
    assert text_map.chapters[0].end_char == text_map.chapters[1].start_char


def test_epub_corrupt_entry_warns_and_skips(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.epub"
    _corrupt_entry(MINI_EPUB, corrupt, "OEBPS/ch2.xhtml")

    text_map = extract_epub_text(corrupt, work_id="w1")

    titles = [chapter.title for chapter in text_map.chapters]
    assert "Chapter One" in titles
    assert "Chapter Three" in titles
    assert "Chapter Two" not in titles
    assert any("OEBPS/ch2.xhtml" in warning for warning in text_map.warnings)
    # The surviving chapters are still usable; the import did not crash.
    assert text_map.total_chars > 0
    assert text_map.chapters[-1].title == "Chapter Three"


def test_rawml_extraction_chapters_and_byte_offsets() -> None:
    data = MINI_RAWML.read_bytes()
    text_map = extract_rawml_text(data, work_id="w1")
    assert text_map.format == "azw3"
    assert text_map.total_bytes == len(data)
    assert text_map.has_bytes is True
    assert [chapter.title for chapter in text_map.chapters] == [
        "Part One",
        "Chapter 1",
        "Chapter 2",
        "Chapter 3",
    ]
    assert text_map.chapters[0].narrated is False  # part header
    assert text_map.chapters[1].narrated is True

    chapter = next(c for c in text_map.chapters if c.title == "Chapter 1")
    alpha = data.index(b"<p>Alpha one.</p>")
    assert chapter.start_byte is not None and chapter.end_byte is not None
    assert chapter.start_byte <= alpha < chapter.end_byte
    paragraph = chapter.paragraph_at(alpha, by="byte")
    assert paragraph is not None and paragraph.text == "Alpha one."
    assert chapter.paragraph_at(alpha - 1, by="byte") is None


def test_rawml_toc_uses_the_numeric_heading_before_the_title() -> None:
    data = (
        b'<html><body><h2>1</h2><h2>An Animal of No Significance</h2>'
        b'<p>First paragraph.</p><h2>2</h2><h2>The Tree of Knowledge</h2>'
        b'<p>Second paragraph.</p></body></html>'
    )
    toc = [
        _TocEntry(
            title="1. An Animal of No Significance", href="", level=2, order=0
        ),
        _TocEntry(title="2. The Tree of Knowledge", href="", level=2, order=1),
    ]
    text_map = extract_rawml_text(data, work_id="w1", toc=toc)
    first, second = text_map.chapters
    assert first.title == "1. An Animal of No Significance"
    assert first.start_byte == data.index(b"<h2>1</h2>")
    assert first.end_byte == data.index(b"<h2>2</h2>")
    assert second.start_byte == data.index(b"<h2>2</h2>")
    assert first.book_chapter_no == 1


def test_kindleunpack_invocation_and_metadata(tmp_path: Path) -> None:
    book = tmp_path / "mini.azw3"
    shutil.copyfile(MINI_RAWML, Path(str(book) + ".rawml"))
    book.write_bytes(b"fake azw3")
    script = _fake_kindleunpack(tmp_path)

    text_map = extract_azw3_text(book, work_id="w1", kindleunpack=script)

    assert text_map.title == "Mini"
    assert text_map.author == "Example Author"
    assert text_map.asin == "B000MINI"
    assert [chapter.title for chapter in text_map.chapters] == [
        "Chapter 1",
        "Chapter 2",
        "Chapter 3",
    ]
    assert text_map.has_bytes


def test_azw3_without_kindleunpack_is_a_clear_error(tmp_path: Path) -> None:
    book = tmp_path / "book.azw3"
    book.write_bytes(b"x")
    with pytest.raises(ValueError, match="KindleUnpack"):
        extract_azw3_text(
            book, work_id="w1", kindleunpack=tmp_path / "missing-kindleunpack.py"
        )
    # The dispatcher also rejects the format before running anything.
    assert text_format_for_path(book) == "azw3"


def test_text_map_json_round_trip_is_atomic(tmp_path: Path) -> None:
    text_map = extract_epub_text(MINI_EPUB, work_id="w1")
    destination = tmp_path / "map.json"
    write_text_map(destination, text_map)
    loaded = read_text_map(destination)
    assert loaded.to_json() == text_map.to_json()
    assert loaded.chapters[1].paragraphs[1].text == "Beta two."
    assert not list(tmp_path.glob(".map.json.*"))


def test_extract_dispatch_rejects_unknown_suffix(tmp_path: Path) -> None:
    path = tmp_path / "book.txt"
    path.write_text("not a book")
    with pytest.raises(ValueError, match="unsupported"):
        extract_text_source(path, work_id="w1")


@pytest.mark.skipif(
    not Path("/tmp/opencode/kindle-tools/KindleUnpack/lib/kindleunpack.py").is_file(),
    reason="real KindleUnpack not available",
)
def test_sapiens_rawml_span_when_available() -> None:
    rawml = next(
        Path("/tmp/opencode/sapiens-unpack/mobi8").glob("*.rawml"), None
    )
    if rawml is None:
        pytest.skip("Sapiens rawml not unpacked")
    ncx = rawml.parent / "OEBPS" / "toc.ncx"
    if not ncx.is_file():
        pytest.skip("Sapiens TOC not unpacked")
    from app.modules.library.reading.text import _parse_ncx

    toc = _parse_ncx(ncx.read_bytes(), "Text")
    text_map = extract_rawml_text(rawml.read_bytes(), work_id="w_sapiens", toc=toc)
    chapter = next(c for c in text_map.chapters if c.book_chapter_no == 1)
    assert chapter.start_byte == 12497
    assert chapter.end_byte == 50131
    paragraph = chapter.paragraph_at(15556, by="byte")
    assert paragraph is not None
    assert paragraph.text.startswith("Biologists classify organisms into species.")
