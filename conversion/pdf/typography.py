"""Extract lightweight PDF text-object typography for heading detection."""

from __future__ import annotations

import logging
import math
from typing import Any

import pypdfium2 as pdfium

logger = logging.getLogger(__name__)


def extract_page_typography(page: Any) -> list[dict[str, Any]]:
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
    records: list[dict[str, Any]] = []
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
                    # Font size is measured along the text's vertical axis.
                    # Horizontal-only stretching must not inflate the apparent
                    # point size used by the heading classifier.
                    candidate_scale = math.hypot(matrix.c, matrix.d)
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
                font = obj.get_font()
                font_name = str(font.get_base_name() or "") if font is not None else ""
                try:
                    weight = int(font.get_weight()) if font is not None else 400
                except (AttributeError, TypeError, ValueError):
                    weight = 400
                normalized_name = font_name.casefold()
                # PDFium may report weight 0 (unknown) for embedded/base-14
                # fonts. Font naming is a useful independent fallback.
                bold = weight >= 600 or any(
                    token in normalized_name
                    for token in ("bold", "demi", "semibold", "black", "heavy")
                )
                records.append({
                    "text": text,
                    "bbox": [
                        max(0.0, min(1.0, (x0 - left_bound) / page_width)),
                        max(0.0, min(1.0, (top_bound - y1) / page_height)),
                        max(0.0, min(1.0, (x1 - left_bound) / page_width)),
                        max(0.0, min(1.0, (top_bound - y0) / page_height)),
                    ],
                    "font_size": font_size,
                    "font_weight": weight,
                    "bold": bold,
                    "font_name": font_name,
                    "italic": any(token in normalized_name for token in ("italic", "oblique", "kursiv")),
                })
            except Exception as exc:
                logger.debug("Skipping unreadable PDF text-object typography: %s", exc)
    finally:
        text_page.close()
    return records
