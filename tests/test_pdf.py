import io
import sys
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium
import pytest
from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app  # noqa: E402


@pytest.fixture()
def client():
    app.AUTH_USER = app.AUTH_PASS = ""
    return app.app.test_client()


def make_test_pdf(path):
    image = Image.effect_noise((2400, 2400), 80).convert("RGB")
    image_buffer = io.BytesIO()
    image.save(image_buffer, format="JPEG", quality=96)
    image_buffer.seek(0)
    image.close()

    pdf = canvas.Canvas(str(path), pagesize=(612, 792))
    pdf.setTitle("Inkslim PDF test")
    pdf.drawString(72, 740, "This text should remain searchable in Optimize PDF mode.")
    pdf.drawImage(ImageReader(image_buffer), 40, 100, width=530, height=530)
    pdf.showPage()
    pdf.drawString(72, 740, "Second page")
    pdf.showPage()
    pdf.save()
    return path.read_bytes()


def post_pdf(client, content, filename="sample.pdf", **form):
    data = {"file": (io.BytesIO(content), filename), **form}
    return client.post("/shrink", data=data, content_type="multipart/form-data")


def test_pdf_optimize_keeps_selectable_text(client, tmp_path):
    original = make_test_pdf(tmp_path / "source.pdf")
    response = post_pdf(
        client,
        original,
        "Sample Document.pdf",
        pdf_mode="optimize",
        pdf_dpi="72",
        quality="60",
        min_kb="1",
        gray="1",
    )
    assert response.status_code == 200, response.get_json(silent=True)
    assert response.mimetype == "application/pdf"
    assert "Sample Document-small.pdf" in response.headers["Content-Disposition"]

    output_path = tmp_path / "optimized.pdf"
    output_path.write_bytes(response.data)
    pdf = pdfium.PdfDocument(str(output_path))
    try:
        assert len(pdf) == 2
        page = pdf[0]
        text_page = page.get_textpage()
        try:
            assert "searchable" in text_page.get_text_range()
        finally:
            text_page.close()
            page.close()
    finally:
        pdf.close()


def test_optimize_skips_reference_scan_when_pdf_has_no_soft_masks(tmp_path, monkeypatch):
    source = tmp_path / "source.pdf"
    destination = tmp_path / "optimized.pdf"
    make_test_pdf(source)

    def unexpected_reference_scan(_pdf, _target_objgens):
        raise AssertionError("reference scan should be skipped when there are no soft masks")

    monkeypatch.setattr(app, "_count_pdf_object_references", unexpected_reference_scan)
    app.optimize_pdf(
        source, destination, dpi=72, quality=65, min_kb=1, grayscale=False
    )
    assert destination.is_file()


def test_pdf_ereader_mode_rasterizes_pages(client, tmp_path):
    original = make_test_pdf(tmp_path / "source.pdf")
    response = post_pdf(
        client,
        original,
        "Sample Document.pdf",
        pdf_mode="ereader",
        width="768",
        height="1024",
        quality="70",
        gray="1",
    )
    assert response.status_code == 200, response.get_json(silent=True)

    output_path = tmp_path / "ereader.pdf"
    output_path.write_bytes(response.data)
    with pikepdf.open(output_path) as pdf:
        assert len(pdf.pages) == 2
        for page in pdf.pages:
            text = page.Resources.get("/XObject", {})
            assert any(
                obj.get("/Subtype") == pikepdf.Name("/Image")
                for obj in text.values()
            )

    rendered = pdfium.PdfDocument(str(output_path))
    try:
        page = rendered[0]
        text_page = page.get_textpage()
        try:
            assert text_page.get_text_range().strip() == ""
        finally:
            text_page.close()
            page.close()
    finally:
        rendered.close()


def test_rejects_invalid_pdf(client):
    response = post_pdf(client, b"not a PDF", "invalid.pdf")
    assert response.status_code == 422
    assert "valid PDF" in response.get_json()["error"]


# ---------------------------------------------------------------------------
# Regression tests for behaviour that the first tests did not check:
# images must really shrink, colours must survive, and results must never grow.
# ---------------------------------------------------------------------------

import numpy as np  # noqa: E402  (installed with pytest extras, see requirements-dev.txt)


def noisy_image(size, mode="RGB"):
    base = Image.effect_noise(size, 70).convert("RGB")
    return base if mode == "RGB" else base.convert(mode)


def jpeg_bytes(image, quality):
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


def pdf_with_image(path, image_data, pages=2, pagesize=(595, 842)):
    pdf = canvas.Canvas(str(path), pagesize=pagesize)
    for _ in range(pages):
        pdf.drawImage(ImageReader(io.BytesIO(image_data)), 0, 0, width=pagesize[0], height=pagesize[1])
        pdf.showPage()
    pdf.save()
    return path.read_bytes()


def first_image(pdf_bytes):
    """Return (width, height, filter) of the first image. Read while the PDF is still open."""
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        for obj in pdf.objects:
            if isinstance(obj, pikepdf.Stream) and obj.get("/Subtype") == pikepdf.Name("/Image"):
                return int(obj.Width), int(obj.Height), str(obj.get("/Filter"))
    raise AssertionError("no image found in PDF")


def render_patch(pdf_bytes):
    document = pdfium.PdfDocument(io.BytesIO(pdf_bytes))
    try:
        bitmap = document[0].render(scale=0.25)
        array = np.asarray(bitmap.to_pil().convert("RGB"), dtype=float)
        bitmap.close()
        return array
    finally:
        document.close()


def test_optimize_really_downsamples_and_shrinks(client, tmp_path):
    original = pdf_with_image(tmp_path / "big.pdf", jpeg_bytes(noisy_image((2480, 3508)), 90))
    response = post_pdf(client, original, "big.pdf", pdf_mode="optimize", pdf_dpi="150", quality="75", min_kb="1")
    assert response.status_code == 200, response.get_json(silent=True)
    assert len(response.data) < len(original) * 0.5
    width, height, _ = first_image(response.data)
    assert width <= 1240 + 1 and height <= 1754 + 1  # A4 at 150 dpi


def test_optimize_recompresses_high_quality_images_without_resizing(client, tmp_path):
    # Already at 150 dpi, but saved at JPEG quality 97: must still shrink.
    original = pdf_with_image(tmp_path / "hq.pdf", jpeg_bytes(noisy_image((1240, 1754)), 97))
    response = post_pdf(client, original, "hq.pdf", pdf_mode="optimize", pdf_dpi="150", quality="75", min_kb="1")
    assert response.status_code == 200, response.get_json(silent=True)
    assert len(response.data) < len(original) * 0.8


def test_optimize_cmyk_colours_are_preserved(client, tmp_path):
    # Regression: re-encoding CMYK JPEGs without the right /Decode array made them near-black.
    image = Image.new("RGB", (1500, 2100), (250, 250, 250))
    for index, colour in enumerate([(220, 30, 30), (30, 170, 50), (40, 60, 210), (240, 210, 30)]):
        block = Image.new("RGB", (300, 800), colour)
        image.paste(block, (60 + index * 340, 300))
    image = Image.blend(image, noisy_image(image.size), 0.05)
    original = pdf_with_image(tmp_path / "cmyk.pdf", jpeg_bytes(image.convert("CMYK"), 92), pages=1)

    response = post_pdf(client, original, "cmyk.pdf", pdf_mode="optimize", pdf_dpi="100", quality="75", min_kb="1")
    assert response.status_code == 200, response.get_json(silent=True)

    before, after = render_patch(original), render_patch(response.data)
    assert float(np.abs(before - after).mean()) < 25  # near-black output would give about 190


def test_ereader_mode_that_would_grow_the_file_is_rejected(client, tmp_path):
    pdf = canvas.Canvas(str(tmp_path / "text.pdf"), pagesize=(595, 842))
    for page in range(10):
        for line in range(50):
            pdf.drawString(50, 800 - line * 14, f"Page {page} line {line}: plain text that compresses very well.")
        pdf.showPage()
    pdf.save()
    original = (tmp_path / "text.pdf").read_bytes()

    response = post_pdf(client, original, "text.pdf", pdf_mode="ereader", quality="75", gray="1")
    assert response.status_code == 422
    assert "Optimize PDF" in response.get_json()["error"]


def test_ereader_images_are_not_ascii85_encoded(client, tmp_path):
    original = pdf_with_image(tmp_path / "scan.pdf", jpeg_bytes(noisy_image((2480, 3508)), 90))
    response = post_pdf(client, original, "scan.pdf", pdf_mode="ereader", quality="70", gray="1")
    assert response.status_code == 200, response.get_json(silent=True)
    _, _, image_filter = first_image(response.data)
    assert "/DCTDecode" in image_filter  # sanity check: the filter was really read
    assert "/ASCII85Decode" not in image_filter


def _make_pdf_with_smask(
    path,
    *,
    size=(1600, 1600),
    page_size=(600, 600),
    with_matte=False,
    shared=False,
    image_quality=96,
    alpha_mode="half",
    solid_image=False,
    reuse_across_pages=False,
    predictor=False,
    mask_decode=False,
    smask_in_data=False,
    include_smask=True,
    mask_also_xobject=False,
    mask_filter="FlateDecode",
):
    import zlib

    if solid_image:
        rgb = Image.new("RGB", size, (20, 80, 220))
    else:
        rgb = noisy_image(size, "RGB")

    if alpha_mode == "gradient":
        alpha_values = np.tile(
            np.linspace(0, 255, size[0], dtype=np.uint8), (size[1], 1)
        )
        alpha = Image.fromarray(alpha_values)
    else:
        alpha = Image.new("L", size, 0)
        alpha.paste(255, (size[0] // 2, 0, size[0], size[1]))

    pdf = pikepdf.Pdf.new()
    alpha_bytes = alpha.tobytes()
    if predictor:
        # PNG predictor 15 uses a per-row filter byte. Encode each row with
        # the Up filter (2), storing differences from the previous row.
        encoded_rows = bytearray()
        previous_row = bytes(size[0])
        for row_index in range(size[1]):
            row = alpha_bytes[row_index * size[0] : (row_index + 1) * size[0]]
            encoded_rows.append(2)
            encoded_rows.extend(
                (value - previous) & 0xFF
                for value, previous in zip(row, previous_row)
            )
            previous_row = row
        alpha_bytes = bytes(encoded_rows)
    if mask_filter == "DCTDecode":
        mask_data = jpeg_bytes(alpha, quality=95)
    else:
        mask_data = zlib.compress(alpha_bytes, level=6)
    smask_stream = pdf.make_stream(mask_data)
    smask_stream["/Type"] = pikepdf.Name("/XObject")
    smask_stream["/Subtype"] = pikepdf.Name("/Image")
    smask_stream["/Width"] = size[0]
    smask_stream["/Height"] = size[1]
    smask_stream["/ColorSpace"] = pikepdf.Name("/DeviceGray")
    smask_stream["/BitsPerComponent"] = 8
    smask_stream["/Filter"] = pikepdf.Name(f"/{mask_filter}")
    if predictor:
        smask_stream["/DecodeParms"] = pikepdf.Dictionary(
            {
                "/Predictor": 15,
                "/Colors": 1,
                "/BitsPerComponent": 8,
                "/Columns": size[0],
            }
        )
    if mask_decode:
        smask_stream["/Decode"] = pikepdf.Array([1, 0])
    if with_matte:
        smask_stream["/Matte"] = pikepdf.Array([1.0, 1.0, 1.0])

    def add_image():
        img_stream = pdf.make_stream(jpeg_bytes(rgb, image_quality))
        img_stream["/Type"] = pikepdf.Name("/XObject")
        img_stream["/Subtype"] = pikepdf.Name("/Image")
        img_stream["/Width"] = size[0]
        img_stream["/Height"] = size[1]
        img_stream["/ColorSpace"] = pikepdf.Name("/DeviceRGB")
        img_stream["/BitsPerComponent"] = 8
        img_stream["/Filter"] = pikepdf.Name("/DCTDecode")
        if include_smask:
            img_stream["/SMask"] = smask_stream
        if smask_in_data:
            img_stream["/SMaskInData"] = 1
        return img_stream

    im0 = add_image()
    xobjects = pikepdf.Dictionary({"/Im0": im0})
    content_ops = b"1 0 0 rg 0 0 600 600 re f q 600 0 0 600 0 0 cm /Im0 Do Q"
    if mask_also_xobject:
        xobjects["/MaskAsImage"] = smask_stream
        content_ops += b" q 100 0 0 100 0 0 cm /MaskAsImage Do Q"
    if shared:
        im1 = add_image()
        xobjects["/Im1"] = im1
        content_ops += b" q 300 0 0 300 0 0 cm /Im1 Do Q"

    page = pdf.add_blank_page(page_size=page_size)
    page["/Resources"] = pikepdf.Dictionary({"/XObject": xobjects})
    page["/Contents"] = pdf.make_stream(content_ops)
    if reuse_across_pages:
        second = pdf.add_blank_page(page_size=page_size)
        second["/Resources"] = pikepdf.Dictionary(
            {"/XObject": pikepdf.Dictionary({"/Im0": im0})}
        )
        second["/Contents"] = pdf.make_stream(content_ops)

    pdf.save(path)
    rgb.close()
    alpha.close()
    return path.read_bytes()


@pytest.mark.parametrize("grayscale", [False, True])
def test_optimize_smask_resizes_alpha_and_preserves_transparent_and_opaque_regions(
    client, tmp_path, grayscale
):
    original = _make_pdf_with_smask(
        tmp_path / "smask.pdf", size=(1600, 1600), solid_image=True
    )
    response = post_pdf(
        client,
        original,
        "smask.pdf",
        pdf_mode="optimize",
        pdf_dpi="72",
        quality="65",
        min_kb="1",
        gray="1" if grayscale else "0",
    )
    assert response.status_code == 200, response.get_json(silent=True)
    assert len(response.data) < len(original)

    with pikepdf.open(io.BytesIO(response.data)) as pdf:
        image = pdf.pages[0].Resources["/XObject"]["/Im0"]
        smask = image["/SMask"]
        assert (int(image["/Width"]), int(image["/Height"])) == (600, 600)
        assert (int(smask["/Width"]), int(smask["/Height"])) == (600, 600)
        assert smask["/ColorSpace"] == pikepdf.Name("/DeviceGray")
        assert smask["/BitsPerComponent"] == 8
        assert smask["/Filter"] == pikepdf.Name("/FlateDecode")
        assert image["/ColorSpace"] == pikepdf.Name(
            "/DeviceGray" if grayscale else "/DeviceRGB"
        )

    rendered = render_patch(response.data)
    transparent = rendered[:, 5:35]
    opaque = rendered[:, 115:145]
    assert transparent[:, :, 0].mean() > 220
    assert transparent[:, :, 1].mean() < 35
    assert transparent[:, :, 2].mean() < 35
    if grayscale:
        assert np.abs(opaque[:, :, 0] - opaque[:, :, 2]).mean() < 8
    else:
        assert opaque[:, :, 2].mean() > 150
        assert opaque[:, :, 0].mean() < 100


def test_optimize_smask_resampling_preserves_intermediate_alpha(client, tmp_path):
    original = _make_pdf_with_smask(
        tmp_path / "gradient.pdf",
        size=(1600, 1600),
        solid_image=True,
        alpha_mode="gradient",
    )
    with pikepdf.open(io.BytesIO(original)) as source_pdf:
        source_image = source_pdf.pages[0].Resources["/XObject"]["/Im0"]
        source_image_bytes = source_image.read_raw_bytes()
        source_mask_bytes = source_image["/SMask"].read_raw_bytes()
    response = post_pdf(
        client,
        original,
        "gradient.pdf",
        pdf_mode="optimize",
        pdf_dpi="72",
        quality="70",
        min_kb="1",
    )
    assert response.status_code == 200, response.get_json(silent=True)

    assert len(response.data) < len(original)
    with pikepdf.open(io.BytesIO(response.data)) as pdf:
        image = pdf.pages[0].Resources["/XObject"]["/Im0"]
        output_mask = image["/SMask"]
        assert (int(image["/Width"]), int(image["/Height"])) == (600, 600)
        assert (int(output_mask["/Width"]), int(output_mask["/Height"])) == (600, 600)
        assert image.read_raw_bytes() != source_image_bytes
        assert output_mask.read_raw_bytes() != source_mask_bytes

    rendered = render_patch(response.data)
    middle = rendered[:, 70:80]
    # The blue source should blend with the red page background at intermediate alpha.
    assert 85 < middle[:, :, 0].mean() < 190
    assert 10 < middle[:, :, 1].mean() < 80
    assert 65 < middle[:, :, 2].mean() < 170


def test_optimize_supports_smask_flate_decode_parameters(client, tmp_path):
    original = _make_pdf_with_smask(
        tmp_path / "predictor.pdf",
        size=(1600, 1600),
        predictor=True,
        solid_image=True,
    )
    response = post_pdf(
        client,
        original,
        "predictor.pdf",
        pdf_mode="optimize",
        pdf_dpi="72",
        quality="65",
        min_kb="1",
    )
    assert response.status_code == 200, response.get_json(silent=True)
    with pikepdf.open(io.BytesIO(response.data)) as pdf:
        smask = pdf.pages[0].Resources["/XObject"]["/Im0"]["/SMask"]
        assert int(smask["/Width"]) == 600
        assert "/DecodeParms" not in smask

    rendered = render_patch(response.data)
    transparent = rendered[:, 5:35]
    opaque = rendered[:, 115:145]
    assert transparent[:, :, 0].mean() > 220
    assert transparent[:, :, 1].mean() < 35
    assert transparent[:, :, 2].mean() < 35
    assert opaque[:, :, 2].mean() > 150
    assert opaque[:, :, 0].mean() < 100


def test_optimize_skips_shared_smask(tmp_path):
    source = tmp_path / "shared.pdf"
    _make_pdf_with_smask(source, size=(1200, 1200), shared=True)
    destination = tmp_path / "shared-out.pdf"
    app.optimize_pdf(source, destination, dpi=72, quality=65, min_kb=1, grayscale=False)

    with pikepdf.open(destination) as pdf:
        im0 = pdf.pages[0].Resources["/XObject"]["/Im0"]
        im1 = pdf.pages[0].Resources["/XObject"]["/Im1"]
        assert int(im0["/Width"]) == 1200 and int(im1["/Width"]) == 1200
        assert int(im0["/SMask"]["/Width"]) == 1200


def test_optimize_smask_reused_image_object_across_pages(tmp_path):
    source = tmp_path / "reused.pdf"
    _make_pdf_with_smask(
        source, size=(1600, 1600), reuse_across_pages=True, solid_image=True
    )
    destination = tmp_path / "reused-out.pdf"
    app.optimize_pdf(destination=destination, source=source, dpi=72, quality=65, min_kb=1, grayscale=False)

    with pikepdf.open(destination) as pdf:
        assert len(pdf.pages) == 2
        for page in pdf.pages:
            image = page.Resources["/XObject"]["/Im0"]
            assert (int(image["/Width"]), int(image["/Height"])) == (600, 600)
            assert (int(image["/SMask"]["/Width"]), int(image["/SMask"]["/Height"])) == (600, 600)


def test_optimize_does_not_replace_smask_pair_without_combined_size_saving(tmp_path):
    source = tmp_path / "already-small.jpg.pdf"
    _make_pdf_with_smask(
        source,
        size=(1600, 1600),
        page_size=(1599, 1599),
        image_quality=15,
        mask_filter="DCTDecode",
    )
    with pikepdf.open(source) as source_pdf:
        source_image = source_pdf.pages[0].Resources["/XObject"]["/Im0"]
        source_mask = source_image["/SMask"]
        source_image_bytes = source_image.read_raw_bytes()
        source_mask_bytes = source_mask.read_raw_bytes()
        source_image_filter = source_image["/Filter"]
        source_mask_filter = source_mask["/Filter"]

    destination = tmp_path / "already-small-out.pdf"
    app.optimize_pdf(
        source, destination, dpi=72, quality=95, min_kb=1, grayscale=False
    )

    with pikepdf.open(destination) as pdf:
        image = pdf.pages[0].Resources["/XObject"]["/Im0"]
        mask = image["/SMask"]
        assert image.read_raw_bytes() == source_image_bytes
        assert mask.read_raw_bytes() == source_mask_bytes
        assert image["/Filter"] == source_image_filter == pikepdf.Name("/DCTDecode")
        assert mask["/Filter"] == source_mask_filter == pikepdf.Name("/DCTDecode")
        assert int(image["/Width"]) == 1600
        assert int(image["/Height"]) == 1600
        assert int(mask["/Width"]) == 1600
        assert int(mask["/Height"]) == 1600


@pytest.mark.parametrize("unsupported", ["matte", "decode", "smask-in-data"])
def test_optimize_skips_unsupported_smask_variants(tmp_path, unsupported):
    source = tmp_path / f"{unsupported}.pdf"
    _make_pdf_with_smask(
        source,
        size=(1200, 1200),
        with_matte=unsupported == "matte",
        mask_decode=unsupported == "decode",
        smask_in_data=unsupported == "smask-in-data",
    )
    destination = tmp_path / f"{unsupported}-out.pdf"
    app.optimize_pdf(source, destination, dpi=72, quality=65, min_kb=1, grayscale=False)

    with pikepdf.open(destination) as pdf:
        image = pdf.pages[0].Resources["/XObject"]["/Im0"]
        assert int(image["/Width"]) == 1200
        assert int(image["/SMask"]["/Width"]) == 1200


def test_optimize_recompresses_smask_image_without_resizing(client, tmp_path):
    original = _make_pdf_with_smask(
        tmp_path / "same-size.pdf",
        size=(600, 600),
        page_size=(600, 600),
        solid_image=False,
    )
    with pikepdf.open(io.BytesIO(original)) as source_pdf:
        source_image = source_pdf.pages[0].Resources["/XObject"]["/Im0"]
        source_image_bytes = source_image.read_raw_bytes()
        source_mask_bytes = source_image["/SMask"].read_raw_bytes()
    response = post_pdf(
        client,
        original,
        "same-size.pdf",
        pdf_mode="optimize",
        pdf_dpi="72",
        quality="60",
        min_kb="1",
    )
    assert response.status_code == 200, response.get_json(silent=True)
    with pikepdf.open(io.BytesIO(response.data)) as pdf:
        image = pdf.pages[0].Resources["/XObject"]["/Im0"]
        output_mask = image["/SMask"]
        assert (int(image["/Width"]), int(image["/Height"])) == (600, 600)
        assert (int(output_mask["/Width"]), int(output_mask["/Height"])) == (600, 600)
        assert image.read_raw_bytes() != source_image_bytes
        assert output_mask.read_raw_bytes() == source_mask_bytes


def _make_pdf_with_jpx_alpha(path):
    rgba = Image.new("RGBA", (1200, 1200), (40, 120, 210, 128))
    encoded = io.BytesIO()
    try:
        rgba.save(encoded, format="JPEG2000")
    except (OSError, KeyError) as exc:
        pytest.skip(f"Pillow JPEG2000 encoder is unavailable: {exc}")
    finally:
        rgba.close()

    pdf = pikepdf.Pdf.new()
    image = pdf.make_stream(encoded.getvalue())
    image["/Type"] = pikepdf.Name("/XObject")
    image["/Subtype"] = pikepdf.Name("/Image")
    image["/Width"] = 1200
    image["/Height"] = 1200
    image["/ColorSpace"] = pikepdf.Name("/DeviceRGB")
    image["/BitsPerComponent"] = 8
    image["/Filter"] = pikepdf.Name("/JPXDecode")
    image["/SMaskInData"] = 1

    page = pdf.add_blank_page(page_size=(600, 600))
    page["/Resources"] = pikepdf.Dictionary(
        {"/XObject": pikepdf.Dictionary({"/Im0": image})}
    )
    page["/Contents"] = pdf.make_stream(b"q 600 0 0 600 0 0 cm /Im0 Do Q")
    pdf.save(path)
    return path.read_bytes()


def test_optimize_skips_actual_jpx_alpha_image(tmp_path):
    source = tmp_path / "embedded-alpha.pdf"
    _make_pdf_with_jpx_alpha(source)
    with pikepdf.open(source) as source_pdf:
        source_image = source_pdf.pages[0].Resources["/XObject"]["/Im0"]
        assert source_image["/Filter"] == pikepdf.Name("/JPXDecode")
        assert source_image["/SMaskInData"] == 1
        source_bytes = source_image.read_raw_bytes()

    destination = tmp_path / "embedded-alpha-out.pdf"
    app.optimize_pdf(source, destination, dpi=72, quality=65, min_kb=1, grayscale=False)

    with pikepdf.open(destination) as pdf:
        image = pdf.pages[0].Resources["/XObject"]["/Im0"]
        assert int(image["/Width"]) == 1200
        assert image["/Filter"] == pikepdf.Name("/JPXDecode")
        assert image["/SMaskInData"] == 1
        assert image.read_raw_bytes() == source_bytes


def test_optimize_skips_smask_also_referenced_as_normal_image_xobject(tmp_path):
    source = tmp_path / "mask-also-image.pdf"
    _make_pdf_with_smask(
        source,
        size=(1200, 1200),
        mask_also_xobject=True,
    )
    destination = tmp_path / "mask-also-image-out.pdf"
    app.optimize_pdf(source, destination, dpi=72, quality=65, min_kb=1, grayscale=False)

    with pikepdf.open(destination) as pdf:
        xobjects = pdf.pages[0].Resources["/XObject"]
        owner_image = xobjects["/Im0"]
        mask_as_image = xobjects["/MaskAsImage"]
        assert int(owner_image["/Width"]) == 1200
        assert int(owner_image["/SMask"]["/Width"]) == 1200
        assert int(mask_as_image["/Width"]) == 1200
