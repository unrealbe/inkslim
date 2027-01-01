"""Conservative document structure detection from cleaned paragraphs.

Explicit chapter labels, unambiguous numbered headings, standalone all-caps
labels and conservatively detected visual display headings are annotated.
Source paragraph text is never rewritten; the annotations are persisted separately.
"""
from __future__ import annotations

import math
import re
import unicodedata
from typing import Any, Iterable

SCHEMA_VERSION = 7
# Headings that are recognized only by their shape (a leading number, or short capitals) are
# accepted from OCR text only when the OCR was reasonably sure about it. Artwork, spines and
# logos give fragments such as "4 x Pa > a x oe I z m" that otherwise become chapters.
# Explicit labels such as "Chapter 4" are specific enough not to need this.
MIN_HEADING_OCR_CONFIDENCE = 75.0
_CHAPTER = re.compile(
    r"^(?:chapter|hoofdstuk|chapitre|kapitel|deel|part|partie|teil)\s+"
    r"(?:\d{1,3}|[ivxlcdm]{1,12}|[a-z]+)"
    r"(?:\s*[:.\-–—]\s*.+)?$",
    re.IGNORECASE,
)
_SECTION = {
    "prologue", "epilogue", "foreword", "afterword", "preface",
    "introduction", "conclusion", "contents", "voorwoord", "nawoord",
    "inleiding", "besluit", "inhoud",
}
_NUMBERED = re.compile(r"^(\d{1,3}(?:\.\d{1,2}){0,2})\s+(.{2,75})$")
_TERMINAL = re.compile(r"[.!?…]$")
_TOC_LABELS = {
    "contents", "table of contents", "content", "inhoud", "inhoudsopgave",
    "sommaire", "table des matieres", "inhalt", "inhaltsverzeichnis", "indice",
}
# These are front-matter/marketing labels, not meaningful navigation targets.
# Keep this deliberately narrow: don't suppress arbitrary short uppercase text.
_NON_NAVIGATION_LABELS = {"newsletter"}
_ISBN_LINE = re.compile(r"^isbn(?:[- ]?(?:10|13))?(?:\s+|$|[:#]).*$", re.IGNORECASE)
_TOC_ENTRY = re.compile(
    r"^.{3,100}?(?:\.{2,}|…+|\s+)\s*(?:\d{1,4}|[ivxlcdm]{1,8})$",
    re.IGNORECASE,
)
_COPYRIGHT_SIGNALS = (
    "copyright", "all rights reserved", "isbn", "published by",
    "first published", "edition", "©",
)


def _page_role(
    paragraphs: list[dict[str, Any]], *, page_number: int, total_pages: int
) -> tuple[str | None, str | None]:
    """Classify only highly recognizable early contents/copyright pages.

    These pages are omitted from the reading flow because EPUB navigation is
    generated from the detected structure. Ambiguous pages remain untouched.
    """
    early_page_limit = min(10, max(1, (total_pages + 4) // 5))
    if page_number > early_page_limit:
        return None, None

    texts = [
        " ".join(str(item.get("text", "")).split()).strip()
        for item in paragraphs
        if isinstance(item, dict) and isinstance(item.get("text"), str)
    ]
    texts = [item for item in texts if item]
    if not texts:
        return None, None

    normalized = {_normalize(item).strip(" :.-") for item in texts}
    has_contents_label = bool(normalized & _TOC_LABELS)
    toc_entries = sum(
        1 for item in texts
        if len(item) <= 120 and not _TERMINAL.search(item)
        and _TOC_ENTRY.fullmatch(item)
    )
    if (has_contents_label and toc_entries >= 2) or (
        toc_entries >= 4 and toc_entries / len(texts) >= 0.6
    ):
        reason = (
            "contents_heading_and_page_numbered_entries"
            if has_contents_label else "repeated_page_numbered_entries"
        )
        return "contents", reason

    joined = " ".join(texts).casefold()
    signals = {signal for signal in _COPYRIGHT_SIGNALS if signal in joined}
    word_count = sum(len(item.split()) for item in texts)
    if word_count <= 120 and (
        len(signals) >= 2
        or ("all rights reserved" in signals and "isbn" in signals)
    ):
        return "copyright", "multiple_copyright_metadata_signals"

    return None, None


def _bbox(paragraph: dict[str, Any]) -> tuple[float, float, float, float] | None:
    value = paragraph.get("bbox")
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        box = tuple(float(item) for item in value)
    except (TypeError, ValueError):
        return None
    x0, y0, x1, y1 = box
    return box if 0 <= x0 <= x1 <= 1 and 0 <= y0 <= y1 <= 1 else None


def _normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _unreliable_ocr(paragraph: dict[str, Any]) -> bool:
    """True when the paragraph is OCR text that the engine itself was not sure about."""
    if paragraph.get("source") == "native":
        return False
    confidence = paragraph.get("confidence")
    return (
        isinstance(confidence, (int, float))
        and not isinstance(confidence, bool)
        and confidence < MIN_HEADING_OCR_CONFIDENCE
    )


def _visual_typography(
    paragraph: dict[str, Any], records: list[Any]
) -> list[dict[str, Any]]:
    """Return compatible styles whose combined text runs cover the paragraph."""
    paragraph_box = _bbox(paragraph)
    if paragraph_box is None or not records:
        return []
    px0, py0, px1, py1 = paragraph_box
    paragraph_area = max(0.000001, (px1 - px0) * (py1 - py0))
    groups: dict[tuple[float, bool, bool], list[tuple[float, float, float, float]]] = {}
    for record in records:
        box = record.get("bbox")
        try:
            x0, y0, x1, y1 = (float(value) for value in box)
            size = float(record.get("font_size"))
            weight = int(record.get("font_weight", 400))
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(value) for value in (x0, y0, x1, y1, size)):
            continue
        if x0 >= x1 or y0 >= y1 or size <= 0:
            continue
        clipped = (
            max(px0, x0), max(py0, y0), min(px1, x1), min(py1, y1)
        )
        if clipped[0] >= clipped[2] or clipped[1] >= clipped[3]:
            continue
        bold = bool(record.get("bold")) or weight >= 600
        italic = bool(record.get("italic"))
        # Group only near-identical sizes with the same emphasis. This allows
        # fragmented headings while preventing a large regular run and a
        # separate bold body run from manufacturing a style neither has.
        key = (round(size, 1), bold, italic)
        groups.setdefault(key, []).append(clipped)

    def union_area(rectangles: list[tuple[float, float, float, float]]) -> float:
        xs = sorted({edge for rect in rectangles for edge in (rect[0], rect[2])})
        area = 0.0
        for left, right in zip(xs, xs[1:]):
            if right <= left:
                continue
            intervals = sorted(
                (rect[1], rect[3]) for rect in rectangles
                if rect[0] < right and rect[2] > left
            )
            covered_y = 0.0
            if intervals:
                current_start, current_end = intervals[0]
                for y0, y1 in intervals[1:]:
                    if y0 <= current_end:
                        current_end = max(current_end, y1)
                    else:
                        covered_y += current_end - current_start
                        current_start, current_end = y0, y1
                covered_y += current_end - current_start
            area += (right - left) * covered_y
        return area

    styles = []
    for (size, bold, italic), rectangles in groups.items():
        coverage = union_area(rectangles) / paragraph_area
        if coverage >= 0.35:
            styles.append({
                "font_size": size,
                "bold": bold,
                "italic": italic,
                "coverage": min(1.0, coverage),
            })
    return styles


def _looks_like_visual_heading(text: str) -> bool:
    """Accept short, punctuated-free headings across supported languages.

    Strong typography/layout evidence is more reliable than English title-case
    rules. Requiring an uppercase first letter avoids promoting ordinary
    sentence-case body text while allowing Dutch, French, German and accents.
    """
    words = text.split()
    if not 2 <= len(words) <= 10:
        return False
    first_letter = next((char for char in text if char.isalpha()), "")
    return bool(first_letter and first_letter.isupper() and not _TERMINAL.search(text))


def _looks_like_title_case_heading(text: str) -> bool:
    """Recognize title case across common European book languages."""
    connectors = {
        "a", "an", "and", "as", "at", "but", "by", "for", "from", "in",
        "into", "nor", "of", "on", "or", "over", "per", "the", "to", "up",
        "via", "vs", "with", "de", "het", "van", "der", "den", "des",
        "la", "le", "les", "du", "et", "en", "au", "aux", "un", "une",
        "da", "di", "del", "della", "das", "do", "dos", "e",
    }
    words = re.findall(r"[^\W\d_]+(?:['’][^\W\d_]+)?", text, re.UNICODE)
    if not 2 <= len(words) <= 10:
        return False
    for index, word in enumerate(words):
        if index > 0 and word.casefold() in connectors:
            continue
        first_letter = next((char for char in word if char.isalpha()), "")
        if not first_letter or not first_letter.isupper():
            return False
    return True


def _weighted_body_font_size(records: Iterable[Any]) -> float | None:
    """Estimate body size from a compact, text-weighted size histogram."""
    weight_by_size: dict[float, int] = {}
    for record in records:
        try:
            size = float(record.get("font_size"))
            if not math.isfinite(size) or size <= 0:
                continue
            text_length = record.get("text_length")
            if type(text_length) is int and text_length >= 0:
                weight = max(1, text_length)
            else:
                text = " ".join(str(record.get("text", "")).split()).strip()
                weight = max(1, len(text))
        except (AttributeError, TypeError, ValueError):
            continue
        weight_by_size[size] = weight_by_size.get(size, 0) + weight
    if not weight_by_size:
        return None

    weighted = sorted(weight_by_size.items())
    threshold = sum(weight for _, weight in weighted) * 0.40
    cumulative = 0
    for size, weight in weighted:
        cumulative += weight
        if cumulative >= threshold:
            return size
    return weighted[-1][0]


def _has_vertical_isolation(
    paragraph: dict[str, Any], page_paragraphs: list[dict[str, Any]]
) -> bool:
    """Require clear whitespace both above and below a potential display line."""
    target = _bbox(paragraph)
    if target is None:
        return False
    _, top, _, bottom = target
    height = bottom - top
    if height <= 0:
        return False

    previous_bottoms: list[float] = []
    next_tops: list[float] = []
    paragraph_index = paragraph.get("paragraph_index")
    for other in page_paragraphs:
        if other is paragraph or other.get("paragraph_index") == paragraph_index:
            continue
        other_box = _bbox(other)
        if other_box is None:
            continue
        _, other_top, _, other_bottom = other_box
        if other_bottom <= top:
            previous_bottoms.append(other_bottom)
        elif other_top >= bottom:
            next_tops.append(other_top)
        else:
            # A vertically overlapping paragraph is not whitespace. This also
            # conservatively rejects text in an adjacent column at the same y.
            return False

    # Both neighboring text regions must be separated by a substantial gap.
    # This is deliberately relative to the candidate's line height so the
    # rule works across page sizes and common PDF coordinate scales.
    minimum_gap = max(0.012, height * 0.55)
    # A missing neighbour means the candidate is at the page edge (or the
    # neighbour was removed as a running header/footer). Treat that side as
    # open whitespace; require a measured gap on every side with a neighbour.
    gap_above = top - max(previous_bottoms) if previous_bottoms else minimum_gap
    gap_below = min(next_tops) - bottom if next_tops else minimum_gap
    return gap_above >= minimum_gap and gap_below >= minimum_gap


def _is_page_opening_paragraph(
    paragraph: dict[str, Any], page_paragraphs: list[dict[str, Any]]
) -> bool:
    """Return whether a paragraph is among the first two page text blocks."""
    paragraph_index = paragraph.get("paragraph_index")
    for position, candidate in enumerate(page_paragraphs):
        if not isinstance(candidate, dict):
            continue
        if candidate is paragraph or (
            paragraph_index is not None
            and candidate.get("paragraph_index") == paragraph_index
        ):
            return position <= 1
    return False


def _classify(
    paragraph: dict[str, Any], *, suppressed: list[bool] | None = None,
    typography: list[Any] | None = None,
    median_font_size: float | None = None,
    layout_isolated: bool = False,
    page_opening: bool = False,
) -> dict[str, Any] | None:
    text = paragraph.get("text")
    box = _bbox(paragraph)
    if not isinstance(text, str) or box is None:
        return None
    clean = " ".join(text.split()).strip()
    normalized = _normalize(clean)
    if not 3 <= len(clean) <= 100 or _TERMINAL.search(clean) or box[1] > 0.82 or box[3] < 0.02:
        return None
    # ISBN metadata and a standalone newsletter label are commonly mistaken for
    # display headings by the all-caps heuristic, creating junk EPUB TOC entries.
    if normalized in _NON_NAVIGATION_LABELS or _ISBN_LINE.fullmatch(clean):
        return None

    shape_only = False
    visual_styles = _visual_typography(paragraph, typography or [])
    if _CHAPTER.fullmatch(normalized):
        kind, confidence, reason, chapter_start = (
            "chapter_heading", 0.98, "explicit_multilingual_chapter_label", True
        )
    elif normalized in _SECTION:
        kind, confidence, reason, chapter_start = (
            "section_heading", 0.94, "recognized_standalone_section_label", False
        )
    else:
        shape_only = True
        numbered = _NUMBERED.fullmatch(clean)
        if numbered:
            number = numbered.group(1)
            kind = "chapter_heading" if "." not in number else "section_heading"
            confidence, reason, chapter_start = 0.88, "standalone_numbered_heading", "." not in number
        else:
            letters = [character for character in clean if character.isalpha()]
            words = clean.split()
            if len(letters) < 4 or len(words) > 10:
                return None
            if sum(character.isupper() for character in letters) / len(letters) >= 0.85:
                kind, confidence, reason, chapter_start = (
                    "display_heading", 0.78, "short_standalone_all_caps_text", False
                )
            else:
                # Visual styling is an additional signal, never a replacement
                # for standalone geometry and conservative text-length limits.
                if (
                    paragraph.get("source") != "native"
                    or not visual_styles
                    or median_font_size is None
                    or not _looks_like_visual_heading(clean)
                ):
                    return None
                # Evaluate each compatible style independently. Do not combine
                # the size from one run with bold/italic from another.
                strongly_emphasized = any(
                    (style["font_size"] / max(0.1, median_font_size) >= 1.28)
                    or (
                        style["bold"]
                        and style["font_size"] / max(0.1, median_font_size) >= 1.12
                    )
                    or (
                        style["italic"] and style["bold"]
                        and style["font_size"] / max(0.1, median_font_size) >= 1.05
                    )
                    # Same-size emphasis is accepted only when the paragraph
                    # is also isolated by generous whitespace on both sides.
                    # This catches italic/bold display lines without relying
                    # on a particular background color or frame.
                    or (
                        layout_isolated
                        and (style["italic"] or style["bold"])
                        and style["coverage"] >= 0.70
                        and style["font_size"] / max(0.1, median_font_size) >= 0.95
                        and _looks_like_title_case_heading(clean)
                    )
                    for style in visual_styles
                )
                if not strongly_emphasized:
                    return None
                # A large title opening a page is a plausible story/chapter
                # boundary, unlike an inline display heading. Keep it eligible
                # for Gemini's semantic decision rather than locking it out.
                page_opening_title = (
                    page_opening
                    and box[1] < 0.35
                    and any(
                        style["font_size"] / max(0.1, median_font_size) >= 1.5
                        for style in visual_styles
                    )
                )
                if page_opening_title:
                    kind, confidence, reason, chapter_start = (
                        "display_heading", 0.86,
                        "large_visual_page_opening_title", False
                    )
                else:
                    kind, confidence, reason, chapter_start = (
                        "styled_heading", 0.84,
                        "visually_emphasized_standalone_text", False
                    )

    paragraph_index = paragraph.get("paragraph_index")
    if type(paragraph_index) is not int or paragraph_index < 0:
        return None

    if shape_only and _unreliable_ocr(paragraph):
        if suppressed is not None:
            suppressed.append(True)
        return None
    return {
        "paragraph_index": paragraph_index,
        "text": clean,
        "kind": kind,
        "chapter_start": chapter_start,
        "confidence": confidence,
        "reason": reason,
        "bbox": list(box),
    }



def _repeated_running_title_keys(
    pages: dict[int, list[dict[str, Any]]], *, total_pages: int
) -> set[tuple[int, int]]:
    """Identify identical native-text titles repeated at stable top-page positions.

    Running titles can sit just below the legacy marginalia cutoff. Use a
    document-level repetition check so visually large headers are not promoted
    to separate EPUB chapters merely because they survive page cleanup.
    """
    minimum_pages = max(3, math.ceil(total_pages * 0.20))
    occurrences: dict[str, list[tuple[int, int, float, float]]] = {}
    for page_number, paragraphs in pages.items():
        for paragraph in paragraphs:
            if paragraph.get("source") != "native":
                continue
            text = paragraph.get("text")
            box = _bbox(paragraph)
            if not isinstance(text, str) or box is None:
                continue
            clean = " ".join(text.split())
            words = clean.split()
            if not 2 <= len(words) <= 10 or not 3 <= len(clean) <= 100:
                continue
            center_x = (box[0] + box[2]) / 2
            center_y = (box[1] + box[3]) / 2
            # Running titles belong near the top edge; genuine mid-page
            # display headings are deliberately outside this repetition rule.
            if center_y > 0.25:
                continue
            key = _normalize(clean)
            if key:
                occurrences.setdefault(key, []).append(
                    (page_number, paragraph.get("paragraph_index"), center_x, center_y)
                )

    repeated: set[tuple[int, int]] = set()
    for items in occurrences.values():
        page_numbers = {item[0] for item in items}
        if len(page_numbers) < minimum_pages:
            continue
        xs = [item[2] for item in items]
        ys = [item[3] for item in items]
        if max(xs) - min(xs) > 0.10 or max(ys) - min(ys) > 0.035:
            continue
        repeated.update(
            (page_number, paragraph_index)
            for page_number, paragraph_index, _, _ in items
            if type(paragraph_index) is int and paragraph_index >= 0
        )
    return repeated

def detect_document_structure(
    pages: dict[int, list[dict[str, Any]]], *, total_pages: int,
    typography_by_page: dict[int, list[Any]] | None = None,
) -> tuple[dict[str, Any], dict[int, list[dict[str, Any]]]]:
    """Return document-level chapter index and separate per-page annotations."""
    if total_pages < 1:
        raise ValueError("total_pages must be at least 1")
    if any(type(page) is not int or page < 1 or page > total_pages for page in pages):
        raise ValueError("page number is outside the document")

    annotations: dict[int, list[dict[str, Any]]] = {}
    chapters: list[dict[str, Any]] = []
    heading_count = 0
    suppressed_low_confidence = 0
    page_roles: dict[str, str] = {}
    excluded_pages: list[int] = []
    exclusion_reasons: dict[str, str] = {}
    # Estimate the body font from the whole document. A page-local baseline
    # fails on sparse pages and footnote-heavy pages where the heading itself
    # or footnotes dominate the local distribution.
    all_typography = (
        record
        for records in (typography_by_page or {}).values()
        for record in records
    )
    document_body_font_size = _weighted_body_font_size(all_typography)

    for page_number in range(1, total_pages + 1):
        page_paragraphs = pages.get(page_number, [])
        role, reason = _page_role(
            page_paragraphs, page_number=page_number, total_pages=total_pages
        )
        if role is not None:
            page_roles[str(page_number)] = role
            excluded_pages.append(page_number)
            if reason:
                exclusion_reasons[str(page_number)] = reason
            annotations[page_number] = []
            continue
        page_annotations = []
        page_typography = (typography_by_page or {}).get(page_number, [])
        median_font_size = document_body_font_size
        for paragraph in page_paragraphs:
            suppression = []
            annotation = _classify(
                paragraph, suppressed=suppression, typography=page_typography,
                median_font_size=median_font_size,
                layout_isolated=_has_vertical_isolation(paragraph, page_paragraphs),
                page_opening=_is_page_opening_paragraph(paragraph, page_paragraphs),
            )
            if annotation is None:
                suppressed_low_confidence += len(suppression)
                continue
            heading_count += 1
            if annotation["chapter_start"]:
                chapter = {
                    "chapter_index": len(chapters) + 1,
                    "page_number": page_number,
                    "paragraph_index": annotation["paragraph_index"],
                    "title": annotation["text"],
                    "confidence": annotation["confidence"],
                    "reason": annotation["reason"],
                }
                chapters.append(chapter)
                annotation["chapter_index"] = chapter["chapter_index"]
            page_annotations.append(annotation)
        annotations[page_number] = page_annotations

    # A large repeated running title may otherwise be mistaken for a
    # chapter-opening display heading by the document-model fallback. Keep its
    # visual emphasis inline, but remove chapter eligibility.
    repeated_running_titles = _repeated_running_title_keys(
        pages, total_pages=total_pages
    )
    for page_number, page_annotations in annotations.items():
        for annotation in page_annotations:
            key = (page_number, annotation.get("paragraph_index"))
            if (
                key in repeated_running_titles
                and annotation.get("reason") == "large_visual_page_opening_title"
            ):
                annotation["kind"] = "styled_heading"
                annotation["confidence"] = 0.84
                annotation["reason"] = "repeated_running_title"

    analysis = {
        "schema_version": SCHEMA_VERSION,
        "total_pages": total_pages,
        "page_roles": page_roles,
        "excluded_pages": excluded_pages,
        "exclusion_reasons": exclusion_reasons,
        "heading_count": heading_count,
        "suppressed_low_confidence_headings": suppressed_low_confidence,
        "chapter_count": len(chapters),
        "chapters": chapters,
    }
    return analysis, annotations
