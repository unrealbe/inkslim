"""Extract lightweight PDF text-object typography for heading detection."""

from __future__ import annotations

import ctypes
import logging
import math
from typing import Any

import pypdfium2 as pdfium

logger = logging.getLogger(__name__)


class TypographyRecord:
    """Compact mapping-like record for the few fields structure detection uses."""

    __slots__ = ("bbox", "font_size", "text_length", "bold", "italic")

    def __init__(self, bbox, font_size, text_length, bold, italic):
        self.bbox = bbox
        self.font_size = font_size
        self.text_length = text_length
        self.bold = bold
        self.italic = italic

    def get(self, key: str, default=None):
        return getattr(self, key, default)

    def __getitem__(self, key: str):
        return getattr(self, key)


def _font_is_italic(font_name: str) -> bool:
    """Recognize common PDF font naming conventions for italic faces."""
    normalized = str(font_name or "").casefold().strip()
    return (
        any(token in normalized for token in ("italic", "oblique", "kursiv"))
        or normalized.endswith(("-it", "-boldit", "-semiboldit"))
    )


def _effective_font_scale(matrix: Any) -> float:
    """Return transformed text height perpendicular to its baseline."""
    baseline_scale = math.hypot(matrix.a, matrix.b)
    determinant = abs(matrix.a * matrix.d - matrix.b * matrix.c)
    if baseline_scale <= 0:
        return 0.0
    return determinant / baseline_scale


def extract_page_typography(page: Any) -> list[TypographyRecord]:
    """Return normalized bounds and font attributes for native PDF text objects.

    Text-page and page-object handles are scoped to this call. PDFium owns the
    page objects and font handles, so they must not be closed individually.
    A malformed text object is skipped without failing text extraction.
    """
    left_bound, bottom_bound, right_bound, top_bound = (
        float(value) for value in page.get_bbox()
    )
    page_width = right_bound - left_bound
    page_height = top_bound - bottom_bound
    if (
        page_width <= 0 or page_height <= 0
        or not all(math.isfinite(value) for value in (
            left_bound, bottom_bound, right_bound, top_bound
        ))
    ):
        return []

    text_page = page.get_textpage()
    records: list[TypographyRecord] = []
    try:
        text_objects = page.get_objects(
            filter=[pdfium.raw.FPDF_PAGEOBJ_TEXT],
            textpage=text_page,
        )
        for obj in text_objects:
            try:
                text = " ".join(str(obj.extract()).split()).strip()
                if not text:
                    continue
                x0, y0, x1, y1 = (float(value) for value in obj.get_bounds())
                font_size = float(obj.get_font_size())
                if (
                    not all(math.isfinite(value) for value in (x0, y0, x1, y1, font_size))
                    or x0 >= x1 or y0 >= y1 or font_size <= 0
                ):
                    continue
                # PDFium reports the font's nominal size. Include the text
                # object and enclosing Form XObject transforms so visual size
                # comparisons reflect the rendered page appearance.
                effective_scale = 1.0
                container_transform = None
                try:
                    matrix = obj.get_matrix()
                    container = getattr(obj, "container", None)
                    while container is not None:
                        parent_matrix = container.get_matrix()
                        matrix = matrix.multiply(parent_matrix)
                        container_transform = (
                            parent_matrix if container_transform is None
                            else container_transform.multiply(parent_matrix)
                        )
                        container = getattr(container, "container", None)
                    # Measure the transformed text height perpendicular to
                    # its baseline. The raw vertical vector includes shear, so
                    # its length alone overstates the font size on skewed text.
                    candidate_scale = _effective_font_scale(matrix)
                    if math.isfinite(candidate_scale) and candidate_scale > 0:
                        effective_scale = candidate_scale
                except (AttributeError, TypeError, ValueError, OverflowError):
                    # Older/unsupported page-object wrappers retain nominal
                    # font size rather than losing all typography metadata.
                    container_transform = None
                if container_transform is not None:
                    # Form children expose bounds in their parent form's
                    # coordinates; map those bounds through all ancestors to
                    # page coordinates before matching reconstructed text.
                    x0, y0, x1, y1 = container_transform.on_rect(x0, y0, x1, y1)
                font_size *= effective_scale
                # Font metadata is optional. A damaged/unsupported font
                # must not discard otherwise valid text geometry and size.
                font_name = ""
                weight = 400
                try:
                    font = obj.get_font()
                except Exception:
                    font = None
                if font is not None:
                    try:
                        font_name = str(font.get_base_name() or "")
                    except Exception:
                        font_name = ""
                    try:
                        weight = int(font.get_weight())
                    except Exception:
                        weight = 400
                normalized_name = font_name.casefold()
                # PDFium's raw API exposes font flags and italic angle; the
                # pypdfium2 PdfFont helper does not wrap these functions.
                # Keep the font-name heuristic as a fallback when metadata is
                # unavailable or the underlying PDF font is malformed.
                font_flags = 0
                italic_angle = 0.0
                if font is not None:
                    try:
                        font_flags = int(pdfium.raw.FPDFFont_GetFlags(font))
                    except Exception:
                        font_flags = 0
                    try:
                        # PDFium writes the italic angle (degrees
                        # counterclockwise from vertical) through an output
                        # pointer and returns whether the call succeeded.
                        angle = ctypes.c_int()
                        if pdfium.raw.FPDFFont_GetItalicAngle(
                            font, ctypes.byref(angle)
                        ):
                            italic_angle = float(angle.value)
                    except Exception:
                        italic_angle = 0.0
                # PDFium's FPDF_FONT_ITALIC flag is bit 6 (0x40).
                italic = (
                    bool(font_flags & 0x40)
                    or (math.isfinite(italic_angle) and abs(italic_angle) > 0.01)
                    or _font_is_italic(normalized_name)
                )
                # PDFium may report weight 0 (unknown) for embedded/base-14
                # fonts. Font naming is a useful independent fallback.
                bold = weight >= 600 or any(
                    token in normalized_name
                    for token in ("bold", "demi", "semibold", "black", "heavy")
                )
                records.append(TypographyRecord(
                    bbox=(
                        max(0.0, min(1.0, (x0 - left_bound) / page_width)),
                        max(0.0, min(1.0, (top_bound - y1) / page_height)),
                        max(0.0, min(1.0, (x1 - left_bound) / page_width)),
                        max(0.0, min(1.0, (top_bound - y0) / page_height)),
                    ),
                    font_size=font_size,
                    text_length=len(text),
                    bold=bold,
                    italic=italic,
                ))
            except Exception as exc:
                logger.debug("Skipping unreadable PDF text-object typography: %s", exc)
    finally:
        text_page.close()
    return records
