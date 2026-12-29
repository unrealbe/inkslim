"""Tests for Gemini AI structure refinement and chapter classification."""

from __future__ import annotations

import io
import json
import urllib.error
import zipfile
from xml.etree import ElementTree as ET
from unittest.mock import MagicMock, patch

import pytest

from conversion.document import build_document_model
from conversion.epub.builder import build_epub
from conversion.gemini import (
    DEFAULT_GEMINI_MODEL,
    GeminiApiError,
    apply_gemini_structure_refinement,
    build_structure_refinement_prompt,
    call_gemini_generate_content,
    extract_gemini_json_payload,
    extract_structure_candidates,
    query_gemini_structure,
)
from conversion.pdf.models import PageAnalysis, PageDecision
from conversion.storage import JobWorkspace


def test_extract_gemini_json_payload_valid():
    response = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": json.dumps({"chapters": [{"page_number": 1, "paragraph_index": 0, "title": "Ch 1"}]})}
                    ]
                }
            }
        ]
    }
    data = extract_gemini_json_payload(response)
    assert data["chapters"][0]["title"] == "Ch 1"


def test_extract_gemini_json_payload_markdown_code_block():
    text = "```json\n{\"book_title\": \"Test Book\", \"chapters\": []}\n```"
    response = {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": text}]
                }
            }
        ]
    }
    data = extract_gemini_json_payload(response)
    assert data["book_title"] == "Test Book"
    assert data["chapters"] == []


def test_extract_gemini_json_payload_errors():
    with pytest.raises(GeminiApiError, match="no candidate"):
        extract_gemini_json_payload({})

    with pytest.raises(GeminiApiError, match="no content"):
        extract_gemini_json_payload({"candidates": [{}]})

    with pytest.raises(GeminiApiError, match="no parts"):
        extract_gemini_json_payload({"candidates": [{"content": {}}]})

    with pytest.raises(GeminiApiError, match="not valid JSON"):
        extract_gemini_json_payload({"candidates": [{"content": {"parts": [{"text": "not-json"}]}}]})

    with pytest.raises(GeminiApiError, match="must be a JSON object"):
        extract_gemini_json_payload({"candidates": [{"content": {"parts": [{"text": "[1, 2]"}]}}]})


def test_call_gemini_generate_content_success():
    fake_body = json.dumps({
        "candidates": [{"content": {"parts": [{"text": "{\"confidence\": 0.9}"}]}}]
    }).encode("utf-8")

    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.read.return_value = fake_body
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.__exit__.return_value = None

    with patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen:
        result = call_gemini_generate_content("hello", api_key="secret-key")
        assert "candidates" in result
        mock_urlopen.assert_called_once()
        req = mock_urlopen.call_args[0][0]
        assert "key=" not in req.full_url
        assert "secret-key" not in req.full_url
        assert req.get_method() == "POST"
        assert req.headers["Content-type"] == "application/json"
        assert req.get_header("X-goog-api-key") == "secret-key"


def test_call_gemini_generate_content_http_error():
    fp = io.BytesIO(b'{"error": {"message": "Invalid API key"}}')
    http_err = urllib.error.HTTPError(
        url="https://example.com", code=403, msg="Forbidden", hdrs={}, fp=fp
    )

    with patch("urllib.request.urlopen", side_effect=http_err):
        with pytest.raises(GeminiApiError, match="Gemini HTTP 403 error"):
            call_gemini_generate_content("test", api_key="bad-key")


def test_call_gemini_generate_content_network_error():
    with patch("urllib.request.urlopen", side_effect=TimeoutError("Request timed out")):
        with pytest.raises(GeminiApiError, match="timed out"):
            call_gemini_generate_content("test", api_key="key")


def test_call_gemini_generate_content_validates_inputs():
    with pytest.raises(ValueError, match="api_key cannot be empty"):
        call_gemini_generate_content("test", api_key="")
    with pytest.raises(ValueError, match="timeout_seconds must be positive"):
        call_gemini_generate_content("test", api_key="key", timeout_seconds=0)


def test_extract_structure_candidates():
    stitched_pages = {
        1: [
            {"paragraph_index": 0, "text": "Contents", "bbox": [0.1, 0.1, 0.9, 0.15]},
            {"paragraph_index": 1, "text": "Chapter 1 ... 5", "bbox": [0.1, 0.2, 0.9, 0.25]},
        ],
        2: [
            {"paragraph_index": 0, "text": "Chapter 1: The Gathering", "bbox": [0.1, 0.1, 0.9, 0.15]},
            {"paragraph_index": 1, "text": "The wind was rising across the moor.", "bbox": [0.1, 0.2, 0.9, 0.3]},
            {"paragraph_index": 2, "text": "Short note", "bbox": [0.1, 0.35, 0.5, 0.4]},
        ],
    }
    structure_analysis = {
        "excluded_pages": [1],
        "chapters": [{"page_number": 2, "paragraph_index": 0, "title": "Chapter 1: The Gathering"}],
    }
    page_annotations = {
        1: [],
        2: [
            {
                "paragraph_index": 0,
                "text": "Chapter 1: The Gathering",
                "kind": "chapter_heading",
                "chapter_start": True,
            }
        ],
    }

    candidates = extract_structure_candidates(
        stitched_pages, structure_analysis, page_annotations, total_pages=2
    )

    # Page 1 is excluded, so only page 2 candidates are present
    assert all(c["page_number"] == 2 for c in candidates)
    # The existing chapter start is retained with role="chapter_start"
    p0 = next(c for c in candidates if c["paragraph_index"] == 0)
    assert p0["role"] == "chapter_start"
    assert "The Gathering" in p0["text"]


def test_build_structure_refinement_prompt():
    candidates = [
        {"page_number": 2, "paragraph_index": 0, "text": "Chapter 1", "role": "chapter_start"},
        {"page_number": 10, "paragraph_index": 0, "text": "Chapter 2", "role": "heading"},
    ]
    prompt = build_structure_refinement_prompt(
        candidates, total_pages=20, existing_chapters=[{"page_number": 2, "paragraph_index": 0, "title": "Chapter 1"}], title="My Book"
    )
    assert "My Book" in prompt
    assert "Total Pages: 20" in prompt
    assert "Page 2, p_idx 0 [chapter_start]: Chapter 1" in prompt


def test_apply_gemini_structure_refinement():
    stitched_pages = {
        1: [
            {"paragraph_index": 0, "text": "PROLOGUE", "bbox": [0.1, 0.1, 0.9, 0.15]},
            {"paragraph_index": 1, "text": "Old tales told in shadows.", "bbox": [0.1, 0.2, 0.9, 0.4]},
        ],
        2: [
            {"paragraph_index": 0, "text": "1. THE BEGINNING", "bbox": [0.1, 0.1, 0.9, 0.15]},
            {"paragraph_index": 1, "text": "It started in the spring.", "bbox": [0.1, 0.2, 0.9, 0.4]},
        ],
        3: [
            {"paragraph_index": 0, "text": "FALSE ALARM NOISE", "bbox": [0.1, 0.1, 0.9, 0.15]},
            {"paragraph_index": 1, "text": "More story text.", "bbox": [0.1, 0.2, 0.9, 0.4]},
        ],
    }
    # Initial rule-based structure had a false positive on page 3
    structure_analysis = {
        "schema_version": 2,
        "total_pages": 3,
        "page_roles": {},
        "excluded_pages": [],
        "exclusion_reasons": {},
        "heading_count": 2,
        "chapter_count": 2,
        "chapters": [
            {"chapter_index": 1, "page_number": 2, "paragraph_index": 0, "title": "1. THE BEGINNING", "confidence": 0.88, "reason": "numbered"},
            {"chapter_index": 2, "page_number": 3, "paragraph_index": 0, "title": "FALSE ALARM NOISE", "confidence": 0.78, "reason": "caps"},
        ],
    }
    page_annotations = {
        1: [{"paragraph_index": 0, "text": "PROLOGUE", "kind": "section_heading", "chapter_start": False}],
        2: [{"paragraph_index": 0, "text": "1. THE BEGINNING", "kind": "chapter_heading", "chapter_start": True, "chapter_index": 1}],
        3: [{"paragraph_index": 0, "text": "FALSE ALARM NOISE", "kind": "chapter_heading", "chapter_start": True, "chapter_index": 2}],
    }

    gemini_result = {
        "book_title": "The Chronicles",
        "book_author": "Jane Doe",
        "chapters": [
            {"page_number": 1, "paragraph_index": 0, "title": "Prologue", "reason": "identifies prologue as starting section"},
            {"page_number": 2, "paragraph_index": 0, "title": "Chapter 1: The Beginning", "reason": "numbered chapter start"},
        ],
        "confidence": 0.96,
        "reasoning": "Detected prologue and chapter 1, discarded noise on page 3",
    }

    updated_structure, updated_annotations = apply_gemini_structure_refinement(
        stitched_pages, structure_analysis, page_annotations, gemini_result, total_pages=3
    )

    assert updated_structure["ai_refined"] is True
    assert updated_structure["chapter_count"] == 2
    assert updated_structure["suggested_title"] == "The Chronicles"
    assert updated_structure["suggested_author"] == "Jane Doe"
    assert [ch["title"] for ch in updated_structure["chapters"]] == [
        "Prologue", "Chapter 1: The Beginning"
    ]

    # Page 1 now has chapter_start=True
    assert updated_annotations[1][0]["chapter_start"] is True
    assert updated_annotations[1][0]["chapter_index"] == 1

    # Page 2 has chapter_start=True
    assert updated_annotations[2][0]["chapter_start"] is True
    assert updated_annotations[2][0]["chapter_index"] == 2

    # Page 3 false alarm is demoted to section_heading with chapter_start=False
    assert updated_annotations[3][0]["chapter_start"] is False
    assert updated_annotations[3][0]["kind"] == "section_heading"


def test_apply_gemini_structure_refinement_rejects_invalid_locations():
    stitched_pages = {
        1: [{"paragraph_index": 0, "text": "Introduction"}],
    }
    structure_analysis = {
        "chapters": [{"chapter_index": 1, "page_number": 1, "paragraph_index": 0, "title": "Intro"}],
        "excluded_pages": [],
    }
    page_annotations = {
        1: [{"paragraph_index": 0, "text": "Introduction", "kind": "chapter_heading", "chapter_start": True}],
    }

    # Gemini proposed out-of-range page numbers and invalid indices
    gemini_result = {
        "chapters": [
            {"page_number": 99, "paragraph_index": 0, "title": "Ghost Chapter"},
            {"page_number": 1, "paragraph_index": 42, "title": "Out of Bounds"},
            {"page_number": 1, "paragraph_index": 0, "title": ""},  # empty title
        ],
    }

    updated_structure, updated_annotations = apply_gemini_structure_refinement(
        stitched_pages, structure_analysis, page_annotations, gemini_result, total_pages=1
    )

    # 0 valid chapters -> retains existing structure
    assert updated_structure["ai_refined"] is False
    assert updated_structure["ai_skipped_reason"] == "no_valid_chapters_returned"
    assert updated_structure["chapters"][0]["title"] == "Intro"


def test_workspace_ai_structure_checkpoint(tmp_path):
    workspace = JobWorkspace(tmp_path / "job-1")
    workspace.create()

    assert workspace.load_ai_structure_analysis() is None

    sample_analysis = {
        "book_title": "Test Book",
        "chapters": [{"page_number": 1, "paragraph_index": 0, "title": "Ch 1"}],
    }
    saved_path = workspace.save_ai_structure_analysis(sample_analysis)
    assert saved_path.exists()

    loaded = workspace.load_ai_structure_analysis()
    assert loaded == sample_analysis


def test_query_gemini_structure_integration():
    stitched_pages = {
        1: [{"paragraph_index": 0, "text": "Chapter 1: Begin", "bbox": [0.1, 0.1, 0.9, 0.15]}],
    }
    structure_analysis = {
        "chapters": [{"page_number": 1, "paragraph_index": 0, "title": "Chapter 1: Begin"}],
        "excluded_pages": [],
    }
    page_annotations = {
        1: [{"paragraph_index": 0, "text": "Chapter 1: Begin", "kind": "chapter_heading", "chapter_start": True}],
    }

    fake_response = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "text": json.dumps({
                                "book_title": "Verified Book",
                                "chapters": [
                                    {"page_number": 1, "paragraph_index": 0, "title": "Chapter 1: The Beginning"}
                                ],
                                "confidence": 0.98,
                            })
                        }
                    ]
                }
            }
        ]
    }

    with patch("conversion.gemini.call_gemini_generate_content", return_value=fake_response):
        result = query_gemini_structure(
            stitched_pages,
            structure_analysis,
            page_annotations,
            total_pages=1,
            api_key="mock-api-key",
            model=DEFAULT_GEMINI_MODEL,
        )
        assert result["book_title"] == "Verified Book"
        assert result["chapters"][0]["title"] == "Chapter 1: The Beginning"


def _make_page_analysis(page_number: int, decision: PageDecision) -> PageAnalysis:
    return PageAnalysis(
        page_number=page_number,
        width=612,
        height=792,
        character_count=100,
        word_count=20,
        image_count=0,
        has_native_text=True,
        native_text_quality=0.95,
        decision=decision,
    )


def test_worker_gemini_structure_pipeline_and_caching(tmp_path):
    from conversion.models import Job, JobStatus, PageMetrics, PageResult, QualityStatus, TextBlock, TextSource
    from conversion.pdf.models import PageAnalysis, PageDecision
    from conversion.pdf.ocr_processor import PdfOcrJobProcessor
    from conversion.storage import JobStore

    store = JobStore(tmp_path / "jobs.sqlite3", tmp_path / "jobs")
    dummy_input = tmp_path / "test.pdf"
    dummy_input.write_bytes(b"%PDF-1.4\n%dummy\n")
    job = store.create_job(dummy_input, "test.pdf")

    workspace = store.workspace(job.id)
    workspace.create()

    # Pre-populate checkpoints for a 2-page document
    for page in (1, 2):
        workspace.save_page_analysis(
            _make_page_analysis(page, PageDecision.USE_NATIVE)
        )
        workspace.save_page_result(
            PageResult(
                page_number=page,
                width=612,
                height=792,
                blocks=[
                    TextBlock(
                        text=f"Chapter {page}" if page == 1 else "Story continues",
                        bbox=(0.1, 0.1, 0.9, 0.2),
                        block_type="text",
                        confidence=95.0,
                        source=TextSource.NATIVE,
                        line_number=1,
                        paragraph_number=1,
                    )
                ],
                source=TextSource.NATIVE,
                quality=QualityStatus.HIGH,
            )
        )
        workspace.save_page_paragraphs(
            page,
            [
                {
                    "paragraph_index": 0,
                    "text": f"Chapter {page}: Title" if page == 1 else "Story continues on page 2",
                    "bbox": [0.1, 0.1, 0.9, 0.2],
                    "confidence": 95.0,
                    "source": "native",
                }
            ],
        )
        workspace.save_page_dehyphenated(
            page,
            [
                {
                    "paragraph_index": 0,
                    "text": f"Chapter {page}: Title" if page == 1 else "Story continues on page 2",
                    "bbox": [0.1, 0.1, 0.9, 0.2],
                    "confidence": 95.0,
                    "source": "native",
                }
            ],
            removed_soft_hyphens=0,
        )
        workspace.save_page_cleaned_paragraphs(
            page,
            [
                {
                    "paragraph_index": 0,
                    "text": f"Chapter {page}: Title" if page == 1 else "Story continues on page 2",
                    "bbox": [0.1, 0.1, 0.9, 0.2],
                    "confidence": 95.0,
                    "source": "native",
                }
            ],
        )

    workspace.save_marginalia_analysis(
        {"schema_version": 2, "total_pages": 2, "items": [], "removed_paragraphs": 0, "pages_with_removals": [], "removed": []}
    )
    workspace.save_stitched_paragraphs(
        {
            1: [{"paragraph_index": 0, "text": "Chapter 1: Title", "bbox": [0.1, 0.1, 0.9, 0.2]}],
            2: [{"paragraph_index": 0, "text": "Story continues on page 2", "bbox": [0.1, 0.1, 0.9, 0.2]}],
        },
        {"schema_version": 1, "total_pages": 2, "stitched_cross_page_paragraphs": 0, "stitched_transitions": []},
    )

    mock_doc = MagicMock()
    mock_doc.__enter__.return_value = mock_doc
    mock_doc.__len__.return_value = 2

    gemini_data = {
        "book_title": "AI Book Title",
        "chapters": [
            {"page_number": 1, "paragraph_index": 0, "title": "Chapter 1: Title"},
            {"page_number": 2, "paragraph_index": 0, "title": "Chapter 2: Continuation"},
        ],
        "confidence": 0.95,
    }

    processor = PdfOcrJobProcessor(
        gemini_api_key="secret-api-key",
        gemini_model="gemini-3.5-flash-lite",
    )

    with patch("conversion.pdf.ocr_processor.open_pdf_document", return_value=mock_doc), \
         patch("conversion.gemini.query_gemini_structure", return_value=gemini_data) as mock_query, \
         patch("conversion.pdf.ocr_processor.generate_job_epub", return_value=tmp_path / "out.epub"), \
         patch("conversion.pdf.ocr_processor.build_quality_report", return_value=tmp_path / "report.json"):

        result = processor(job, workspace, store)
        assert result.next_status == JobStatus.COMPLETED
        mock_query.assert_called_once()

        # Verify AI structure checkpoint was written
        ai_ckpt = workspace.load_ai_structure_analysis()
        assert ai_ckpt == gemini_data

        # Verify structure analysis checkpoint has ai_refined = True
        struct = workspace.load_structure_analysis()
        assert struct["ai_refined"] is True
        assert struct["chapter_count"] == 2

    # An unchanged rerun must reuse the cached Gemini structure without an API call.
    with patch("conversion.pdf.ocr_processor.open_pdf_document", return_value=mock_doc), \
         patch("conversion.gemini.query_gemini_structure") as mock_cached_query, \
         patch("conversion.pdf.ocr_processor.generate_job_epub", return_value=tmp_path / "out.epub"), \
         patch("conversion.pdf.ocr_processor.build_quality_report", return_value=tmp_path / "report.json"):
        cached_result = processor(job, workspace, store)
        assert cached_result.next_status == JobStatus.COMPLETED
        mock_cached_query.assert_not_called()

    # A missing page annotation invalidates derived AI structure and EPUB outputs,
    # so Gemini must refine the rebuilt structure again.
    workspace.page_structure_path(2).unlink()
    assert workspace.load_page_structure(2) is None

    with patch("conversion.pdf.ocr_processor.open_pdf_document", return_value=mock_doc), \
         patch("conversion.gemini.query_gemini_structure", return_value=gemini_data) as mock_query_again, \
         patch("conversion.pdf.ocr_processor.generate_job_epub", return_value=tmp_path / "out.epub"), \
         patch("conversion.pdf.ocr_processor.build_quality_report", return_value=tmp_path / "report.json"):

        result2 = processor(job, workspace, store)
        assert result2.next_status == JobStatus.COMPLETED
        mock_query_again.assert_called_once()

        # Restored structure analysis still reflects AI refinement
        struct2 = workspace.load_structure_analysis()
        assert struct2["ai_refined"] is True
        assert struct2["chapter_count"] == 2
        p2_annot = workspace.load_page_structure(2)
        assert p2_annot[0]["chapter_start"] is True


@pytest.mark.parametrize(
    "gemini_response",
    [
        GeminiApiError("429 Too Many Requests"),
        {
            "chapters": [
                {"page_number": 1, "paragraph_index": 0, "title": "AI chapter"}
            ],
            "confidence": "not-a-number",
        },
    ],
    ids=["api-error", "invalid-confidence"],
)
def test_worker_gemini_structure_fallback_on_unusable_response(tmp_path, gemini_response):
    from conversion.models import Job, JobStatus, PageMetrics, PageResult, QualityStatus, TextBlock, TextSource
    from conversion.pdf.models import PageAnalysis, PageDecision
    from conversion.pdf.ocr_processor import PdfOcrJobProcessor
    from conversion.storage import JobStore

    store = JobStore(tmp_path / "jobs.sqlite3", tmp_path / "jobs")
    dummy_input = tmp_path / "test.pdf"
    dummy_input.write_bytes(b"%PDF-1.4\n%dummy\n")
    job = store.create_job(dummy_input, "test.pdf")

    workspace = store.workspace(job.id)
    workspace.create()

    for page in (1,):
        workspace.save_page_analysis(
            _make_page_analysis(page, PageDecision.USE_NATIVE)
        )
        workspace.save_page_result(
            PageResult(
                page_number=page,
                width=612,
                height=792,
                blocks=[
                    TextBlock(
                        text="Chapter 1",
                        bbox=(0.1, 0.1, 0.9, 0.2),
                        block_type="text",
                        confidence=95.0,
                        source=TextSource.NATIVE,
                        line_number=1,
                        paragraph_number=1,
                    )
                ],
                source=TextSource.NATIVE,
                quality=QualityStatus.HIGH,
            )
        )
        workspace.save_page_paragraphs(
            page,
            [
                {
                    "paragraph_index": 0,
                    "text": "Chapter 1: Native Chapter",
                    "bbox": [0.1, 0.1, 0.9, 0.2],
                    "confidence": 95.0,
                    "source": "native",
                }
            ],
        )
        workspace.save_page_dehyphenated(
            page,
            [
                {
                    "paragraph_index": 0,
                    "text": "Chapter 1: Native Chapter",
                    "bbox": [0.1, 0.1, 0.9, 0.2],
                    "confidence": 95.0,
                    "source": "native",
                }
            ],
            removed_soft_hyphens=0,
        )
        workspace.save_page_cleaned_paragraphs(
            page,
            [
                {
                    "paragraph_index": 0,
                    "text": "Chapter 1: Native Chapter",
                    "bbox": [0.1, 0.1, 0.9, 0.2],
                    "confidence": 95.0,
                    "source": "native",
                }
            ],
        )

    workspace.save_marginalia_analysis(
        {"schema_version": 2, "total_pages": 1, "items": [], "removed_paragraphs": 0, "pages_with_removals": [], "removed": []}
    )
    workspace.save_stitched_paragraphs(
        {1: [{"paragraph_index": 0, "text": "Chapter 1: Native Chapter", "bbox": [0.1, 0.1, 0.9, 0.2]}]},
        {"schema_version": 1, "total_pages": 1, "stitched_cross_page_paragraphs": 0, "stitched_transitions": []},
    )

    mock_doc = MagicMock()
    mock_doc.__enter__.return_value = mock_doc
    mock_doc.__len__.return_value = 1
    processor = PdfOcrJobProcessor(
        gemini_api_key="secret-api-key",
    )

    with patch("conversion.pdf.ocr_processor.open_pdf_document", return_value=mock_doc), \
         patch(
             "conversion.gemini.query_gemini_structure",
             side_effect=gemini_response if isinstance(gemini_response, Exception) else None,
             return_value=gemini_response if not isinstance(gemini_response, Exception) else None,
         ) as mock_query, \
         patch("conversion.pdf.ocr_processor.generate_job_epub", return_value=tmp_path / "out.epub"), \
         patch("conversion.pdf.ocr_processor.build_quality_report", return_value=tmp_path / "report.json"):

        # Must not raise GeminiApiError or malformed confidence errors; should complete smoothly
        result = processor(job, workspace, store)
        assert result.next_status == JobStatus.COMPLETED

        # The fallback must be exercised, not merely inferred from heuristic output.
        mock_query.assert_called_once()

        struct = workspace.load_structure_analysis()
        assert struct["chapter_count"] == 1
        assert struct["chapters"][0]["title"] == "Chapter 1: Native Chapter"
        # Since API call failed, ai_refined is not True
        assert struct.get("ai_refined") is not True




def test_structure_candidates_include_adjacent_context_for_semantic_classification():
    stitched_pages = {
        1: [
            {"paragraph_index": 0, "text": "BLACK LIBRARY"},
            {"paragraph_index": 1, "text": "Promotional publisher text."},
            {"paragraph_index": 2, "text": "THE LONG AND HUNGRY ROAD"},
            {"paragraph_index": 3, "text": "Adrian Tchaikovsky"},
            {"paragraph_index": 4, "text": "The story begins in earnest."},
        ],
        2: [
            {"paragraph_index": 0, "text": "ABOUT THE AUTHOR"},
            {"paragraph_index": 1, "text": "Adrian Tchaikovsky is the author of ..."},
            {"paragraph_index": 2, "text": "An Extract from Leviathan"},
            {"paragraph_index": 3, "text": "The tacticarium had been carved ..."},
        ],
    }
    annotations = {
        1: [{"paragraph_index": 0, "kind": "display_heading", "chapter_start": False},
            {"paragraph_index": 2, "kind": "display_heading", "chapter_start": False}],
        2: [{"paragraph_index": 0, "kind": "display_heading", "chapter_start": False},
            {"paragraph_index": 2, "kind": "display_heading", "chapter_start": False}],
    }
    candidates = extract_structure_candidates(
        stitched_pages, {"chapters": [], "excluded_pages": []}, annotations, 2
    )
    story = next(item for item in candidates if item["text"] == "THE LONG AND HUNGRY ROAD")
    bio = next(item for item in candidates if item["text"] == "ABOUT THE AUTHOR")
    excerpt = next(item for item in candidates if item["text"] == "An Extract from Leviathan")
    assert story["context_after"] == "Adrian Tchaikovsky"
    assert bio["context_after"].startswith("Adrian Tchaikovsky is the author")
    assert excerpt["context_after"].startswith("The tacticarium")


def test_structure_prompt_requests_semantic_book_sections():
    prompt = build_structure_refinement_prompt(
        [{"page_number": 4, "paragraph_index": 2, "text": "ABOUT THE AUTHOR",
          "role": "heading", "context_after": "A short biography."}],
        total_pages=20, existing_chapters=[], title="Example",
    )
    assert "main story" in prompt
    assert "author biographies" in prompt
    assert "separately titled excerpts" in prompt
    assert '"kind": "story"' in prompt


def test_apply_gemini_structure_refinement_keeps_semantic_section_kinds():
    stitched_pages = {
        1: [
            {"paragraph_index": 0, "text": "THE LONG AND HUNGRY ROAD"},
            {"paragraph_index": 1, "text": "Adrian Tchaikovsky"},
            {"paragraph_index": 2, "text": "The story starts here."},
        ],
        2: [
            {"paragraph_index": 0, "text": "ABOUT THE AUTHOR"},
            {"paragraph_index": 1, "text": "The author biography."},
            {"paragraph_index": 2, "text": "An Extract from Leviathan"},
            {"paragraph_index": 3, "text": "The tacticarium had been carved ..."},
        ],
    }
    structure = {"chapters": [], "excluded_pages": [], "heading_count": 0}
    annotations = {1: [], 2: []}
    result = {
        "confidence": 0.96,
        "chapters": [
            {"page_number": 1, "paragraph_index": 0, "title": "The Long and Hungry Road", "kind": "story"},
            {"page_number": 2, "paragraph_index": 0, "title": "About the Author", "kind": "author_bio"},
            {"page_number": 2, "paragraph_index": 2, "title": "An Extract from Leviathan", "kind": "excerpt"},
        ],
    }
    updated, updated_annotations = apply_gemini_structure_refinement(
        stitched_pages, structure, annotations, result, total_pages=2,
    )
    assert [(item["title"], item["kind"]) for item in updated["chapters"]] == [
        ("The Long and Hungry Road", "story"),
        ("About the Author", "author_bio"),
        ("An Extract from Leviathan", "excerpt"),
    ]
    assert updated_annotations[1][0]["chapter_start"] is True
    assert updated_annotations[2][0]["chapter_start"] is True
    assert updated_annotations[2][1]["chapter_start"] is True


def test_semantic_backmatter_headings_are_candidates_even_on_later_pages():
    stitched_pages = {
        31: [{"paragraph_index": 0, "text": "The final story paragraph."}],
        32: [
            {"paragraph_index": 0, "text": "The last paragraph of the story."},
            {"paragraph_index": 1, "text": "Some additional layout text."},
            {"paragraph_index": 2, "text": "Another layout paragraph."},
            {"paragraph_index": 3, "text": "An Extract from Leviathan",
             "bbox": [0.1, 0.62, 0.9, 0.68]},
            {"paragraph_index": 4, "text": "The tacticarium had been carved ..."},
        ],
    }
    candidates = extract_structure_candidates(
        stitched_pages, {"chapters": [], "excluded_pages": []}, {31: [], 32: []}, 35
    )
    excerpt = next(item for item in candidates if item["text"] == "An Extract from Leviathan")
    assert excerpt["page_number"] == 32
    assert excerpt["paragraph_index"] == 3
    assert excerpt["context_before"] == "Another layout paragraph."
    assert excerpt["context_after"] == "The tacticarium had been carved ..."



def test_semantic_structure_uses_persisted_paragraph_indices_through_epub(tmp_path):
    # Production paragraph reconstruction assigns identities starting at 1.
    # Gemini must preserve those identities rather than returning enumerate()
    # offsets (which start at 0).
    stitched_pages = {
        1: [
            {"paragraph_index": 1, "text": "BLACK LIBRARY"},
            {"paragraph_index": 2, "text": "Publisher promotion and website information."},
            {"paragraph_index": 3, "text": "THE LONG AND HUNGRY ROAD"},
            {"paragraph_index": 4, "text": "Adrian Tchaikovsky"},
            {"paragraph_index": 5, "text": "The story begins here."},
        ],
        2: [
            {"paragraph_index": 1, "text": "ABOUT THE AUTHOR"},
            {"paragraph_index": 2, "text": "Adrian Tchaikovsky is the author of this story."},
            {"paragraph_index": 3, "text": "An Extract from Leviathan"},
            {"paragraph_index": 4, "text": "The tacticarium had been carved into the rock."},
        ],
    }
    annotations = {
        1: [
            {"paragraph_index": 1, "kind": "display_heading", "chapter_start": False},
            {"paragraph_index": 3, "kind": "display_heading", "chapter_start": False},
        ],
        2: [
            {"paragraph_index": 1, "kind": "display_heading", "chapter_start": False},
            {"paragraph_index": 3, "kind": "display_heading", "chapter_start": False},
        ],
    }
    candidates = extract_structure_candidates(
        stitched_pages,
        {"chapters": [], "excluded_pages": []},
        annotations,
        2,
    )
    story_candidate = next(
        item for item in candidates if item["text"] == "THE LONG AND HUNGRY ROAD"
    )
    assert story_candidate["paragraph_index"] == 3
    assert story_candidate["role"] == "heading"
    assert story_candidate["context_after"] == "Adrian Tchaikovsky"

    structure, updated_annotations = apply_gemini_structure_refinement(
        stitched_pages,
        {"chapters": [], "excluded_pages": [], "heading_count": 4},
        annotations,
        {
            "confidence": 0.96,
            "chapters": [
                {"page_number": 1, "paragraph_index": 3,
                 "title": "The Long and Hungry Road", "kind": "story"},
                {"page_number": 2, "paragraph_index": 1,
                 "title": "About the Author", "kind": "author_bio"},
                {"page_number": 2, "paragraph_index": 3,
                 "title": "An Extract from Leviathan", "kind": "excerpt"},
            ],
        },
        total_pages=2,
    )

    assert [
        (item["page_number"], item["paragraph_index"], item["kind"])
        for item in structure["chapters"]
    ] == [
        (1, 3, "story"),
        (2, 1, "author_bio"),
        (2, 3, "excerpt"),
    ]
    assert [
        item["paragraph_index"] for item in updated_annotations[1]
        if item["chapter_start"]
    ] == [3]
    assert [
        item["paragraph_index"] for item in updated_annotations[2]
        if item["chapter_start"]
    ] == [1, 3]

    document = build_document_model(
        stitched_pages,
        structure,
        updated_annotations,
        total_pages=2,
        title="The Long and Hungry Road",
        author="Adrian Tchaikovsky",
    )
    assert [chapter.title for chapter in document.chapters] == [
        "Front matter",
        "The Long and Hungry Road",
        "About the Author",
        "An Extract from Leviathan",
    ]
    expected_paragraphs = [
        ["BLACK LIBRARY", "Publisher promotion and website information."],
        ["Adrian Tchaikovsky", "The story begins here."],
        ["Adrian Tchaikovsky is the author of this story."],
        ["The tacticarium had been carved into the rock."],
    ]
    assert [
        [paragraph.text for paragraph in chapter.paragraphs]
        for chapter in document.chapters
    ] == expected_paragraphs

    output = build_epub(
        tmp_path / "semantic-structure.epub",
        document.metadata,
        document.to_epub_chapters(),
    )
    with zipfile.ZipFile(output) as archive:
        chapter_files = sorted(
            name for name in archive.namelist()
            if name.startswith("OEBPS/chapter_") and name.endswith(".xhtml")
        )
        nav = ET.fromstring(archive.read("OEBPS/nav.xhtml"))
        chapter_text = []
        for filename in chapter_files:
            chapter_root = ET.fromstring(archive.read(filename))
            body = chapter_root.find("{http://www.w3.org/1999/xhtml}body")
            assert body is not None
            chapter_text.append([
                node.text or ""
                for node in body.iter()
                if node.tag in {
                    "{http://www.w3.org/1999/xhtml}p",
                    "{http://www.w3.org/1999/xhtml}h2",
                    "{http://www.w3.org/1999/xhtml}h3",
                }
            ])

    assert len(chapter_files) == 4
    assert chapter_text == expected_paragraphs
    toc = nav.find(
        ".//xhtml:nav[@epub:type='toc']",
        {
            "xhtml": "http://www.w3.org/1999/xhtml",
            "epub": "http://www.idpf.org/2007/ops",
        },
    )
    assert toc is not None
    toc_links = toc.findall(
        ".//xhtml:a", {"xhtml": "http://www.w3.org/1999/xhtml"}
    )
    assert [link.text for link in toc_links] == [
        "Front matter",
        "The Long and Hungry Road",
        "About the Author",
        "An Extract from Leviathan",
    ]
    assert [link.attrib["href"] for link in toc_links] == [
        f"chapter_{index:04d}.xhtml" for index in range(1, 5)
    ]


def test_apply_gemini_structure_refinement_sanitizes_unknown_or_malformed_kind():
    stitched_pages = {1: [{"paragraph_index": 0, "text": "Chapter title"}]}
    structure = {"chapters": [], "excluded_pages": [], "heading_count": 0}
    updated, _ = apply_gemini_structure_refinement(
        stitched_pages,
        structure,
        {1: []},
        {"confidence": 0.9, "chapters": [
            {"page_number": 1, "paragraph_index": 0, "title": "Chapter title", "kind": []}
        ]},
        total_pages=1,
    )
    assert updated["chapters"][0]["kind"] == "chapter"


def test_semantic_hint_does_not_promote_long_body_paragraphs():
    body = "The biography of the expedition is described in detail here. " * 4
    candidates = extract_structure_candidates(
        {32: [
            {"paragraph_index": 0, "text": "The last story paragraph."},
            {"paragraph_index": 1, "text": "Another paragraph."},
            {"paragraph_index": 2, "text": "A third paragraph."},
            {"paragraph_index": 3, "text": "A fourth paragraph."},
            {"paragraph_index": 4, "text": body, "bbox": [0.1, 0.72, 0.9, 0.85]},
        ]},
        {"chapters": [], "excluded_pages": []},
        {32: []},
        35,
    )
    assert all(item["paragraph_index"] != 4 for item in candidates)



def test_semantic_heading_context_crosses_page_boundaries():
    candidates = extract_structure_candidates(
        {
            8: [{"paragraph_index": 0, "text": "The final paragraph before the page turn."}],
            9: [
                {"paragraph_index": 0, "text": "ABOUT THE AUTHOR"},
                {"paragraph_index": 1, "text": "The author biography starts here."},
            ],
        },
        {"chapters": [], "excluded_pages": []},
        {8: [], 9: [{"paragraph_index": 0, "kind": "display_heading"}]},
        20,
    )
    heading = next(item for item in candidates if item["text"] == "ABOUT THE AUTHOR")
    assert heading["context_before"] == "The final paragraph before the page turn."
    assert heading["context_after"] == "The author biography starts here."


def test_malformed_bounding_box_does_not_break_candidate_extraction():
    candidates = extract_structure_candidates(
        {
            32: [
                {"paragraph_index": 0, "text": "Story paragraph one."},
                {"paragraph_index": 1, "text": "Story paragraph two."},
                {"paragraph_index": 2, "text": "Story paragraph three."},
                {"paragraph_index": 3, "text": "Some paragraph with malformed geometry.",
                 "bbox": [0.1, "not-a-number", 0.9, 0.8]},
            ],
        },
        {"chapters": [], "excluded_pages": []},
        {32: []},
        35,
    )
    assert all(item["paragraph_index"] != 3 for item in candidates)


def test_candidate_sampling_reserves_slots_for_actual_headings():
    paragraphs = [
        {"paragraph_index": 0, "text": "Chapter 7", "bbox": [0.1, 0.1, 0.9, 0.15]},
    ] + [
        {"paragraph_index": index, "text": f"Short top paragraph {index}.",
         "bbox": [0.1, 0.1, 0.9, 0.15]}
        for index in range(1, 20)
    ]
    candidates = extract_structure_candidates(
        {30: paragraphs},
        {"chapters": [{"page_number": 30, "paragraph_index": 0, "title": "Chapter 7"}],
         "excluded_pages": []},
        {30: [{"paragraph_index": 0, "text": "Chapter 7", "chapter_start": True}]},
        35,
        max_candidates=3,
    )
    assert len(candidates) == 3
    assert any(item["role"] == "chapter_start" for item in candidates)


def test_candidate_sampling_preserves_annotated_headings_before_semantic_hints():
    paragraphs = [
        {"paragraph_index": index, "text": "About the Author"}
        for index in range(5)
    ] + [
        {"paragraph_index": 5, "text": "Chapter 9", "bbox": [0.1, 0.1, 0.9, 0.15]}
    ]
    candidates = extract_structure_candidates(
        {30: paragraphs},
        {
            "chapters": [{"page_number": 30, "paragraph_index": 5, "title": "Chapter 9"}],
            "excluded_pages": [],
        },
        {30: [{"paragraph_index": 5, "text": "Chapter 9", "chapter_start": True}]},
        35,
        max_candidates=3,
    )
    assert len(candidates) == 3
    assert any(
        item["page_number"] == 30 and item["paragraph_index"] == 5
        and item["role"] == "chapter_start"
        for item in candidates
    )


def test_gemini_refinement_rejects_multiple_toc_entries_but_keeps_body_chapter():
    from conversion.gemini import _is_contents_page

    toc_page = [
        {"paragraph_index": 0, "text": "CONTENTS"},
        {"paragraph_index": 1, "text": "Part 1: The Reasons We're Doomed .... 1"},
        {"paragraph_index": 2, "text": "Part 2: Our Supernatural Beings .... 27"},
        {"paragraph_index": 3, "text": "Part 3: This Great Sick Country .... 83"},
        {"paragraph_index": 4, "text": "Part 4: The Rest of the World .... 141"},
    ]
    body_page = [
        {"paragraph_index": 0, "text": "Part 1: The Reasons We're Doomed"},
        {"paragraph_index": 1, "text": "The first paragraph of the actual chapter."},
        {"paragraph_index": 2, "text": "A second paragraph of narrative."},
    ]
    assert _is_contents_page(toc_page)
    assert not _is_contents_page(body_page)

    stitched = {1: toc_page, 12: body_page}
    structure, _ = apply_gemini_structure_refinement(
        stitched,
        {"chapters": [], "excluded_pages": [], "heading_count": 0},
        {1: [], 12: []},
        {"confidence": 0.98, "chapters": [
            {"page_number": 1, "paragraph_index": 1,
             "title": "Part 1: The Reasons We're Doomed", "kind": "chapter"},
            {"page_number": 12, "paragraph_index": 0,
             "title": "Part 1: The Reasons We're Doomed", "kind": "chapter"},
        ]},
        total_pages=12,
    )
    assert [(item["page_number"], item["paragraph_index"])
            for item in structure["chapters"]] == [(12, 0)]


def test_gemini_refinement_does_not_require_a_contents_page():
    stitched = {
        1: [
            {"paragraph_index": 0, "text": "A short introduction."},
            {"paragraph_index": 1, "text": "Chapter 1: The Beginning"},
            {"paragraph_index": 2, "text": "The story starts here."},
        ],
        2: [
            {"paragraph_index": 0, "text": "Chapter 2: The Journey"},
            {"paragraph_index": 1, "text": "The journey continues."},
        ],
    }
    structure, _ = apply_gemini_structure_refinement(
        stitched,
        {"chapters": [], "excluded_pages": [], "heading_count": 0},
        {1: [], 2: []},
        {"confidence": 0.95, "chapters": [
            {"page_number": 1, "paragraph_index": 1,
             "title": "Chapter 1: The Beginning", "kind": "chapter"},
            {"page_number": 2, "paragraph_index": 0,
             "title": "Chapter 2: The Journey", "kind": "chapter"},
        ]},
        total_pages=2,
    )
    assert len(structure["chapters"]) == 2



def test_contents_page_detection_does_not_misclassify_equations_or_roman_words():
    from conversion.gemini import _is_contents_page

    chapter_with_equations = [
        {"paragraph_index": 0, "text": "Chapter 1"},
        {"paragraph_index": 1, "text": "Solve the following equations."},
        {"paragraph_index": 2, "text": "x = 1"},
        {"paragraph_index": 3, "text": "y = 2"},
        {"paragraph_index": 4, "text": "z = 3"},
    ]
    ordinary_prose_with_roman_suffixes = [
        {"paragraph_index": 0, "text": "The results did"},
        {"paragraph_index": 1, "text": "The treatment was mild"},
        {"paragraph_index": 2, "text": "The author said"},
    ]

    assert not _is_contents_page(chapter_with_equations)
    assert not _is_contents_page(ordinary_prose_with_roman_suffixes)


def test_contents_page_detection_accepts_numbered_entries_with_contents_heading():
    from conversion.gemini import _is_contents_page

    numbered_contents = [
        {"paragraph_index": 0, "text": "CONTENTS"},
        {"paragraph_index": 1, "text": "Introduction 1"},
        {"paragraph_index": 2, "text": "The First Part 12"},
        {"paragraph_index": 3, "text": "The Second Part 28"},
    ]

    assert _is_contents_page(numbered_contents)


def test_contents_page_detection_accepts_roman_page_numbers_with_contents_heading():
    from conversion.gemini import _is_contents_page

    numbered_contents = [
        {"paragraph_index": 0, "text": "TABLE OF CONTENTS"},
        {"paragraph_index": 1, "text": "Introduction iii"},
        {"paragraph_index": 2, "text": "The First Part xii"},
        {"paragraph_index": 3, "text": "The Second Part xxviii"},
    ]

    assert _is_contents_page(numbered_contents)



def test_styled_headings_are_context_only_not_gemini_candidates():
    stitched = {
        1: [
            {"paragraph_index": 0, "text": "A visually styled inline heading"},
            {"paragraph_index": 1, "text": "The narrative begins below it."},
        ],
    }
    annotations = {
        1: [{
            "paragraph_index": 0, "text": "A visually styled inline heading",
            "kind": "styled_heading", "chapter_start": False,
        }],
    }
    candidates = extract_structure_candidates(
        stitched, {"chapters": [], "excluded_pages": []}, annotations, 1,
    )
    assert all(item["paragraph_index"] != 0 for item in candidates)


def test_gemini_cannot_promote_styled_heading_to_navigation_chapter():
    stitched = {
        1: [
            {"paragraph_index": 0, "text": "Why Lonny Can't Read and Doesn't Give a Flip"},
            {"paragraph_index": 1, "text": "The story follows below."},
        ],
    }
    annotations = {
        1: [{
            "paragraph_index": 0,
            "text": "Why Lonny Can't Read and Doesn't Give a Flip",
            "kind": "styled_heading", "chapter_start": False,
        }],
    }
    structure, updated = apply_gemini_structure_refinement(
        stitched,
        {"chapters": [], "excluded_pages": [], "heading_count": 1},
        annotations,
        {"confidence": 0.99, "chapters": [
            {"page_number": 1, "paragraph_index": 0,
             "title": "Why Lonny Can't Read and Doesn't Give a Flip", "kind": "chapter"},
            {"page_number": 1, "paragraph_index": 1,
             "title": "The story follows below", "kind": "story"},
        ]},
        total_pages=1,
    )

    assert [(item["paragraph_index"], item["kind"]) for item in structure["chapters"]] == [
        (1, "story"),
    ]
    assert updated[1][0]["kind"] == "styled_heading"
    assert updated[1][0]["chapter_start"] is False


def test_candidate_limit_caps_even_when_annotated_headings_exceed_it():
    paragraphs = [
        {"paragraph_index": index, "text": f"HEADING {index}"}
        for index in range(20)
    ]
    annotations = {
        1: [
            {"paragraph_index": index, "kind": "display_heading", "chapter_start": False}
            for index in range(20)
        ],
    }
    candidates = extract_structure_candidates(
        {1: paragraphs}, {"chapters": [], "excluded_pages": []},
        annotations, 1, max_candidates=5,
    )
    assert len(candidates) == 5



def test_candidate_sampling_never_drops_explicit_chapters_for_display_headings():
    chapter_count = 121
    heading_count = 1080
    paragraphs = [
        {"paragraph_index": index, "text": f"Chapter {index + 1}"}
        for index in range(chapter_count)
    ] + [
        {"paragraph_index": chapter_count + index, "text": f"DISPLAY HEADING {index}"}
        for index in range(heading_count)
    ]
    annotations = {
        1: [
            {"paragraph_index": index, "kind": "chapter_heading", "chapter_start": True}
            for index in range(chapter_count)
        ] + [
            {"paragraph_index": chapter_count + index, "kind": "display_heading", "chapter_start": False}
            for index in range(heading_count)
        ],
    }

    candidates = extract_structure_candidates(
        {1: paragraphs}, {"chapters": [], "excluded_pages": []},
        annotations, 1, max_candidates=1200,
    )

    chapter_candidates = [item for item in candidates if item["role"] == "chapter_start"]
    assert len(candidates) == 1200
    assert len(chapter_candidates) == chapter_count
    assert {item["paragraph_index"] for item in chapter_candidates} == set(range(chapter_count))



def test_large_visual_page_opening_title_remains_eligible_for_gemini_chapter_detection():
    stitched = {
        1: [
            {"paragraph_index": 0, "text": "The House on the Hill"},
            {"paragraph_index": 1, "text": "He never left"},
        ],
    }
    annotations = {
        1: [{
            "paragraph_index": 0, "text": "The House on the Hill",
            "kind": "display_heading", "chapter_start": False,
        }],
    }
    candidates = extract_structure_candidates(
        stitched, {"chapters": [], "excluded_pages": []}, annotations, 1,
    )
    assert any(item["paragraph_index"] == 0 and item["role"] == "heading"
               for item in candidates)

    structure, updated = apply_gemini_structure_refinement(
        stitched,
        {"chapters": [], "excluded_pages": [], "heading_count": 1},
        annotations,
        {"confidence": 0.97, "chapters": [{
            "page_number": 1, "paragraph_index": 0,
            "title": "The House on the Hill", "kind": "story",
        }]},
        total_pages=1,
    )
    assert [(item["page_number"], item["paragraph_index"], item["kind"])
            for item in structure["chapters"]] == [(1, 0, "story")]
    assert updated[1][0]["chapter_start"] is True


def test_gemini_refinement_is_skipped_when_heuristic_chapters_exceed_candidate_cap(monkeypatch):
    import conversion.gemini as gemini

    chapters = [
        {"chapter_index": index + 1, "page_number": index + 1,
         "paragraph_index": 0, "title": f"Chapter {index + 1}"}
        for index in range(1201)
    ]
    structure = {"chapters": chapters, "excluded_pages": []}
    annotations = {
        index + 1: [{
            "paragraph_index": 0, "text": f"Chapter {index + 1}",
            "kind": "chapter_heading", "chapter_start": True,
        }]
        for index in range(1201)
    }

    def fail_if_called(*args, **kwargs):
        raise AssertionError("Gemini must not receive an incomplete chapter candidate set")

    monkeypatch.setattr(gemini, "call_gemini_generate_content", fail_if_called)
    result = gemini.query_gemini_structure(
        {index + 1: [{"paragraph_index": 0, "text": f"Chapter {index + 1}"}]
         for index in range(1201)},
        structure, annotations, total_pages=1201, api_key="test-key",
    )
    assert result["chapters"] == []
    assert result["reasoning"] == "heuristic_chapter_count_exceeds_candidate_limit"
    preserved, _ = gemini.apply_gemini_structure_refinement(
        {index + 1: [{"paragraph_index": 0, "text": f"Chapter {index + 1}"}]
         for index in range(1201)},
        structure, annotations, result, total_pages=1201,
    )
    assert preserved["chapters"] == chapters
    assert preserved["ai_refined"] is False
    assert preserved["ai_skipped_reason"] == "heuristic_chapter_count_exceeds_candidate_limit"


def test_styled_semantic_section_title_remains_gemini_candidate():
    stitched = {
        18: [
            {"paragraph_index": 0, "text": "About the Author"},
            {"paragraph_index": 1, "text": "The author biography begins here."},
        ],
    }
    annotations = {
        18: [{
            "paragraph_index": 0, "text": "About the Author",
            "kind": "styled_heading", "chapter_start": False,
        }],
    }

    candidates = extract_structure_candidates(
        stitched, {"chapters": [], "excluded_pages": []},
        annotations, 20,
    )

    heading = next(item for item in candidates if item["paragraph_index"] == 0)
    assert heading["role"] == "semantic_section_hint"
    assert heading["context_after"] == "The author biography begins here."


def test_gemini_can_promote_styled_semantic_section_title_to_navigation():
    stitched = {
        18: [
            {"paragraph_index": 0, "text": "An Extract from Leviathan"},
            {"paragraph_index": 1, "text": "The excerpt begins with this paragraph."},
        ],
    }
    annotations = {
        18: [{
            "paragraph_index": 0, "text": "An Extract from Leviathan",
            "kind": "styled_heading", "chapter_start": False,
        }],
    }
    structure, updated = apply_gemini_structure_refinement(
        stitched,
        {"chapters": [], "excluded_pages": [], "heading_count": 1},
        annotations,
        {"confidence": 0.97, "chapters": [{
            "page_number": 18, "paragraph_index": 0,
            "title": "An Extract from Leviathan", "kind": "excerpt",
        }]},
        total_pages=20,
    )

    assert structure["chapter_count"] == 1
    assert structure["chapters"][0]["kind"] == "excerpt"
    assert updated[18][0]["kind"] == "chapter_heading"
    assert updated[18][0]["chapter_start"] is True
