from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

import app


def test_conversion_ui_exposes_upload_language_and_job_controls():
    app.AUTH_USER = app.AUTH_PASS = ""
    response = app.app.test_client().get("/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)

    assert 'id="processing-action"' in html
    assert 'value="shrink"' in html
    assert 'value="convert"' in html
    assert 'id="conversion-options"' in html
    assert html.index('id="operation-card"') < html.index('id="drop"')
    assert 'id="selection-panel"' in html
    assert 'id="selected-files"' in html
    assert 'id="start-processing"' in html
    assert 'Start processing' in html
    assert 'href="#operation-card"' in html
    assert 'href="#results"' in html
    assert 'id="empty-history"' in html
    assert 'value="nld+eng"' not in html
    assert 'value="fra+eng"' not in html
    assert 'id="conversion-language"' in html
    assert 'id="report-panel"' in html
    assert 'Visible line-end hyphenation check unavailable for this report' in html
    assert 'Object.prototype.hasOwnProperty.call(textQuality, "visible_hyphenation")' in html
    assert 'Print / Save as PDF' in html
    assert 'View report' in html
    assert 'JSON report' in html
    assert 'id="conversion-drop"' not in html
    assert 'id="conversion-file"' not in html
    assert 'value="auto"' not in html
    assert 'value="eng" selected' in html
    assert '/static/dashboard.css' in html
    assert 'class="sidebar"' in html
    assert 'Your e-book workspace' in html
    assert 'value="nld"' in html
    assert 'value="eng"' in html
    assert 'value="fra"' in html
    assert 'value="deu"' in html
    assert 'id="conversion-list"' in html
    assert 'id="clear-conversion-history"' in html
    assert 'className = "job-activity"' in html
    assert 'Activity log' in html
    assert 'function loadJobActivity(item)' in html
    assert '"/events?after_id="' in html
    assert 'window.setTimeout(() => loadJobActivity(item),4000)' in html
    assert 'PDF-to-EPUB history' in html
    assert 'loadConversionHistory()' in html
    assert 'fetch("/api/conversions?limit=20"' in html
    assert 'addDeleteAction(item,job)' in html
    assert 'Permanently delete this conversion' in html
    assert 'Clear completed, failed and cancelled conversions' in html
    assert 'method:"DELETE"' in html
    assert 'Download EPUB' in html
    assert 'Send to Calibre-Web' in html
    assert 'job.links.send_to_cwa' in html
    assert 'JSON report' in html
    assert '"Pages with results"' in html
    assert 'warning.page_numbers.join(", ")' in html
    assert 'warning.message || warning.code' in html
    assert 'imageStats.embedded_in_epub' in html
    assert 'imageStats.optimization_saved_bytes' in html
    assert 'report.document_structure' in html
    assert 'EPUB structure check' in html
    assert 'Duplicate cover check' in html
    assert 'report.duplicate_covers || imageStats.duplicate_cover_detection' in html
    assert 'no images were removed automatically' in html
    assert "First-page image checkpoint incomplete; duplicate detection was not run" in html
    assert 'Possible repeated headings: ' in html
    assert 'duplicateHeadings.count + " · Source pages " + duplicatePages.join(", ")' in html
    assert '...(Array.isArray(structure.warnings) ? structure.warnings : [])' in html
    assert '(warning.message || warning.code || "Content warning")' in html
    assert 'POSSIBLE_DUPLICATE_HEADINGS' not in html
    assert 'Possible printed page-number artefacts' in html
    assert 'images included in the EPUB' in html
    assert 'files.input_size_bytes' in html
    assert 'completed · PDF' in html



def test_activity_log_fetches_incrementally_and_bounds_polling_errors():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the browser-side activity log")

    app.AUTH_USER = app.AUTH_PASS = ""
    html = app.app.test_client().get("/").get_data(as_text=True)
    match = re.search(
        r"async function loadJobActivity\(item\) \{.*?\n\}\nfunction terminalConversion",
        html,
        re.DOTALL,
    )
    assert match is not None
    loader = match.group(0).split("\nfunction terminalConversion", 1)[0]
    script = f"""
class Element {{
  constructor() {{ this.children = []; this.dataset = {{}}; this.textContent = ""; this.className = ""; }}
  append(...items) {{ for (const item of items) item.parent = this; this.children.push(...items); }}
  appendChild(item) {{ item.parent = this; this.children.push(item); }}
  querySelectorAll(selector) {{
    return selector === ".job-activity-empty"
      ? this.children.filter(item => item.className.includes("job-activity-empty")) : [];
  }}
  remove() {{ if (this.parent) this.parent.children = this.parent.children.filter(item => item !== this); }}
}}
const list = new Element();
const activity = {{open:true}};
const item = {{
  dataset: {{jobId:"job-1",activityAfterId:"0",terminal:"false"}},
  isConnected:true,
  querySelector(selector) {{ return selector === ".job-activity" ? activity : list; }}
}};
let responseMode = "success";
let requestedUrl = "";
let scheduled = 0;
const fetch = async url => {{
  requestedUrl = url;
  if (responseMode === "failure") throw new Error("temporary network failure");
  if (responseMode === "gone") return {{status:404,ok:false}};
  return {{
    status:200,ok:true,
    json:async () => ({{
      events:[{{id:7,event_type:"analyzing",message:"Analyzing",created_at:"2026-12-08T21:00:00+00:00"}}],
      next_after_id:7
    }})
  }};
}};
const document = {{createElement:() => new Element()}};
const window = {{
  setTimeout() {{ scheduled += 1; return scheduled; }},
  clearTimeout() {{}}
}};
{loader}
(async () => {{
  await loadJobActivity(item);
  if (!requestedUrl.includes("after_id=0") || item.dataset.activityAfterId !== "7") {{
    throw new Error("Activity cursor was not fetched and advanced");
  }}
  if (scheduled !== 1 || list.children.length !== 1) {{
    throw new Error("Successful active-job polling was not scheduled correctly");
  }}
  responseMode = "failure";
  await loadJobActivity(item);
  await loadJobActivity(item);
  const errors = list.querySelectorAll(".job-activity-empty");
  if (errors.length !== 1 || !errors[0].className.includes("err")) {{
    throw new Error("Repeated failures accumulated duplicate error rows");
  }}
  const beforeGone = scheduled;
  responseMode = "gone";
  await loadJobActivity(item);
  if (item.dataset.activityGone !== "true" || scheduled !== beforeGone) {{
    throw new Error("Deleted jobs should stop activity polling after HTTP 404");
  }}
}})().catch(error => {{ console.error(error); process.exit(1); }});
"""
    result = subprocess.run([node, "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_quality_report_renderer_displays_structure_warning_as_user_facing_text():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the browser-side report renderer")

    app.AUTH_USER = app.AUTH_PASS = ""
    html = app.app.test_client().get("/").get_data(as_text=True)
    match = re.search(
        r"function showQualityReport\(url\) \{.*?\n\}\nfunction renderConversionJob",
        html,
        re.DOTALL,
    )
    assert match is not None

    report = {
        "job": {"input_name": "sample.pdf", "total_pages": 4},
        "summary": {"pages_with_results": 4, "total_pages": 4, "decisions": {}, "result_sources": {}},
        "content_quality": {"text_page_coverage": 1, "pages_with_text": 4, "pages_without_text": 0},
        "text_quality": {
            "visible_hyphenation": {
                "status": "complete",
                "candidate_count": 2,
                "pages_with_candidates": [2, 4],
            },
        },
        "images": {},
        "duplicate_covers": {
            "status": "complete",
            "cover_candidate": {"page_number": 1, "classification_confidence": 0.91},
            "duplicate_count": 1,
            "matches": [{"page_number": 3, "image_index": 1}],
            "near_duplicate_count": 1,
            "near_matches": [{"page_number": 5, "image_index": 2, "hamming_distance": 2}],
            "removed_count": 0,
            "automatic_removal_enabled": False,
        },
        "document_structure": {
            "status": "available",
            "reading_order": {
            "status": "review",
            "out_of_order_transitions": 0,
            "out_of_order_paragraph_transitions": 1,
        },
            "duplicate_headings": {
                "count": 1,
                "occurrences": [{"occurrence_count": 2, "page_numbers": [2, 4]}],
            },
            "possible_page_number_artifacts": {"count": 0, "page_numbers": []},
            "warnings": [{
                "code": "POSSIBLE_DUPLICATE_HEADINGS",
                "message": "Identical heading text occurs more than once; review whether repeated headings are intentional.",
            }],
        },
        "structure": {
            "heading_count": 3,
            "chapter_count": 3,
            "ai_refined": True,
            "ai_model": "gemini-3.5-flash-lite",
        },
        "ai_ocr_corrections": {
            "enabled": True,
            "applied": True,
            "evaluated_paragraphs": 4,
            "corrected_paragraphs": 2,
            "confidence_threshold": 75.0,
            "model": "gemini-3.5-flash-lite",
        },
        "output": {},
    }
    renderer = match.group(0).split("\nfunction renderConversionJob", 1)[0]
    script = f"""
class Element {{
  constructor(tag) {{ this.tag = tag; this.children = []; this.style = {{}}; this._text = ""; }}
  append(...items) {{ this.children.push(...items); }}
  appendChild(item) {{ this.children.push(item); }}
  replaceChildren(...items) {{ this.children = [...items]; this._text = ""; }}
  scrollIntoView() {{}}
  addEventListener() {{}}
  set textContent(value) {{ this._text = String(value); this.children = []; }}
  get textContent() {{ return this._text + this.children.map(item => item.textContent || "").join(" "); }}
}}
const panel = new Element("section");
const document = {{ createElement: tag => new Element(tag) }};
const window = {{ print() {{}} }};
const $ = () => panel;
const fmt = value => String(value) + " bytes";
const report = {json.dumps(report)};
const fetch = async () => ({{ ok: true, json: async () => report }});
{renderer}
showQualityReport("/report");
setImmediate(() => {{
  const rendered = panel.textContent;
  if (!rendered.includes("1 paragraph-order issue(s)")) {{
    throw new Error("Paragraph reading-order diagnostic was not rendered: " + rendered);
  }}
  if (!rendered.includes("Visible line-end hyphenation: 2 candidate(s) · Source pages 2, 4 · source text unchanged")) {{
    throw new Error("Visible hyphenation diagnostic was not rendered: " + rendered);
  }}
  if (!rendered.includes("Possible repeated headings: 1 · Source pages 2, 4")) {{
    throw new Error("Repeated-heading summary was not rendered: " + rendered);
  }}
  if (!rendered.includes("Identical heading text occurs more than once")) {{
    throw new Error("Structure warning message was not rendered: " + rendered);
  }}
  if (rendered.includes("POSSIBLE_DUPLICATE_HEADINGS")) {{
    throw new Error("Internal warning code leaked into the UI");
  }}
  if (!rendered.includes("Duplicate cover check")) {{
    throw new Error("Duplicate-cover section was not rendered: " + rendered);
  }}
  if (!rendered.includes("Cover candidate: source page 1 · 91% confidence")) {{
    throw new Error("First-page cover candidate and confidence were not rendered: " + rendered);
  }}
  if (!rendered.includes("1 exact duplicate(s) · 1 possible visual match(es) · scan complete")) {{
    throw new Error("Duplicate-cover counts were not rendered: " + rendered);
  }}
  if (!rendered.includes("Byte-identical images on source pages 3")) {{
    throw new Error("Exact duplicate page was not rendered: " + rendered);
  }}
  if (!rendered.includes("Possible visual matches on source pages 5 · review manually")) {{
    throw new Error("Near-duplicate page was not rendered: " + rendered);
  }}
  if (!rendered.includes("Detection only: no images were removed automatically.")) {{
    throw new Error("Non-destructive detection notice was not rendered: " + rendered);
  }}
  if (!rendered.includes("Chapter structure: AI-refined (gemini-3.5-flash-lite)")) {{
    throw new Error("AI structure refinement status was not rendered: " + rendered);
  }}
  if (!rendered.includes("AI OCR text cleanup: 2/4 low-confidence paragraphs corrected (gemini-3.5-flash-lite)")) {{
    throw new Error("AI OCR cleanup status was not rendered: " + rendered);
  }}
}});
"""
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    assert result.returncode == 0


def test_existing_shrink_interface_remains_available():
    app.AUTH_USER = app.AUTH_PASS = ""
    response = app.app.test_client().get("/")
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert 'id="drop"' in html
    assert 'id="file"' in html
    assert html.count('type="file"') == 1
    assert 'id="epub-settings"' in html
    assert 'id="pdf-settings"' in html
    assert 'xhr.open("POST","shrink")' in html


def test_dashboard_stylesheet_is_served():
    app.AUTH_USER = app.AUTH_PASS = ""
    response = app.app.test_client().get("/static/dashboard.css")
    assert response.status_code == 200
    css = response.get_data(as_text=True)
    assert ".app-shell" in css
    assert ".sidebar" in css
    assert "@media(max-width:760px)" in css



def test_version_endpoint_exposes_release_and_commit_metadata(monkeypatch):
    monkeypatch.setattr(app, "APP_VERSION", "0.1.0-dev")
    monkeypatch.setattr(app, "APP_COMMIT", "abcdef1234567890")
    response = app.app.test_client().get("/api/version")
    assert response.status_code == 200
    assert response.get_json() == {
        "version": "0.1.0-dev",
        "commit": "abcdef1234567890",
    }


def test_conversion_progress_status_targets_visible_status_and_shows_percentage():
    app.AUTH_USER = app.AUTH_PASS = ""
    response = app.app.test_client().get("/")
    html = response.get_data(as_text=True)
    assert 'meta.className = "meta job-status"' in html
    assert 'item.querySelector(".job-status")' in html
    assert 'const percentage = Math.round((completedPages / totalPages) * 100);' in html
    assert 'progress.value = percentage;' in html
    assert 'completedPages + "/" + totalPages + " pages · " + percentage + "%"' in html
    assert 'progress.setAttribute("aria-label","Conversion progress: " + percentage + "%")' in html
    assert 'progress.setAttribute("aria-label","Conversion progress")' in html
    assert 'Math.max(0,Math.min(Number(details.completed_pages) || 0,Number(details.total_pages)))' in html


def test_index_reflects_cwa_enabled_flag(monkeypatch):
    app.AUTH_USER = app.AUTH_PASS = ""
    monkeypatch.delenv("CWA_INGEST_DIR", raising=False)
    app.app.config.pop("CWA_INGEST_DIR", None)
    html_disabled = app.app.test_client().get("/").get_data(as_text=True)
    assert 'data-cwa-enabled="false"' in html_disabled

    monkeypatch.setitem(app.app.config, "CWA_INGEST_DIR", "/cwa-book-ingest")
    html_enabled = app.app.test_client().get("/").get_data(as_text=True)
    assert 'data-cwa-enabled="true"' in html_enabled
    assert 'fetch("send-to-cwa",{method:"POST",body:cwaForm})' in html_enabled
