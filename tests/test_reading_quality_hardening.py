from datetime import datetime, timezone
from pathlib import Path
import zipfile

from conversion.document import DocumentChapter, DocumentModel, DocumentParagraph
from conversion.epub import Block, Chapter, EpubMetadata, build_epub
from conversion.epub.validation import validate_epub
from conversion.pagination import detect_repeated_marginalia
from conversion.storage import JobWorkspace
from conversion.quality_report import _document_structure_diagnostics, _hyphenation_diagnostics


def _paragraph(index, text, bbox):
    return {"paragraph_index": index, "text": text, "bbox": list(bbox)}


def test_repeated_margin_text_requires_consistent_position():
    pages = {
        1: [_paragraph(0, "Example Header", (0.1, 0.03, 0.4, 0.07))],
        2: [_paragraph(0, "Example Header", (0.3, 0.03, 0.6, 0.07))],
        3: [_paragraph(0, "Example Header", (0.6, 0.03, 0.9, 0.07))],
    }
    analysis, cleaned = detect_repeated_marginalia(pages, total_pages=3)
    assert analysis["removed_paragraphs"] == 0
    assert all(len(cleaned[page]) == 1 for page in pages)


def test_repeated_margin_text_at_stable_position_is_removed():
    pages = {
        page: [_paragraph(0, "Example Header", (0.1, 0.03, 0.5, 0.07))]
        for page in range(1, 4)
    }
    analysis, cleaned = detect_repeated_marginalia(pages, total_pages=3)
    assert analysis["removed_paragraphs"] == 3
    assert all(cleaned[page] == [] for page in pages)


class _HyphenationWorkspace:
    def __init__(self, checkpoints):
        self.checkpoints = checkpoints

    def load_page_hyphenation_candidates(self, page):
        return self.checkpoints.get(page)


def test_hyphenation_diagnostics_are_aggregated_without_exposing_text():
    workspace = _HyphenationWorkspace({
        1: [{"fragment": "informa", "continuation": "tie", "suggested_join": "informatie"}],
        2: [],
        3: None,
    })
    result = _hyphenation_diagnostics(workspace, 3)
    assert result["status"] == "incomplete"
    assert result["candidate_count"] == 1
    assert result["pages_with_candidates"] == [1]
    assert result["missing_checkpoint_pages"] == [3]
    assert result["automatic_corrections"] == 0
    assert all(
        value not in str(result)
        for value in ("informa", "tie", "informatie")
    )


class _DocumentWorkspace:
    def __init__(self, model):
        self.model = model

    def load_document_model(self):
        return self.model


def test_reading_order_diagnostics_detect_paragraph_regression_within_page():
    model = DocumentModel(
        metadata=EpubMetadata(title="Order", language="en"),
        chapters=[DocumentChapter(title="Order", paragraphs=[
            DocumentParagraph("First", source_page=1, paragraph_index=2),
            DocumentParagraph("Second", source_page=1, paragraph_index=1),
        ])],
    )
    result = _document_structure_diagnostics(_DocumentWorkspace(model), 1)
    assert result["reading_order"]["status"] == "review"
    assert result["reading_order"]["out_of_order_paragraph_transitions"] == 1
    assert result["warnings"][0]["code"] == "SOURCE_PARAGRAPH_ORDER_REGRESSION"


def test_epub_navigation_must_link_to_every_spine_document(tmp_path: Path):
    source = build_epub(
        tmp_path / "source.epub",
        EpubMetadata(title="Navigation", language="en"),
        [
            Chapter("Chapter 1", [Block("p", "First chapter body.")]),
            Chapter("Chapter 2", [Block("p", "Second chapter body.")]),
        ],
        modified=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    broken = tmp_path / "missing-toc-link.epub"
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(broken, "w") as output:
        for info in original.infolist():
            data = original.read(info.filename)
            if info.filename == "OEBPS/nav.xhtml":
                text = data.decode("utf-8")
                text = text.replace(
                    '<li><a href="chapter_0002.xhtml">Chapter 2</a></li>', ""
                )
                data = text.encode("utf-8")
            output.writestr(info, data)
    errors = validate_epub(broken)
    assert errors and "does not link to every spine document" in errors[0]

def test_epub_navigation_order_must_match_spine_order(tmp_path: Path):
    source = build_epub(
        tmp_path / "source-order.epub",
        EpubMetadata(title="Navigation order", language="en"),
        [
            Chapter("Chapter 1", [Block("p", "First chapter body.")]),
            Chapter("Chapter 2", [Block("p", "Second chapter body.")]),
        ],
        modified=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    broken = tmp_path / "reversed-toc.epub"
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(broken, "w") as output:
        for info in original.infolist():
            data = original.read(info.filename)
            if info.filename == "OEBPS/nav.xhtml":
                text = data.decode("utf-8")
                first = '<li><a href="chapter_0001.xhtml">Chapter 1</a></li>'
                second = '<li><a href="chapter_0002.xhtml">Chapter 2</a></li>'
                text = text.replace(first + "\n      " + second, second + "\n      " + first)
                data = text.encode("utf-8")
            output.writestr(info, data)
    errors = validate_epub(broken)
    assert errors and "order does not match the EPUB spine order" in errors[0]


def test_epub_validation_selects_toc_not_landmarks_nav(tmp_path: Path):
    source = build_epub(
        tmp_path / "source-with-landmarks.epub",
        EpubMetadata(title="Navigation types", language="en"),
        [
            Chapter("Chapter 1", [Block("p", "First chapter body.")]),
            Chapter("Chapter 2", [Block("p", "Second chapter body.")]),
        ],
        modified=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    updated = tmp_path / "with-landmarks.epub"
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(updated, "w") as output:
        for info in original.infolist():
            data = original.read(info.filename)
            if info.filename == "OEBPS/nav.xhtml":
                text = data.decode("utf-8")
                toc = '<nav epub:type="toc"'
                landmarks = (
                    '<nav epub:type="landmarks"><h2>Landmarks</h2><ol>'
                    '<li><a href="chapter_0001.xhtml">Start</a></li>'
                    '</ol></nav>\\n  '
                )
                text = text.replace(toc, landmarks + toc, 1)
                data = text.encode("utf-8")
            output.writestr(info, data)
    assert validate_epub(updated) == ()


def test_page_order_regression_is_not_double_counted_as_paragraph_order():
    model = DocumentModel(
        metadata=EpubMetadata(title="Page order", language="en"),
        chapters=[DocumentChapter(title="Page order", paragraphs=[
            DocumentParagraph("Later source page", source_page=2, paragraph_index=1),
            DocumentParagraph("Earlier source page", source_page=1, paragraph_index=1),
        ])],
    )
    result = _document_structure_diagnostics(_DocumentWorkspace(model), 2)
    assert result["reading_order"]["out_of_order_transitions"] == 1
    assert result["reading_order"]["out_of_order_paragraph_transitions"] == 0


def test_repeated_margin_text_requires_consistent_vertical_position():
    pages = {
        1: [_paragraph(0, "Example Header", (0.1, 0.03, 0.5, 0.07))],
        2: [_paragraph(0, "Example Header", (0.1, 0.06, 0.5, 0.10))],
        3: [_paragraph(0, "Example Header", (0.1, 0.09, 0.5, 0.13))],
    }
    analysis, cleaned = detect_repeated_marginalia(pages, total_pages=3)
    assert analysis["removed_paragraphs"] == 0
    assert all(len(cleaned[page]) == 1 for page in pages)


def test_page_furniture_rebuild_invalidates_gemini_ocr_corrections(tmp_path: Path):
    workspace = JobWorkspace(tmp_path / "job")
    workspace.create()
    workspace.save_ai_ocr_corrections({"schema_version": 1, "corrections": [
        {"paragraph_index": 1, "corrected_text": "old paragraph"}
    ]})
    workspace.save_page_cleaned_paragraphs(1, [{"paragraph_index": 1, "text": "old paragraph"}])
    workspace.save_stitched_paragraphs(
        {1: [{"paragraph_index": 1, "text": "old paragraph"}]},
        {"schema_version": 1, "total_pages": 1},
    )

    workspace.invalidate_page_furniture_derived_outputs()

    assert workspace.load_ai_ocr_corrections() is None
    assert workspace.load_page_cleaned_paragraphs(1) is None
    assert workspace.load_stitched_paragraphs(1) is None
