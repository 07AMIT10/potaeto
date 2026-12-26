"""Map a Kindle ``lpr`` position to an audiobook time, and back.

v1 is chapter/paragraph proportional: the audio is allocated across the text
chapters that the audiobook actually narrates. Front matter, part headers, and
back matter (Notes/Index/etc.) are skipped so they do not shift every chapter
start. An optional manual anchor list pins chapter starts to silence-detected
audio boundaries; within a chapter, text fraction is still used.

The map never invents an audio time for a non-narrated chapter. The service and
tools surface that as ``not_narrated`` so a request to "continue the Index" does
not silently jump into the middle of the book.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from app.modules.library.reading.text import TextChapter, TextMap, normalize_title

#: Confidence attached to each mapping method. A chapter map or manual anchors
#: are exact at chapter boundaries; whole-book proportional is an estimate;
#: EPUB-only percent is the weakest because there is no byte space.
CONFIDENCE_CHAPTERS = 1.0
CONFIDENCE_PROPORTIONAL = 0.6
CONFIDENCE_PERCENT_ONLY = 0.3


@dataclass(frozen=True)
class ChapterWindow:
    """The audio window assigned to one narrated text chapter."""

    chapter_no: int
    audio_start: float
    audio_end: float

    @property
    def duration(self) -> float:
        return max(0.0, self.audio_end - self.audio_start)


@dataclass
class TextAudioMap:
    """Bidirectional text <-> audio map for one work."""

    text_map: TextMap
    audio_duration: float
    audio_chapters: list[dict[str, Any]] | None = None
    manual_anchors: list[dict[str, Any]] | None = None
    audio_end_seconds: float | None = None
    recall_max_seconds: float = 120.0
    recall_default_seconds: float = 45.0
    windows: dict[int, ChapterWindow] = field(default_factory=dict)
    method: str = "proportional"
    confidence: float = CONFIDENCE_PROPORTIONAL
    warnings: list[str] = field(default_factory=list)
    audio_end: float = field(init=False, default=0.0)

    def __post_init__(self) -> None:
        self.audio_duration = max(0.0, float(self.audio_duration))
        self.audio_end = min(
            self.audio_duration,
            max(0.0, float(self.audio_end_seconds or self.audio_duration)),
        )
        if self.audio_end <= 0:
            self.audio_end = self.audio_duration
        self.recall_max_seconds = max(0.0, float(self.recall_max_seconds))
        self.recall_default_seconds = max(0.0, float(self.recall_default_seconds))
        self._narrated = [
            chapter for chapter in self.text_map.chapters if chapter.narrated
        ]
        if not self._narrated:
            # A map that marked everything non-narrated (good heuristic, bad
            # metadata) should still be usable rather than produce no windows.
            self._narrated = list(self.text_map.chapters)
            if self._narrated:
                self.warnings.append(
                    "no narrated chapters marked; using every chapter"
                )
        self._build_windows()

    # -- construction ---------------------------------------------------

    @property
    def has_byte_space(self) -> bool:
        return self.text_map.has_bytes

    def _narrated_weights(self) -> list[float]:
        return [
            max(1.0, float(chapter.end_char - chapter.start_char))
            for chapter in self._narrated
        ]

    def _build_windows(self) -> None:
        if not self._narrated or self.audio_duration <= 0:
            return
        if self._try_audio_chapters():
            self.method = "audio_chapters_1to1"
            self.confidence = CONFIDENCE_CHAPTERS
            return
        anchors = self._resolve_anchors(self.manual_anchors or [])
        if anchors:
            self._build_anchored(anchors)
            self.method = "manual_anchors"
            self.confidence = CONFIDENCE_CHAPTERS
            return
        self._build_proportional()
        self.method = "proportional"
        self.confidence = (
            CONFIDENCE_PROPORTIONAL if self.has_byte_space else CONFIDENCE_PERCENT_ONLY
        )

    def _try_audio_chapters(self) -> bool:
        chapters = self.audio_chapters or []
        if len(chapters) != len(self._narrated) or not chapters:
            return False
        starts: list[float] = []
        ends: list[float] = []
        for index, item in enumerate(chapters):
            start = max(0.0, float(item.get("start_seconds") or 0))
            end = item.get("end_seconds")
            duration = item.get("duration_seconds")
            if end is not None:
                end_value = float(end)
            elif duration is not None:
                end_value = start + float(duration)
            elif index + 1 < len(chapters):
                end_value = float(chapters[index + 1].get("start_seconds") or start)
            else:
                end_value = self.audio_end
            starts.append(start)
            ends.append(max(start, end_value))

        order = self._match_audio_titles(chapters)
        for audio_index, chapter in zip(order, self._narrated):
            self.windows[chapter.chapter_no] = ChapterWindow(
                chapter_no=chapter.chapter_no,
                audio_start=min(starts[audio_index], self.audio_end),
                audio_end=min(ends[audio_index], self.audio_end),
            )
        return bool(self.windows)

    def _match_audio_titles(
        self, audio_chapters: list[dict[str, Any]]
    ) -> list[int]:
        """Return audio indices in text-chapter order, preferring title matches."""
        remaining = set(range(len(audio_chapters)))
        matches: dict[int, int] = {}
        for chapter_index, chapter in enumerate(self._narrated):
            candidates = _title_candidates(chapter.title)
            for audio_index in sorted(remaining):
                title = str(audio_chapters[audio_index].get("title") or "")
                audio_candidates = _title_candidates(title)
                if candidates & audio_candidates:
                    matches[chapter_index] = audio_index
                    remaining.discard(audio_index)
                    break
        ordered: list[int] = []
        for chapter_index in range(len(self._narrated)):
            if chapter_index in matches:
                ordered.append(matches[chapter_index])
            else:
                ordered.append(min(remaining))
                remaining.discard(min(remaining))
        return ordered

    def _resolve_anchors(
        self, anchors: Iterable[dict[str, Any]]
    ) -> dict[int, float]:
        """Resolve anchor dicts to narrated chapter indices -> audio seconds."""
        resolved: dict[int, float] = {}
        for anchor in anchors:
            if not isinstance(anchor, dict):
                continue
            seconds = anchor.get("audio_seconds", anchor.get("seconds"))
            try:
                value = float(seconds)
            except (TypeError, ValueError):
                self.warnings.append(f"anchor with invalid audio_seconds ignored: {anchor!r}")
                continue
            if value < 0 or value > self.audio_duration + 1:
                self.warnings.append(f"anchor outside the audiobook ignored: {anchor!r}")
                continue
            index = self._chapter_index_for_anchor(anchor)
            if index is None:
                continue
            self._narrated[index]
            resolved[index] = min(max(0.0, value), self.audio_end)
        return resolved

    def _anchor_chapter(self, anchor: dict[str, Any]) -> TextChapter | None:
        book_no = anchor.get("book_chapter_no")
        if book_no is not None:
            try:
                wanted = int(book_no)
            except (TypeError, ValueError):
                wanted = None
            if wanted is not None:
                for chapter in self.text_map.chapters:
                    if chapter.book_chapter_no == wanted:
                        return chapter
        title = anchor.get("title")
        if title:
            wanted_title = normalize_title(str(title))
            for chapter in self.text_map.chapters:
                normalized = normalize_title(chapter.title)
                if normalized == wanted_title or wanted_title in normalized:
                    return chapter
        chapter_no = anchor.get("chapter_no")
        if chapter_no is not None:
            try:
                wanted_no = int(chapter_no)
            except (TypeError, ValueError):
                wanted_no = None
            if wanted_no is not None:
                for chapter in self.text_map.chapters:
                    if chapter.chapter_no == wanted_no:
                        return chapter
        return None

    def _chapter_index_for_anchor(self, anchor: dict[str, Any]) -> int | None:
        chapter = self._anchor_chapter(anchor)
        if chapter is None:
            self.warnings.append(f"anchor did not match a chapter: {anchor!r}")
            return None
        if not chapter.narrated:
            self.warnings.append(
                f"anchor for non-narrated chapter {chapter.title!r} ignored"
            )
            return None
        for index, candidate in enumerate(self._narrated):
            if candidate.chapter_no == chapter.chapter_no:
                return index
        return None

    def _build_proportional(self) -> None:
        weights = self._narrated_weights()
        total = sum(weights)
        if total <= 0:
            total = float(len(weights))
        cursor = 0.0
        for chapter, weight in zip(self._narrated, weights):
            start = self.audio_end * cursor / total
            cursor += weight
            end = self.audio_end * cursor / total
            self.windows[chapter.chapter_no] = ChapterWindow(
                chapter_no=chapter.chapter_no,
                audio_start=start,
                audio_end=end,
            )

    def _build_anchored(self, anchors: dict[int, float]) -> None:
        """Pin chapter starts, interpolating gaps by text character count."""
        weights = self._narrated_weights()
        cumulative = [0.0]
        for weight in weights:
            cumulative.append(cumulative[-1] + weight)
        count = len(self._narrated)
        starts: list[float | None] = [None] * count

        anchor_indices = sorted(anchors)
        for index in anchor_indices:
            starts[index] = anchors[index]

        def interpolate(left: int, left_time: float, right: int, right_time: float) -> None:
            if right <= left:
                return
            span = cumulative[right] - cumulative[left]
            for index in range(left, right):
                if starts[index] is not None:
                    continue
                if span <= 0:
                    starts[index] = left_time + (right_time - left_time) * (
                        index - left
                    ) / max(1, right - left)
                else:
                    starts[index] = left_time + (right_time - left_time) * (
                        cumulative[index] - cumulative[left]
                    ) / span
            if right < len(starts):
                starts[right] = right_time

        first = anchor_indices[0]
        interpolate(0, 0.0, first, anchors[first])
        for left, right in itertools.pairwise(anchor_indices):
            interpolate(left, anchors[left], right, anchors[right])
        last = anchor_indices[-1]
        interpolate(last, anchors[last], count, self.audio_end)

        # Fill any remaining holes (defensive; the interpolation above covers
        # every index when the anchors are inside the narrated set).
        for index in range(count):
            if starts[index] is None:
                starts[index] = 0.0 if index == 0 else float(starts[index - 1])

        for index, chapter in enumerate(self._narrated):
            start = min(max(0.0, float(starts[index] or 0.0)), self.audio_end)
            end = (
                min(max(start, float(starts[index + 1] or start)), self.audio_end)
                if index + 1 < count
                else self.audio_end
            )
            if end <= start and index + 1 < count:
                end = start
            self.windows[chapter.chapter_no] = ChapterWindow(
                chapter_no=chapter.chapter_no,
                audio_start=start,
                audio_end=end,
            )

    # -- text -> audio --------------------------------------------------

    def _chapter_for_byte(self, lpr: int) -> tuple[TextChapter, float]:
        chapter = self.text_map.chapters[0]
        for candidate in self.text_map.chapters:
            if candidate.start_byte is None:
                continue
            if candidate.start_byte <= lpr:
                chapter = candidate
            else:
                break
        return chapter, self._fraction_byte(chapter, lpr)

    def _chapter_for_char(self, char_offset: float) -> tuple[TextChapter, float]:
        chapter = self.text_map.chapters[0]
        for candidate in self.text_map.chapters:
            if candidate.start_char <= char_offset:
                chapter = candidate
            else:
                break
        span = max(1, chapter.end_char - chapter.start_char)
        fraction = (float(char_offset) - chapter.start_char) / span
        return chapter, _clamp(fraction, 0.0, 1.0)

    @staticmethod
    def _fraction_byte(chapter: TextChapter, lpr: int) -> float:
        if chapter.start_byte is None or chapter.end_byte is None:
            return 0.0
        span = max(1, chapter.end_byte - chapter.start_byte)
        return _clamp((float(lpr) - chapter.start_byte) / span, 0.0, 1.0)

    def _char_for_fraction(self, chapter: TextChapter, fraction: float) -> float:
        return chapter.start_char + fraction * max(
            0, chapter.end_char - chapter.start_char
        )

    def _percent_for_char(self, char_offset: float) -> float:
        if self.text_map.total_chars <= 0:
            return 0.0
        return _clamp(char_offset / self.text_map.total_chars * 100.0, 0.0, 100.0)

    def _window_for(self, chapter: TextChapter) -> ChapterWindow | None:
        return self.windows.get(chapter.chapter_no)

    def _audio_time(self, chapter: TextChapter, fraction: float) -> float | None:
        window = self._window_for(chapter)
        if window is None:
            return None
        return window.audio_start + fraction * window.duration

    def lpr_to_position(self, lpr: float) -> dict[str, Any]:
        """Resolve a Kindle ``lpr`` byte offset to chapter + audio time."""
        if not self.text_map.chapters:
            return self._empty("no text chapters")
        if not self.has_byte_space:
            return self._empty(
                "this text source has no byte offsets; use percent", "no_byte_space"
            )
        chapter, fraction = self._chapter_for_byte(int(lpr))
        return self._position_card(chapter, fraction, by="byte")

    def percent_to_position(self, percent: float) -> dict[str, Any]:
        """Resolve a 0-100 book percentage (EPUB fallback) to audio time."""
        if not self.text_map.chapters:
            return self._empty("no text chapters")
        value = _clamp(float(percent), 0.0, 100.0)
        char_offset = value / 100.0 * max(0, self.text_map.total_chars)
        chapter, fraction = self._chapter_for_char(char_offset)
        return self._position_card(chapter, fraction, by="char")

    def _position_card(
        self, chapter: TextChapter, fraction: float, *, by: str
    ) -> dict[str, Any]:
        char_offset = self._char_for_fraction(chapter, fraction)
        percent = self._percent_for_char(char_offset)
        if by == "byte":
            paragraph = chapter.paragraph_at(int(self._byte_for_fraction(chapter, fraction)), by="byte")
        else:
            paragraph = chapter.paragraph_at(int(char_offset), by="char")
        paragraph_text = paragraph.text if paragraph is not None else ""
        previous_text = ""
        previous_position: float | None = None
        if paragraph is not None:
            index = chapter.paragraphs.index(paragraph)
            if index > 0:
                previous = chapter.paragraphs[index - 1]
                previous_text = previous.text
                previous_position = self._paragraph_audio_time(chapter, previous, by)
        card: dict[str, Any] = {
            "chapter_no": chapter.chapter_no,
            "book_chapter_no": chapter.book_chapter_no,
            "chapter_title": chapter.title,
            "chapter_fraction": round(fraction, 6),
            "percent": round(percent, 3),
            "char_offset": round(char_offset, 3),
            "lpr": (
                round(self._byte_for_fraction(chapter, fraction))
                if by == "byte" and chapter.start_byte is not None
                else None
            ),
            "paragraph_text": paragraph_text,
            "previous_paragraph_text": previous_text,
            "narrated": bool(chapter.narrated),
            "method": self.method,
            "confidence": self.confidence,
        }
        if not chapter.narrated:
            card.update(
                {
                    "audio_seconds": None,
                    "recall_seconds": 0.0,
                    "previous_paragraph_audio_seconds": None,
                    "reason": "not_narrated",
                    "message": (
                        f"Kindle is in {chapter.title!r}, which the audiobook "
                        "does not narrate."
                    ),
                }
            )
            return card

        mapped = self._audio_time(chapter, fraction)
        if mapped is None:
            card.update(
                {
                    "audio_seconds": None,
                    "recall_seconds": 0.0,
                    "previous_paragraph_audio_seconds": None,
                    "reason": "no_audio_window",
                    "message": "No audio duration is available for this book.",
                }
            )
            return card

        recall_seconds = self._recall_seconds(chapter, mapped, paragraph, previous_position)
        card.update(
            {
                "mapped_audio_seconds": round(mapped, 3),
                "audio_seconds": round(max(0.0, mapped - recall_seconds), 3),
                "recall_seconds": round(recall_seconds, 3),
                "previous_paragraph_audio_seconds": (
                    None if previous_position is None else round(previous_position, 3)
                ),
                "reason": None,
                "message": (
                    f"Kindle {chapter.title!r} at {percent:.1f}% maps to "
                    f"{_clock(mapped)}; start one paragraph earlier at "
                    f"{_clock(max(0.0, mapped - recall_seconds))}."
                ),
            }
        )
        return card

    def _byte_for_fraction(self, chapter: TextChapter, fraction: float) -> float:
        if chapter.start_byte is None or chapter.end_byte is None:
            return 0.0
        return chapter.start_byte + fraction * max(
            0, chapter.end_byte - chapter.start_byte
        )

    def _paragraph_audio_time(
        self, chapter: TextChapter, paragraph, by: str
    ) -> float | None:
        window = self._window_for(chapter)
        if window is None:
            return None
        if by == "byte" and chapter.start_byte is not None and paragraph.start_byte is not None:
            span = max(1, (chapter.end_byte or chapter.start_byte) - chapter.start_byte)
            fraction = _clamp(
                (paragraph.start_byte - chapter.start_byte) / span, 0.0, 1.0
            )
        else:
            span = max(1, chapter.end_char - chapter.start_char)
            fraction = _clamp(
                (paragraph.start_char - chapter.start_char) / span, 0.0, 1.0
            )
        return window.audio_start + fraction * window.duration

    def _recall_seconds(
        self,
        chapter: TextChapter,
        mapped: float,
        paragraph,
        previous_audio: float | None,
    ) -> float:
        if previous_audio is not None:
            rewind = mapped - previous_audio
        elif paragraph is None:
            rewind = self.recall_default_seconds
        else:
            window = self._window_for(chapter)
            chapter_start = window.audio_start if window is not None else 0.0
            rewind = min(self.recall_default_seconds, max(0.0, mapped - chapter_start))
            if rewind <= 0:
                rewind = self.recall_default_seconds
        return _clamp(rewind, 0.0, self.recall_max_seconds)

    # -- audio -> text --------------------------------------------------

    def audio_to_lpr(self, audio_seconds: float) -> dict[str, Any]:
        """Map an audio time back to a paragraph-snapped Kindle/EPUB position."""
        if not self._narrated:
            return self._empty("no text chapters")
        value = _clamp(float(audio_seconds), 0.0, self.audio_end)
        chapter, fraction = self._chapter_for_audio(value)
        return self._audio_to_card(chapter, fraction, value)

    def _chapter_for_audio(self, value: float) -> tuple[TextChapter, float]:
        chosen = self._narrated[0]
        fraction = 0.0
        for chapter in self._narrated:
            window = self.windows.get(chapter.chapter_no)
            if window is None:
                continue
            if value < window.audio_start:
                return chapter, 0.0
            if window.audio_start <= value < window.audio_end:
                span = window.duration
                chosen = chapter
                fraction = 0.0 if span <= 0 else (value - window.audio_start) / span
                return chosen, _clamp(fraction, 0.0, 1.0)
            chosen = chapter
            fraction = 1.0
        return chosen, fraction

    def _audio_to_card(
        self, chapter: TextChapter, fraction: float, audio_seconds: float
    ) -> dict[str, Any]:
        if self.has_byte_space and chapter.start_byte is not None:
            raw = round(self._byte_for_fraction(chapter, fraction))
            paragraph = chapter.paragraph_at(raw, by="byte")
            if paragraph is not None and paragraph.start_byte is not None:
                lpr = int(paragraph.start_byte)
            else:
                lpr = int(chapter.start_byte)
            char_offset = self._char_for_fraction(chapter, fraction)
            paragraph_text = paragraph.text if paragraph is not None else ""
        else:
            raw_char = round(self._char_for_fraction(chapter, fraction))
            paragraph = chapter.paragraph_at(raw_char, by="char")
            char_offset = (
                float(paragraph.start_char)
                if paragraph is not None
                else float(chapter.start_char)
            )
            lpr = None
            paragraph_text = paragraph.text if paragraph is not None else ""

        return {
            "audio_seconds": round(audio_seconds, 3),
            "chapter_no": chapter.chapter_no,
            "book_chapter_no": chapter.book_chapter_no,
            "chapter_title": chapter.title,
            "chapter_fraction": round(fraction, 6),
            "lpr": lpr,
            "char_offset": round(char_offset, 3),
            "percent": round(self._percent_for_char(char_offset), 3),
            "audio_percent": round(
                (audio_seconds / self.audio_duration * 100.0)
                if self.audio_duration > 0
                else 0.0,
                3,
            ),
            "paragraph_text": paragraph_text,
            "snapped_to_paragraph": paragraph is not None,
            "manual_location": lpr is None,
            "method": self.method,
            "confidence": self.confidence,
            "message": (
                f"Audio {_clock(audio_seconds)} maps to {chapter.title!r} "
                f"({self._percent_for_char(char_offset):.1f}%)."
            ),
        }

    # -- misc -----------------------------------------------------------

    def _empty(self, message: str, reason: str = "no_text") -> dict[str, Any]:
        return {
            "chapter_no": None,
            "book_chapter_no": None,
            "chapter_title": "",
            "chapter_fraction": None,
            "percent": None,
            "lpr": None,
            "char_offset": None,
            "paragraph_text": "",
            "previous_paragraph_text": "",
            "narrated": None,
            "audio_seconds": None,
            "mapped_audio_seconds": None,
            "recall_seconds": 0.0,
            "reason": reason,
            "method": self.method,
            "confidence": self.confidence,
            "message": message,
        }

    def summary(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "confidence": self.confidence,
            "audio_duration": round(self.audio_duration, 3),
            "audio_end": round(self.audio_end, 3),
            "narrated_chapters": [chapter.chapter_no for chapter in self._narrated],
            "windows": [
                {
                    "chapter_no": window.chapter_no,
                    "audio_start": round(window.audio_start, 3),
                    "audio_end": round(window.audio_end, 3),
                }
                for window in sorted(
                    self.windows.values(), key=lambda item: item.audio_start
                )
            ],
            "warnings": list(self.warnings),
        }


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _clock(seconds: float) -> str:
    total = max(0, round(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _title_candidates(title: str) -> set[str]:
    normalized = normalize_title(title)
    candidates = {normalized} if normalized else set()
    stripped = re.sub(r"^chapter\s+\d+\s*[:.\-]?\s*", "", normalized)
    if stripped:
        candidates.add(stripped)
    return candidates
