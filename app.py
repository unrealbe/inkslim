"""Inkslim web app for shrinking EPUB and PDF files.

EPUB processing is delegated to epub-shrink.sh.
PDF optimization uses pikepdf; e-reader rendering uses PDFium and ReportLab.
Uploads are handled in temporary directories and removed after processing.
"""

import hmac
import io
import logging
import os
import re
import subprocess
import stat
import tempfile
import time
import zipfile
import zlib
from pathlib import Path

import pikepdf
import pypdfium2 as pdfium
from PIL import Image
import reportlab.rl_config as rl_config
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from flask import Flask, Response, jsonify, request, send_file

from conversion.api import conversion_api, cwa_ingest_dir, write_to_cwa_ingest

# Store page images as raw JPEG (DCTDecode). ReportLab's default ASCII85 text encoding
# makes every image about 20 percent larger for no benefit.
rl_config.useA85 = 0

app = Flask(__name__)
MAX_MB = int(os.environ.get("MAX_UPLOAD_MB", "500"))
MAX_EXTRACTED_MB = int(os.environ.get("MAX_EXTRACTED_MB", "1000"))
MAX_PDF_PAGES = int(os.environ.get("MAX_PDF_PAGES", "5000"))
TIMEOUT = int(os.environ.get("SHRINK_TIMEOUT", "840"))
SCRIPT = Path(
    os.environ.get(
        "SHRINK_SCRIPT", str(Path(__file__).with_name("epub-shrink.sh"))
    )
).expanduser().resolve()

if not SCRIPT.is_file():
    raise RuntimeError(f"epub-shrink.sh not found at {SCRIPT}")
AUTH_USER = os.environ.get("BASIC_AUTH_USER", "")
AUTH_PASS = os.environ.get("BASIC_AUTH_PASS", "")


def validate_auth_config(username: str, password: str) -> None:
    """Reject partial Basic Auth configuration instead of silently disabling login."""
    if bool(username) != bool(password):
        raise RuntimeError(
            "BASIC_AUTH_USER and BASIC_AUTH_PASS must either both be set or both be empty"
        )


validate_auth_config(AUTH_USER, AUTH_PASS)
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
APP_VERSION = os.environ.get("INKSLIM_VERSION", "0.1.0-dev").removeprefix("v")
APP_COMMIT = os.environ.get("INKSLIM_COMMIT", "unknown")

app.config["MAX_CONTENT_LENGTH"] = MAX_MB * 1024 * 1024
app.config["CONVERSION_MAX_PDF_PAGES"] = MAX_PDF_PAGES
app.register_blueprint(conversion_api)
app.logger.setLevel(getattr(logging, LOG_LEVEL, logging.INFO))


@app.after_request
def add_security_headers(response: Response) -> Response:
    """Add essential security headers to all responses."""
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = (
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
    )
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "frame-ancestors 'none'"
    )
    return response


@app.before_request
def require_login():
    """Optional password protection (set BASIC_AUTH_USER and BASIC_AUTH_PASS)."""
    if not AUTH_USER or request.path == "/healthz":
        return None

    auth = request.authorization
    if auth:
        ok_user = hmac.compare_digest(
            (auth.username or "").encode(), AUTH_USER.encode()
        )
        ok_pass = hmac.compare_digest(
            (auth.password or "").encode(), AUTH_PASS.encode()
        )
        if ok_user and ok_pass:
            return None

    return Response(
        "Authentication required",
        401,
        {"WWW-Authenticate": 'Basic realm="inkslim"'},
    )


@app.errorhandler(413)
def too_large(_error):
    return jsonify(error=f"File exceeds {MAX_MB} MB."), 413


def number(name, default, low, high):
    """Read a bounded integer from the form, using a safe default."""
    try:
        value = int(request.form.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def safe_stem(filename):
    stem = Path(os.path.basename(filename or "book")).stem
    stem = re.sub(r"[\x00-\x1f\\/:*?\"<>|]", "_", stem).strip(" .") or "book"
    return stem[:150]


def validate_epub_safety(source: Path) -> tuple[bool, str]:
    """Reject EPUB archives with unsafe paths or excessive extraction requirements."""
    max_extracted_bytes = MAX_EXTRACTED_MB * 1024 * 1024

    try:
        with zipfile.ZipFile(source) as archive:
            entries = archive.infolist()
            if len(entries) > 10000:
                return False, "EPUB contains too many files (possible ZIP bomb)."

            total_uncompressed = 0
            has_mimetype = False
            for info in entries:
                name = info.filename
                parts = name.split("/")
                if (
                    not name
                    or chr(92) in name
                    or name.startswith("/")
                    or any(part == ".." for part in parts)
                    or (len(name) >= 2 and name[1] == ":")
                    or chr(0) in name
                ):
                    return False, "EPUB contains invalid paths."

                if stat.S_ISLNK(info.external_attr >> 16):
                    return False, "EPUB contains symlinks."
                if info.flag_bits & 0x1:
                    return False, "EPUB contains encrypted files."
                if info.file_size < 0:
                    return False, "EPUB contains invalid file metadata."

                total_uncompressed += info.file_size
                if total_uncompressed > max_extracted_bytes:
                    return (
                        False,
                        f"EPUB uncompressed size exceeds {MAX_EXTRACTED_MB} MB limit.",
                    )
                if name == "mimetype":
                    has_mimetype = True

            if not has_mimetype:
                return False, "EPUB is missing its mimetype file."
            try:
                if archive.read("mimetype") != b"application/epub+zip":
                    return False, "EPUB has an invalid mimetype file."
            except (zipfile.BadZipFile, RuntimeError, ValueError, OSError):
                return False, "EPUB is corrupted or has invalid structure."

            return True, ""
    except (zipfile.BadZipFile, OSError, ValueError):
        return False, "Invalid EPUB file."
    except Exception:
        app.logger.exception("Unexpected error while validating EPUB archive")
        return False, "Invalid EPUB file."


def inspect_pdf(path):
    """Validate a PDF and return its page count and basic document metadata."""
    try:
        with pikepdf.open(path) as pdf:
            page_count = len(pdf.pages)
            if page_count < 1:
                raise ValueError("This PDF does not contain any pages.")
            metadata = {}
            for key in ("/Title", "/Author", "/Subject", "/Keywords", "/Creator"):
                value = pdf.docinfo.get(key)
                if value:
                    metadata[key] = str(value)
            return page_count, metadata
    except pikepdf.PasswordError as exc:
        raise ValueError(
            "Password-protected PDFs are not supported. Remove the password first."
        ) from exc
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("This does not appear to be a valid PDF.") from exc


def pdf_page_pixel_limits(pdf, dpi):
    """Estimate a safe image-pixel ceiling from the largest page box in the PDF."""
    max_width_pt = 0.0
    max_height_pt = 0.0
    for page in pdf.pages:
        box = page.cropbox
        width_pt = abs(float(box[2]) - float(box[0]))
        height_pt = abs(float(box[3]) - float(box[1]))
        max_width_pt = max(max_width_pt, width_pt)
        max_height_pt = max(max_height_pt, height_pt)
    if max_width_pt <= 0 or max_height_pt <= 0:
        max_width_pt, max_height_pt = 612.0, 792.0
    return (
        max(1, round(max_width_pt * dpi / 72)),
        max(1, round(max_height_pt * dpi / 72)),
    )


def _count_pdf_object_references(pdf, target_objgen):
    """Count direct references to an indirect object throughout the PDF graph."""
    reference_count = 0
    visited = set()
    scan_failed = False

    def visit(value):
        nonlocal reference_count, scan_failed
        try:
            if isinstance(value, pikepdf.Stream) and value.objgen == target_objgen:
                reference_count += 1
                return

            objgen = getattr(value, "objgen", (0, 0))
            if objgen != (0, 0):
                if objgen in visited:
                    return
                visited.add(objgen)

            if isinstance(value, (pikepdf.Stream, pikepdf.Dictionary)):
                for key in value.keys():
                    visit(value[key])
            elif isinstance(value, pikepdf.Array):
                for item in value:
                    visit(item)
        except Exception:
            # An incomplete reference scan must fail closed: do not mutate a mask
            # when the PDF object graph cannot be inspected reliably.
            scan_failed = True

    # pdf.objects lists the indirect objects themselves; traverse each root's
    # children without counting the root as a reference to itself.
    try:
        for root in list(pdf.objects):
            if getattr(root, "objgen", (0, 0)) == target_objgen:
                continue
            objgen = getattr(root, "objgen", (0, 0))
            if objgen != (0, 0):
                if objgen in visited:
                    continue
                visited.add(objgen)
            if isinstance(root, (pikepdf.Stream, pikepdf.Dictionary)):
                for key in root.keys():
                    visit(root[key])
            elif isinstance(root, pikepdf.Array):
                for item in root:
                    visit(item)
    except Exception:
        scan_failed = True

    return 2 if scan_failed else reference_count


def _is_optimizable_smask(smask_obj, width, height, ref_counts):
    """Return whether a soft mask is safe to resize with its owning image."""
    if not isinstance(smask_obj, pikepdf.Stream):
        return False
    if ref_counts.get(smask_obj.objgen, 0) != 1:
        return False
    if smask_obj.get("/Subtype") != pikepdf.Name("/Image"):
        return False
    if (
        smask_obj.get("/ImageMask", False)
        or "/Matte" in smask_obj
        or "/Mask" in smask_obj
        or "/SMask" in smask_obj
        or "/Decode" in smask_obj
    ):
        return False
    if smask_obj.get("/ColorSpace") != pikepdf.Name("/DeviceGray"):
        return False
    if int(smask_obj.get("/BitsPerComponent", 0)) != 8:
        return False
    return (
        int(smask_obj.get("/Width", 0)) == width
        and int(smask_obj.get("/Height", 0)) == height
    )


def optimize_pdf(source, destination, dpi, quality, min_kb, grayscale):
    """Downsample large embedded PDF images while preserving supported soft masks."""
    changed_images = 0
    skipped_images = 0

    with pikepdf.open(source) as pdf:
        max_width, max_height = pdf_page_pixel_limits(pdf, dpi)

        # Count image-dictionary references, not page placements: one image XObject
        # can safely be reused on multiple pages, but a mask shared by distinct
        # image XObjects must remain untouched.
        smask_objgens = set()
        for candidate in list(pdf.objects):
            try:
                if (
                    isinstance(candidate, pikepdf.Stream)
                    and candidate.get("/Subtype") == pikepdf.Name("/Image")
                ):
                    smask = candidate.get("/SMask")
                    if isinstance(smask, pikepdf.Stream):
                        smask_objgens.add(smask.objgen)
            except Exception:
                continue
        # A mask must have exactly one incoming reference in the whole PDF
        # graph: its owner's /SMask entry. Any other use (including /XObject)
        # means mutating it in place would change another image as well.
        smask_ref_counts = {
            objgen: _count_pdf_object_references(pdf, objgen)
            for objgen in smask_objgens
        }

        # Iterate indirect PDF objects so images referenced from nested Form XObjects
        # are included as well. Inline images and unsupported masks remain untouched.
        for obj in list(pdf.objects):
            try:
                if not isinstance(obj, pikepdf.Stream):
                    continue
                if obj.get("/Subtype") != pikepdf.Name("/Image"):
                    continue
                # A soft-mask stream is processed only through its owning image.
                if obj.objgen in smask_ref_counts:
                    continue
                if (
                    obj.get("/ImageMask", False)
                    or "/Mask" in obj
                    or "/SMaskInData" in obj
                ):
                    skipped_images += 1
                    continue

                width = int(obj.get("/Width", 0))
                height = int(obj.get("/Height", 0))
                if width < 1 or height < 1:
                    skipped_images += 1
                    continue
                # Bilevel scans (CCITT/JBIG2) are already tiny; JPEG would only make them bigger.
                if int(obj.get("/BitsPerComponent", 8)) == 1:
                    skipped_images += 1
                    continue

                smask_obj = obj.get("/SMask")
                has_smask = isinstance(smask_obj, pikepdf.Stream)
                if smask_obj is not None and not has_smask:
                    skipped_images += 1
                    continue
                if has_smask and not _is_optimizable_smask(
                    smask_obj, width, height, smask_ref_counts
                ):
                    skipped_images += 1
                    continue

                raw_bytes = obj.read_raw_bytes()
                smask_raw_bytes = smask_obj.read_raw_bytes() if has_smask else b""
                if len(raw_bytes) + len(smask_raw_bytes) < min_kb * 1024:
                    continue

                try:
                    pil_image = pikepdf.PdfImage(obj).as_pil_image(apply_mask=False)
                except Exception:
                    skipped_images += 1
                    continue

                smask_pil = None
                converted = None
                try:
                    if not has_smask and (
                        "A" in pil_image.getbands()
                        or pil_image.info.get("transparency") is not None
                    ):
                        skipped_images += 1
                        continue

                    scale = min(1.0, max_width / width, max_height / height)
                    new_size = (
                        max(1, round(width * scale)),
                        max(1, round(height * scale)),
                    )
                    resized = new_size != (width, height)
                    if new_size != pil_image.size:
                        resized_image = pil_image.resize(
                            new_size, Image.Resampling.LANCZOS
                        )
                        pil_image.close()
                        pil_image = resized_image

                    if grayscale:
                        converted = pil_image.convert("L")
                        color_space = pikepdf.Name("/DeviceGray")
                    else:
                        # CMYK (and anything else) becomes RGB. Writing CMYK JPEGs back without
                        # the matching /Decode array turns them almost black in PDF viewers.
                        converted = pil_image.convert("RGB")
                        color_space = pikepdf.Name("/DeviceRGB")

                    buffer = io.BytesIO()
                    converted.save(
                        buffer,
                        format="JPEG",
                        quality=quality,
                        optimize=True,
                        progressive=True,
                    )
                    jpeg_data = buffer.getvalue()

                    new_smask_bytes = None
                    if has_smask and resized:
                        # Decode any supported source filter/predictor, resize the
                        # grayscale alpha plane, then store raw 8-bit samples with
                        # FlateDecode. Flate compression is lossless; resampling is not.
                        decoded_smask = pikepdf.PdfImage(smask_obj).as_pil_image()
                        try:
                            smask_pil = decoded_smask.convert("L")
                        finally:
                            decoded_smask.close()
                        if smask_pil.size != new_size:
                            resized_smask = smask_pil.resize(
                                new_size, Image.Resampling.LANCZOS
                            )
                            smask_pil.close()
                            smask_pil = resized_smask
                        new_smask_bytes = zlib.compress(smask_pil.tobytes(), level=9)

                    if has_smask:
                        original_total = len(raw_bytes) + len(smask_raw_bytes)
                        optimized_mask_size = (
                            len(new_smask_bytes)
                            if new_smask_bytes is not None
                            else len(smask_raw_bytes)
                        )
                        optimized_total = len(jpeg_data) + optimized_mask_size
                        # Apply the same 10% threshold to the complete image/mask pair,
                        # including when the existing mask is retained unchanged.
                        if optimized_total > original_total * 0.9:
                            skipped_images += 1
                            continue
                    elif len(jpeg_data) > len(raw_bytes) * 0.9:
                        # Avoid pointless generation loss when the image is already compact.
                        skipped_images += 1
                        continue

                    obj.write(jpeg_data, filter=pikepdf.Name("/DCTDecode"))
                    obj["/Width"] = new_size[0]
                    obj["/Height"] = new_size[1]
                    obj["/ColorSpace"] = color_space
                    obj["/BitsPerComponent"] = 8
                    for key in ("/Decode", "/DecodeParms"):
                        if key in obj:
                            del obj[key]

                    if new_smask_bytes is not None:
                        smask_obj.write(
                            new_smask_bytes, filter=pikepdf.Name("/FlateDecode")
                        )
                        smask_obj["/Width"] = new_size[0]
                        smask_obj["/Height"] = new_size[1]
                        smask_obj["/ColorSpace"] = pikepdf.Name("/DeviceGray")
                        smask_obj["/BitsPerComponent"] = 8
                        if "/DecodeParms" in smask_obj:
                            del smask_obj["/DecodeParms"]

                    changed_images += 1
                finally:
                    pil_image.close()
                    if converted is not None:
                        converted.close()
                    if smask_pil is not None:
                        smask_pil.close()
            except Exception as exc:
                # One unusual image should not prevent the rest of the PDF being optimized.
                skipped_images += 1
                app.logger.debug("Skipped a PDF image during optimization: %s", exc)

        pdf.save(
            destination,
            compress_streams=True,
            recompress_flate=True,
            object_stream_mode=pikepdf.ObjectStreamMode.generate,
        )

    if changed_images == 0 and skipped_images > 0:
        app.logger.warning(
            "No images were optimized (%d skipped). Unsupported masks, bilevel or unsupported images "
            "are left untouched.",
            skipped_images,
        )
    app.logger.info(
        "PDF image optimization finished: images_changed=%d images_skipped=%d "
        "target_dpi=%d grayscale=%s",
        changed_images,
        skipped_images,
        dpi,
        grayscale,
    )

def render_pdf_for_ereader(source, destination, width, height, quality, grayscale, metadata):
    """Render every PDF page to an e-reader-sized JPEG and rebuild a simple PDF."""
    document = pdfium.PdfDocument(str(source))
    pdf_canvas = None

    try:
        pdf_canvas = canvas.Canvas(str(destination), pageCompression=1)
        pdf_canvas.setTitle(metadata.get("/Title", ""))
        pdf_canvas.setAuthor(metadata.get("/Author", ""))
        pdf_canvas.setSubject(metadata.get("/Subject", ""))
        pdf_canvas.setKeywords(metadata.get("/Keywords", ""))
        pdf_canvas.setCreator("Inkslim")

        for page_index in range(len(document)):
            page = document[page_index]
            try:
                page_width_pt, page_height_pt = page.get_size()
                scale = min(width / page_width_pt, height / page_height_pt)
                bitmap = page.render(
                    scale=scale,
                    grayscale=grayscale,
                    fill_color=(255, 255, 255, 255),
                    draw_annots=True,
                    may_draw_forms=True,
                )
                rendered_image = bitmap.to_pil()
                image = None
                image_buffer = io.BytesIO()
                try:
                    image = rendered_image.convert("L" if grayscale else "RGB")
                    image.save(
                        image_buffer,
                        format="JPEG",
                        quality=quality,
                        optimize=True,
                        progressive=True,
                    )
                    image_buffer.seek(0)

                    pdf_canvas.setPageSize((page_width_pt, page_height_pt))
                    pdf_canvas.drawImage(
                        ImageReader(image_buffer),
                        0,
                        0,
                        width=page_width_pt,
                        height=page_height_pt,
                    )
                    pdf_canvas.showPage()
                finally:
                    if image is not None:
                        image.close()
                    rendered_image.close()
                    image_buffer.close()
                    bitmap.close()
            finally:
                page.close()

        pdf_canvas.save()
    finally:
        document.close()


def validate_processed_pdf(path, expected_pages):
    """Check that a PDF processor produced a readable file with all pages."""
    try:
        with pikepdf.open(path) as pdf:
            if len(pdf.pages) != expected_pages:
                raise RuntimeError("The PDF processor produced an incomplete output file.")
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError("The PDF processor produced an invalid output file.") from exc


@app.get("/favicon.ico")
def favicon():
    """Serve a dedicated browser favicon at the conventional root URL."""
    icon_path = Path(__file__).with_name("static") / "inkslim-favicon.png"
    return send_file(icon_path, mimetype="image/png", max_age=86400)


@app.get("/healthz")
def healthz():
    return "ok"


@app.get("/api/version")
def version():
    return jsonify(version=APP_VERSION, commit=APP_COMMIT)


@app.get("/")
def index():
    html = INDEX_HTML.replace(
        "__CWA_ENABLED__",
        "true" if cwa_ingest_dir() is not None else "false",
    )
    return Response(html, mimetype="text/html")


@app.post("/send-to-cwa")
def send_shrunk_to_cwa():
    ingest_dir = cwa_ingest_dir()
    if ingest_dir is None:
        return jsonify(error="Calibre-Web Automated ingest folder is not configured."), 503
    if not ingest_dir.is_dir():
        return jsonify(error="Calibre-Web Automated ingest folder is not available."), 503

    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return jsonify(error="A file is required in the 'file' field."), 400
    ext = Path(upload.filename).suffix.lower()
    if ext not in {".epub", ".pdf"}:
        return jsonify(error="Only .epub and .pdf files can be sent to Calibre-Web Automated."), 400

    target_name = f"{safe_stem(upload.filename)}{ext}"
    try:
        target_path = write_to_cwa_ingest(
            ingest_dir,
            target_name,
            lambda dest: upload.save(dest),
        )
    except OSError:
        app.logger.exception("Could not copy %s to CWA ingest dir %s", target_name, ingest_dir)
        return jsonify(error="Could not copy the file to Calibre-Web Automated."), 500

    return jsonify(
        sent=True,
        filename=target_path.name,
        message=f"Sent {target_path.name} to Calibre-Web Automated.",
    )


@app.post("/shrink")
def shrink():
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return jsonify(error="No file received."), 400

    filename = upload.filename
    extension = Path(filename).suffix.lower()
    if extension not in {".epub", ".pdf"}:
        return jsonify(error="Only .epub and .pdf files are supported."), 400

    width = number("width", 768, 200, 4000)
    height = number("height", 1024, 200, 6000)
    quality = number("quality", 75, 10, 100)
    min_kb = number("min_kb", 50, 1, 10000)
    grayscale = request.form.get("gray") == "1"
    pdf_mode = request.form.get("pdf_mode", "optimize")
    if pdf_mode not in {"optimize", "ereader"}:
        pdf_mode = "optimize"
    pdf_dpi = number("pdf_dpi", 150, 72, 600)

    started = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="inkslim-") as tmp_dir:
        tmp = Path(tmp_dir)
        source = tmp / ("book.epub" if extension == ".epub" else "book.pdf")
        output_dir = tmp / "out"
        output_dir.mkdir()
        upload.save(source)
        original_size = source.stat().st_size

        app.logger.info(
            "Processing started: format=%s size_bytes=%d mode=%s",
            extension[1:].upper(),
            original_size,
            pdf_mode if extension == ".pdf" else "epub-shrink",
        )

        if extension == ".epub":
            is_safe, error_msg = validate_epub_safety(source)
            if not is_safe:
                return jsonify(error=error_msg), 422

            if not zipfile.is_zipfile(source):
                return jsonify(error="This does not appear to be a valid EPUB."), 422

            command = [
                "bash", SCRIPT,
                "-w", str(width),
                "-h", str(height),
                "-q", str(quality),
                "-m", str(min_kb),
                "-o", str(output_dir),
            ]
            if grayscale:
                command.append("-g")
            command.append(str(source))

            try:
                result = subprocess.run(
                    command, capture_output=True, text=True, timeout=TIMEOUT
                )
            except subprocess.TimeoutExpired:
                app.logger.error("EPUB processing timed out")
                return jsonify(error="EPUB processing took too long."), 504

            output = output_dir / "book-small.epub"
            if not output.is_file():
                # epub-shrink.sh reports problems through its exit code (see the script header),
                # so the text it prints can be translated or reworded without breaking this check.
                if result.returncode == 2:
                    return jsonify(
                        error="No size reduction was possible with these settings."
                    ), 422
                if result.returncode == 3:
                    return jsonify(error="This does not appear to be a valid EPUB."), 422
                app.logger.error(
                    "epub-shrink failed (exit %s): %s", result.returncode, result.stderr[-1000:]
                )
                return jsonify(error="EPUB processing failed."), 500

            mime_type = "application/epub+zip"
            output_extension = ".epub"
            processing_mode = "epub-shrink"
            page_count = None

        else:
            try:
                page_count, metadata = inspect_pdf(source)
                if page_count > MAX_PDF_PAGES:
                    return jsonify(
                        error=f"PDF exceeds maximum page limit of {MAX_PDF_PAGES}."
                    ), 422
            except ValueError as exc:
                return jsonify(error=str(exc)), 422

            output = output_dir / "book-small.pdf"
            try:
                if pdf_mode == "optimize":
                    optimize_pdf(source, output, pdf_dpi, quality, min_kb, grayscale)
                else:
                    render_pdf_for_ereader(
                        source, output, width, height, quality, grayscale, metadata
                    )
                validate_processed_pdf(output, page_count)
            except Exception as exc:
                app.logger.exception("PDF processing failed: mode=%s", pdf_mode)
                # Only our own, user-safe messages are shown; anything else stays in the log.
                message = str(exc) if isinstance(exc, RuntimeError) else "PDF processing failed."
                return jsonify(error=message), 500

            mime_type = "application/pdf"
            output_extension = ".pdf"
            processing_mode = pdf_mode

        new_size = output.stat().st_size
        if extension == ".pdf" and new_size >= original_size:
            if pdf_mode == "ereader":
                message = ("E-reader mode would make this PDF larger (typical for text-based PDFs). "
                           "Use Optimize PDF instead.")
            else:
                message = "No size reduction was possible with these settings."
            return jsonify(error=message), 422
        data = io.BytesIO(output.read_bytes())
        elapsed = time.monotonic() - started
        saved_percent = (
            100 * (original_size - new_size) / original_size if original_size else 0
        )
        app.logger.info(
            "Processing completed: format=%s mode=%s pages=%s elapsed=%.1fs "
            "original_mb=%.2f output_mb=%.2f saved_percent=%.1f",
            extension[1:].upper(),
            processing_mode,
            page_count if page_count is not None else "n/a",
            elapsed,
            original_size / 1048576,
            new_size / 1048576,
            saved_percent,
        )

    response = send_file(
        data,
        mimetype=mime_type,
        as_attachment=True,
        download_name=f"{safe_stem(filename)}-small{output_extension}",
    )
    response.headers["X-Original-Size"] = str(original_size)
    response.headers["X-New-Size"] = str(new_size)
    return response


INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#2f6f5e">
<title>Inkslim - EPUB &amp; PDF optimizer</title>
<link rel="icon" type="image/png" sizes="32x32" href="/static/inkslim-favicon.png">
<link rel="icon" type="image/png" sizes="192x192" href="/static/inkslim-icon-192.png">
<link rel="apple-touch-icon" href="/static/inkslim-icon-192.png">
<link rel="manifest" href="/static/site.webmanifest">
<style>
  :root {
    --bg:#f6f5f1; --card:#fff; --text:#1d1d1b; --muted:#6b6a66;
    --line:#d9d7d0; --accent:#2f6f5e; --accent-text:#fff; --drop:#eef4f1;
    --err:#b3261e;
  }
  @media (prefers-color-scheme:dark) {
    :root {
      --bg:#151615; --card:#1e201f; --text:#ecebe6; --muted:#9a9890;
      --line:#34372f; --accent:#5fb89f; --accent-text:#0e1512; --drop:#1b2924;
      --err:#f2a29b;
    }  }
  * { box-sizing:border-box; }
  body {
    margin:0; background:var(--bg); color:var(--text);
    font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
    padding:24px 16px 48px;
  }
  main { max-width:640px; margin:0 auto; }
  .brand { display:flex; align-items:center; gap:12px; margin:0 0 20px; }
  .brand img { width:52px; height:52px; border-radius:11px; flex:0 0 auto; }
  h1 { font-size:1.5rem; margin:0 0 2px; line-height:1.2; }
  p.sub { color:var(--muted); margin:0; }
  .card {
    background:var(--card); border:1px solid var(--line);
    border-radius:12px; padding:16px; margin-bottom:16px;
  }
  #drop {
    border:2px dashed var(--line); border-radius:12px; padding:36px 16px;
    text-align:center; cursor:pointer; transition:background .15s,border-color .15s;
  }
  #drop.over { background:var(--drop); border-color:var(--accent); }
  #drop strong { display:block; font-size:1.1rem; }
  #drop span { color:var(--muted); font-size:.9rem; }
  details summary { cursor:pointer; font-weight:600; }
  .settings-panel summary { list-style-position:inside; }
  .grid { display:grid; grid-template-columns:1fr 1fr; gap:12px; margin-top:12px; }
  label { display:block; font-size:.85rem; color:var(--muted); }
  input[type=number],select {
    width:100%; margin-top:2px; padding:8px; font:inherit; color:var(--text);
    background:var(--bg); border:1px solid var(--line); border-radius:8px;
  }
  .check {
    display:flex; align-items:center; gap:8px; margin-top:12px;
    color:var(--text); font-size:1rem;
  }
  .hint { color:var(--muted); font-size:.85rem; margin-top:12px; }
  .section-heading { font-weight:600; margin:14px 0 2px; }
  .mode-fields[hidden] { display:none !important; }
  ul { list-style:none; margin:0; padding:0; }
  li { padding:12px 0; border-top:1px solid var(--line); }
  li:first-child { border-top:0; }
  .name { font-weight:600; word-break:break-word; }
  .meta { color:var(--muted); font-size:.9rem; }
  .err { color:var(--err); }
  progress { width:100%; height:8px; margin-top:6px; accent-color:var(--accent); }
  a.btn {
    display:inline-block; margin-top:6px; padding:8px 14px; border-radius:8px;
    background:var(--accent); color:var(--accent-text);
    text-decoration:none; font-weight:600;
  }
  h2 { font-size:1.15rem; margin:0 0 6px; }
  #conversion-language, #processing-action {
    width:100%; margin:4px 0 12px; padding:8px; font:inherit; color:var(--text);
    background:var(--bg); border:1px solid var(--line); border-radius:8px;
  }
  #conversion-options[hidden], .mode-fields[hidden] { display:none !important; }
  .report-panel { margin-top:16px; }
  .report-stats { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:10px; }
  .report-stat { background:var(--bg); border:1px solid var(--line); border-radius:9px; padding:12px; }
  .report-stat strong { display:block; font-size:1.35rem; }
  .report-stat span { color:var(--muted); font-size:.82rem; }
  .report-bar { height:9px; background:var(--line); border-radius:99px; overflow:hidden; margin:8px 0; }
  .report-bar span { display:block; height:100%; background:var(--accent); }
  .report-actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:12px; }
  .report-actions button { border:1px solid var(--line); border-radius:8px; padding:8px 12px; background:var(--bg); color:var(--text); font:inherit; cursor:pointer; }
  @media print {
    body { background:white; color:black; padding:0; }
    body > main > :not(#report-panel) { display:none !important; }
    #report-panel { display:block !important; border:0; color:black; }
    #report-panel .report-stat { background:white; }
    #report-panel .report-actions { display:none; }
  }
  .conversion-drop {
    border:2px dashed var(--line); border-radius:12px; padding:24px 16px;
    text-align:center; cursor:pointer; transition:background .15s,border-color .15s;
  }
  .conversion-drop.over { background:var(--drop); border-color:var(--accent); }
  .conversion-drop strong { display:block; }
  .conversion-drop span { color:var(--muted); font-size:.9rem; }
  #start-processing {
    margin-top:12px; border:0; border-radius:8px; padding:10px 16px;
    background:var(--accent); color:var(--accent-text); font:inherit;
    font-weight:650; cursor:pointer;
  }
  #start-processing:disabled { opacity:.45; cursor:not-allowed; }
  #clear-selected-files {
    border:1px solid var(--line); border-radius:8px; padding:6px 10px;
    background:var(--bg); color:var(--text); font:inherit; font-size:.85rem;
  }
  .selected-file { display:flex; justify-content:space-between; align-items:center; gap:12px; }
  .selected-file button {
    border:1px solid var(--line); border-radius:7px; padding:4px 8px;
    background:var(--bg); color:var(--text); cursor:pointer;
  }
  .selected-file.invalid .meta { color:var(--err); }
  .job-actions { display:flex; flex-wrap:wrap; gap:8px; margin-top:8px; }
  button.job-button {
    border:1px solid var(--line); border-radius:8px; padding:7px 11px;
    background:var(--bg); color:var(--text); font:inherit; cursor:pointer;
  }
  button.job-button:disabled { opacity:.5; cursor:not-allowed; }
  .job-actions a.btn { margin-top:0; }
  .job-activity { margin-top:10px; border-top:1px solid var(--line); padding-top:8px; }
  .job-activity summary { color:var(--muted); font-size:.88rem; cursor:pointer; }
  .job-activity-events { margin:8px 0 0; padding:0 0 0 18px; }
  .job-activity-events li { border:0; padding:4px 0; font-size:.86rem; }
  .job-activity-events time { color:var(--muted); margin-right:6px; }
  .job-activity-empty { color:var(--muted); font-size:.85rem; margin:8px 0 0; }
  .history-header {
    display:flex; justify-content:space-between; align-items:center;
    gap:12px; margin-bottom:8px; font-weight:600;
  }
  #clear-conversion-history {
    border:1px solid var(--line); border-radius:8px; padding:6px 10px;
    background:var(--bg); color:var(--text); font:inherit; font-size:.85rem;
    cursor:pointer;
  }
  #clear-conversion-history:hover:not(:disabled) { border-color:var(--accent); }
  #clear-conversion-history:disabled { opacity:.5; cursor:not-allowed; }
  #clear-history {
    border:1px solid var(--line); border-radius:8px; padding:6px 10px;
    background:var(--bg); color:var(--text); font:inherit; font-size:.85rem;
    cursor:pointer;
  }
  #clear-history:hover:not(:disabled) { border-color:var(--accent); }
  #clear-history:disabled { opacity:.5; cursor:not-allowed; }
  @media (max-width:440px) { .grid { grid-template-columns:1fr; } }
</style>
<link rel="stylesheet" href="/static/dashboard.css">
</head>
<body data-cwa-enabled="__CWA_ENABLED__">
<div class="app-shell">
  <aside class="sidebar" aria-label="Main navigation">
    <a class="sidebar-brand" href="#workspace"><img src="/static/inkslim-icon-192.png" alt=""><span>inkslim<small>BOOK WORKSPACE</small></span></a>
    <div class="sidebar-label">WORKSPACE</div>
    <nav class="sidebar-nav">
      <a class="active" href="#workspace"><span class="nav-icon">⌂</span> Overview</a>
      <a href="#operation-card"><span class="nav-icon">⇄</span> PDF to EPUB</a>
      <a href="#results"><span class="nav-icon">▤</span> Optimization history</a>
    </nav>
    <div class="sidebar-footer"><span class="status-dot"></span> Self-hosted and private</div>
  </aside>
  <div class="app-main">
    <div class="topbar"><span>YOUR LIBRARY TOOLKIT</span><span class="topbar-status"><i></i> LOCAL PROCESSING <small id="app-version">v0.1.0-dev</small></span></div>
<main id="workspace">
  <header class="page-heading">
    <div class="eyebrow">OVERVIEW</div>
    <h1>Your e-book workspace</h1>
    <p class="sub">Optimize your books or turn PDFs into reflowable EPUBs.</p>
  </header>

  <section class="card operation-card" id="operation-card">
    <label for="processing-action">Choose an operation</label>
    <select id="processing-action">
      <option value="shrink">Optimize PDF or EPUB</option>
      <option value="convert">Convert PDF to EPUB</option>
    </select>
    <div id="conversion-options" hidden>
      <label for="conversion-language">OCR language</label>
      <select id="conversion-language">
        <option value="eng" selected>English (default)</option>
        <option value="nld">Dutch</option>
        <option value="fra">French</option>
        <option value="deu">German</option>
      </select>
      <p class="hint">One OCR language is used per book. The EPUB document language is inferred separately from reconstructed text.</p>
    </div>
    <p class="hint" id="action-hint">PDF and EPUB files are optimized while preserving their original format.</p>
  </section>

  <div id="drop" class="card" tabindex="0" role="button" aria-label="Choose files for the selected operation">
    <strong>Select or drop files</strong>
    <span>Files are queued locally. Nothing starts until you press Start processing.</span>
    <input id="file" type="file" accept=".epub,.pdf,application/epub+zip,application/pdf" multiple hidden>
  </div>

  <section class="card" id="selection-panel" hidden>
    <div class="history-header">
      <span>Selected files</span>
      <button id="clear-selected-files" type="button">Clear selection</button>
    </div>
    <ul id="selected-files"></ul>
    <button id="start-processing" type="button" disabled>Start processing</button>
    <p class="hint" id="selection-hint">Review your files before starting.</p>
  </section>

  <details class="card settings-panel" id="epub-settings" open>
    <summary>EPUB settings</summary>
    <div class="grid">
      <label style="grid-column:1 / -1">Preset
        <select id="epub_preset">
          <option value="glo">Kobo Glo / black-and-white e-ink (768 x 1024, grayscale)</option>
          <option value="color">Colour screen, tablet or phone (1200 x 1600)</option>
          <option value="custom">Custom values</option>
        </select>
      </label>
      <label>Maximum width (px)<input id="epub_width" type="number" value="768" min="200" max="4000"></label>
      <label>Maximum height (px)<input id="epub_height" type="number" value="1024" min="200" max="6000"></label>
      <label>JPEG quality (10-100)<input id="epub_quality" type="number" value="75" min="10" max="100"></label>
      <label>Only process images larger than (kB)<input id="epub_min_kb" type="number" value="50" min="1" max="10000"></label>
    </div>
    <label class="check"><input id="epub_gray" type="checkbox" checked> Grayscale (smaller; no loss on a black-and-white screen)</label>
    <p class="hint">These settings apply only to EPUB files. Images are never enlarged.</p>
  </details>

  <details class="card settings-panel" id="pdf-settings">
    <summary>PDF settings</summary>
    <div class="grid">
      <label style="grid-column:1 / -1">PDF processing mode
        <select id="pdf_mode">
          <option value="optimize">Optimize PDF (keep text selectable)</option>
          <option value="ereader">E-reader mode (convert pages to images)</option>
        </select>
      </label>
    </div>

    <div class="mode-fields" id="pdf-optimize-fields">
      <div class="section-heading">Optimize PDF</div>
      <div class="grid">
        <label>Embedded image resolution (DPI)<input id="pdf_dpi" type="number" value="150" min="72" max="600"></label>
        <label>Only process images larger than (kB)<input id="pdf_min_kb" type="number" value="50" min="1" max="10000"></label>
      </div>
    </div>

    <div class="mode-fields" id="pdf-ereader-fields" hidden>
      <div class="section-heading">E-reader page size</div>
      <div class="grid">
        <label>Maximum width (px)<input id="pdf_width" type="number" value="768" min="200" max="4000"></label>
        <label>Maximum height (px)<input id="pdf_height" type="number" value="1024" min="200" max="6000"></label>
      </div>
    </div>

    <div class="grid">
      <label>JPEG quality (10-100)<input id="pdf_quality" type="number" value="75" min="10" max="100"></label>
    </div>
    <label class="check"><input id="pdf_gray" type="checkbox"> Grayscale</label>
    <p class="hint" id="pdf-mode-hint">Optimize PDF compresses embedded images while preserving selectable text and vector graphics. Digital signatures may no longer be valid, and some interactive features may change.</p>
    <p class="hint">These settings apply only to PDF files and are independent of EPUB settings.</p>
  </details>

  <section class="card" id="conversion-results" hidden>
    <div class="history-header">
      <span>PDF-to-EPUB history</span>
      <button id="clear-conversion-history" type="button" disabled>Clear history</button>
    </div>
    <ul id="conversion-list"></ul>
  </section>
  <section class="card report-panel" id="report-panel" hidden aria-live="polite"></section>

  <p class="hint">Your original files are never modified. Optimization uploads are deleted after processing. PDF-to-EPUB jobs, including original PDFs, checkpoints and results, are stored locally on your server while processing and retained for 24 hours after completion by default.</p>

  <div class="card" id="results">
    <div class="history-header">
      <span>History</span>
      <button id="clear-history" type="button" disabled>Clear history</button>
    </div>
    <p class="meta" id="empty-history">No optimization history yet.</p>
    <ul id="list"></ul>
  </div>
</main>
  </div>
</div>

<script>
const $ = (id) => document.getElementById(id);
const drop = $("drop"), fileInput = $("file"), list = $("list"), results = $("results");
const clearButton = $("clear-history");
const pdfMode = $("pdf_mode");
const pdfOptimizeFields = $("pdf-optimize-fields");
const pdfEreaderFields = $("pdf-ereader-fields");
const pdfModeHint = $("pdf-mode-hint");
const conversionList = $("conversion-list");
const processingAction = $("processing-action");
const conversionOptions = $("conversion-options");
const actionHint = $("action-hint");
const conversionResults = $("conversion-results");
const clearConversionHistoryButton = $("clear-conversion-history");
const selectionPanel = $("selection-panel");
const selectedFilesList = $("selected-files");
const startProcessingButton = $("start-processing");
const clearSelectedFilesButton = $("clear-selected-files");
const selectionHint = $("selection-hint");
const pendingFiles = [];
const CONVERSION_HISTORY_KEY = "inkslim.conversion-jobs.v1";
const SETTINGS_KEY = "inkslim.preferences.v1";

const PRESETS = {
  glo: {width:768,height:1024,quality:75,min_kb:50,gray:true},
  color: {width:1200,height:1600,quality:80,min_kb:50,gray:false}
};
const SETTING_IDS = [
  "epub_preset","epub_width","epub_height","epub_quality","epub_min_kb","epub_gray",
  "pdf_mode","pdf_dpi","pdf_min_kb","pdf_width","pdf_height","pdf_quality","pdf_gray"
];
const PANEL_IDS = ["epub-settings","pdf-settings"];

function loadPreferences() {
  try {
    const saved = JSON.parse(localStorage.getItem(SETTINGS_KEY) || "{}");
    for (const id of SETTING_IDS) {
      if (!(id in (saved.values || {}))) continue;
      const element = $(id);
      if (element.type === "checkbox") element.checked = Boolean(saved.values[id]);
      else element.value = String(saved.values[id]);
    }
    for (const id of PANEL_IDS) {
      if (typeof saved.panels?.[id] === "boolean") $(id).open = saved.panels[id];
    }
  } catch (error) {
    console.warn("Could not restore Inkslim preferences:", error);
  }
}
function savePreferences() {
  const values = {};
  for (const id of SETTING_IDS) {
    const element = $(id);
    values[id] = element.type === "checkbox" ? element.checked : element.value;
  }
  const panels = Object.fromEntries(PANEL_IDS.map(id => [id,$(id).open]));
  try {
    localStorage.setItem(SETTINGS_KEY,JSON.stringify({values,panels}));
  } catch (error) {
    console.warn("Could not save Inkslim preferences:", error);
  }
}
loadPreferences();

function applyEpubPreset() {
  const preset = PRESETS[$("epub_preset").value];
  if (preset) {
    $("epub_width").value = preset.width;
    $("epub_height").value = preset.height;
    $("epub_quality").value = preset.quality;
    $("epub_min_kb").value = preset.min_kb;
    $("epub_gray").checked = preset.gray;
  }
  savePreferences();
}
$("epub_preset").addEventListener("change",applyEpubPreset);

for (const id of SETTING_IDS) {
  const element = $(id);
  element.addEventListener("input",() => {
    if (id.startsWith("epub_") && id !== "epub_preset") $("epub_preset").value = "custom";
    savePreferences();
  });
  element.addEventListener("change",() => {
    if (id.startsWith("epub_") && id !== "epub_preset") $("epub_preset").value = "custom";
    updatePdfControls();
    savePreferences();
  });
}
for (const id of PANEL_IDS) $(id).addEventListener("toggle",savePreferences);

function updatePdfControls() {
  const optimize = pdfMode.value === "optimize";
  pdfOptimizeFields.hidden = !optimize;
  pdfEreaderFields.hidden = optimize;
  pdfModeHint.textContent = optimize
    ? "Optimize PDF compresses embedded images while preserving selectable text and vector graphics. Digital signatures may no longer be valid, and some interactive features may change."
    : "E-reader mode renders every page as an image at the selected dimensions. Best for scanned books and comics; text-based PDFs usually get larger. Text selection, search, links, bookmarks, forms and signature validation are not retained.";
}
updatePdfControls();

drop.addEventListener("click",() => fileInput.click());
drop.addEventListener("keydown",(event) => {
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    fileInput.click();
  }
});
for (const eventName of ["dragenter","dragover"]) {
  drop.addEventListener(eventName,(event) => {
    event.preventDefault();
    drop.classList.add("over");
  });
}
for (const eventName of ["dragleave","drop"]) {
  drop.addEventListener(eventName,(event) => {
    event.preventDefault();
    drop.classList.remove("over");
  });
}
drop.addEventListener("drop",(event) => addFiles(event.dataTransfer.files));
fileInput.addEventListener("change",() => {
  addFiles(fileInput.files);
  fileInput.value = "";
});

const navLinks = [...document.querySelectorAll(".sidebar-nav a")];
function setActiveNavigation(hash) {
  for (const link of navLinks) {
    link.classList.toggle("active", link.getAttribute("href") === hash);
  }
}
navLinks.forEach(link => link.addEventListener("click",() => {
  const target = link.getAttribute("href");
  if (target === "#operation-card") {
    processingAction.value = "convert";
    updateProcessingAction();
    renderPendingFiles();
  }
  setActiveNavigation(target);
}));
window.addEventListener("hashchange",() => setActiveNavigation(location.hash || "#workspace"));
setActiveNavigation(location.hash || "#workspace");

fetch("/api/version",{cache:"no-store"}).then(response => {
  if (!response.ok) throw new Error("Version unavailable");
  return response.json();
}).then(info => {
  const versionLabel = $("app-version");
  if (versionLabel) versionLabel.textContent = "v" + info.version +
    (info.commit && info.commit !== "unknown" ? " · " + info.commit.slice(0,7) : "");
}).catch(() => {});

function savedConversionJobs() {
  try {
    const value = JSON.parse(localStorage.getItem(CONVERSION_HISTORY_KEY) || "[]");
    return Array.isArray(value) ? value.filter(job => job && typeof job.id === "string") : [];
  } catch (_) { return []; }
}
function saveConversionJobs(jobs) {
  try { localStorage.setItem(CONVERSION_HISTORY_KEY,JSON.stringify(jobs.slice(-20))); }
  catch (error) { console.warn("Could not save conversion history:",error); }
}
function conversionItem(id,name,initialMessage="Loading job status...") {
  const item = document.createElement("li");
  item.dataset.jobId = id || "";
  const title = document.createElement("div");
  title.className = "name";
  title.textContent = name;
  const identity = document.createElement("div");
  identity.className = "meta job-identity";
  identity.textContent = id ? "Job " + id.slice(0,8) : "Creating job...";
  const meta = document.createElement("div");
  meta.className = "meta job-status";
  meta.textContent = initialMessage;
  const progress = document.createElement("progress");
  progress.max = 100;
  progress.removeAttribute("value");
  progress.setAttribute("aria-label","Conversion progress");
  const actions = document.createElement("div");
  actions.className = "job-actions";
  const activity = document.createElement("details");
  activity.className = "job-activity";
  const activitySummary = document.createElement("summary");
  activitySummary.textContent = "Activity log";
  const activityEvents = document.createElement("ol");
  activityEvents.className = "job-activity-events";
  activity.append(activitySummary,activityEvents);
  activity.addEventListener("toggle",() => {
    if (activity.open) loadJobActivity(item);
    else if (item._activityTimer) {
      window.clearTimeout(item._activityTimer);
      item._activityTimer = null;
    }
  });
  item.append(title,identity,meta,progress,actions,activity);
  conversionList.prepend(item);
  conversionResults.hidden = false;
  updateConversionHistoryState();
  return item;
}
function conversionMeta(item,message,isError=false) {
  const meta = item.querySelector(".job-status");
  meta.textContent = message;
  meta.classList.toggle("err",isError);
}
async function loadJobActivity(item) {
  const activity = item.querySelector(".job-activity");
  const list = item.querySelector(".job-activity-events");
  if (!activity || !list || !item.dataset.jobId) return;
  if (item.dataset.activityLoading === "true") {
    if (item.dataset.terminal === "true") item._activityReload = true;
    return;
  }
  item.dataset.activityLoading = "true";
  try {
    const afterId = Number(item.dataset.activityAfterId || 0);
    const response = await fetch(
      "/api/conversions/" + encodeURIComponent(item.dataset.jobId) +
      "/events?after_id=" + afterId + "&limit=50",
      {cache:"no-store"}
    );
    if (response.status === 404) {
      item.dataset.activityGone = "true";
      throw new Error("This conversion no longer exists.");
    }
    if (!response.ok) throw new Error("Could not load activity log.");
    const payload = await response.json();
    list.querySelectorAll(".job-activity-empty").forEach(row => row.remove());
    for (const event of payload.events || []) {
      const row = document.createElement("li");
      const time = document.createElement("time");
      time.dateTime = event.created_at || "";
      const parsed = event.created_at ? new Date(event.created_at) : null;
      time.textContent = parsed && !Number.isNaN(parsed.getTime())
        ? parsed.toLocaleString() : "";
      const message = document.createElement("span");
      message.textContent = event.message || event.event_type || "Job updated";
      row.append(time,message);
      list.appendChild(row);
    }
    item.dataset.activityAfterId = String(payload.next_after_id || afterId);
    if (!list.children.length) {
      const empty = document.createElement("li");
      empty.className = "job-activity-empty";
      empty.textContent = "No activity recorded yet.";
      list.appendChild(empty);
    }
  } catch (error) {
    list.querySelectorAll(".job-activity-empty").forEach(row => row.remove());
    const failed = document.createElement("li");
    failed.className = "job-activity-empty err";
    failed.textContent = error.message;
    list.appendChild(failed);
  } finally {
    item.dataset.activityLoading = "false";
    if (item._activityReload && activity.open && item.isConnected) {
      item._activityReload = false;
      loadJobActivity(item);
    } else if (
      activity.open && item.dataset.terminal !== "true" &&
      item.dataset.activityGone !== "true" && item.isConnected
    ) {
      item._activityTimer = window.setTimeout(() => loadJobActivity(item),4000);
    }
  }
}
function terminalConversion(status) {
  return ["completed","failed","cancelled"].includes(status);
}
function updateConversionHistoryState() {
  conversionResults.hidden = conversionList.children.length === 0;
  clearConversionHistoryButton.disabled =
    !conversionList.querySelector('li[data-terminal="true"]');
}
function forgetSavedConversion(id) {
  saveConversionJobs(savedConversionJobs().filter(entry => entry.id !== id));
}
async function deleteConversionJob(item,job) {
  if (!window.confirm("Permanently delete this conversion, its uploaded PDF, EPUB, report and intermediate files?")) return;
  const response = await fetch(job.links.delete,{method:"DELETE",cache:"no-store"});
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || "Could not delete conversion.");
  forgetSavedConversion(job.id);
  item.remove();
  updateConversionHistoryState();
}
function addDeleteAction(item,job) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "job-button";
  button.textContent = "Delete";
  button.addEventListener("click",async () => {
    button.disabled = true;
    try { await deleteConversionJob(item,job); }
    catch (error) { conversionMeta(item,error.message,true); button.disabled = false; }
  });
  item.querySelector(".job-actions").appendChild(button);
}
function conversionAction(item,label,url) {
  const link = document.createElement("a");
  link.className = "btn";
  link.textContent = label;
  link.href = url;
  item.querySelector(".job-actions").appendChild(link);
}
function showQualityReport(url) {
  const panel = $("report-panel");
  panel.replaceChildren();
  panel.hidden = false;
  const heading = document.createElement("h2");
  heading.textContent = "Conversion quality report";
  const loading = document.createElement("p");
  loading.className = "meta";
  loading.textContent = "Loading report...";
  panel.append(heading,loading);
  panel.scrollIntoView({behavior:"smooth",block:"start"});
  fetch(url).then(response => {
    if (!response.ok) throw new Error("Could not load quality report.");
    return response.json();
  }).then(report => {
    panel.replaceChildren(heading);
    const job = report.job || {}, output = report.output || {};
    const summary = report.summary || {}, quality = report.content_quality || {};
    const decisions = summary.decisions || {}, sources = summary.result_sources || {};
    const title = document.createElement("p");
    title.className = "meta";
    title.textContent = (job.input_name || "PDF conversion") + " · " +
      (job.total_pages || summary.total_pages || 0) + " pages";
    panel.appendChild(title);
    const stats = document.createElement("div");
    stats.className = "report-stats";
    const values = [
      [(summary.pages_with_results || 0) + "/" + (summary.total_pages || 0),"Pages with results"],
      [Number(output.word_count || 0).toLocaleString(),"Words extracted"],
      [decisions.use_native || 0,"Native text pages"],
      [decisions.ocr_required || 0,"OCR pages"],
      [output.chapter_count || 0,"Chapters"],
      [output.paragraph_count || 0,"Paragraphs"]
    ];
    for (const [value,label] of values) {
      const card = document.createElement("div"), strong = document.createElement("strong");
      const caption = document.createElement("span");
      card.className = "report-stat"; strong.textContent = value; caption.textContent = label;
      card.append(strong,caption); stats.appendChild(card);
    }
    panel.appendChild(stats);
    const coverage = Number(quality.text_page_coverage || 0);
    const coverageTitle = document.createElement("h3");
    coverageTitle.textContent = "Text coverage";
    const coverageText = document.createElement("p");
    coverageText.textContent = Math.round(coverage * 100) + "% · " +
      (quality.pages_with_text || 0) + " pages with text · " +
      (quality.pages_without_text || 0) + " without text";
    const bar = document.createElement("div"), fill = document.createElement("span");
    bar.className = "report-bar"; fill.style.width = Math.max(0,Math.min(100,coverage * 100)) + "%";
    bar.appendChild(fill); panel.append(coverageTitle,coverageText,bar);
    const diagnostics = document.createElement("p");
    diagnostics.className = "meta";
    const confidence = summary.mean_ocr_confidence;
    diagnostics.textContent = "OCR confidence: " +
      (confidence == null ? "n/a" : Number(confidence).toFixed(2) + "%") +
      " · Native: " + (sources.native || 0) + " · Tesseract: " + (sources.tesseract || 0);
    panel.appendChild(diagnostics);
    const aiOcr = report.ai_ocr_corrections || {};
    if (aiOcr.enabled) {
      const aiOcrLine = document.createElement("p");
      aiOcrLine.className = "meta";
      aiOcrLine.textContent = aiOcr.evaluated_paragraphs > 0
        ? "AI OCR text cleanup: " + (aiOcr.corrected_paragraphs || 0) + "/" +
          aiOcr.evaluated_paragraphs + " low-confidence paragraphs corrected" +
          (aiOcr.model ? " (" + aiOcr.model + ")" : "")
        : "AI OCR text cleanup: no low-confidence paragraphs needed correction" +
          (aiOcr.model ? " (" + aiOcr.model + ")" : "");
      panel.appendChild(aiOcrLine);
    }
    const imageStats = report.images || {};
    const imageTitle = document.createElement("h3");
    imageTitle.textContent = "Image preservation";
    const imageDetails = document.createElement("p");
    imageDetails.textContent =
      (imageStats.pages_with_images || 0) + " pages with images · " +
      (imageStats.detected_count || 0) + " detected · " +
      (imageStats.extracted_count || 0) + " extracted";
    const imageStorage = document.createElement("p");
    imageStorage.className = "meta";
    imageStorage.textContent =
      "Not extracted: " + (imageStats.not_extracted_count || 0) +
      " · Missing assets: " + (imageStats.missing_asset_count || 0) +
      " · Extracted data: " + fmt(imageStats.extracted_bytes || 0);
    const imageStatus = document.createElement("p");
    imageStatus.className = "meta";
    imageStatus.textContent = imageStats.status === "embedded"
      ? (imageStats.embedded_in_epub || 0) + " images included in the EPUB · " +
        fmt(imageStats.embedded_bytes || 0) + " embedded data."
      : imageStats.status === "not_yet_embedded"
        ? "Images have been extracted from the PDF but are not yet included in the EPUB."
        : imageStats.status === "no_images"
          ? "No images were included in the EPUB."
          : imageStats.status === "epub_unreadable"
            ? "The generated EPUB could not be inspected for embedded images."
            : imageStats.status === "incomplete"
              ? "Image detection or extraction was incomplete; some source images may be missing."
              : "Image extraction status unavailable.";
    panel.append(imageTitle,imageDetails,imageStorage,imageStatus);
    const duplicateCovers = report.duplicate_covers || imageStats.duplicate_cover_detection || {};
    const duplicateTitle = document.createElement("h3");
    duplicateTitle.textContent = "Duplicate cover check";
    const duplicateSummary = document.createElement("p");
    duplicateSummary.className = "meta";
    const coverCandidate = duplicateCovers.cover_candidate || {};
    const firstPageCheckpointIncomplete = duplicateCovers.status === "incomplete" &&
      !coverCandidate.page_number &&
      Array.isArray(duplicateCovers.warnings) &&
      duplicateCovers.warnings.includes("FIRST_PAGE_IMAGE_CHECKPOINT_INCOMPLETE");
    if (firstPageCheckpointIncomplete) {
      duplicateSummary.textContent =
        "First-page image checkpoint incomplete; duplicate detection was not run and no match counts are available.";
      panel.append(duplicateTitle,duplicateSummary);
    } else if (duplicateCovers.status === "complete" || duplicateCovers.status === "incomplete") {
      duplicateSummary.textContent =
        (duplicateCovers.duplicate_count || 0) + " exact duplicate(s) · " +
        (duplicateCovers.near_duplicate_count || 0) + " possible visual match(es)" +
        (duplicateCovers.status === "incomplete" ? " · scan incomplete" : " · scan complete");
      panel.append(duplicateTitle,duplicateSummary);
      if (coverCandidate.page_number) {
        const candidate = document.createElement("p");
        candidate.className = "meta";
        candidate.textContent = "Cover candidate: source page " + coverCandidate.page_number +
          " · " + Math.round(Number(coverCandidate.classification_confidence || 0) * 100) + "% confidence";
        panel.appendChild(candidate);
      }
      const exactMatches = Array.isArray(duplicateCovers.matches) ? duplicateCovers.matches : [];
      if (exactMatches.length) {
        const exact = document.createElement("p");
        exact.className = "meta";
        exact.textContent = "Byte-identical images on source pages " +
          [...new Set(exactMatches.map(item => item.page_number))].sort((a,b) => a-b).join(", ");
        panel.appendChild(exact);
      }
      const nearMatches = Array.isArray(duplicateCovers.near_matches) ? duplicateCovers.near_matches : [];
      if (nearMatches.length) {
        const near = document.createElement("p");
        near.className = "meta";
        near.textContent = "Possible visual matches on source pages " +
          [...new Set(nearMatches.map(item => item.page_number))].sort((a,b) => a-b).join(", ") +
          " · review manually";
        panel.appendChild(near);
      }
      const safety = document.createElement("p");
      safety.className = "meta";
      safety.textContent = "Detection only: no images were removed automatically.";
      panel.appendChild(safety);
    } else {
      duplicateSummary.textContent = "No high-confidence first-page cover candidate; duplicate detection was not run.";
      panel.append(duplicateTitle,duplicateSummary);
    }
    if (Number(imageStats.optimized_image_count) > 0) {
      const optimization = document.createElement("p");
      optimization.className = "meta";
      optimization.textContent = "Optimized " + imageStats.optimized_image_count +
        " images · Saved " + fmt(imageStats.optimization_saved_bytes || 0);
      panel.appendChild(optimization);
    }
    if (imageStats.detection_complete === false) {
      const imageNote = document.createElement("p");
      imageNote.className = "meta";
      imageNote.textContent = "Image detection is incomplete: " +
        (imageStats.scan_failure_pages || []).length + " scan failures · " +
        (imageStats.missing_checkpoint_pages || []).length + " missing page checkpoints.";
      panel.appendChild(imageNote);
    }
    const structure = report.document_structure || {};
    const structureMeta = report.structure || {};
    const structureTitle = document.createElement("h3");
    structureTitle.textContent = "EPUB structure check";
    const aiStatus = document.createElement("p");
    aiStatus.className = "meta";
    aiStatus.textContent = structureMeta.ai_refined
      ? "Chapter structure: AI-refined" + (structureMeta.ai_model ? " (" + structureMeta.ai_model + ")" : "")
      : "Chapter structure: local heuristics";
    const structureDetails = document.createElement("p");
    structureDetails.className = "meta";
    if (structure.status === "available") {
      const readingOrder = structure.reading_order || {};
      structureDetails.textContent = "Source order: " +
        (readingOrder.status === "review" ? "review needed" : "OK") +
        " · " + (readingOrder.out_of_order_transitions || 0) + " page-order issue(s)" +
        " · " + (readingOrder.out_of_order_paragraph_transitions || 0) + " paragraph-order issue(s)";
      panel.append(structureTitle,aiStatus,structureDetails);
      const duplicateHeadings = structure.duplicate_headings || {};
      if (Number(duplicateHeadings.count) > 0) {
        const duplicateDetails = document.createElement("p");
        duplicateDetails.className = "meta";
        const duplicatePages = [...new Set((duplicateHeadings.occurrences || [])
          .flatMap(item => item.page_numbers || []))].sort((a,b) => a-b);
        duplicateDetails.textContent = "Possible repeated headings: " +
          duplicateHeadings.count + " · Source pages " + duplicatePages.join(", ");
        panel.appendChild(duplicateDetails);
      }
      const pageNumbers = structure.possible_page_number_artifacts || {};
      if (Number(pageNumbers.count) > 0) {
        const pageNumberDetails = document.createElement("p");
        pageNumberDetails.className = "meta";
        pageNumberDetails.textContent = "Possible printed page-number artefacts: " +
          pageNumbers.count + " · Source pages " + (pageNumbers.page_numbers || []).join(", ");
        panel.appendChild(pageNumberDetails);
      }
    } else {
      structureDetails.textContent = "Document structure checks are unavailable.";
      panel.append(structureTitle,aiStatus,structureDetails);
    }
    const textQuality = report.text_quality || {};
    const hyphenation = textQuality.visible_hyphenation || {};
    const textQualityTitle = document.createElement("h3");
    textQualityTitle.textContent = "Text quality";
    const hyphenationDetails = document.createElement("p");
    hyphenationDetails.className = "meta";
    if (!Object.prototype.hasOwnProperty.call(textQuality, "visible_hyphenation")) {
      hyphenationDetails.textContent = "Visible line-end hyphenation check unavailable for this report";
    } else if (hyphenation.status === "complete") {
      const candidatePages = (hyphenation.pages_with_candidates || []).join(", ");
      hyphenationDetails.textContent = "Visible line-end hyphenation: " +
        (hyphenation.candidate_count || 0) + " candidate(s)" +
        (candidatePages ? " · Source pages " + candidatePages : "") +
        " · source text unchanged";
    } else if (hyphenation.status === "incomplete") {
      hyphenationDetails.textContent = "Visible line-end hyphenation check incomplete" +
        (hyphenation.missing_checkpoint_pages && hyphenation.missing_checkpoint_pages.length
          ? " · Missing checkpoints on pages " + hyphenation.missing_checkpoint_pages.join(", ")
          : "");
    } else {
      hyphenationDetails.textContent = "Visible line-end hyphenation check unavailable for this report";
    }
    panel.append(textQualityTitle,hyphenationDetails);
    const warningTitle = document.createElement("h3");
    warningTitle.textContent = "Content warnings";
    const warnings = document.createElement("p");
    const warningItems = [
      ...(Array.isArray(quality.warnings) ? quality.warnings : []),
      ...(Array.isArray(structure.warnings) ? structure.warnings : [])
    ];
    const warningLines = warningItems.map(warning => {
      if (typeof warning === "string") return warning;
      const pages = Array.isArray(warning.page_numbers) && warning.page_numbers.length
        ? " (pages " + warning.page_numbers.join(", ") + ")" : "";
      return (warning.message || warning.code || "Content warning") + pages;
    });
    warnings.textContent = warningLines.length ? warningLines.join(" · ") : "No content warnings.";
    panel.append(warningTitle,warnings);
    const outputInfo = document.createElement("p");
    outputInfo.className = "meta";
    outputInfo.textContent = "EPUB size: " + fmt(output.epub_bytes || 0) +
      " · Source PDF: " + fmt(output.source_pdf_bytes || 0);
    panel.appendChild(outputInfo);
    const actions = document.createElement("div"), print = document.createElement("button");
    actions.className = "report-actions"; print.type = "button";
    print.textContent = "Print / Save as PDF"; print.addEventListener("click",() => window.print());
    actions.appendChild(print); panel.appendChild(actions);
  }).catch(error => { loading.textContent = error.message; loading.className = "meta err"; });
}
function renderConversionJob(item,job) {
  const progress = item.querySelector("progress");
  const actions = item.querySelector(".job-actions");
  actions.replaceChildren();
  const status = job.status;
  const details = job.progress || {};
  item.dataset.terminal = terminalConversion(status) ? "true" : "false";
  if (item.dataset.terminal === "true") {
    if (item._activityTimer) {
      window.clearTimeout(item._activityTimer);
      item._activityTimer = null;
    }
    const activity = item.querySelector(".job-activity");
    if (activity && activity.open) loadJobActivity(item);
  }
  item.querySelector(".name").textContent = job.input_name || item.querySelector(".name").textContent;
  item.querySelector(".job-identity").textContent = "Job " + (job.short_id || job.id.slice(0,8)) +
    (job.completed_at ? " · completed " + new Date(job.completed_at).toLocaleString() : "");
  if (Number(details.total_pages) > 0) {
    const totalPages = Number(details.total_pages);
    const completedPages = Math.max(0,Math.min(Number(details.completed_pages) || 0,totalPages));
    const percentage = Math.round((completedPages / totalPages) * 100);
    progress.max = 100;
    progress.value = percentage;
    progress.setAttribute("aria-label","Conversion progress: " + percentage + "%");
    const current = details.current_page ? " · page " + details.current_page : "";
    conversionMeta(item,status.replaceAll("_"," ") + " · " +
      completedPages + "/" + totalPages + " pages · " + percentage + "%" + current +
      (details.message ? " · " + details.message : ""));
  } else {
    progress.max = 100;
    progress.removeAttribute("value");
    progress.setAttribute("aria-label","Conversion progress");
    conversionMeta(item,status.replaceAll("_"," ") +
      (details.message ? " · " + details.message : ""));
  }
  if (status === "completed") {
    progress.value = progress.max;
    const files = job.files || {};
    const inputSize = Number(files.input_size_bytes);
    const outputSize = Number(files.output_size_bytes);
    if (Number.isFinite(inputSize) && Number.isFinite(outputSize)) {
      const difference = outputSize - inputSize;
      const sizeChange = difference < 0
        ? " · " + fmt(Math.abs(difference)) + " smaller"
        : difference > 0 ? " · " + fmt(difference) + " larger" : " · same size";
      const pageSummary = Number(details.total_pages) > 0
        ? " · " + (details.completed_pages || 0) + "/" + details.total_pages + " pages · " +
          Math.round((Math.max(0,Math.min(Number(details.completed_pages) || 0,Number(details.total_pages))) /
            Number(details.total_pages)) * 100) + "%"
        : "";
      conversionMeta(item,"completed" + pageSummary + " · " +
        String(files.input_format || "pdf").toUpperCase() + " " + fmt(inputSize) +
        " → " + String(files.output_format || "epub").toUpperCase() + " " +
        fmt(outputSize) + sizeChange);
    } else {
      conversionMeta(item,"completed · PDF → EPUB");
    }
    conversionAction(item,"Download EPUB",job.links.download);
    if (job.links && job.links.send_to_cwa) {
      const cwaButton = document.createElement("button");
      cwaButton.type = "button"; cwaButton.className = "job-button";
      cwaButton.textContent = "Send to Calibre-Web";
      cwaButton.addEventListener("click",async () => {
        cwaButton.disabled = true;
        cwaButton.textContent = "Sending...";
        try {
          const response = await fetch(job.links.send_to_cwa,{method:"POST"});
          const body = await response.json().catch(() => ({}));
          if (!response.ok) throw new Error(body.error || "Could not send to Calibre-Web Automated.");
          cwaButton.textContent = "Sent to Calibre-Web";
          conversionMeta(item,body.message || "Sent to Calibre-Web Automated.");
        } catch (error) {
          cwaButton.disabled = false;
          cwaButton.textContent = "Send to Calibre-Web";
          conversionMeta(item,error.message,true);
        }
      });
      actions.appendChild(cwaButton);
    }
    const reportButton = document.createElement("button");
    reportButton.type = "button"; reportButton.className = "job-button";
    reportButton.textContent = "View report";
    reportButton.addEventListener("click",() => showQualityReport(job.links.report));
    actions.appendChild(reportButton);
    conversionAction(item,"JSON report",job.links.report);
    addDeleteAction(item,job);
  } else if (status === "failed") {
    conversionMeta(item,(job.error?.message || "Conversion failed.") +
      (job.error?.code ? " (" + job.error.code + ")" : ""),true);
    addDeleteAction(item,job);
  } else if (status === "cancelled") {
    addDeleteAction(item,job);
  }
  updateConversionHistoryState();
  return terminalConversion(status);
}
async function refreshConversion(item) {
  if (!item.isConnected) return;
  const id = item.dataset.jobId;
  if (!id) return;
  try {
    const response = await fetch("/api/conversions/" + encodeURIComponent(id),{cache:"no-store"});
    if (!response.ok) throw new Error(response.status === 404 ? "Job no longer exists." : "Could not retrieve job status.");
    const job = await response.json();
    const finished = renderConversionJob(item,job);
    const actions = item.querySelector(".job-actions");
    if (!finished) {
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "job-button";
      cancel.textContent = "Cancel";
      cancel.addEventListener("click",async () => {
        cancel.disabled = true;
        try {
          const result = await fetch("/api/conversions/" + encodeURIComponent(id),{method:"DELETE"});
          const updated = await result.json();
          if (!result.ok && result.status !== 409) throw new Error(updated.error || "Cancellation failed.");
          renderConversionJob(item,updated);
          if (!["completed","failed","cancelled"].includes(updated.status)) {
            conversionMeta(item,"Cancellation requested; stopping after the current page.");
          }
        } catch (error) {
          conversionMeta(item,error.message,true);          cancel.disabled = false;
        }
      });
      actions.appendChild(cancel);
      window.setTimeout(() => refreshConversion(item),2000);
    }
  } catch (error) {
    conversionMeta(item,error.message,true);
  }
}
async function submitConversion(file) {
  const item = conversionItem("",file.name,"Submitting...");
  const form = new FormData();
  form.append("file",file);
  form.append("language",$("conversion-language").value);
  try {
    const response = await fetch("/api/conversions",{method:"POST",body:form});
    const job = await response.json();
    if (!response.ok) throw new Error(job.error || "Could not create conversion job.");
    item.dataset.jobId = job.id;
    item.querySelector(".job-identity").textContent = "Job " + job.id.slice(0,8);
    if (item.querySelector(".job-activity")?.open) loadJobActivity(item);
    const saved = savedConversionJobs().filter(entry => entry.id !== job.id);
    saved.push({id:job.id,name:file.name});
    saveConversionJobs(saved);
    refreshConversion(item);
  } catch (error) {
    conversionMeta(item,error.message,true);
    item.querySelector("progress").remove();
  }
}
function updateProcessingAction() {
  const convert = processingAction.value === "convert";
  conversionOptions.hidden = !convert;
  $("epub-settings").hidden = convert;
  $("pdf-settings").hidden = convert;
  actionHint.textContent = convert
    ? "PDF files are converted to reflowable EPUBs. Choose one OCR language per book."
    : "PDF and EPUB files are optimized while preserving their original format.";
}
processingAction.addEventListener("change",() => {
  updateProcessingAction();
  renderPendingFiles();
});
updateProcessingAction();
async function loadConversionHistory() {
  try {
    const response = await fetch("/api/conversions?limit=20",{cache:"no-store"});
    if (!response.ok) throw new Error("Could not load conversion history.");
    const jobs = await response.json();
    conversionList.replaceChildren();
    const saved = [];
    for (const job of jobs.slice().reverse()) {
      const item = conversionItem(job.id,job.input_name || "PDF conversion");
      renderConversionJob(item,job);
      saved.push({id:job.id,name:job.input_name || "PDF conversion"});
      if (!terminalConversion(job.status)) refreshConversion(item);
    }
    saveConversionJobs(saved);
    updateConversionHistoryState();
  } catch (error) {
    console.warn(error.message);
    for (const job of savedConversionJobs()) {
      const item = conversionItem(job.id,job.name || "Previous PDF conversion");
      refreshConversion(item);
    }
  }
}

clearConversionHistoryButton.addEventListener("click",async () => {
  if (!window.confirm("Clear completed, failed and cancelled conversions? Uploaded PDFs, EPUBs, reports and intermediate files will be permanently deleted. Active conversions will be kept.")) return;
  clearConversionHistoryButton.disabled = true;
  try {
    const response = await fetch("/api/conversions/history",{method:"DELETE",cache:"no-store"});
    const body = await response.json();
    if (!response.ok) throw new Error(body.error || "Could not clear conversion history.");
    for (const item of [...conversionList.children]) {
      if (item.dataset.terminal === "true") item.remove();
    }
    const activeIds = new Set([...conversionList.children].map(item => item.dataset.jobId));
    saveConversionJobs(savedConversionJobs().filter(job => activeIds.has(job.id)));
  } catch (error) {
    window.alert(error.message);
  } finally {
    updateConversionHistoryState();
  }
});

loadConversionHistory();

function fmt(bytes) {
  if (bytes >= 1048576) return (bytes / 1048576).toFixed(1) + " MB";
  return Math.max(1,Math.round(bytes / 1024)) + " KB";
}
function outName(name) {
  const extension = name.toLowerCase().endsWith(".pdf") ? ".pdf" : ".epub";
  return name.slice(0,-extension.length) + "-small" + extension;
}
const queue = [];
let busy = false;

async function startSelectedFiles() {
  if (startProcessingButton.disabled) return;
  const files = pendingFiles.slice();
  pendingFiles.length = 0;
  renderPendingFiles();
  if (processingAction.value === "convert") {
    for (const file of files) await submitConversion(file);
    return;
  }
  for (const file of files) {
    const item = document.createElement("li");
    item.dataset.state = "queued";
    item.innerHTML = '<div class="name"></div><div class="meta"></div>';
    item.querySelector(".name").textContent = file.name;
    list.appendChild(item);
    queue.push({file,li:item,settings:settingsForFile(file)});
    setMeta(item,"Queued... (" + fmt(file.size) + ")",false,"queued");
  }
  updateHistory();
  next();
}
startProcessingButton.addEventListener("click",startSelectedFiles);
clearSelectedFilesButton.addEventListener("click",() => {
  pendingFiles.length = 0;
  renderPendingFiles();
});

function settingsForFile(file) {
  if (file.name.toLowerCase().endsWith(".pdf")) {
    return {
      width:$("pdf_width").value,
      height:$("pdf_height").value,
      quality:$("pdf_quality").value,
      min_kb:$("pdf_min_kb").value,
      gray:$("pdf_gray").checked ? "1" : "0",
      pdf_mode:pdfMode.value,
      pdf_dpi:$("pdf_dpi").value
    };
  }
  return {
    width:$("epub_width").value,
    height:$("epub_height").value,
    quality:$("epub_quality").value,
    min_kb:$("epub_min_kb").value,
    gray:$("epub_gray").checked ? "1" : "0"
  };
}
function updateHistory() {
  results.hidden = false;
  $("empty-history").hidden = list.children.length > 0;
  clearButton.disabled = !list.querySelector('li[data-state="done"], li[data-state="error"]');
}
function clearHistory() {
  const finished = list.querySelectorAll('li[data-state="done"], li[data-state="error"]');
  for (const item of finished) {
    const link = item.querySelector("a.btn");
    if (link && link.href.startsWith("blob:")) URL.revokeObjectURL(link.href);
    item.remove();
  }
  updateHistory();
}
clearButton.addEventListener("click",clearHistory);

function renderPendingFiles() {
  selectedFilesList.replaceChildren();
  let hasInvalid = false;
  pendingFiles.forEach((file,index) => {
    const name = file.name.toLowerCase();
    const supported = name.endsWith(".pdf") || name.endsWith(".epub");
    const compatible = supported &&
      (processingAction.value !== "convert" || name.endsWith(".pdf"));
    hasInvalid ||= !compatible;
    const item = document.createElement("li");
    item.className = "selected-file" + (compatible ? "" : " invalid");
    const details = document.createElement("div");
    const title = document.createElement("div");
    title.className = "name";
    title.textContent = file.name;
    const meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent = fmt(file.size) + (compatible ? "" :
      (supported ? " · PDF-to-EPUB accepts PDF files only" : " · Unsupported file type"));
    details.append(title,meta);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "Remove";
    remove.setAttribute("aria-label","Remove " + file.name);
    remove.addEventListener("click",() => {
      pendingFiles.splice(index,1);
      renderPendingFiles();
    });
    item.append(details,remove);
    selectedFilesList.appendChild(item);
  });
  selectionPanel.hidden = pendingFiles.length === 0;
  startProcessingButton.disabled = pendingFiles.length === 0 || hasInvalid;
  selectionHint.textContent = hasInvalid
    ? "Remove unsupported files or choose the matching operation before starting."
    : (processingAction.value === "convert"
      ? "Ready to create reflowable EPUBs. OCR starts only after you press Start processing."
      : "Ready to optimize the selected files. Processing starts only after you press Start processing.");
}
function addFiles(files) {
  for (const file of files) {
    const name = file.name.toLowerCase();
    if (!name.endsWith(".epub") && !name.endsWith(".pdf")) continue;
    pendingFiles.push(file);
  }
  renderPendingFiles();
}
function setMeta(item,message,isError,state) {
  const meta = item.querySelector(".meta");
  if (!meta) return;
  meta.textContent = message;
  meta.classList.toggle("err",Boolean(isError));
  if (state) item.dataset.state = state;
  updateHistory();
}
function next() {
  if (busy || !queue.length) return;
  busy = true;
  const {file,li,settings} = queue.shift();
  const form = new FormData();
  form.append("file",file);
  for (const [key,value] of Object.entries(settings)) form.append(key,value);

  const bar = document.createElement("progress");
  bar.max = 100;
  bar.value = 0;
  li.appendChild(bar);
  setMeta(li,"Uploading...",false,"uploading");

  const xhr = new XMLHttpRequest();
  xhr.open("POST","shrink");
  xhr.responseType = "blob";
  xhr.upload.onprogress = (event) => {
    if (event.lengthComputable) bar.value = (event.loaded / event.total) * 100;
  };
  xhr.upload.onload = () => {
    bar.removeAttribute("value");
    setMeta(li,"Processing... this may take a moment.",false,"processing");
  };
  xhr.onload = async () => {
    bar.remove();
    if (xhr.status === 200) {
      const before = Number(xhr.getResponseHeader("X-Original-Size")) || file.size;
      const after = Number(xhr.getResponseHeader("X-New-Size")) || xhr.response.size;
      const percent = Math.round(100 - (after / before) * 100);
      const change = percent > 0 ? "(-" + percent + "%)" : percent < 0 ? "(+" + Math.abs(percent) + "% larger)" : "(same size)";
      setMeta(li,fmt(before) + " → " + fmt(after) + "  " + change,false,"done");
      const actions = document.createElement("div");
      actions.className = "job-actions";
      const link = document.createElement("a");
      link.className = "btn";
      link.textContent = "Download";
      link.href = URL.createObjectURL(xhr.response);
      link.download = outName(file.name);
      actions.appendChild(link);
      if (document.body.dataset.cwaEnabled === "true") {
        const cwaButton = document.createElement("button");
        cwaButton.type = "button";
        cwaButton.className = "job-button";
        cwaButton.textContent = "Send to Calibre-Web";
        cwaButton.addEventListener("click",async () => {
          cwaButton.disabled = true;
          cwaButton.textContent = "Sending...";
          try {
            const cwaForm = new FormData();
            cwaForm.append("file",xhr.response,outName(file.name));
            const response = await fetch("send-to-cwa",{method:"POST",body:cwaForm});
            const body = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(body.error || "Could not send to Calibre-Web Automated.");
            cwaButton.textContent = "Sent to Calibre-Web";
            setMeta(li,body.message || "Sent to Calibre-Web Automated.",false,"done");
          } catch (error) {
            cwaButton.disabled = false;
            cwaButton.textContent = "Send to Calibre-Web";
            setMeta(li,error.message,true,"done");
          }
        });
        actions.appendChild(cwaButton);
      }
      li.appendChild(actions);
    } else {
      let message = "Failed (" + xhr.status + ").";
      try { message = JSON.parse(await xhr.response.text()).error || message; } catch (_) {}
      setMeta(li,message,true,"error");
    }
    busy = false;
    updateHistory();
    next();
  };
  xhr.onerror = () => {
    bar.remove();
    setMeta(li,"Connection lost.",true,"error");
    busy = false;
    updateHistory();
    next();
  };
  xhr.send(form);
}
</script>
</body>
</html>
"""