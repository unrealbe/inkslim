from __future__ import annotations

import zipfile
from pathlib import Path

from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from conversion.models import JobStatus
from conversion.pdf.ocr_processor import PdfConversionJobProcessor
from conversion.storage import JobStore
from conversion.worker import ConversionWorker


def _make_synthetic_reading_quality_pdf(path: Path) -> Path:
    """Create a redistributable three-page fixture with known reading features."""
    image_path = path.with_suffix(".png")
    Image.new("RGB", (160, 110), (225, 145, 65)).save(image_path, format="PNG")

    pdf = canvas.Canvas(str(path), pagesize=(612, 792))
    pdf.setTitle("Synthetic Reading Quality Regression")
    pdf.setAuthor("Inkslim test suite")

    for page_number in range(1, 4):
        pdf.setFont("Helvetica", 9)
        pdf.drawString(72, 760, "INKSLIM SYNTHETIC REGRESSION")
        pdf.setFont("Helvetica", 11)

        if page_number == 2:
            lines = [
                "De informatieverwerking wordt op deze pagina gecontro-",
                "leerd zonder automatische tekstcorrectie.",
                "De oorspronkelijke zichtbare woordafbreking blijft behouden.",
                "Deze regels vormen samen een doorlopende tekstpassage.",
            ]
        else:
            lines = [
                "This synthetic page contains enough readable native text",
                "to exercise the PDF to EPUB conversion pipeline reliably.",
                "Paragraphs retain their source order and readable content.",
                "The fixture contains no third party or copyrighted material.",
            ]

        for line_number, line in enumerate(lines):
            pdf.drawString(72, 700 - line_number * 18, line)

        if page_number == 2:
            pdf.drawImage(
                ImageReader(str(image_path)),
                250,
                500,
                width=112,
                height=77,
                preserveAspectRatio=True,
                mask="auto",
            )
            pdf.drawString(
                72, 420, "This paragraph follows the source-page illustration."
            )

        pdf.setFont("Helvetica", 9)
        pdf.drawCentredString(306, 24, str(page_number))
        pdf.showPage()

    pdf.save()
    return path


def test_native_pdf_to_epub_preserves_text_images_and_reports_page_furniture(
    tmp_path: Path,
):
    source = _make_synthetic_reading_quality_pdf(tmp_path / "synthetic-book.pdf")
    store = JobStore(tmp_path / "jobs.sqlite3", tmp_path / "jobs")
    job = store.create_job(source, source.name, language="eng")
    processor = PdfConversionJobProcessor(native_text_sample_interval=0)
    worker = ConversionWorker(store, processor, worker_id="synthetic-regression")

    assert worker.run_once()
    assert store.get_job(job.id).status is JobStatus.READY_FOR_OCR
    assert worker.run_once()

    completed = store.get_job(job.id)
    assert completed.status is JobStatus.COMPLETED
    assert completed.output_path is not None

    workspace = store.workspace(job.id)
    marginalia = workspace.load_marginalia_analysis()
    assert marginalia is not None
    assert marginalia["total_pages"] == 3
    assert marginalia["removed_paragraphs"] >= 6
    assert {item["kind"] for item in marginalia["items"]} >= {
        "header",
        "page_number",
    }

    # The PDF image extraction checkpoint and the final EPUB must both contain
    # the illustration from its original source page.
    page_images = workspace.load_page_images(2)
    assert page_images is not None and len(page_images.images) == 1

    with zipfile.ZipFile(completed.output_path) as archive:
        chapter_paths = sorted(
            name
            for name in archive.namelist()
            if name.startswith("OEBPS/chapter_") and name.endswith(".xhtml")
        )
        assert chapter_paths
        chapter_text = "\n".join(
            archive.read(name).decode("utf-8") for name in chapter_paths
        )
        assert "INKSLIM SYNTHETIC REGRESSION" not in chapter_text
        assert "gecontro-" in chapter_text
        assert "leerd zonder automatische tekstcorrectie." in chapter_text
        assert "De oorspronkelijke zichtbare woordafbreking blijft behouden." in chapter_text
        assert 'class="pdf-illustration"' in chapter_text
        assert "Source PDF page 2" in chapter_text
        assert "This paragraph follows the source-page illustration." in chapter_text
        assert any(
            name.startswith("OEBPS/images/") and name.lower().endswith(".png")
            for name in archive.namelist()
        )
