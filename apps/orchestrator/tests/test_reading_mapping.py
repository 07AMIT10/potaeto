"""Mapping: chapter/percent -> audio, recall, anchors, narrated skipping."""

from __future__ import annotations

import pytest

from app.modules.library.reading.mapping import CONFIDENCE_CHAPTERS, TextAudioMap
from app.modules.library.reading.text import Paragraph, TextChapter, TextMap


def _chapter(
    no: int,
    start_char: int,
    end_char: int,
    start_byte: int | None,
    end_byte: int | None,
    *,
    title: str | None = None,
    narrated: bool = True,
    book_no: int | None = None,
    paragraph_offsets: tuple[tuple[int, int | None], ...] = (),
) -> TextChapter:
    return TextChapter(
        chapter_no=no,
        title=title or f"Chapter {no}",
        level=2,
        narrated=narrated,
        start_char=start_char,
        end_char=end_char,
        start_byte=start_byte,
        end_byte=end_byte,
        book_chapter_no=book_no,
        paragraphs=[
            Paragraph(
                start_char=char,
                start_byte=byte,
                text=f"Paragraph {no}.{index + 1}",
            )
            for index, (char, byte) in enumerate(paragraph_offsets)
        ],
    )


def _three_chapters(*, narrated: tuple[bool, bool, bool] = (True, True, True)) -> TextMap:
    chapters = [
        _chapter(
            1,
            0,
            100,
            0,
            100,
            title="One",
            narrated=narrated[0],
            book_no=1,
            paragraph_offsets=((0, 0), (50, 50)),
        ),
        _chapter(
            2,
            100,
            200,
            100,
            200,
            title="Two",
            narrated=narrated[1],
            book_no=2,
            paragraph_offsets=((100, 100), (150, 150)),
        ),
        _chapter(
            3,
            200,
            300,
            200,
            300,
            title="Three",
            narrated=narrated[2],
            book_no=3,
            paragraph_offsets=((200, 200), (250, 250)),
        ),
    ]
    return TextMap(
        work_id="w1",
        format="azw3",
        title="Example",
        author="Author",
        total_chars=300,
        total_bytes=300,
        chapters=chapters,
    )


def test_proportional_lpr_maps_to_chapter_fraction_and_recall() -> None:
    mapping = TextAudioMap(_three_chapters(), 300)
    card = mapping.lpr_to_position(150)
    assert mapping.method == "proportional"
    assert card["chapter_title"] == "Two"
    assert card["chapter_fraction"] == 0.5
    assert card["mapped_audio_seconds"] == 150
    assert card["previous_paragraph_audio_seconds"] == 100
    assert card["recall_seconds"] == 50
    assert card["audio_seconds"] == 100
    assert card["percent"] == 50.0
    assert card["confidence"] == 0.6


def test_lpr_exactly_at_a_paragraph_start_uses_that_paragraph() -> None:
    mapping = TextAudioMap(_three_chapters(), 300)
    card = mapping.lpr_to_position(150)
    assert card["paragraph_text"] == "Paragraph 2.2"
    assert card["previous_paragraph_text"] == "Paragraph 2.1"


def test_lpr_at_chapter_boundary_belongs_to_the_next_chapter() -> None:
    mapping = TextAudioMap(_three_chapters(), 300)
    card = mapping.lpr_to_position(200)
    assert card["chapter_title"] == "Three"
    assert card["chapter_fraction"] == 0.0


def test_recall_is_capped() -> None:
    chapter = _chapter(
        1,
        0,
        100,
        0,
        100,
        title="One",
        paragraph_offsets=((0, 0), (100, 100)),
    )
    text_map = TextMap(
        work_id="w1",
        format="azw3",
        total_chars=100,
        total_bytes=100,
        chapters=[chapter],
    )
    mapping = TextAudioMap(text_map, 300, recall_max_seconds=30)
    card = mapping.lpr_to_position(100)
    assert card["mapped_audio_seconds"] == 300
    assert card["recall_seconds"] == 30


def test_first_paragraph_uses_the_default_recall() -> None:
    chapter = _chapter(
        1, 0, 100, 0, 100, title="One", paragraph_offsets=((0, 0), (50, 50))
    )
    text_map = TextMap(
        work_id="w1",
        format="azw3",
        total_chars=100,
        total_bytes=100,
        chapters=[chapter],
    )
    mapping = TextAudioMap(text_map, 300, recall_default_seconds=45)
    card = mapping.lpr_to_position(0)
    assert card["recall_seconds"] == 45


def test_non_narrated_chapter_is_not_mapped_to_audio() -> None:
    text_map = _three_chapters(narrated=(True, False, True))
    mapping = TextAudioMap(text_map, 300)
    windows = {
        window.chapter_no: (window.audio_start, window.audio_end)
        for window in mapping.windows.values()
    }
    assert windows[1] == (0, 150)
    assert 2 not in windows
    assert windows[3] == (150, 300)

    card = mapping.lpr_to_position(150)
    assert card["narrated"] is False
    assert card["reason"] == "not_narrated"
    assert card["audio_seconds"] is None
    assert "does not narrate" in card["message"]

    inverse = mapping.audio_to_lpr(200)
    assert inverse["chapter_title"] == "Three"
    assert inverse["lpr"] == 200


def test_manual_anchor_pins_chapter_start_not_proportional() -> None:
    mapping = TextAudioMap(
        _three_chapters(),
        300,
        manual_anchors=[
            {"book_chapter_no": 1, "audio_seconds": 200},
            {"book_chapter_no": 2, "audio_seconds": 250},
        ],
    )
    assert mapping.method == "manual_anchors"
    assert mapping.confidence == CONFIDENCE_CHAPTERS
    assert mapping.windows[1].audio_start == 200
    assert mapping.windows[2].audio_start == 250
    card = mapping.lpr_to_position(50)
    assert card["mapped_audio_seconds"] == 225
    assert card["recall_seconds"] == 25


def test_manual_anchor_interpolates_the_unpinned_tail() -> None:
    mapping = TextAudioMap(
        _three_chapters(),
        300,
        manual_anchors=[{"book_chapter_no": 1, "audio_seconds": 100}],
    )
    assert mapping.windows[1].audio_start == 100
    assert mapping.windows[2].audio_start == pytest.approx(166.667, abs=0.01)
    assert mapping.windows[3].audio_start == pytest.approx(233.333, abs=0.01)
    assert mapping.windows[3].audio_end == 300


def test_audio_chapters_one_to_one_win_over_proportional() -> None:
    mapping = TextAudioMap(
        _three_chapters(),
        300,
        audio_chapters=[
            {"title": "One", "start_seconds": 0, "duration_seconds": 90},
            {"title": "Two", "start_seconds": 90, "duration_seconds": 110},
            {"title": "Three", "start_seconds": 200, "duration_seconds": 100},
        ],
    )
    assert mapping.method == "audio_chapters_1to1"
    assert mapping.confidence == 1.0
    card = mapping.lpr_to_position(150)
    assert card["mapped_audio_seconds"] == 145
    assert mapping.windows[2].audio_start == 90
    assert mapping.windows[2].audio_end == 200


def test_inverse_snaps_to_the_nearest_paragraph_start() -> None:
    mapping = TextAudioMap(_three_chapters(), 300)
    card = mapping.audio_to_lpr(160)
    assert card["chapter_title"] == "Two"
    assert card["lpr"] == 150
    assert card["paragraph_text"] == "Paragraph 2.2"


def test_epub_percent_fallback_has_no_sidecar_position() -> None:
    text_map = _three_chapters()
    for chapter in text_map.chapters:
        chapter.start_byte = None
        chapter.end_byte = None
        for paragraph in chapter.paragraphs:
            paragraph.start_byte = None
    text_map.total_bytes = 0
    mapping = TextAudioMap(text_map, 300)
    assert mapping.has_byte_space is False
    assert mapping.confidence == 0.3

    assert mapping.lpr_to_position(150)["reason"] == "no_byte_space"
    card = mapping.percent_to_position(50)
    assert card["chapter_title"] == "Two"
    assert card["mapped_audio_seconds"] == 150

    inverse = mapping.audio_to_lpr(150)
    assert inverse["lpr"] is None
    assert inverse["manual_location"] is True
    assert inverse["percent"] == 50.0


def test_anchor_for_non_narrated_chapter_is_ignored() -> None:
    text_map = _three_chapters(narrated=(True, False, True))
    mapping = TextAudioMap(
        text_map,
        300,
        manual_anchors=[{"book_chapter_no": 2, "audio_seconds": 10}],
    )
    assert mapping.windows[1].audio_start == 0
    assert 2 not in mapping.windows
    assert mapping.windows[3].audio_start == 150
    assert any("non-narrated" in warning for warning in mapping.warnings)


def test_sapiens_chapter_one_regression_numbers() -> None:
    """The real rawml spans and Sapiens anchors produce the documented map."""
    chapter_one = TextChapter(
        chapter_no=5,
        title="1. An Animal of No Significance",
        level=2,
        narrated=True,
        start_char=3284,
        end_char=49852,
        start_byte=12497,
        end_byte=50131,
        book_chapter_no=1,
        paragraphs=[
            Paragraph(
                start_char=3284,
                start_byte=14232,
                text="There were humans long before there was history.",
            ),
            Paragraph(
                start_char=3284,
                start_byte=14518,
                text="On a hike in East Africa 2 million years ago...",
            ),
            Paragraph(
                start_char=6343,
                start_byte=15556,
                text="Biologists classify organisms into species.",
            ),
        ],
    )
    chapter_two = TextChapter(
        chapter_no=6,
        title="2. The Tree of Knowledge",
        level=2,
        narrated=True,
        start_char=49852,
        end_char=96791,
        start_byte=50131,
        end_byte=97103,
        book_chapter_no=2,
        paragraphs=[
            Paragraph(
                start_char=49852,
                start_byte=50270,
                text="The Tree of Knowledge.",
            )
        ],
    )
    text_map = TextMap(
        work_id="w_sapiens",
        format="azw3",
        title="Sapiens",
        total_chars=900112,
        total_bytes=1083132,
        chapters=[chapter_one, chapter_two],
    )
    mapping = TextAudioMap(
        text_map,
        55122.92,
        manual_anchors=[
            {"book_chapter_no": 1, "audio_seconds": 26.0},
            {"book_chapter_no": 2, "audio_seconds": 2292.4},
        ],
        audio_end_seconds=55122.92,
    )

    card = mapping.lpr_to_position(15556)
    assert card["chapter_fraction"] == pytest.approx(0.081283, abs=1e-6)
    assert card["mapped_audio_seconds"] == pytest.approx(210.220, abs=0.01)
    assert card["paragraph_text"].startswith("Biologists classify")
    assert card["previous_paragraph_text"].startswith("On a hike")

    inverse = mapping.audio_to_lpr(card["mapped_audio_seconds"])
    assert inverse["lpr"] == 15556
    assert inverse["chapter_fraction"] == pytest.approx(0.081283, abs=1e-6)

