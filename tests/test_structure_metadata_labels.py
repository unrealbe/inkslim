"""Regression tests for metadata accidentally becoming EPUB navigation headings."""

import pytest

from conversion.structure import detect_document_structure


def paragraph(index, text):
    return {
        "paragraph_index": index,
        "text": text,
        "bbox": [0.1, 0.08, 0.9, 0.14],
        "confidence": 96.0,
        "source": "native",
        "line_indices": [index],
    }


@pytest.mark.parametrize(
    "text",
    [
        "ISBN",
        "ISBN 978-1-2345-6789-0",
        "ISBN: 978-1-2345-6789-0",
        "ISBN10 1-2345-6789-X",
        "ISBN13 978-1-2345-6789-0",
        "ISBN-10: 1-2345-6789-X",
        "ISBN-13: 978-1-2345-6789-0",
        "NEWSLETTER",
        "Newsletter",
    ],
)
def test_front_matter_metadata_labels_do_not_become_navigation_headings(text):
    analysis, annotations = detect_document_structure(
        {1: [paragraph(0, text)]}, total_pages=20
    )

    assert analysis["heading_count"] == 0
    assert analysis["chapter_count"] == 0
    assert analysis["chapters"] == []
    assert annotations[1] == []


@pytest.mark.parametrize("text", ["THE LAST VOYAGE", "ISBN-RELATED TOPICS"])
def test_legitimate_all_caps_display_heading_is_still_detected(text):
    analysis, annotations = detect_document_structure(
        {1: [paragraph(0, text)]}, total_pages=20
    )

    assert analysis["heading_count"] == 1
    assert annotations[1][0]["text"] == text
    assert annotations[1][0]["kind"] == "display_heading"
