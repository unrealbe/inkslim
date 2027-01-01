from copy import deepcopy

import pytest

from conversion.structure import detect_document_structure


def paragraph(index, text, bbox=(0.1, 0.08, 0.9, 0.14)):
    return {
        "paragraph_index": index, "text": text, "bbox": list(bbox),
        "confidence": 95.0, "source": "native", "line_indices": [index],
    }


def test_detects_explicit_chapter_labels_and_indexes_them():
    pages = {
        1: [paragraph(1, "CHAPTER 1"), paragraph(2, "Ordinary prose continues here.", (0.1, 0.2, 0.9, 0.4))],
        4: [paragraph(1, "Hoofdstuk 2: De terugkeer")],
    }
    analysis, annotations = detect_document_structure(pages, total_pages=4)
    assert analysis["chapter_count"] == 2
    assert [item["title"] for item in analysis["chapters"]] == ["CHAPTER 1", "Hoofdstuk 2: De terugkeer"]
    assert annotations[1][0]["chapter_index"] == 1
    assert annotations[4][0]["chapter_index"] == 2


def test_detects_numbered_and_all_caps_headings_but_not_body_sentences():
    pages = {1: [
        paragraph(1, "1 Introduction"),
        paragraph(2, "BACKGROUND AND SCOPE", (0.1, 0.3, 0.9, 0.36)),
        paragraph(3, "This is a normal sentence.", (0.1, 0.45, 0.9, 0.55)),
    ]}
    analysis, annotations = detect_document_structure(pages, total_pages=1)
    assert analysis["heading_count"] == 2
    assert [item["kind"] for item in annotations[1]] == ["chapter_heading", "display_heading"]
    assert annotations[1][0]["chapter_start"] is True
    assert annotations[1][1]["confidence"] < annotations[1][0]["confidence"]


def test_recognizes_standalone_section_labels_without_starting_chapter():
    analysis, annotations = detect_document_structure({1: [paragraph(1, "Prologue")]}, total_pages=1)
    assert analysis["chapter_count"] == 0
    assert annotations[1][0]["kind"] == "section_heading"
    assert annotations[1][0]["chapter_start"] is False


def test_does_not_classify_long_or_lower_page_body_text():
    pages = {1: [
        paragraph(1, "THIS IS A VERY LONG BLOCK OF ALL CAPS BODY TEXT THAT SHOULD NOT BE A HEADING"),
        paragraph(2, "IMPORTANT", (0.1, 0.9, 0.9, 0.95)),
        paragraph(3, "A short sentence.", (0.1, 0.3, 0.9, 0.4)),
    ]}
    analysis, annotations = detect_document_structure(pages, total_pages=1)
    assert analysis["heading_count"] == 0
    assert annotations[1] == []


def test_preserves_source_paragraphs_and_rejects_invalid_document_size():
    source = [paragraph(1, "CHAPTER 1")]
    before = deepcopy(source)
    detect_document_structure({1: source}, total_pages=1)
    assert source == before
    with pytest.raises(ValueError, match="total_pages"):
        detect_document_structure({}, total_pages=0)


def test_accepts_zero_indexed_paragraph():
    pages = {1: [paragraph(0, "CHAPTER 1")]}
    analysis, annotations = detect_document_structure(pages, total_pages=1)
    assert analysis["chapter_count"] == 1
    assert annotations[1][0]["paragraph_index"] == 0


def test_rejects_top_edge_or_extreme_margin_text():
    pages = {1: [paragraph(1, "CHAPTER 1", bbox=(0.1, 0.0, 0.9, 0.015))]}
    analysis, annotations = detect_document_structure(pages, total_pages=1)
    assert analysis["chapter_count"] == 0


def test_contents_page_is_excluded_and_cannot_create_false_chapters():
    pages = {
        1: [
            paragraph(0, "Contents"),
            paragraph(1, "4 x Pa > a x oe I z m ........ 4"),
            paragraph(2, "CHAPTER 1 The Beginning ........ 5"),
            paragraph(3, "CHAPTER 2 The Journey ........ 12"),
        ],
        5: [
            paragraph(0, "CHAPTER 1"),
            paragraph(1, "The actual story begins here.", (0.1, 0.2, 0.9, 0.4)),
        ],
    }

    analysis, annotations = detect_document_structure(pages, total_pages=35)

    assert analysis["schema_version"] == 7
    assert analysis["page_roles"] == {"1": "contents"}
    assert analysis["excluded_pages"] == [1]
    assert analysis["exclusion_reasons"]["1"] == "contents_heading_and_page_numbered_entries"
    assert annotations[1] == []
    assert analysis["chapter_count"] == 1
    assert analysis["chapters"][0]["page_number"] == 5
    assert analysis["chapters"][0]["title"] == "CHAPTER 1"


def test_repeated_page_numbered_entries_can_identify_contents_without_label():
    pages = {
        2: [
            paragraph(0, "A Beginning ........ 3"),
            paragraph(1, "The Long Road ........ 8"),
            paragraph(2, "The Return ........ 21"),
            paragraph(3, "Afterword ........ 34"),
        ],
        3: [paragraph(0, "Ordinary prose continues here.", (0.1, 0.2, 0.9, 0.4))],
    }

    analysis, _ = detect_document_structure(pages, total_pages=40)

    assert analysis["page_roles"] == {"2": "contents"}
    assert analysis["excluded_pages"] == [2]


def test_copyright_page_is_excluded_only_with_multiple_metadata_signals():
    pages = {
        1: [
            paragraph(0, "Copyright © 2024 Example Publisher"),
            paragraph(1, "All rights reserved. ISBN 978-1-2345-6789-0"),
        ],
        2: [paragraph(0, "A meaningful dedication to my family.")],
    }

    analysis, annotations = detect_document_structure(pages, total_pages=30)

    assert analysis["page_roles"] == {"1": "copyright"}
    assert analysis["excluded_pages"] == [1]
    assert annotations[1] == []
    assert 2 not in analysis["page_roles"]


def test_late_contents_like_page_is_not_excluded():
    pages = {
        12: [
            paragraph(0, "Contents"),
            paragraph(1, "Chapter One ........ 15"),
            paragraph(2, "Chapter Two ........ 25"),
        ],
    }

    analysis, _ = detect_document_structure(pages, total_pages=40)

    assert analysis["excluded_pages"] == []


def ocr_paragraph(index, text, confidence, *, source="tesseract", bbox=(0.1, 0.08, 0.9, 0.14)):
    return {
        "paragraph_index": index, "text": text, "bbox": list(bbox),
        "confidence": confidence, "source": source, "line_indices": [index],
    }


def test_low_confidence_ocr_with_a_leading_number_is_not_a_chapter():
    # Real example: vertical book spines on an advertisement page.
    garbage = "4 x Pa > a xoeI zm"
    analysis, annotations = detect_document_structure(
        {1: [ocr_paragraph(1, garbage, 66.1)]}, total_pages=1
    )
    assert analysis["chapter_count"] == 0
    assert analysis["heading_count"] == 0
    assert annotations[1] == []
    assert analysis["suppressed_low_confidence_headings"] == 1


def test_the_same_numbered_text_read_confidently_is_still_a_chapter():
    analysis, annotations = detect_document_structure(
        {1: [ocr_paragraph(1, "4 The Long Road", 91.0)]}, total_pages=1
    )
    assert analysis["chapter_count"] == 1
    assert annotations[1][0]["kind"] == "chapter_heading"
    assert analysis["suppressed_low_confidence_headings"] == 0


def test_low_confidence_ocr_capitals_are_not_a_display_heading():
    pages = {1: [
        ocr_paragraph(1, "SY NUOSSS SNIDSNBAY", 33.0),
        ocr_paragraph(2, "BACKGROUND AND SCOPE", 93.0, bbox=(0.1, 0.3, 0.9, 0.36)),
    ]}
    analysis, annotations = detect_document_structure(pages, total_pages=1)
    assert [item["text"] for item in annotations[1]] == ["BACKGROUND AND SCOPE"]
    assert analysis["suppressed_low_confidence_headings"] == 1


def test_explicit_chapter_label_does_not_need_confident_ocr():
    analysis, annotations = detect_document_structure(
        {1: [ocr_paragraph(1, "CHAPTER 4", 58.0)], 2: [ocr_paragraph(1, "Prologue", 61.0)]},
        total_pages=2,
    )
    assert analysis["chapter_count"] == 1
    assert annotations[2][0]["kind"] == "section_heading"
    assert analysis["suppressed_low_confidence_headings"] == 0


def test_native_text_is_never_held_back_by_a_confidence_value():
    analysis, _ = detect_document_structure(
        {1: [ocr_paragraph(1, "1 Introduction", 12.0, source="native")]}, total_pages=1
    )
    assert analysis["chapter_count"] == 1


def test_text_that_mixes_native_and_ocr_follows_its_confidence():
    analysis, _ = detect_document_structure(
        {1: [ocr_paragraph(1, "2 Seven Rivers", 60.0, source="mixed")]}, total_pages=1
    )
    assert analysis["chapter_count"] == 0
    assert analysis["suppressed_low_confidence_headings"] == 1


def test_paragraphs_without_a_confidence_value_are_accepted():
    analysis, _ = detect_document_structure(
        {1: [ocr_paragraph(1, "3 Harbour Lights", None)]}, total_pages=1
    )
    assert analysis["chapter_count"] == 1



def test_invalid_paragraph_index_is_not_counted_as_suppressed_heading():
    analysis, annotations = detect_document_structure(
        {1: [ocr_paragraph(-1, "4 x Pa > a xoeI zm", 40.0)]}, total_pages=1
    )
    assert analysis["suppressed_low_confidence_headings"] == 0
    assert annotations[1] == []



def test_visually_emphasized_standalone_title_case_text_becomes_display_heading():
    title = paragraph(
        1, "Why Lonny Can't Read and Doesn't Give a Flip",
        bbox=(0.12, 0.20, 0.88, 0.25),
    )
    body = paragraph(
        2, "The ordinary story continues in the following paragraph.",
        bbox=(0.1, 0.32, 0.9, 0.38),
    )
    typography = [
        {"bbox": [0.12, 0.20, 0.88, 0.25], "font_size": 18,
         "font_weight": 700, "italic": True},
        {"bbox": [0.1, 0.32, 0.9, 0.38], "font_size": 10,
         "font_weight": 400, "italic": False},
    ]
    analysis, annotations = detect_document_structure(
        {1: [title, body]}, total_pages=1, typography_by_page={1: typography}
    )
    assert analysis["heading_count"] == 1
    assert annotations[1][0]["text"] == title["text"]
    assert annotations[1][0]["kind"] == "display_heading"
    assert annotations[1][0]["chapter_start"] is False
    assert annotations[1][0]["reason"] == "large_visual_page_opening_title"


def test_italic_running_text_and_unstyled_title_case_are_not_visual_headings():
    running = paragraph(
        1, "This italic sentence continues as ordinary body text",
        bbox=(0.1, 0.2, 0.9, 0.26),
    )
    plain_title = paragraph(
        2, "A Quiet Place Beyond the River",
        bbox=(0.1, 0.4, 0.9, 0.46),
    )
    typography = [
        {"bbox": [0.1, 0.2, 0.9, 0.26], "font_size": 10,
         "font_weight": 400, "italic": True},
        {"bbox": [0.1, 0.4, 0.9, 0.46], "font_size": 10,
         "font_weight": 400, "italic": False},
    ]
    analysis, annotations = detect_document_structure(
        {1: [running, plain_title]}, total_pages=1,
        typography_by_page={1: typography},
    )
    assert analysis["heading_count"] == 0
    assert annotations[1] == []


def test_visual_heading_detection_does_not_promote_ocr_text():
    candidate = ocr_paragraph(
        1, "Why Lonny Can't Read and Doesn't Give a Flip", 99.0,
        bbox=(0.12, 0.20, 0.88, 0.25),
    )
    typography = [{
        "bbox": [0.12, 0.20, 0.88, 0.25], "font_size": 18,
        "font_weight": 700, "italic": True,
    }, {
        "bbox": [0.1, 0.1, 0.9, 0.8], "font_size": 10,
        "font_weight": 400, "italic": False,
    }]
    analysis, annotations = detect_document_structure(
        {1: [candidate]}, total_pages=1, typography_by_page={1: typography}
    )
    assert analysis["heading_count"] == 0
    assert annotations[1] == []


def test_larger_regular_title_case_heading_needs_no_background_or_bold():
    title = paragraph(
        1, "A Quiet Place Beyond the River",
        bbox=(0.18, 0.20, 0.82, 0.26),
    )
    body = paragraph(
        2, "The ordinary story continues in the following paragraph.",
        bbox=(0.1, 0.34, 0.9, 0.40),
    )
    typography = [
        {"bbox": [0.18, 0.20, 0.82, 0.26], "font_size": 18,
         "font_weight": 400, "bold": False, "italic": False},
        {"bbox": [0.1, 0.34, 0.9, 0.40], "font_size": 10,
         "font_weight": 400, "bold": False, "italic": False},
    ]
    analysis, annotations = detect_document_structure(
        {1: [title, body]}, total_pages=1,
        typography_by_page={1: typography},
    )
    assert analysis["heading_count"] == 1
    assert annotations[1][0]["text"] == title["text"]
    assert annotations[1][0]["kind"] == "display_heading"
    assert annotations[1][0]["chapter_start"] is False



def test_fragmented_visual_heading_runs_are_combined_without_mixing_styles():
    title = paragraph(
        1, "Why Lonny Can't Read and Doesn't Give a Flip",
        bbox=(0.1, 0.20, 0.9, 0.25),
    )
    body_text = "The ordinary body text remains regular and readable."
    body = paragraph(2, body_text, bbox=(0.1, 0.32, 0.9, 0.38))
    title_text = title["text"]
    width = 0.8 / 4
    typography = [
        {
            "text": title_text[index * 11:(index + 1) * 11],
            "bbox": [0.1 + index * width, 0.20, 0.1 + (index + 1) * width, 0.25],
            "font_size": 18, "font_weight": 700, "bold": True, "italic": True,
        }
        for index in range(4)
    ] + [{
        "text": body_text, "bbox": [0.1, 0.32, 0.9, 0.38],
        "font_size": 10, "font_weight": 400, "bold": False, "italic": False,
    }]

    analysis, annotations = detect_document_structure(
        {1: [title, body]}, total_pages=1, typography_by_page={1: typography}
    )

    assert analysis["heading_count"] == 1
    assert annotations[1][0]["kind"] == "display_heading"


def test_visual_heading_does_not_combine_size_and_bold_from_different_runs():
    title = paragraph(
        1, "A Quiet Place Beyond the River",
        bbox=(0.1, 0.20, 0.9, 0.26),
    )
    typography = [
        {
            "text": title["text"], "bbox": [0.1, 0.20, 0.55, 0.26],
            "font_size": 11.5, "font_weight": 400, "bold": False, "italic": False,
        },
        {
            "text": "separate emphasized fragment",
            "bbox": [0.45, 0.20, 0.9, 0.26],
            "font_size": 10, "font_weight": 700, "bold": True, "italic": False,
        },
        {
            "text": "Ordinary body paragraph with enough characters.",
            "bbox": [0.1, 0.4, 0.9, 0.46],
            "font_size": 10, "font_weight": 400, "bold": False, "italic": False,
        },
    ]

    analysis, annotations = detect_document_structure(
        {1: [title]}, total_pages=1, typography_by_page={1: typography}
    )

    assert analysis["heading_count"] == 0
    assert annotations[1] == []


def test_large_italic_sentence_case_text_is_not_promoted_to_heading():
    sentence = paragraph(
        1, "this italic sentence continues as ordinary body text",
        bbox=(0.1, 0.20, 0.9, 0.26),
    )
    typography = [
        {
            "text": sentence["text"], "bbox": sentence["bbox"],
            "font_size": 18, "font_weight": 400, "bold": False, "italic": True,
        },
        {
            "text": "Ordinary body text remains at the regular size.",
            "bbox": [0.1, 0.4, 0.9, 0.46],
            "font_size": 10, "font_weight": 400, "bold": False, "italic": False,
        },
    ]

    analysis, annotations = detect_document_structure(
        {1: [sentence]}, total_pages=1, typography_by_page={1: typography}
    )

    assert analysis["heading_count"] == 0
    assert annotations[1] == []


def test_split_heading_objects_do_not_outvote_body_text_for_baseline():
    title = paragraph(
        1, "A Quiet Place Beyond the River At Dawn",
        bbox=(0.1, 0.20, 0.9, 0.26),
    )
    body_text = "This ordinary body paragraph is a little longer than a title."
    body = paragraph(2, body_text, bbox=(0.1, 0.4, 0.9, 0.46))
    typography = [
        {
            "text": "A Quiet Place Beyond",
            "bbox": [0.1, 0.20, 0.5, 0.26],
            "font_size": 18, "font_weight": 700, "bold": True, "italic": False,
        },
        {
            "text": "the River At Dawn",
            "bbox": [0.5, 0.20, 0.9, 0.26],
            "font_size": 18, "font_weight": 700, "bold": True, "italic": False,
        },
        {
            "text": body_text, "bbox": [0.1, 0.4, 0.9, 0.46],
            "font_size": 10, "font_weight": 400, "bold": False, "italic": False,
        },
    ]

    analysis, annotations = detect_document_structure(
        {1: [title, body]}, total_pages=1, typography_by_page={1: typography}
    )

    assert analysis["heading_count"] == 1
    assert annotations[1][0]["kind"] == "display_heading"



def test_same_size_italic_title_is_detected_when_isolated_by_whitespace():
    title = paragraph(
        2, "Why Lonny Can't Read and Doesn't Give a Flip",
        bbox=(0.12, 0.20, 0.88, 0.25),
    )
    surrounding = [
        paragraph(1, "The preceding paragraph ends before the display line.", (0.1, 0.08, 0.9, 0.14)),
        title,
        paragraph(3, "The following paragraph resumes after the display line.", (0.1, 0.32, 0.9, 0.38)),
    ]
    typography = [
        {"text": "The preceding paragraph ends before the display line.",
         "bbox": [0.1, 0.08, 0.9, 0.14], "font_size": 10,
         "font_weight": 400, "bold": False, "italic": False},
        {"text": title["text"], "bbox": title["bbox"], "font_size": 10,
         "font_weight": 400, "bold": False, "italic": True},
        {"text": "The following paragraph resumes after the display line.",
         "bbox": [0.1, 0.32, 0.9, 0.38], "font_size": 10,
         "font_weight": 400, "bold": False, "italic": False},
    ]

    analysis, annotations = detect_document_structure(
        {1: surrounding}, total_pages=1, typography_by_page={1: typography},
    )

    assert analysis["heading_count"] == 1
    assert annotations[1][0]["text"] == title["text"]
    assert annotations[1][0]["kind"] == "styled_heading"
    assert annotations[1][0]["chapter_start"] is False


def test_same_size_italic_text_without_vertical_isolation_stays_body_text():
    preceding = paragraph(1, "The preceding paragraph ends immediately above.", (0.1, 0.08, 0.9, 0.20))
    candidate = paragraph(
        2, "Why Lonny Can't Read and Doesn't Give a Flip",
        bbox=(0.12, 0.20, 0.88, 0.25),
    )
    following = paragraph(3, "The following paragraph starts immediately below.", (0.1, 0.25, 0.9, 0.38))
    typography = [
        {"text": preceding["text"], "bbox": preceding["bbox"], "font_size": 10,
         "font_weight": 400, "bold": False, "italic": False},
        {"text": candidate["text"], "bbox": candidate["bbox"], "font_size": 10,
         "font_weight": 400, "bold": False, "italic": True},
        {"text": following["text"], "bbox": following["bbox"], "font_size": 10,
         "font_weight": 400, "bold": False, "italic": False},
    ]

    analysis, annotations = detect_document_structure(
        {1: [preceding, candidate, following]},
        total_pages=1, typography_by_page={1: typography},
    )

    assert analysis["heading_count"] == 0
    assert annotations[1] == []



def test_overlapping_neighbour_prevents_same_size_italic_heading():
    preceding = paragraph(
        1, "The preceding paragraph slightly overlaps the display line.",
        (0.1, 0.10, 0.9, 0.21),
    )
    candidate = paragraph(
        2, "Why Lonny Can't Read and Doesn't Give a Flip",
        bbox=(0.12, 0.20, 0.88, 0.25),
    )
    following = paragraph(
        3, "The following paragraph resumes after the display line.",
        (0.1, 0.32, 0.9, 0.38),
    )
    typography = [
        {"text": preceding["text"], "bbox": preceding["bbox"], "font_size": 10,
         "font_weight": 400, "bold": False, "italic": False},
        {"text": candidate["text"], "bbox": candidate["bbox"], "font_size": 10,
         "font_weight": 400, "bold": False, "italic": True},
        {"text": following["text"], "bbox": following["bbox"], "font_size": 10,
         "font_weight": 400, "bold": False, "italic": False},
    ]

    analysis, annotations = detect_document_structure(
        {1: [preceding, candidate, following]},
        total_pages=1, typography_by_page={1: typography},
    )

    assert analysis["heading_count"] == 0
    assert annotations[1] == []


@pytest.mark.parametrize("position", ["top", "bottom", "only"])
def test_same_size_italic_heading_is_isolated_at_page_edges(position):
    title_bbox = {
        "top": (0.12, 0.02, 0.88, 0.07),
        "bottom": (0.12, 0.75, 0.88, 0.80),
        "only": (0.12, 0.40, 0.88, 0.45),
    }[position]
    title = paragraph(
        2, "Why Lonny Can't Read and Doesn't Give a Flip",
        bbox=title_bbox,
    )
    surrounding = [title]
    typography = [{
        "text": title["text"], "bbox": title["bbox"], "font_size": 10,
        "font_weight": 400, "bold": False, "italic": True,
    }]
    if position == "top":
        body = paragraph(3, "The following paragraph resumes after the display line.",
                         (0.1, 0.15, 0.9, 0.21))
        surrounding.append(body)
        typography.append({
            "text": body["text"], "bbox": body["bbox"], "font_size": 10,
            "font_weight": 400, "bold": False, "italic": False,
        })
    elif position == "bottom":
        body = paragraph(1, "The preceding paragraph ends before the display line.",
                         (0.1, 0.60, 0.9, 0.66))
        surrounding.insert(0, body)
        typography.insert(0, {
            "text": body["text"], "bbox": body["bbox"], "font_size": 10,
            "font_weight": 400, "bold": False, "italic": False,
        })

    analysis, annotations = detect_document_structure(
        {1: surrounding}, total_pages=1, typography_by_page={1: typography},
    )
    assert analysis["heading_count"] == 1
    assert any(item["kind"] == "styled_heading" for item in annotations[1])


@pytest.mark.parametrize("heading", [
    "De geschiedenis van het oude huis",
    "De Tuin van de Herinnering",
    "Final Thoughts",
    "Łódź In The Winter",
    "Čapek And The Robots",
])
def test_visual_headings_accept_sentence_case_short_and_accented_titles(heading):
    title = paragraph(1, heading, bbox=(0.12, 0.20, 0.88, 0.25))
    body = paragraph(2, "The ordinary story continues in the following paragraph.",
                     (0.1, 0.34, 0.9, 0.40))
    typography = [
        {"text": heading, "bbox": title["bbox"], "font_size": 18,
         "font_weight": 700, "bold": True, "italic": False},
        {"text": body["text"], "bbox": body["bbox"], "font_size": 10,
         "font_weight": 400, "bold": False, "italic": False},
    ]
    analysis, annotations = detect_document_structure(
        {1: [title, body]}, total_pages=1, typography_by_page={1: typography},
    )
    assert analysis["heading_count"] == 1
    assert annotations[1][0]["text"] == heading


def test_document_wide_baseline_prevents_footnote_heavy_page_false_positive():
    body_paragraphs = [
        paragraph(index, "Ordinary body paragraph with enough characters to establish the normal font size.",
                  (0.1, 0.05 + index * 0.035, 0.9, 0.075 + index * 0.035))
        for index in range(1, 15)
    ]
    footnote_page = [
        paragraph(1, "Maria Lopez and John Smith", (0.1, 0.20, 0.9, 0.25)),
        paragraph(2, "Small footnote text with many characters " * 3, (0.1, 0.30, 0.9, 0.38)),
    ]
    typography = {
        1: [
            {"text": item["text"], "bbox": item["bbox"], "font_size": 10,
             "font_weight": 400, "bold": False, "italic": False}
            for item in body_paragraphs
        ],
        2: [
            {"text": footnote_page[0]["text"], "bbox": footnote_page[0]["bbox"],
             "font_size": 11, "font_weight": 400, "bold": False, "italic": False},
            {"text": footnote_page[1]["text"], "bbox": footnote_page[1]["bbox"],
             "font_size": 8, "font_weight": 400, "bold": False, "italic": False},
        ],
    }
    analysis, annotations = detect_document_structure(
        {1: body_paragraphs, 2: footnote_page}, total_pages=2,
        typography_by_page=typography,
    )
    assert analysis["heading_count"] == 0
    assert annotations[2] == []


def test_document_wide_baseline_detects_large_title_on_sparse_page():
    ordinary = [
        paragraph(index, "Ordinary body paragraph establishing the document font size.",
                  (0.1, 0.05 + index * 0.035, 0.9, 0.075 + index * 0.035))
        for index in range(1, 10)
    ]
    title = paragraph(1, "The House on the Hill", (0.12, 0.20, 0.88, 0.25))
    body = paragraph(2, "He never left", (0.1, 0.34, 0.9, 0.40))
    typography = {
        1: [
            {"text": item["text"], "bbox": item["bbox"], "font_size": 10,
             "font_weight": 400, "bold": False, "italic": False}
            for item in ordinary
        ],
        2: [
            {"text": title["text"], "bbox": title["bbox"], "font_size": 22,
             "font_weight": 700, "bold": True, "italic": False},
            {"text": body["text"], "bbox": body["bbox"], "font_size": 10,
             "font_weight": 400, "bold": False, "italic": False},
        ],
    }
    analysis, annotations = detect_document_structure(
        {1: ordinary, 2: [title, body]}, total_pages=2,
        typography_by_page=typography,
    )
    assert analysis["heading_count"] == 1
    assert annotations[2][0]["kind"] == "display_heading"



def test_large_visual_heading_in_page_body_remains_inline_only():
    preceding = paragraph(1, "The preceding narrative paragraph continues the story.",
                          (0.1, 0.08, 0.9, 0.14))
    title = paragraph(2, "A New Development in the Story",
                      (0.12, 0.35, 0.88, 0.41))
    following = paragraph(3, "The narrative resumes after the emphasized heading.",
                          (0.1, 0.50, 0.9, 0.56))
    typography = [
        {"text": preceding["text"], "bbox": preceding["bbox"], "font_size": 10,
         "font_weight": 400, "bold": False, "italic": False},
        {"text": title["text"], "bbox": title["bbox"], "font_size": 18,
         "font_weight": 700, "bold": True, "italic": False},
        {"text": following["text"], "bbox": following["bbox"], "font_size": 10,
         "font_weight": 400, "bold": False, "italic": False},
    ]
    analysis, annotations = detect_document_structure(
        {1: [preceding, title, following]}, total_pages=1,
        typography_by_page={1: typography},
    )
    assert analysis["heading_count"] == 1
    assert annotations[1][0]["kind"] == "styled_heading"
    assert annotations[1][0]["chapter_start"] is False



def test_repeated_large_running_titles_are_not_chapter_eligible():
    pages = {}
    typography = {}
    for page_number in range(1, 6):
        pages[page_number] = [
            paragraph(
                1, "The House on the Hill",
                (0.12, 0.12, 0.88, 0.15),
            ),
            paragraph(
                2, " ".join(["Ordinary body text continues here."] * 30),
                (0.1, 0.30, 0.9, 0.55),
            ),
        ]
        typography[page_number] = [
            {
                "bbox": [0.12, 0.12, 0.88, 0.15],
                "font_size": 18,
                "font_weight": 400,
                "italic": False,
            },
            {
                "bbox": [0.1, 0.30, 0.9, 0.55],
                "font_size": 10,
                "font_weight": 400,
                "italic": False,
            },
        ]

    analysis, annotations = detect_document_structure(
        pages, total_pages=5, typography_by_page=typography,
    )

    assert analysis["chapter_count"] == 0
    assert analysis["heading_count"] == 5
    for page_number in range(1, 6):
        assert annotations[page_number][0]["kind"] == "styled_heading"
        assert annotations[page_number][0]["reason"] == "repeated_running_title"
        assert annotations[page_number][0]["chapter_start"] is False
