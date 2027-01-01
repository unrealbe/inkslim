from __future__ import annotations

import ctypes
from pathlib import Path
from types import SimpleNamespace

import pytest
import pypdfium2 as pdfium
from PIL import Image
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from conversion.pdf.images import PageImage, PageImages, extract_page_images
from conversion.pdf.typography import (
    _effective_font_scale, _font_is_italic, extract_page_typography,
)
from conversion.storage import JobWorkspace


def _make_pdf_with_images(tmp_path: Path) -> Path:
    png_path, jpeg_path = tmp_path / "illustration.png", tmp_path / "photo.jpg"
    Image.new("RGB", (320, 240), "red").save(png_path)
    Image.new("RGB", (640, 480), "blue").save(jpeg_path, quality=90)
    pdf_path = tmp_path / "images.pdf"
    page = canvas.Canvas(str(pdf_path), pagesize=letter)
    page.drawImage(str(png_path), 72, 300, width=240, height=180)
    page.drawImage(str(jpeg_path), 350, 500, width=180, height=135)
    page.showPage()
    page.save()
    return pdf_path


def test_page_image_checkpoint_round_trip_and_safe_path():
    image = PageImage(2, 1, (0.1, 0.2, 0.8, 0.9), 320, 240,
                      "image/png", "images/000002-0001.png", 0.49)
    checkpoint = PageImages(2, (image,), ("IMAGE_NOTE",))
    assert PageImages.from_dict(checkpoint.to_dict()) == checkpoint
    with pytest.raises(ValueError, match="safe relative"):
        PageImage(1, 1, (0, 0, 1, 1), 10, 10, "image/png",
                  "images/../outside.png", 1)


def test_extract_page_images_preserves_png_jpeg_and_normalized_position(tmp_path):
    pdf_path = _make_pdf_with_images(tmp_path)
    workspace = JobWorkspace(tmp_path / "workspace")
    workspace.create()
    with pdfium.PdfDocument(str(pdf_path)) as document:
        page = document[0]
        try:
            result = extract_page_images(page, 1, workspace)
        finally:
            page.close()
    assert len(result.images) == 2
    assert result.detected_count == 2
    assert {image.media_type for image in result.images} == {"image/png", "image/jpeg"}
    assert not any(warning.startswith("IMAGE_EXTRACTION_FAILED") for warning in result.warnings)
    assert all(0 < image.coverage < 1 for image in result.images)
    # Verify the extractor produced real, decodable image assets, not merely
    # checkpoint entries or empty files.
    for extracted_image in result.images:
        asset = workspace.root / extracted_image.source_path
        assert asset.is_file()
        assert asset.stat().st_size > 0
        with Image.open(asset) as decoded:
            decoded.verify()
        with Image.open(asset) as decoded:
            assert decoded.size == (extracted_image.width, extracted_image.height)
            assert decoded.format.lower() in {"png", "jpeg"}
    assert result.images[0].bbox[0] == pytest.approx(72 / 612, abs=0.02)
    assert result.images[0].bbox[1] == pytest.approx((792 - 480) / 792, abs=0.02)


def test_extract_page_images_closes_non_context_manager_pdfium_bitmap(tmp_path):
    class FakeBitmap:
        def __init__(self):
            self.closed = False

        def to_pil(self):
            return Image.new("RGB", (24, 16), "purple")

        def close(self):
            self.closed = True

    class FakeImageObject:
        def __init__(self):
            self.bitmap = FakeBitmap()

        def get_px_size(self):
            return 24, 16

        def get_bounds(self):
            return 72, 300, 96, 316

        def extract(self, path, fb_format="png"):
            # Simulate a PDF image format that PDFium cannot export directly,
            # forcing the rendered-bitmap fallback.
            return None

        def get_bitmap(self, render=True):
            return self.bitmap

    class FakePage:
        def __init__(self, image):
            self.image = image

        def get_objects(self, filter=None, max_depth=15):
            return [self.image]

        def get_bbox(self):
            return 0, 0, 612, 792

    workspace = JobWorkspace(tmp_path / "workspace")
    workspace.create()
    image_object = FakeImageObject()

    result = extract_page_images(FakePage(image_object), 1, workspace)

    assert result.detected_count == 1
    assert len(result.images) == 1
    extracted = workspace.root / result.images[0].source_path
    assert extracted.is_file()
    with Image.open(extracted) as rendered:
        assert rendered.size == (24, 16)
        assert rendered.getpixel((0, 0)) == (128, 0, 128)
    assert image_object.bitmap.closed



def test_extract_page_typography_reads_bold_italic_heading_from_real_pdf(tmp_path):
    pdf_path = tmp_path / "typography.pdf"
    page = canvas.Canvas(str(pdf_path), pagesize=letter)
    # No colored or black background: typography alone must remain detectable.
    page.setFillColorRGB(0, 0, 0)
    page.setFont("Times-BoldItalic", 18)
    heading = "Why Lonny Can't Read and Doesn't Give a Flip"
    page.drawString(72, 668, heading)
    page.setFillColorRGB(0, 0, 0)
    page.setFont("Times-Roman", 10)
    page.drawString(72, 620, "The ordinary body text remains regular.")
    page.showPage()
    page.save()

    with pdfium.PdfDocument(str(pdf_path)) as document:
        pdf_page = document[0]
        try:
            records = extract_page_typography(pdf_page)
        finally:
            pdf_page.close()

    heading_record = next(item for item in records if item["font_size"] == pytest.approx(18))
    assert heading_record["font_size"] == pytest.approx(18)
    assert heading_record["bold"] is True
    assert heading_record["italic"] is True
    assert heading_record["bbox"][0] == pytest.approx(72 / 612, abs=0.02)
    body_record = next(item for item in records if item["font_size"] == pytest.approx(10))
    assert body_record["font_size"] == pytest.approx(10)
    assert body_record["bold"] is False
    assert body_record["italic"] is False



def test_extract_page_typography_accounts_for_pdf_text_scaling(tmp_path):
    pdf_path = tmp_path / "scaled-typography.pdf"
    page = canvas.Canvas(str(pdf_path), pagesize=letter)
    page.saveState()
    page.scale(1.8, 1.8)
    page.setFont("Times-Bold", 10)
    page.drawString(40, 300, "A Scaled Visual Heading")
    page.restoreState()
    page.showPage()
    page.save()

    with pdfium.PdfDocument(str(pdf_path)) as document:
        pdf_page = document[0]
        try:
            records = extract_page_typography(pdf_page)
        finally:
            pdf_page.close()

    heading = next(item for item in records if item["font_size"] == pytest.approx(18, abs=0.5))
    assert heading["font_size"] == pytest.approx(18, abs=0.5)



def test_extract_page_typography_transforms_nested_form_bounds(tmp_path):
    pdf_path = tmp_path / "nested-form-typography.pdf"
    page = canvas.Canvas(str(pdf_path), pagesize=letter)
    page.beginForm("heading-form", 0, 0, 200, 100)
    page.setFont("Times-Bold", 10)
    page.drawString(10, 20, "Nested Scaled Heading")
    page.endForm()
    page.saveState()
    page.translate(72, 500)
    page.scale(1.8, 1.8)
    page.doForm("heading-form")
    page.restoreState()
    page.showPage()
    page.save()

    with pdfium.PdfDocument(str(pdf_path)) as document:
        pdf_page = document[0]
        try:
            records = extract_page_typography(pdf_page)
        finally:
            pdf_page.close()

    heading = next(item for item in records if item["font_size"] == pytest.approx(18, abs=0.5))
    assert heading["font_size"] == pytest.approx(18, abs=0.5)
    # The child object's local x coordinate must include the enclosing
    # translated/scaled Form XObject transform.
    assert heading["bbox"][0] == pytest.approx(
        (72 + 10.16 * 1.8) / 612, abs=0.02
    )



@pytest.mark.parametrize(
    ("scale_x", "scale_y", "expected_size"),
    [(1.5, 1.0, 10.0), (1.0, 1.5, 15.0)],
    ids=["horizontal-only-scale", "vertical-scale"],
)
def test_extract_page_typography_uses_vertical_scale_only(
    tmp_path, scale_x, scale_y, expected_size,
):
    pdf_path = tmp_path / f"anisotropic-{scale_x}-{scale_y}.pdf"
    page = canvas.Canvas(str(pdf_path), pagesize=letter)
    page.saveState()
    page.scale(scale_x, scale_y)
    page.setFont("Times-Bold", 10)
    page.drawString(40, 300, "Anisotropically Scaled Heading")
    page.restoreState()
    page.showPage()
    page.save()

    with pdfium.PdfDocument(str(pdf_path)) as document:
        pdf_page = document[0]
        try:
            records = extract_page_typography(pdf_page)
        finally:
            pdf_page.close()

    heading = records[0]
    assert heading["font_size"] == pytest.approx(expected_size, abs=0.5)



@pytest.mark.parametrize("font_name", [
    "MinionPro-It", "AGaramondPro-It", "AGaramondPro-BoldIt",
    "SomeFont-SemiboldIt", "Times-Italic", "Example-Oblique",
])
def test_italic_font_name_recognizes_common_postscript_suffixes(font_name):
    assert _font_is_italic(font_name)


@pytest.mark.parametrize("font_name", [
    "MinionPro-Regular", "AGaramondPro", "Times-Roman", "Example-Bold",
])
def test_italic_font_name_rejects_regular_and_bold_faces(font_name):
    assert not _font_is_italic(font_name)


@pytest.mark.parametrize(
    ("flags", "italic_angle", "expected"),
    [(0x40, 0.0, True), (0, -12.0, True), (0, 0.0, False)],
)
def test_extract_page_typography_uses_pdfium_italic_metadata(
    flags, italic_angle, expected, monkeypatch,
):
    class FakeTextPage:
        def close(self):
            self.closed = True

    class FakeFont:
        def get_base_name(self):
            return "EmbeddedSubsetFont"

        def get_weight(self):
            return 400

    class FakeTextObject:
        def extract(self):
            return "A Visually Emphasized Heading"

        def get_bounds(self):
            return 72, 600, 300, 620

        def get_font_size(self):
            return 18

        def get_matrix(self):
            raise AttributeError("matrix unavailable")

        def get_font(self):
            return FakeFont()

    class FakePage:
        def get_bbox(self):
            return 0, 0, 612, 792

        def get_textpage(self):
            return FakeTextPage()

        def get_objects(self, filter=None, textpage=None):
            return [FakeTextObject()]

    def fake_get_flags(font):
        assert isinstance(font, FakeFont)
        return flags

    def fake_get_italic_angle(font, angle_out):
        assert isinstance(font, FakeFont)
        # ctypes.byref() exposes the original scalar as _obj; writing it
        # directly avoids relying on platform-specific CArgObject casting.
        angle_out._obj.value = int(italic_angle)
        return 1

    monkeypatch.setattr(pdfium.raw, "FPDFFont_GetFlags", fake_get_flags)
    monkeypatch.setattr(pdfium.raw, "FPDFFont_GetItalicAngle", fake_get_italic_angle)

    records = extract_page_typography(FakePage())

    assert len(records) == 1
    assert records[0]["italic"] is expected


def test_pdfium_raw_font_metadata_api_accepts_real_pdfium_font(tmp_path):
    pdf_path = tmp_path / "raw-font-metadata.pdf"
    page = canvas.Canvas(str(pdf_path), pagesize=letter)
    page.setFont("Times-Italic", 12)
    page.drawString(72, 668, "An Embedded Italic Font")
    page.showPage()
    page.save()

    with pdfium.PdfDocument(str(pdf_path)) as document:
        pdf_page = document[0]
        try:
            text_page = pdf_page.get_textpage()
            try:
                text_object = next(
                    obj for obj in pdf_page.get_objects(
                        filter=[pdfium.raw.FPDF_PAGEOBJ_TEXT],
                        textpage=text_page,
                    )
                    if obj.extract().strip()
                )
                font = text_object.get_font()
                flags = pdfium.raw.FPDFFont_GetFlags(font)
                angle = ctypes.c_int()
                angle_available = pdfium.raw.FPDFFont_GetItalicAngle(
                    font, ctypes.byref(angle)
                )
                assert angle_available
                italic_angle = angle.value
            finally:
                text_page.close()
        finally:
            pdf_page.close()

    assert isinstance(flags, int)
    # The API call must succeed and return an integer. PDFium can return
    # zero for Base-14 fonts even when the selected face is Times-Italic;
    # italic classification therefore also relies on font-name fallback.
    assert isinstance(italic_angle, int)


def test_effective_font_scale_excludes_shear_from_text_height():
    # A 45-degree shear adds a horizontal component to the vertical vector.
    # The perpendicular height remains 10 pt, not 14.14 pt.
    matrix = SimpleNamespace(a=1.0, b=0.0, c=1.0, d=1.0)
    assert _effective_font_scale(matrix) == pytest.approx(1.0)


def test_extract_page_typography_keeps_geometry_when_font_metadata_fails():
    class FakeTextPage:
        def close(self):
            self.closed = True

    class FakeTextObject:
        def extract(self):
            return "A Visually Emphasized Heading"

        def get_bounds(self):
            return 72, 600, 300, 620

        def get_font_size(self):
            return 18

        def get_matrix(self):
            raise AttributeError("matrix unavailable")

        def get_font(self):
            raise pdfium.PdfiumError("broken embedded font metadata")

    class FakePage:
        def get_bbox(self):
            return 0, 0, 612, 792

        def get_textpage(self):
            return FakeTextPage()

        def get_objects(self, filter=None, textpage=None):
            return [FakeTextObject()]

    records = extract_page_typography(FakePage())
    assert len(records) == 1
    assert records[0]["text_length"] == len("A Visually Emphasized Heading")
    assert records[0]["font_size"] == pytest.approx(18)
    assert records[0]["bold"] is False
    assert records[0]["italic"] is False
