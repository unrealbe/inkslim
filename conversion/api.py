"""Public HTTP API for asynchronous PDF-to-EPUB conversion jobs."""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from uuid import UUID

from flask import Blueprint, current_app, jsonify, request, send_file, url_for

from .config import ConversionConfig
from .epub.validation import validate_epub
from .language import normalize_language_selection
from .models import Job, JobStatus
from .pdf.analyzer import PdfAnalysisError, open_pdf_document
from .storage import InvalidJobStateError, JobNotFoundError, JobStore, StorageQuotaExceededError

logger = logging.getLogger(__name__)
conversion_api = Blueprint("conversion_api", __name__, url_prefix="/api/conversions")


def _store() -> JobStore:
    store = current_app.extensions.get("conversion_store")
    if store is None:
        config = ConversionConfig.from_env()
        config.data_dir.mkdir(parents=True, exist_ok=True)
        store = JobStore(config.database_path, config.jobs_dir, max_storage_bytes=config.max_conversion_storage_mb * 1024 * 1024, retention_hours=config.job_retention_hours)
        current_app.extensions["conversion_store"] = store
    return store


def _job_or_404(job_id: str) -> Job | tuple:
    try:
        normalized = str(UUID(job_id))
        job = _store().get_job(normalized)
    except (ValueError, TypeError, AttributeError):
        job = None
    if job is None:
        return jsonify(error="Conversion job not found."), 404
    return job


def cwa_ingest_dir() -> Path | None:
    configured = current_app.config.get("CWA_INGEST_DIR")
    if configured is not None:
        raw = str(configured).strip()
        return Path(raw).expanduser() if raw else None
    return ConversionConfig.from_env().cwa_ingest_dir


def write_to_cwa_ingest(ingest_dir: Path, target_name: str, writer) -> Path:
    """Atomically write an output file into the CWA hot folder using a .tmp staging file."""
    target_path = ingest_dir / Path(target_name).name
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=ingest_dir,
            prefix=".inkslim-",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            writer(temp_file)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, target_path)
    except OSError:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
        raise
    return target_path


def _job_json(job: Job) -> dict:
    try:
        input_size = Path(job.input_path).stat().st_size
    except OSError:
        input_size = None
    try:
        output_size = Path(job.output_path).stat().st_size if job.output_path else None
    except OSError:
        output_size = None
    links = {
        "self": url_for("conversion_api.get_conversion", job_id=job.id),
        "download": url_for("conversion_api.download_conversion", job_id=job.id),
        "report": url_for("conversion_api.download_report", job_id=job.id),
        "delete": url_for("conversion_api.delete_conversion_history", job_id=job.id),
    }
    if cwa_ingest_dir() is not None:
        links["send_to_cwa"] = url_for("conversion_api.send_to_cwa", job_id=job.id)
    payload = {
        "id": job.id,
        "short_id": job.id.split("-", 1)[0],
        "input_name": job.input_name,
        "files": {
            "input_format": Path(job.input_name).suffix.lower().lstrip(".") or None,
            "output_format": "epub",
            "input_size_bytes": input_size,
            "output_size_bytes": output_size,
        },
        "status": job.status.value,
        "language": job.language,
        "progress": {
            "completed_pages": job.completed_pages,
            "total_pages": job.total_pages,
            "current_page": job.current_page,
            "message": job.progress_message,
        },
        "error": (
            {"code": job.error_code, "message": job.error_message}
            if job.status is JobStatus.FAILED else None
        ),
        "created_at": job.created_at,
        "updated_at": job.updated_at,
        "started_at": job.started_at,
        "completed_at": job.completed_at,
        "cancellation_requested": job.cancellation_requested,
        "links": links,
    }
    return payload


def _completed_file(job: Job, stored_path: str | None, filename: str):
    if job.status is not JobStatus.COMPLETED:
        return None, (jsonify(error="The conversion has not completed."), 409)
    if not stored_path:
        return None, (jsonify(error="The requested output is not available."), 404)
    try:
        workspace = _store().workspace(job.id)
        root = workspace.output_dir.resolve(strict=True)
        path = Path(stored_path).resolve(strict=True)
        path.relative_to(root)
        if not path.is_file() or path.is_symlink():
            raise ValueError("Not a regular output file")
    except (OSError, ValueError, RuntimeError):
        return None, (jsonify(error="The requested output is not available."), 404)
    return path, None


def _no_store(response):
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@conversion_api.get("")
def list_conversions():
    try:
        limit = min(max(int(request.args.get("limit", "20")), 1), 100)
    except ValueError:
        return jsonify(error="limit must be an integer"), 400
    response = jsonify([_job_json(job) for job in _store().list_jobs(limit)])
    return _no_store(response)


@conversion_api.delete("/history")
def clear_conversion_history():
    try:
        removed = _store().clear_terminal_jobs()
    except (OSError, ValueError):
        logger.exception("Could not clear conversion history")
        return jsonify(error="Conversion history could not be cleared."), 500
    return _no_store(jsonify(removed=removed))


@conversion_api.post("")
def create_conversion():
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return jsonify(error="A PDF file is required in the 'file' field."), 400
    if Path(upload.filename).suffix.lower() != ".pdf":
        return jsonify(error="Only PDF files are supported for conversion."), 400

    try:
        language = normalize_language_selection(request.form.get("language", "eng"))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400

    max_pages = current_app.config.get("CONVERSION_MAX_PDF_PAGES", 5000)
    with tempfile.TemporaryDirectory(prefix="inkslim-upload-") as temp_dir:
        source = Path(temp_dir) / "upload.pdf"
        upload.save(source)
        if source.stat().st_size == 0:
            return jsonify(error="The uploaded PDF is empty."), 422
        try:
            with open_pdf_document(source) as document:
                page_count = len(document)
                if page_count < 1:
                    return jsonify(error="The PDF does not contain any pages."), 422
                if max_pages and page_count > max_pages:
                    return jsonify(error=f"PDF exceeds maximum page limit of {max_pages}."), 422
        except PdfAnalysisError as exc:
            return jsonify(error=exc.public_message, code=exc.code), 422

        try:
            config = ConversionConfig.from_env()
            store = _store()
            store.cleanup_expired_jobs(config.job_retention_hours)
            job = store.create_job(source, Path(upload.filename).name, language)
        except StorageQuotaExceededError as exc:
            return jsonify(error=str(exc), code="STORAGE_QUOTA_EXCEEDED"), 507
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception:
            logger.exception("Could not create PDF conversion job")
            return jsonify(error="The conversion job could not be created."), 500

    response = jsonify(_job_json(job))
    response.status_code = 201
    response.headers["Location"] = url_for("conversion_api.get_conversion", job_id=job.id)
    return response


@conversion_api.get("/<job_id>")
def get_conversion(job_id: str):
    job = _job_or_404(job_id)
    if isinstance(job, tuple):
        return job
    return _no_store(jsonify(_job_json(job)))


@conversion_api.get("/<job_id>/events")
def get_conversion_events(job_id: str):
    job = _job_or_404(job_id)
    if isinstance(job, tuple):
        return _no_store(job[0]), job[1]
    try:
        after_id = int(request.args.get("after_id", "0"))
        limit = int(request.args.get("limit", "50"))
        if not 0 <= after_id <= 9_223_372_036_854_775_807:
            raise ValueError
        if not 1 <= limit <= 100:
            raise ValueError
        events = _store().list_job_events(job.id, after_id=after_id, limit=limit)
    except ValueError:
        return _no_store(jsonify(error="after_id must be non-negative and limit must be between 1 and 100.")), 400
    except JobNotFoundError:
        return _no_store(jsonify(error="Conversion job not found.")), 404
    next_after_id = events[-1]["id"] if events else after_id
    return _no_store(jsonify(events=events, next_after_id=next_after_id))


@conversion_api.delete("/<job_id>")
def cancel_conversion(job_id: str):
    job = _job_or_404(job_id)
    if isinstance(job, tuple):
        return job
    try:
        cancelled = _store().request_cancel(job.id)
    except JobNotFoundError:
        return jsonify(error="Conversion job not found."), 404
    except InvalidJobStateError:
        return jsonify(error="The conversion job cannot be cancelled in its current state."), 409
    updated = _store().get_job(job.id)
    response = jsonify(_job_json(updated))
    response.status_code = 200 if cancelled else 409
    return response


@conversion_api.delete("/<job_id>/history")
def delete_conversion_history(job_id: str):
    job = _job_or_404(job_id)
    if isinstance(job, tuple):
        return job
    try:
        deleted = _store().delete_job(job.id)
    except InvalidJobStateError:
        return _no_store(jsonify(
            error="Active conversions must be cancelled before deletion."
        )), 409
    except (OSError, ValueError):
        logger.exception("Could not delete conversion job %s", job.id)
        return _no_store(jsonify(error="The conversion could not be deleted.")), 500
    if not deleted:
        return _no_store(jsonify(error="Conversion job not found.")), 404
    return _no_store(jsonify(deleted=True, id=job.id))


@conversion_api.get("/<job_id>/download")
def download_conversion(job_id: str):
    job = _job_or_404(job_id)
    if isinstance(job, tuple):
        return job
    path, error = _completed_file(job, job.output_path, "epub")
    if error:
        return error
    if validate_epub(path):
        logger.error("Completed conversion %s has an invalid EPUB output", job.id)
        return jsonify(error="The generated EPUB is not available."), 404
    response = send_file(
        path,
        mimetype="application/epub+zip",
        as_attachment=True,
        download_name=path.name,
        conditional=False,
        etag=False,
    )
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@conversion_api.get("/<job_id>/report")
def download_report(job_id: str):
    job = _job_or_404(job_id)
    if isinstance(job, tuple):
        return job
    path, error = _completed_file(job, job.report_path, "report")
    if error:
        return error
    try:
        with path.open("r", encoding="utf-8") as stream:
            report = json.load(stream)
        if not isinstance(report, dict):
            raise ValueError("Report root must be an object")
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return jsonify(error="The conversion report is not available."), 404
    response = send_file(
        path,
        mimetype="application/json",
        as_attachment=True,
        download_name=f"quality-report-{job.id[:8]}.json",
        conditional=False,
        etag=False,
    )
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@conversion_api.post("/<job_id>/send-to-cwa")
def send_to_cwa(job_id: str):
    ingest_dir = cwa_ingest_dir()
    if ingest_dir is None:
        return jsonify(error="Calibre-Web Automated ingest folder is not configured."), 503
    if not ingest_dir.is_dir():
        return jsonify(error="Calibre-Web Automated ingest folder is not available."), 503

    job = _job_or_404(job_id)
    if isinstance(job, tuple):
        return job
    path, error = _completed_file(job, job.output_path, "epub")
    if error:
        return error
    if validate_epub(path):
        logger.error("Completed conversion %s has an invalid EPUB output", job.id)
        return jsonify(error="The generated EPUB is not available."), 404

    try:
        target_path = write_to_cwa_ingest(
            ingest_dir,
            path.name,
            lambda dest: _copy_path(path, dest),
        )
    except OSError:
        logger.exception("Could not copy EPUB for job %s to CWA ingest dir %s", job.id, ingest_dir)
        return jsonify(error="Could not copy the EPUB to Calibre-Web Automated."), 500

    return _no_store(jsonify(
        sent=True,
        filename=target_path.name,
        message=f"Sent {target_path.name} to Calibre-Web Automated.",
    ))


def _copy_path(source_path: Path, dest_file) -> None:
    with source_path.open("rb") as source_file:
        shutil.copyfileobj(source_file, dest_file)
