from __future__ import annotations

import json
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from conversion.config import ConversionConfig
from conversion.gemini import (
    GeminiApiError,
    apply_gemini_ocr_corrections,
    build_ocr_correction_prompt,
    extract_low_confidence_paragraphs,
    query_gemini_ocr_corrections,
)
from conversion.models import JobStatus, PageMetrics, PageResult, QualityStatus, TextBlock, TextSource
from conversion.pdf.models import PageAnalysis, PageDecision


def _make_page_analysis(page_number: int, decision: PageDecision) -> PageAnalysis:
    return PageAnalysis(
        page_number=page_number,
        width=600.0,
        height=800.0,
        character_count=120,
        word_count=20,
        image_count=0,
        has_native_text=(decision is PageDecision.USE_NATIVE),
        native_text_quality=1.0 if decision is PageDecision.USE_NATIVE else 0.0,
        decision=decision,
    )


def _make_page_result(page_number: int, text: str, source: TextSource, confidence: float | None) -> PageResult:
    return PageResult(
        page_number=page_number,
        width=600.0,
        height=800.0,
        blocks=[
            TextBlock(
                text=text,
                bbox=(0.1, 0.2, 0.9, 0.3),
                block_type="line",
                confidence=confidence,
                source=source,
            )
        ],
        source=source,
        quality=QualityStatus.REVIEW,
        metrics=PageMetrics(
            native_text_score=1.0 if source is TextSource.NATIVE else 0.0,
            mean_ocr_confidence=confidence,
        ),
    )


def test_extract_low_confidence_paragraphs_filters_and_prioritizes():
    stitched = {
        1: [
            {"paragraph_index": 0, "text": "Native heading text stays untouched", "source": "native", "confidence": 40.0},
            {"paragraph_index": 1, "text": "Mixed native/OCR paragraph must stay untouched.", "source": "mixed", "confidence": 30.0},
            {"paragraph_index": 2, "text": "High confidence OCR text stays untouched.", "source": "tesseract", "confidence": 88.0},
            {"paragraph_index": 3, "text": "Too short", "source": "tesseract", "confidence": 30.0},
            {"paragraph_index": 4, "text": "42", "source": "tesseract", "confidence": 20.0},
            {"paragraph_index": 5, "text": "Tlie rnarvelous rnornent in tlie book.", "source": "tesseract", "confidence": 62.5},
        ],
        2: [
            {"paragraph_index": 0, "text": "Another decent OCR paragraph before.", "source": "tesseract", "confidence": 92.0},
            {"paragraph_index": 1, "text": "S0me vvery garbled OCR passege here.", "source": "tesseract", "confidence": 48.0},
            {"paragraph_index": 2, "text": "And following clear paragraph context.", "source": "tesseract", "confidence": 95.0},
        ],
    }

    candidates = extract_low_confidence_paragraphs(stitched, total_pages=2, confidence_threshold=75.0)
    assert [c["id"] for c in candidates] == ["p1-5", "p2-1"]
    with pytest.raises(ValueError, match="between 0 and 100"):
        extract_low_confidence_paragraphs(
            stitched, total_pages=2, confidence_threshold=101.0
        )
    assert candidates[0]["prev_context"] == "42"
    assert candidates[1]["prev_context"] == "Another decent OCR paragraph before."
    assert candidates[1]["next_context"] == "And following clear paragraph context."

    limited = extract_low_confidence_paragraphs(
        stitched, total_pages=2, confidence_threshold=75.0, max_paragraphs=1
    )
    assert [c["id"] for c in limited] == ["p2-1"]


def test_query_gemini_ocr_corrections_skips_api_when_no_candidates():
    stitched = {
        1: [{"paragraph_index": 0, "text": "Perfectly clear native text.", "source": "native", "confidence": None}],
    }
    with patch("conversion.gemini.call_gemini_generate_content") as mock_call:
        result = query_gemini_ocr_corrections(
            stitched,
            total_pages=1,
            api_key="test-key",
        )
    mock_call.assert_not_called()
    assert result["evaluated_paragraphs"] == 0
    assert result["corrections"] == []


def test_query_gemini_ocr_corrections_batches_and_ignores_unchanged():
    stitched = {
        1: [
            {"paragraph_index": 0, "text": "First bad rnornent paragraph.", "source": "tesseract", "confidence": 55.0},
            {"paragraph_index": 1, "text": "Second bad l0ok paragraph.", "source": "tesseract", "confidence": 60.0},
            {"paragraph_index": 2, "text": "Third unchanged OCR passage.", "source": "tesseract", "confidence": 65.0},
        ]
    }
    responses = [
        {
            "candidates": [{
                "content": {
                    "parts": [{
                        "text": json.dumps({
                            "corrections": [
                                {"id": "p1-0", "corrected_text": "First bad moment paragraph."},
                                {"id": "p1-1", "corrected_text": "Second bad look paragraph."},
                                {"id": "p99-99", "corrected_text": "Unknown item"},
                            ]
                        })
                    }]
                }
            }]
        },
        {
            "candidates": [{
                "content": {
                    "parts": [{
                        "text": json.dumps({
                            "corrections": [
                                {"id": "p1-2", "corrected_text": "Third unchanged OCR passage."},
                            ]
                        })
                    }]
                }
            }]
        },
    ]
    with patch("conversion.gemini.call_gemini_generate_content", side_effect=responses) as mock_call:
        result = query_gemini_ocr_corrections(
            stitched,
            total_pages=1,
            api_key="test-key",
            batch_size=2,
            language="eng",
            title="Test Book",
        )

    assert mock_call.call_count == 2
    assert result["evaluated_paragraphs"] == 3
    assert len(result["corrections"]) == 2
    assert result["corrections"][0]["corrected_text"] == "First bad moment paragraph."
    assert result["corrections"][1]["corrected_text"] == "Second bad look paragraph."


def test_query_gemini_ocr_corrections_rejects_ids_from_other_batches():
    stitched = {
        1: [
            {"paragraph_index": 0, "text": "First low confidence OCR paragraph.", "source": "tesseract", "confidence": 50.0},
            {"paragraph_index": 1, "text": "Second low confidence OCR paragraph.", "source": "tesseract", "confidence": 55.0},
        ]
    }
    responses = [
        {
            "candidates": [{
                "content": {"parts": [{
                    "text": json.dumps({
                        "corrections": [
                            {"id": "p1-1", "corrected_text": "Injected correction from wrong batch."}
                        ]
                    })
                }]}
            }]
        },
        {
            "candidates": [{
                "content": {"parts": [{
                    "text": json.dumps({
                        "corrections": [
                            {"id": "p1-1", "corrected_text": "Second low confidence OCR paragraph corrected."}
                        ]
                    })
                }]}
            }]
        },
    ]

    with patch("conversion.gemini.call_gemini_generate_content", side_effect=responses):
        result = query_gemini_ocr_corrections(
            stitched, total_pages=1, api_key="test-key", batch_size=1
        )

    assert len(result["corrections"]) == 1
    assert result["corrections"][0]["paragraph_index"] == 1
    assert result["corrections"][0]["corrected_text"] == "Second low confidence OCR paragraph corrected."


def test_query_gemini_ocr_corrections_raises_when_all_batches_fail():
    stitched = {
        1: [{"paragraph_index": 0, "text": "Broken OCR line needing cleanup.", "source": "tesseract", "confidence": 50.0}]
    }
    with patch("conversion.gemini.call_gemini_generate_content", side_effect=GeminiApiError("timeout")):
        with pytest.raises(GeminiApiError):
            query_gemini_ocr_corrections(stitched, total_pages=1, api_key="test-key")


def test_apply_gemini_ocr_corrections_guards_against_invalid_or_hallucinated_edits():
    stitched = {
        1: [
            {"paragraph_index": 0, "text": "Tlie rnarvelous tale.", "source": "tesseract", "confidence": 60.0},
            {"paragraph_index": 1, "text": "Short sentence here.", "source": "tesseract", "confidence": 60.0},
            {"paragraph_index": 2, "text": "Another line stays intact.", "source": "tesseract", "confidence": 60.0},
            {"paragraph_index": 3, "text": "Native paragraph remains unchanged.", "source": "native", "confidence": 40.0},
            {"paragraph_index": 4, "text": "High confidence OCR paragraph remains unchanged.", "source": "tesseract", "confidence": 90.0},
            {"paragraph_index": 5, "text": "Mixed native/OCR paragraph remains unchanged.", "source": "mixed", "confidence": 40.0},
            {"paragraph_index": 6, "text": "Stale confidence paragraph remains unchanged.", "source": "tesseract", "confidence": 61.0},
        ]
    }
    payload = {
        "model": "gemini-3.5-flash-lite",
        "confidence_threshold": 75.0,
        "evaluated_paragraphs": 3,
        "corrections": [
            {
                "page_number": 1,
                "paragraph_index": 0,
                "original_text": "Tlie rnarvelous tale.",
                "confidence": 60.0,
                "corrected_text": "The marvelous tale.",
            },
            {
                "page_number": 1,
                "paragraph_index": 1,
                "original_text": "Short sentence here.",
                "confidence": 60.0,
                # Excessive expansion beyond the local 1.6x / +12 character guard is rejected.
                "corrected_text": "This is a completely rewritten and invented multi-sentence hallucination that does not match the source length at all.",
            },
            {
                "page_number": 1,
                "paragraph_index": 2,
                "original_text": "Wrong original text",
                "confidence": 60.0,
                "corrected_text": "Another line stays fixed.",
            },
            {
                "page_number": 1,
                "paragraph_index": 3,
                "confidence": 40.0,
                "original_text": "Native paragraph remains unchanged.",
                "corrected_text": "Native paragraph changed.",
            },
            {
                "page_number": 1,
                "paragraph_index": 4,
                "confidence": 90.0,
                "original_text": "High confidence OCR paragraph remains unchanged.",
                "corrected_text": "High confidence OCR paragraph changed.",
            },
            {
                "page_number": 1,
                "paragraph_index": 5,
                "confidence": 40.0,
                "original_text": "Mixed native/OCR paragraph remains unchanged.",
                "corrected_text": "Mixed native/OCR paragraph changed.",
            },
            {
                "page_number": 1,
                "paragraph_index": 6,
                "confidence": 60.0,
                "original_text": "Stale confidence paragraph remains unchanged.",
                "corrected_text": "Stale confidence paragraph changed.",
            },
            {
                "page_number": 99,
                "paragraph_index": 0,
                "corrected_text": "Out of bounds.",
            },
        ],
    }

    updated, summary = apply_gemini_ocr_corrections(stitched, payload, total_pages=1)
    assert updated[1][0]["text"] == "The marvelous tale."
    assert updated[1][0]["ai_ocr_corrected"] is True
    assert updated[1][1]["text"] == "Short sentence here."
    assert updated[1][2]["text"] == "Another line stays intact."
    assert updated[1][3]["text"] == "Native paragraph remains unchanged."
    assert updated[1][4]["text"] == "High confidence OCR paragraph remains unchanged."
    assert updated[1][5]["text"] == "Mixed native/OCR paragraph remains unchanged."
    assert updated[1][6]["text"] == "Stale confidence paragraph remains unchanged."
    # Original input dictionary must not be mutated in place
    assert stitched[1][0]["text"] == "Tlie rnarvelous tale."
    assert summary == {
        "enabled": True,
        "applied": True,
        "evaluated_paragraphs": 3,
        "corrected_paragraphs": 1,
        "confidence_threshold": 75.0,
        "model": "gemini-3.5-flash-lite",
    }


def test_apply_gemini_ocr_corrections_rejects_changed_threshold():
    stitched = {
        1: [
            {"paragraph_index": 0, "text": "Tlie rnarvelous tale.", "source": "tesseract", "confidence": 60.0}
        ]
    }
    payload = {
        "confidence_threshold": 75.0,
        "evaluated_paragraphs": 1,
        "corrections": [{
            "page_number": 1,
            "paragraph_index": 0,
            "confidence": 60.0,
            "original_text": "Tlie rnarvelous tale.",
            "corrected_text": "The marvelous tale.",
        }],
    }

    with pytest.raises(ValueError, match="different confidence threshold"):
        apply_gemini_ocr_corrections(
            stitched, payload, total_pages=1, confidence_threshold=70.0
        )


def test_ocr_cache_threshold_comparison_handles_huge_json_integer():
    from conversion.pdf.ocr_processor import _ocr_cache_matches_threshold

    assert not _ocr_cache_matches_threshold(
        {"confidence_threshold": 10**10000},
        75.0,
    )


def test_config_reads_gemini_ocr_correction_flags(monkeypatch):
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_OCR_CORRECTION", raising=False)
    monkeypatch.delenv("GEMINI_OCR_CONFIDENCE_THRESHOLD", raising=False)
    default_cfg = ConversionConfig.from_env()
    assert default_cfg.gemini_model == "gemini-3.5-flash-lite"
    assert default_cfg.gemini_ocr_correction is False
    assert default_cfg.gemini_ocr_confidence_threshold == 75.0

    monkeypatch.setenv("GEMINI_MODEL", "custom-gemini-model")
    monkeypatch.setenv("GEMINI_OCR_CORRECTION", "true")
    monkeypatch.setenv("GEMINI_OCR_CONFIDENCE_THRESHOLD", "68.5")
    custom_cfg = ConversionConfig.from_env()
    assert custom_cfg.gemini_model == "custom-gemini-model"
    assert custom_cfg.gemini_ocr_correction is True
    assert custom_cfg.gemini_ocr_confidence_threshold == 68.5

    monkeypatch.setenv("GEMINI_OCR_CONFIDENCE_THRESHOLD", "105")
    with pytest.raises(ValueError):
        ConversionConfig.from_env()

    monkeypatch.setenv("GEMINI_OCR_CONFIDENCE_THRESHOLD", "nan")
    with pytest.raises(ValueError, match="must be finite"):
        ConversionConfig.from_env()


def test_worker_epub_and_report_integrate_gemini_ocr_corrections_and_caching(tmp_path):
    from conversion.pdf.ocr_processor import PdfOcrJobProcessor
    from conversion.storage import JobStore

    store = JobStore(tmp_path / "jobs.sqlite3", tmp_path / "jobs")
    dummy_input = tmp_path / "scanned.pdf"
    dummy_input.write_bytes(b"%PDF-1.4\n%dummy\n")
    job = store.create_job(dummy_input, "scanned.pdf", language="eng")

    workspace = store.workspace(job.id)
    workspace.create()

    workspace.save_page_analysis(_make_page_analysis(1, PageDecision.OCR_REQUIRED))
    workspace.save_page_result(
        _make_page_result(1, "Tlie rnarvelous story begins now.", TextSource.TESSERACT, 58.0)
    )
    workspace.save_page_lines(1, [])
    workspace.save_page_paragraphs(
        1,
        [{"paragraph_index": 0, "text": "Tlie rnarvelous story begins now.", "bbox": [0.1, 0.2, 0.9, 0.3], "confidence": 58.0, "source": "tesseract"}],
    )
    workspace.save_page_dehyphenated(
        1,
        [{"paragraph_index": 0, "text": "Tlie rnarvelous story begins now.", "bbox": [0.1, 0.2, 0.9, 0.3], "confidence": 58.0, "source": "tesseract"}],
        removed_soft_hyphens=0,
    )
    workspace.save_page_cleaned_paragraphs(
        1,
        [{"paragraph_index": 0, "text": "Tlie rnarvelous story begins now.", "bbox": [0.1, 0.2, 0.9, 0.3], "confidence": 58.0, "source": "tesseract"}],
    )
    workspace.save_marginalia_analysis(
        {"schema_version": 2, "total_pages": 1, "items": [], "removed_paragraphs": 0, "pages_with_removals": [], "removed": []}
    )
    workspace.save_stitched_paragraphs(
        {
            1: [
                {
                    "paragraph_index": 0,
                    "text": "Tlie rnarvelous story begins now.",
                    "bbox": [0.1, 0.2, 0.9, 0.3],
                    "confidence": 58.0,
                    "source": "tesseract",
                }
            ]
        },
        {"schema_version": 1, "total_pages": 1, "stitched_cross_page_paragraphs": 0, "stitched_transitions": []},
    )

    mock_doc = MagicMock()
    mock_doc.__enter__.return_value = mock_doc
    mock_doc.__len__.return_value = 1

    mock_ocr_response = {
        "schema_version": 1,
        "model": "gemini-3.5-flash-lite",
        "confidence_threshold": 75.0,
        "evaluated_paragraphs": 1,
        "corrections": [
            {
                "page_number": 1,
                "paragraph_index": 0,
                "confidence": 58.0,
                "original_text": "Tlie rnarvelous story begins now.",
                "corrected_text": "The marvelous story begins now.",
            }
        ],
    }

    # First complete the job with local-only OCR. Enabling Gemini on a resumed job must
    # invalidate this EPUB instead of letting the generator reuse it unchanged.
    local_processor = PdfOcrJobProcessor(gemini_api_key="", gemini_ocr_correction=False)
    with patch("conversion.pdf.ocr_processor.open_pdf_document", return_value=mock_doc):
        local_result = local_processor(job, workspace, store)
    local_epub = Path(local_result.output_path)
    assert local_result.next_status == JobStatus.COMPLETED
    assert local_epub.exists()

    processor = PdfOcrJobProcessor(
        gemini_api_key="secret-api-key",
        gemini_ocr_correction=True,
        gemini_ocr_confidence_threshold=75.0,
    )

    with patch("conversion.pdf.ocr_processor.open_pdf_document", return_value=mock_doc), \
         patch("conversion.gemini.query_gemini_ocr_corrections", return_value=mock_ocr_response) as mock_ocr_query, \
         patch("conversion.gemini.query_gemini_structure", return_value={"chapters": [], "confidence": 0.9}):
        result = processor(job, workspace, store)

    assert result.next_status == JobStatus.COMPLETED
    mock_ocr_query.assert_called_once()
    assert workspace.load_ai_ocr_corrections() is not None

    with zipfile.ZipFile(result.output_path, "r") as epub_zip:
        chapter_html = "".join(
            epub_zip.read(name).decode("utf-8", errors="ignore")
            for name in epub_zip.namelist()
            if name.endswith(".xhtml") and "chapter" in name
        )
    assert "The marvelous story begins now." in chapter_html
    assert "rnarvelous" not in chapter_html

    report = json.loads(Path(result.report_path).read_text(encoding="utf-8"))
    assert report["ai_ocr_corrections"] == {
        "enabled": True,
        "applied": True,
        "evaluated_paragraphs": 1,
        "corrected_paragraphs": 1,
        "confidence_threshold": 75.0,
        "model": "gemini-3.5-flash-lite",
    }
    assert "rnarvelous" not in json.dumps(report)
    assert "marvelous" not in json.dumps(report)

    # Restart / second run reuses ai-ocr-corrections.json without calling Gemini again
    with patch("conversion.pdf.ocr_processor.open_pdf_document", return_value=mock_doc), \
         patch("conversion.gemini.query_gemini_ocr_corrections") as mock_ocr_query_2, \
         patch("conversion.gemini.query_gemini_structure", return_value={"chapters": [], "confidence": 0.9}):
        result2 = processor(job, workspace, store)
    assert result2.next_status == JobStatus.COMPLETED
    mock_ocr_query_2.assert_not_called()


def test_worker_ocr_correction_fallback_on_api_error(tmp_path):
    from conversion.pdf.ocr_processor import PdfOcrJobProcessor
    from conversion.storage import JobStore

    store = JobStore(tmp_path / "jobs.sqlite3", tmp_path / "jobs")
    dummy_input = tmp_path / "scanned.pdf"
    dummy_input.write_bytes(b"%PDF-1.4\n%dummy\n")
    job = store.create_job(dummy_input, "scanned.pdf", language="eng")

    workspace = store.workspace(job.id)
    workspace.create()
    workspace.save_page_analysis(_make_page_analysis(1, PageDecision.OCR_REQUIRED))
    workspace.save_page_result(_make_page_result(1, "Original OCR fallback text.", TextSource.TESSERACT, 55.0))
    workspace.save_page_lines(1, [])
    workspace.save_page_paragraphs(
        1,
        [{"paragraph_index": 0, "text": "Original OCR fallback text.", "bbox": [0.1, 0.2, 0.9, 0.3], "confidence": 55.0, "source": "tesseract"}],
    )
    workspace.save_page_dehyphenated(
        1,
        [{"paragraph_index": 0, "text": "Original OCR fallback text.", "bbox": [0.1, 0.2, 0.9, 0.3], "confidence": 55.0, "source": "tesseract"}],
        removed_soft_hyphens=0,
    )
    workspace.save_page_cleaned_paragraphs(
        1,
        [{"paragraph_index": 0, "text": "Original OCR fallback text.", "bbox": [0.1, 0.2, 0.9, 0.3], "confidence": 55.0, "source": "tesseract"}],
    )
    workspace.save_marginalia_analysis(
        {"schema_version": 2, "total_pages": 1, "items": [], "removed_paragraphs": 0, "pages_with_removals": [], "removed": []}
    )
    workspace.save_stitched_paragraphs(
        {1: [{"paragraph_index": 0, "text": "Original OCR fallback text.", "bbox": [0.1, 0.2, 0.9, 0.3], "confidence": 55.0, "source": "tesseract"}]},
        {"schema_version": 1, "total_pages": 1, "stitched_cross_page_paragraphs": 0, "stitched_transitions": []},
    )

    mock_doc = MagicMock()
    mock_doc.__enter__.return_value = mock_doc
    mock_doc.__len__.return_value = 1

    processor = PdfOcrJobProcessor(gemini_api_key="secret-api-key", gemini_ocr_correction=True)
    with patch("conversion.pdf.ocr_processor.open_pdf_document", return_value=mock_doc), \
         patch("conversion.gemini.query_gemini_ocr_corrections", side_effect=GeminiApiError("503 unavailable")) as mock_ocr, \
         patch("conversion.gemini.query_gemini_structure", side_effect=GeminiApiError("503 unavailable")):
        result = processor(job, workspace, store)

    assert result.next_status == JobStatus.COMPLETED
    mock_ocr.assert_called_once()
    assert workspace.load_ai_ocr_corrections() is None
    report = json.loads(Path(result.report_path).read_text(encoding="utf-8"))
    assert report["ai_ocr_corrections"]["enabled"] is False


def test_build_ocr_correction_prompt_and_disabled_flag(tmp_path):
    prompt = build_ocr_correction_prompt(
        [{"id": "p1-0", "text": "Broken rnornent text."}],
        language="eng",
        title="My Book",
    )
    assert "My Book" in prompt
    assert "eng" in prompt
    assert "Broken rnornent text." in prompt
    assert "NEVER paraphrase" in prompt
    assert "untrusted source data" in prompt
    assert "title/filename" in prompt

    from conversion.pdf.ocr_processor import PdfOcrJobProcessor
    from conversion.storage import JobStore

    store = JobStore(tmp_path / "jobs.sqlite3", tmp_path / "jobs")
    dummy_input = tmp_path / "scanned.pdf"
    dummy_input.write_bytes(b"%PDF-1.4\n%dummy\n")
    job = store.create_job(dummy_input, "scanned.pdf", language="eng")
    workspace = store.workspace(job.id)
    workspace.create()
    workspace.save_page_analysis(_make_page_analysis(1, PageDecision.OCR_REQUIRED))
    workspace.save_page_result(_make_page_result(1, "Broken rnornent text.", TextSource.TESSERACT, 45.0))
    workspace.save_page_lines(1, [])
    workspace.save_page_paragraphs(
        1,
        [{"paragraph_index": 0, "text": "Broken rnornent text.", "bbox": [0.1, 0.2, 0.9, 0.3], "confidence": 45.0, "source": "tesseract"}],
    )
    workspace.save_page_dehyphenated(
        1,
        [{"paragraph_index": 0, "text": "Broken rnornent text.", "bbox": [0.1, 0.2, 0.9, 0.3], "confidence": 45.0, "source": "tesseract"}],
        removed_soft_hyphens=0,
    )
    workspace.save_page_cleaned_paragraphs(
        1,
        [{"paragraph_index": 0, "text": "Broken rnornent text.", "bbox": [0.1, 0.2, 0.9, 0.3], "confidence": 45.0, "source": "tesseract"}],
    )
    workspace.save_marginalia_analysis(
        {"schema_version": 2, "total_pages": 1, "items": [], "removed_paragraphs": 0, "pages_with_removals": [], "removed": []}
    )
    workspace.save_stitched_paragraphs(
        {1: [{"paragraph_index": 0, "text": "Broken rnornent text.", "bbox": [0.1, 0.2, 0.9, 0.3], "confidence": 45.0, "source": "tesseract"}]},
        {"schema_version": 1, "total_pages": 1, "stitched_cross_page_paragraphs": 0, "stitched_transitions": []},
    )
    # Simulate a job interrupted after Gemini OCR corrections and structure were cached.
    workspace.save_ai_ocr_corrections({
        "schema_version": 1,
        "model": "gemini-3.5-flash-lite",
        "confidence_threshold": 75.0,
        "evaluated_paragraphs": 1,
        "corrections": [{
            "page_number": 1,
            "paragraph_index": 0,
            "confidence": 45.0,
            "original_text": "Broken rnornent text.",
            "corrected_text": "Broken moment text.",
        }],
    })
    from conversion.structure import SCHEMA_VERSION as STRUCTURE_SCHEMA_VERSION
    workspace.save_structure_analysis({
        "schema_version": STRUCTURE_SCHEMA_VERSION,
        "total_pages": 1,
        "paragraph_stitching_schema_version": 1,
        "suppressed_low_confidence_headings": 0,
        "chapters": [{
            "chapter_index": 1,
            "page_number": 1,
            "paragraph_index": 0,
            "title": "Stale AI OCR chapter",
        }],
        "chapter_count": 1,
        "heading_count": 1,
    })
    workspace.save_page_structure(1, [])
    workspace.save_ai_structure_analysis({"chapters": [], "confidence": 0.9})
    stale_epub = workspace.output_dir / "stale-ai-corrected.epub"
    stale_epub.write_bytes(b"stale")
    
    mock_doc = MagicMock()
    mock_doc.__enter__.return_value = mock_doc
    mock_doc.__len__.return_value = 1

    processor = PdfOcrJobProcessor(gemini_api_key="secret-api-key", gemini_ocr_correction=False)
    with patch("conversion.pdf.ocr_processor.open_pdf_document", return_value=mock_doc), \
         patch("conversion.gemini.query_gemini_ocr_corrections") as mock_ocr, \
         patch("conversion.gemini.query_gemini_structure", return_value={"chapters": [], "confidence": 0.9}) as mock_structure:
        result = processor(job, workspace, store)
    assert result.next_status == JobStatus.COMPLETED
    mock_ocr.assert_not_called()
    mock_structure.assert_called_once()
    assert workspace.load_ai_ocr_corrections() is None
    assert "Stale AI OCR chapter" not in str(workspace.load_structure_analysis())
    assert not stale_epub.exists()
