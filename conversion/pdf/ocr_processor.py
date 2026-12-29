"""Worker processor for the PDF OCR phase and phase dispatch."""

from __future__ import annotations

import logging
import math
import os
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium

from ..gemini import DEFAULT_GEMINI_MODEL

from ..models import Job, JobStatus
from ..language import ocr_languages_for_selection
from ..ocr import OcrEngine, OcrError, TesseractOcrEngine
from ..storage import JobStore, JobWorkspace
from ..worker import JobCancelled, JobExecutionResult, JobProcessingError
from ..quality_report import build_quality_report
from ..lines import ReconstructedLine, reconstruct_lines
from ..paragraphs import reconstruct_paragraphs
from ..dehyphenation import dehyphenate_paragraphs
from ..hyphenation import detect_visible_hyphenation_candidates
from ..pagination import (
    SCHEMA_VERSION as MARGINALIA_SCHEMA_VERSION,
    detect_repeated_marginalia,
)
from ..stitching import stitch_page_paragraphs
from ..structure import (
    SCHEMA_VERSION as STRUCTURE_SCHEMA_VERSION,
    detect_document_structure,
)
from ..epub.generator import generate_job_epub
from .analyzer import PdfAnalysisError, open_pdf_document
from .models import PageDecision
from .renderer import PDFRenderLimits, RenderPlanError, render_pdf_page
from .typography import extract_page_typography

logger = logging.getLogger(__name__)


def _ocr_cache_matches_threshold(cache: dict, current_threshold: float) -> bool:
    cached_threshold = cache.get("confidence_threshold")
    if (
        not isinstance(cached_threshold, (int, float))
        or isinstance(cached_threshold, bool)
    ):
        return False
    try:
        cached_value = float(cached_threshold)
        current_value = float(current_threshold)
    except (TypeError, ValueError, OverflowError):
        return False
    return (
        math.isfinite(cached_value)
        and math.isfinite(current_value)
        and math.isclose(
            cached_value,
            current_value,
            rel_tol=0.0,
            abs_tol=1e-9,
        )
    )


def _extract_document_typography(
    document, total_pages: int, store, job_id: str,
    *, stitched_pages: dict[int, list[dict[str, Any]]] | None = None,
):
    """Extract typography only where native paragraphs can use it.

    OCR-only and empty pages cannot match PDF text-object typography. Skipping
    them avoids expensive per-object extraction for scanned pages.
    """
    typography_by_page = {}
    for page_index in range(total_pages):
        page_number = page_index + 1
        if store.is_cancel_requested(job_id):
            raise JobCancelled(
                f"Cancellation requested before typography page {page_number}"
            )
        page_paragraphs = (stitched_pages or {}).get(page_number, [])
        sources = [
            paragraph.get("source")
            for paragraph in page_paragraphs
            if isinstance(paragraph, dict)
        ]
        if not page_paragraphs or (
            sources and all(source is not None and source != "native" for source in sources)
        ):
            typography_by_page[page_number] = []
            continue
        page = None
        try:
            # Page acquisition can fail for a damaged page even when its
            # persisted text checkpoints are still usable. Typography is
            # optional, so acquisition and extraction share the same fallback.
            page = document[page_index]
            typography_by_page[page_number] = extract_page_typography(page)
        except Exception as exc:
            # Typography is an enhancement only. A malformed text object or
            # page-open failure must not prevent an otherwise valid conversion.
            logger.warning(
                "Could not extract PDF typography for page %s of job %s: %s",
                page_number, job_id, exc,
            )
            typography_by_page[page_number] = []
        finally:
            if page is not None:
                page.close()
    return typography_by_page


class PdfOcrJobProcessor:
    """OCR only pages explicitly classified OCR_REQUIRED; persist each result."""

    def __init__(
        self,
        render_limits=None,
        *,
        engine: OcrEngine | None = None,
        timeout_seconds: int = 120,
        gemini_api_key: str | None = None,
        gemini_model: str = DEFAULT_GEMINI_MODEL,
        gemini_timeout_seconds: int = 30,
        gemini_ocr_correction: bool = False,
        gemini_ocr_confidence_threshold: float = 75.0,
    ):
        self.render_limits = render_limits or PDFRenderLimits()
        self.engine = engine or TesseractOcrEngine(timeout_seconds=timeout_seconds)
        self.gemini_api_key = (
            gemini_api_key
            if gemini_api_key is not None
            else os.environ.get("GEMINI_API_KEY", "").strip() or None
        )
        self.gemini_model = gemini_model
        self.gemini_timeout_seconds = gemini_timeout_seconds
        self.gemini_ocr_correction = gemini_ocr_correction
        self.gemini_ocr_confidence_threshold = gemini_ocr_confidence_threshold

    def __call__(self, job: Job, workspace: JobWorkspace, store: JobStore) -> JobExecutionResult:
        try:
            document = open_pdf_document(Path(job.input_path))
            with document:
                total_pages = len(document)
                if total_pages < 1:
                    raise PdfAnalysisError("EMPTY_PDF", "The PDF does not contain any pages")
                runtime_checked = False
                for page_index in range(total_pages):
                    page_number = page_index + 1
                    if store.is_cancel_requested(job.id):
                        raise JobCancelled(f"Cancellation requested before OCR page {page_number}")
                    analysis = workspace.load_page_analysis(page_number)
                    if analysis is None:
                        raise JobProcessingError(
                            "ANALYSIS_CHECKPOINT_MISSING",
                            "PDF analysis data is missing; the job must be analyzed again.",
                        )
                    if analysis.decision is not PageDecision.OCR_REQUIRED:
                        continue
                    existing_result = workspace.load_page_result(page_number)
                    if existing_result is not None:
                        if workspace.load_page_lines(page_number) is None:
                            workspace.save_page_lines(
                                page_number,
                                [line.to_dict() for line in reconstruct_lines(existing_result)],
                            )
                        continue
                    if analysis.render_dpi is None:
                        raise JobProcessingError(
                            "OCR_RENDER_UNAVAILABLE",
                            f"Page {page_number} cannot be rendered within the configured safety limits.",
                        )

                    page = document[page_index]
                    try:
                        destination = workspace.rendered_page_path(page_number)
                        page_limits = PDFRenderLimits(
                            dpi=analysis.render_dpi,
                            minimum_dpi=analysis.render_dpi,
                            max_pixels=self.render_limits.max_pixels,
                            max_dimension=self.render_limits.max_dimension,
                        )
                        render_pdf_page(page, destination, limits=page_limits)
                    except RenderPlanError as exc:
                        raise JobProcessingError(
                            "OCR_RENDER_FAILED",
                            f"Page {page_number} could not be rendered safely for text recognition.",
                        ) from exc
                    finally:
                        page.close()

                    try:
                        languages = ocr_languages_for_selection(job.language)
                        if not runtime_checked:
                            # Missing Tesseract or language data fails the job once, before
                            # any page, instead of failing every page with the same message.
                            check_runtime = getattr(self.engine, "check_runtime", None)
                            if callable(check_runtime):
                                check_runtime(languages)
                            runtime_checked = True
                        result = self.engine.recognize(
                            destination, languages, page_number=page_number
                        )
                    except OcrError as exc:
                        raise JobProcessingError(exc.code, exc.public_message) from exc

                    workspace.save_page_result(result)
                    workspace.save_page_lines(
                        page_number,
                        [line.to_dict() for line in reconstruct_lines(result)],
                    )
                    store.update_progress(
                        job.id,
                        status=JobStatus.OCR,
                        current_page=page_number,
                        total_pages=total_pages,
                        message=f"OCR processed page {page_number} of {total_pages}",
                    )
                # Paragraphs are the first shared post-processing representation for
                # native and OCR text. EMPTY pages receive an explicit empty checkpoint.
                for page_number in range(1, total_pages + 1):
                    if store.is_cancel_requested(job.id):
                        raise JobCancelled(
                            f"Cancellation requested before paragraph page {page_number}"
                        )
                    analysis = workspace.load_page_analysis(page_number)
                    if analysis is None:
                        raise JobProcessingError(
                            "ANALYSIS_CHECKPOINT_MISSING",
                            "PDF analysis data is missing; the job must be analyzed again.",
                        )
                    if analysis.decision.value == "empty":
                        lines = []
                    else:
                        raw_lines = workspace.load_page_lines(page_number)
                        if raw_lines is None:
                            page_result = workspace.load_page_result(page_number)
                            if page_result is None:
                                raise JobProcessingError(
                                    "TEXT_CHECKPOINT_MISSING",
                                    f"Text data for page {page_number} is missing.",
                                )
                            reconstructed = reconstruct_lines(page_result)
                            workspace.save_page_lines(
                                page_number,
                                [line.to_dict() for line in reconstructed],
                            )
                            raw_lines = [line.to_dict() for line in reconstructed]
                        try:
                            lines = [ReconstructedLine(
                                line_index=int(item["line_index"]),
                                text=str(item["text"]),
                                bbox=tuple(item["bbox"]),
                                confidence=item.get("confidence"),
                                source=str(item["source"]),
                                source_line_number=item.get("source_line_number"),
                                source_paragraph_number=item.get("source_paragraph_number"),
                            ) for item in raw_lines]
                        except (KeyError, TypeError, ValueError) as exc:
                            raise JobProcessingError(
                                "LINE_CHECKPOINT_INVALID",
                                f"Text line data for page {page_number} is invalid.",
                            ) from exc
                    paragraphs = reconstruct_paragraphs(lines)
                    raw_paragraphs = [paragraph.to_dict() for paragraph in paragraphs]
                    workspace.save_page_paragraphs(page_number, raw_paragraphs)

                    # Visible hyphens at line endings are ambiguous. Record
                    # candidates for later language-aware review; never alter
                    # the paragraph text automatically at this stage.
                    if workspace.load_page_hyphenation_candidates(page_number) is None:
                        candidates = detect_visible_hyphenation_candidates(lines)
                        workspace.save_page_hyphenation_candidates(
                            page_number, candidates
                        )

                    # Keep the original paragraph checkpoint immutable. The
                    # dehyphenated representation is a separate resumable stage.
                    if workspace.load_page_dehyphenated(page_number) is None:
                        processed, removed_soft_hyphens = dehyphenate_paragraphs(
                            raw_paragraphs
                        )
                        workspace.save_page_dehyphenated(
                            page_number,
                            processed,
                            removed_soft_hyphens=removed_soft_hyphens,
                        )
                    store.update_progress(
                        job.id,
                        status=JobStatus.OCR,
                        current_page=page_number,
                        total_pages=total_pages,
                        message=f"Reconstructed paragraphs on page {page_number} of {total_pages}",
                    )
                if store.is_cancel_requested(job.id):
                    raise JobCancelled("Cancellation requested after paragraph reconstruction")

                # Page furniture is a document-level signal; analyze only after
                # all per-page dehyphenated paragraph checkpoints are durable.
                marginalia = workspace.load_marginalia_analysis()
                rebuild_marginalia = (
                    marginalia is None
                    or marginalia.get("total_pages") != total_pages
                    or marginalia.get("schema_version") != MARGINALIA_SCHEMA_VERSION
                )
                if rebuild_marginalia:
                    workspace.invalidate_page_furniture_derived_outputs()
                    pages = {}
                    for page_number in range(1, total_pages + 1):
                        checkpoint = workspace.load_page_dehyphenated(page_number)
                        if checkpoint is None:
                            raise JobProcessingError(
                                "DEHYPHENATION_CHECKPOINT_MISSING",
                                f"Processed text for page {page_number} is missing.",
                            )
                        pages[page_number] = checkpoint[0]
                    marginalia, cleaned_pages = detect_repeated_marginalia(
                        pages, total_pages=total_pages
                    )
                    workspace.save_marginalia_analysis(marginalia)
                else:
                    cleaned_pages = {}

                removed_indexes = {
                    (item["page_number"], item["paragraph_index"])
                    for item in marginalia.get("removed", [])
                }
                for page_number in range(1, total_pages + 1):
                    if store.is_cancel_requested(job.id):
                        raise JobCancelled(
                            f"Cancellation requested before page cleanup {page_number}"
                        )
                    if workspace.load_page_cleaned_paragraphs(page_number) is not None:
                        continue
                    if page_number in cleaned_pages:
                        paragraphs = cleaned_pages[page_number]
                    else:
                        checkpoint = workspace.load_page_dehyphenated(page_number)
                        if checkpoint is None:
                            raise JobProcessingError(
                                "DEHYPHENATION_CHECKPOINT_MISSING",
                                f"Processed text for page {page_number} is missing.",
                            )
                        paragraphs = [
                            paragraph for index, paragraph in enumerate(checkpoint[0])
                            if (page_number, index) not in removed_indexes
                        ]
                    workspace.save_page_cleaned_paragraphs(page_number, paragraphs)
                if store.is_cancel_requested(job.id):
                    raise JobCancelled("Cancellation requested after page furniture cleanup")

                # Stitching is a separate document-level representation. Original
                # per-page cleaned checkpoints remain immutable and resumable.
                stitched_checkpoint = workspace.load_stitched_paragraphs(total_pages)
                if stitched_checkpoint is None:
                    cleaned_pages_for_stitching = {}
                    page_context = {}
                    for page_number in range(1, total_pages + 1):
                        paragraphs = workspace.load_page_cleaned_paragraphs(page_number)
                        analysis = workspace.load_page_analysis(page_number)
                        if paragraphs is None or analysis is None:
                            raise JobProcessingError(
                                "CLEANED_TEXT_CHECKPOINT_MISSING",
                                f"Cleaned text or page analysis for page {page_number} is missing.",
                            )
                        cleaned_pages_for_stitching[page_number] = paragraphs
                        page_context[page_number] = {
                            "decision": analysis.decision.value,
                            "image_count": analysis.image_count,
                        }
                    stitched_pages, stitching_analysis = stitch_page_paragraphs(
                        cleaned_pages_for_stitching, page_context, total_pages=total_pages
                    )
                    workspace.save_stitched_paragraphs(stitched_pages, stitching_analysis)
                else:
                    stitched_pages, _stitching_analysis = stitched_checkpoint

                if store.is_cancel_requested(job.id):
                    raise JobCancelled("Cancellation requested after paragraph stitching")

                cache_exists = workspace.ai_ocr_corrections_path.exists()
                cached_ocr_ai = (
                    workspace.load_ai_ocr_corrections()
                    if self.gemini_ocr_correction else None
                )
                if cache_exists and (
                    not self.gemini_ocr_correction
                    or cached_ocr_ai is None
                    or not _ocr_cache_matches_threshold(
                        cached_ocr_ai, self.gemini_ocr_confidence_threshold
                    )
                ):
                    logger.info(
                        "Invalidating cached Gemini OCR outputs for job %s because OCR cleanup "
                        "is disabled or its confidence threshold changed",
                        job.id,
                    )
                    workspace.invalidate_ai_ocr_derived_outputs()
                    cached_ocr_ai = None

                if cached_ocr_ai is None and self.gemini_api_key and self.gemini_ocr_correction:
                    try:
                        from ..gemini import query_gemini_ocr_corrections

                        cached_ocr_ai = query_gemini_ocr_corrections(
                            stitched_pages,
                            total_pages=total_pages,
                            api_key=self.gemini_api_key,
                            model=self.gemini_model,
                            timeout_seconds=self.gemini_timeout_seconds,
                            confidence_threshold=self.gemini_ocr_confidence_threshold,
                            language=job.language,
                            title=getattr(job, "title", None) or job.input_name,
                        )
                        # A successful first-time AI pass can follow an earlier local-only
                        # attempt. Invalidate its structure and EPUB outputs before saving the
                        # new cache, otherwise the EPUB generator may reuse the local-only file.
                        workspace.invalidate_ai_ocr_derived_outputs()
                        workspace.save_ai_ocr_corrections(cached_ocr_ai)
                    except Exception as exc:
                        logger.warning(
                            "Gemini OCR text correction failed for job %s, "
                            "using original OCR text: %s",
                            job.id,
                            exc,
                        )
                        cached_ocr_ai = None

                if cached_ocr_ai is not None:
                    try:
                        from ..gemini import apply_gemini_ocr_corrections

                        stitched_pages, _ocr_ai_summary = apply_gemini_ocr_corrections(
                            stitched_pages,
                            cached_ocr_ai,
                            total_pages=total_pages,
                            model_name=self.gemini_model,
                            confidence_threshold=self.gemini_ocr_confidence_threshold,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Gemini OCR text correction could not be applied for job %s, "
                            "using original OCR text: %s",
                            job.id,
                            exc,
                        )

                # Structure detection consumes stitched text so paragraph indices
                # and chapter annotations match the EPUB representation.
                structure = workspace.load_structure_analysis()
                has_all_page_structures = all(
                    workspace.load_page_structure(page_number) is not None
                    for page_number in range(1, total_pages + 1)
                )
                rebuild_structure = (
                    structure is None
                    or structure.get("total_pages") != total_pages
                    or structure.get("schema_version") != STRUCTURE_SCHEMA_VERSION
                    or structure.get("paragraph_stitching_schema_version") != 1
                    # Older checkpoints predate current heading rules.
                    or "suppressed_low_confidence_headings" not in structure
                    or not has_all_page_structures
                )
                if rebuild_structure:
                    # Gemini structure suggestions are derived from the structure
                    # and annotations. Never reuse them when either is rebuilt.
                    workspace.invalidate_structure_derived_outputs()
                    typography_by_page = _extract_document_typography(
                        document, total_pages, store, job.id,
                        stitched_pages=stitched_pages,
                    )
                    structure, page_annotations = detect_document_structure(
                        stitched_pages, total_pages=total_pages,
                        typography_by_page=typography_by_page,
                    )
                    if self.gemini_api_key:
                        cached_ai = workspace.load_ai_structure_analysis()
                        if cached_ai is None:
                            try:
                                from ..gemini import query_gemini_structure

                                cached_ai = query_gemini_structure(
                                    stitched_pages,
                                    structure,
                                    page_annotations,
                                    total_pages=total_pages,
                                    api_key=self.gemini_api_key,
                                    model=self.gemini_model,
                                    timeout_seconds=self.gemini_timeout_seconds,
                                    title=getattr(job, "title", None) or job.input_name,
                                )
                                if cached_ai:
                                    workspace.save_ai_structure_analysis(cached_ai)
                            except Exception as exc:
                                logger.warning(
                                    "Gemini structure refinement failed for job %s, "
                                    "falling back to heuristic structure: %s",
                                    job.id,
                                    exc,
                                )
                                cached_ai = None

                        if cached_ai:
                            from ..gemini import apply_gemini_structure_refinement

                            try:
                                structure, page_annotations = apply_gemini_structure_refinement(
                                    stitched_pages,
                                    structure,
                                    page_annotations,
                                    cached_ai,
                                    total_pages=total_pages,
                                    model_name=self.gemini_model,
                                )
                            except Exception as exc:
                                logger.warning(
                                    "Gemini structure refinement could not be applied for job %s, "
                                    "falling back to heuristic structure: %s",
                                    job.id,
                                    exc,
                                )
                else:
                    page_annotations = {}
                for page_number in range(1, total_pages + 1):
                    if store.is_cancel_requested(job.id):
                        raise JobCancelled(
                            f"Cancellation requested before structure page {page_number}"
                        )
                    if not rebuild_structure and workspace.load_page_structure(page_number) is not None:
                        continue
                    annotations = page_annotations.get(page_number, [])
                    workspace.save_page_structure(page_number, annotations)
                if rebuild_structure:
                    structure["paragraph_stitching_schema_version"] = 1
                    workspace.save_structure_analysis(structure)
                if store.is_cancel_requested(job.id):
                    raise JobCancelled("Cancellation requested after document structure detection")
            output_path = generate_job_epub(
                job,
                workspace,
                total_pages=total_pages,
                store=store,
                gemini_ocr_confidence_threshold=self.gemini_ocr_confidence_threshold,
            )
            report_path = build_quality_report(
                job,
                workspace,
                total_pages=total_pages,
                output_path=output_path,
                gemini_ocr_confidence_threshold=self.gemini_ocr_confidence_threshold,
            )
            return JobExecutionResult(
                output_path=output_path,
                report_path=report_path,
                next_status=JobStatus.COMPLETED,
            )
        except (JobCancelled, JobProcessingError):
            raise
        except PdfAnalysisError as exc:
            raise JobProcessingError(exc.code, exc.public_message) from exc
        except pdfium.PdfiumError as exc:
            logger.exception("PDFium failed during OCR for conversion job %s", job.id)
            raise JobProcessingError(
                "OCR_RENDER_FAILED",
                "A PDF page could not be rendered safely for text recognition.",
            ) from exc
        except OSError as exc:
            logger.exception("Storage failure during OCR for conversion job %s", job.id)
            raise JobProcessingError(
                "STORAGE_ERROR", "Inkslim could not save the OCR results."
            ) from exc
        except Exception as exc:
            logger.exception("Unexpected OCR failure for conversion job %s", job.id)
            raise JobProcessingError(
                "OCR_FAILED", "Text recognition failed. Check the worker logs for details."
            ) from exc


class PdfConversionJobProcessor:
    """Dispatch a claimed job to its current PDF pipeline phase."""

    def __init__(
        self,
        render_limits=None,
        *,
        engine: OcrEngine | None = None,
        timeout_seconds: int = 120,
        native_text_sample_interval: int = 10,
        gemini_api_key: str | None = None,
        gemini_model: str = DEFAULT_GEMINI_MODEL,
        gemini_timeout_seconds: int = 30,
        gemini_ocr_correction: bool = False,
        gemini_ocr_confidence_threshold: float = 75.0,
    ):
        from .processor import PdfAnalysisJobProcessor

        self.analysis = PdfAnalysisJobProcessor(
            render_limits=render_limits,
            engine=engine,
            sample_interval=native_text_sample_interval,
            timeout_seconds=timeout_seconds,
        )
        self.ocr = PdfOcrJobProcessor(
            render_limits=render_limits,
            engine=engine,
            timeout_seconds=timeout_seconds,
            gemini_api_key=gemini_api_key,
            gemini_model=gemini_model,
            gemini_timeout_seconds=gemini_timeout_seconds,
            gemini_ocr_correction=gemini_ocr_correction,
            gemini_ocr_confidence_threshold=gemini_ocr_confidence_threshold,
        )

    def __call__(self, job: Job, workspace: JobWorkspace, store: JobStore) -> JobExecutionResult:
        if job.status is JobStatus.ANALYZING:
            return self.analysis(job, workspace, store)
        if job.status is JobStatus.OCR:
            return self.ocr(job, workspace, store)
        raise JobProcessingError(
            "UNSUPPORTED_JOB_PHASE",
            "The conversion job is in an unsupported processing phase.",
        )
