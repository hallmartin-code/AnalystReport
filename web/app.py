"""Flask front end: upload a pitch deck, get the one-page analyst report back.

Wraps the same pipeline the CLI uses (extractor -> analyzer -> renderer). Run
locally with `python web/app.py`; in production gunicorn serves `app:app`.
"""

from __future__ import annotations

import hmac
import io
import json
import os
import sys
import tempfile
import threading
import time
import traceback
import uuid
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from flask import (  # noqa: E402
    Flask,
    jsonify,
    render_template,
    request,
    send_file,
    send_from_directory,
)
from werkzeug.exceptions import RequestEntityTooLarge  # noqa: E402
from werkzeug.utils import secure_filename  # noqa: E402

# Importing src.config loads ROOT/.env, so the os.getenv calls below see it.
# The load used to sit here, after this import, which was too late for the
# ANALYST_REPORT_* settings config reads at its own import time.
from src import (  # noqa: E402
    analyzer,
    config,
    docx_writer,
    extractor,
    longform,
    mailer,
    renderer,
)

# 8000 is a crowded default on a dev box; Railway overrides this with $PORT.
DEFAULT_PORT = "8010"
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "40"))

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024


def _password_required() -> bool:
    """True when APP_PASSWORD is set, which gates a publicly reachable deploy."""
    return bool(os.getenv("APP_PASSWORD"))


def _password_ok(supplied: str) -> bool:
    """Constant-time comparison against APP_PASSWORD."""
    expected = os.getenv("APP_PASSWORD", "")
    if not expected:
        return True
    return hmac.compare_digest(supplied or "", expected)


def _slugify(name: str) -> str:
    """Filesystem-safe stem for the download filename."""
    import re

    return re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_") or "Company"


@app.get("/")
def index():
    """Serve the upload form."""
    return render_template(
        "index.html",
        deck_accept=",".join(config.DECK_SUFFIXES),
        guideline_accept=",".join(config.GUIDELINE_SUFFIXES),
        max_mb=MAX_UPLOAD_MB,
        model=config.LLM_MODEL,
        needs_password=_password_required(),
        field_count=len(config.ALL_KEYS),
        section_count=len(config.SECTIONS),
        firm=config.FIRM_NAME,
        longform_sections=len(longform.TEMPLATE["sections"]),
        longform_words=longform.TEMPLATE["document"].get("target_words", 5000),
    )


@app.get("/favicon.ico")
def favicon():
    """Serve the icon at the root path browsers and crawlers probe by default."""
    return send_from_directory(
        app.static_folder, "favicon.ico", mimetype="image/vnd.microsoft.icon"
    )


@app.get("/healthz")
def healthz():
    """Readiness probe. Spends no tokens unless ?deep=1 is passed."""
    key_configured = bool((os.getenv("ANTHROPIC_API_KEY") or "").strip())
    payload = {
        "ok": key_configured,
        "api_key_configured": key_configured,
        "model": config.LLM_MODEL,
        "template": config.TEMPLATE.get("template_version"),
        "fields": len(config.ALL_KEYS),
        "password_protected": _password_required(),
        "email": {
            "enabled": mailer.is_enabled(),
            "to": mailer.recipients() if mailer.is_enabled() else [],
            "from": mailer.sender() if mailer.is_enabled() else "",
            "reply_to": mailer.reply_to() if mailer.is_enabled() else [],
        },
    }
    if request.args.get("deep"):
        try:
            payload["api"] = analyzer.check_api(config.LLM_MODEL)
        except Exception as error:  # surfaced, not raised: this is a probe
            payload["ok"] = False
            payload["api_error"] = f"{type(error).__name__}: {error}"
    return jsonify(payload)


# --- Report jobs -------------------------------------------------------------
#
# A long-form report takes about five minutes. Railway's edge proxy gives up on
# a request at roughly that point, so holding the HTTP connection open for the
# whole run fails intermittently: a large upload plus a long synthesis is enough
# to cross the line. Long-form runs therefore return a job id immediately and
# the browser polls for it. The one-pager, at 20-40 seconds, still answers on
# the original request.
#
# The registry is in-process, which is why the service runs a single gunicorn
# worker: a job started in one worker must be visible to the request that polls
# for it.

_JOBS: dict[str, Any] = {}
_JOBS_LOCK = threading.Lock()
_JOB_TTL = 3600.0


class PipelineError(Exception):
    """A failure with a message and HTTP status meant for the caller."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _purge_jobs() -> None:
    """Drop finished jobs, and the report bytes they hold, once they age out."""
    cutoff = time.time() - _JOB_TTL
    with _JOBS_LOCK:
        for job_id in [k for k, v in _JOBS.items() if v.get("created", 0) < cutoff]:
            _JOBS.pop(job_id, None)


def _run_pipeline(
    deck_bytes: bytes,
    deck_suffix: str,
    deck_name: str,
    guideline_bytes: bytes | None,
    guideline_suffix: str,
    client_name: str,
    report_format: str,
) -> dict[str, Any]:
    """Extract, synthesize, render and email. Returns the file and its metadata.

    Raises PipelineError for anything the caller should see as a clean failure.
    """
    started = time.time()
    is_longform = report_format == "longform"

    with tempfile.TemporaryDirectory() as workspace:
        workspace_path = Path(workspace)
        deck_path = workspace_path / f"pitchdeck{deck_suffix}"
        deck_path.write_bytes(deck_bytes)

        try:
            deck = extractor.extract_deck(deck_path)
        except Exception as error:
            raise PipelineError(f"Could not read the deck: {error}", 400) from error

        if not deck["full_text"].strip():
            raise PipelineError(
                "No text could be extracted from this deck. If it is a scanned or "
                "image-only PDF, export a text-based version and try again.",
                400,
            )

        guideline_sections: list[str] = []
        guideline_note = ""
        if guideline_suffix and guideline_bytes:
            guideline_path = workspace_path / f"guideline{guideline_suffix}"
            guideline_path.write_bytes(guideline_bytes)
            try:
                guideline_sections = extractor.extract_guideline(guideline_path)["sections"]
            except Exception as error:
                guideline_note = f"Guideline unreadable ({error}); default structure used."

        try:
            if is_longform:
                report = longform.synthesize(
                    extracted_deck=deck, client_name=client_name, model=config.LLM_MODEL
                )
            else:
                report = analyzer.synthesize_report(
                    extracted_deck=deck,
                    guideline_sections=guideline_sections,
                    client_name=client_name,
                    model=config.LLM_MODEL,
                )
        except Exception as error:
            app.logger.error("Synthesis failed: %s", traceback.format_exc())
            raise PipelineError(
                f"Synthesis failed: {type(error).__name__}: {error}", 502
            ) from error

        if is_longform:
            out_path = workspace_path / "report.docx"
            result = docx_writer.render_docx(report, out_path, report_date=date.today())
        else:
            out_path = workspace_path / "report.pdf"
            result = renderer.render_report(
                report, out_path, logo=deck.get("logo"), report_date=date.today()
            )
        file_bytes = out_path.read_bytes()

    company = report.get("company_name") or client_name or "Company"
    checked = longform.all_text_keys() if is_longform else list(config.ALL_KEYS)
    missing = [k for k in checked if str(report.get(k, "")).strip() == config.MISSING]
    download_name = f"{_slugify(company)}_analyst_report.{'docx' if is_longform else 'pdf'}"

    # The long-form email quotes the sections a partner reads first; the PDF
    # email keeps quoting every one-pager section.
    body_sections = (
        [
            (section["heading"], str(report.get(section["key"], "")))
            for section in longform.TEMPLATE["sections"]
            if section["key"] in ("executive_summary", "key_risks", "conclusion")
        ]
        if is_longform
        else None
    )

    # Best-effort delivery: a Resend failure must not cost the analyst the report
    # they just waited on, so the outcome is reported, never raised.
    delivery = mailer.send_report(
        file_bytes,
        download_name,
        report,
        {
            "slide_count": deck["slide_count"],
            "pages": f"{result['words']:,} words" if is_longform else result["pages"],
            "seconds": time.time() - started,
            "model": config.LLM_MODEL,
            "source": deck_name,
            "missing": missing,
            "guideline": "attached" if guideline_suffix else "",
        },
        body_sections=body_sections,
    )
    if delivery.get("error"):
        app.logger.error("Report email failed: %s", delivery["error"])

    elapsed = time.time() - started
    app.logger.info(
        "Generated %s (%s) | slides=%s missing=%s in %.1fs",
        company,
        report_format,
        deck["slide_count"],
        len(missing),
        elapsed,
    )

    headers = {
        "X-Report-Company": company,
        "X-Report-Slides": str(deck["slide_count"]),
        "X-Report-Missing": str(len(missing)),
        "X-Report-Missing-Fields": ", ".join(missing),
        "X-Report-Pages": (
            f"{result['words']:,} words" if is_longform else str(result["pages"])
        ),
        "X-Report-Format": report_format,
        "X-Report-Seconds": f"{elapsed:.0f}",
    }
    if delivery.get("sent"):
        headers["X-Report-Emailed"] = ", ".join(delivery.get("to", []))
    elif delivery.get("error"):
        headers["X-Report-Email-Error"] = delivery["error"][:200]
    if guideline_note:
        headers["X-Report-Note"] = guideline_note

    return {
        "bytes": file_bytes,
        "download_name": download_name,
        "headers": headers,
        "report": report,
    }


def _file_response(outcome: dict[str, Any]):
    """Turn a pipeline outcome into a download carrying its X-Report-* headers."""
    response = send_file(
        io.BytesIO(outcome["bytes"]),
        mimetype=mailer._content_type(outcome["download_name"]),
        as_attachment=True,
        download_name=outcome["download_name"],
    )
    for key, value in outcome["headers"].items():
        response.headers[key] = value
    return response


@app.post("/generate")
def generate():
    """Validate the upload, then run the pipeline inline or as a background job."""
    if not _password_ok(request.form.get("password", "")):
        return jsonify(error="Incorrect password."), 401

    if not (os.getenv("ANTHROPIC_API_KEY") or "").strip():
        return jsonify(
            error="ANTHROPIC_API_KEY is not configured on the server. Add it in the Railway "
            "service variables (or your local .env) and redeploy."
        ), 503

    upload = request.files.get("deck")
    if upload is None or not upload.filename:
        return jsonify(error="No pitch deck was uploaded."), 400

    deck_name = secure_filename(upload.filename)
    deck_suffix = Path(deck_name).suffix.lower()
    if deck_suffix not in config.DECK_SUFFIXES:
        return jsonify(
            error=f"Unsupported deck type '{deck_suffix}'. Upload a "
            f"{' or '.join(config.DECK_SUFFIXES)} file."
        ), 400

    guideline_upload = request.files.get("guideline")
    guideline_suffix = ""
    guideline_bytes = None
    if guideline_upload and guideline_upload.filename:
        guideline_suffix = Path(secure_filename(guideline_upload.filename)).suffix.lower()
        if guideline_suffix not in config.GUIDELINE_SUFFIXES:
            return jsonify(
                error=f"Unsupported guideline type '{guideline_suffix}'. Upload a "
                f"{' or '.join(config.GUIDELINE_SUFFIXES)} file."
            ), 400
        guideline_bytes = guideline_upload.read()

    client_name = (request.form.get("client") or "").strip()
    report_format = (request.form.get("format") or "onepager").strip().lower()
    if report_format not in ("onepager", "longform"):
        return jsonify(error=f"Unknown report format '{report_format}'."), 400

    deck_bytes = upload.read()
    arguments = (
        deck_bytes,
        deck_suffix,
        deck_name,
        guideline_bytes,
        guideline_suffix,
        client_name,
        report_format,
    )

    if report_format != "longform":
        try:
            outcome = _run_pipeline(*arguments)
        except PipelineError as error:
            return jsonify(error=error.message), error.status
        # Keep the finished report as a completed job so the page can offer
        # PDF and JSON re-downloads without rerunning the analysis.
        _purge_jobs()
        job_id = uuid.uuid4().hex
        outcome["headers"]["X-Report-Job"] = job_id
        with _JOBS_LOCK:
            _JOBS[job_id] = {
                "state": "done",
                "created": time.time(),
                "format": report_format,
                "outcome": outcome,
            }
        return _file_response(outcome)

    _purge_jobs()
    job_id = uuid.uuid4().hex
    with _JOBS_LOCK:
        _JOBS[job_id] = {"state": "running", "created": time.time(), "format": report_format}

    def worker() -> None:
        try:
            outcome = _run_pipeline(*arguments)
            outcome["headers"]["X-Report-Job"] = job_id
            update = {"state": "done", "outcome": outcome}
        except PipelineError as error:
            update = {"state": "error", "error": error.message}
        except Exception as error:  # a crash must end the job, not hang it
            app.logger.error("Job %s crashed: %s", job_id, traceback.format_exc())
            update = {"state": "error", "error": f"{type(error).__name__}: {error}"}
        with _JOBS_LOCK:
            if job_id in _JOBS:
                _JOBS[job_id].update(update)

    threading.Thread(target=worker, name=f"report-{job_id[:8]}", daemon=True).start()
    return jsonify(job=job_id, state="running"), 202


@app.get("/jobs/<job_id>")
def job_status(job_id: str):
    """Report on a background job without transferring the file."""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return jsonify(error="Unknown or expired job."), 404
        payload = {
            "state": job["state"],
            "elapsed": round(time.time() - job["created"]),
            "format": job.get("format", ""),
        }
        if job["state"] == "error":
            payload["error"] = job.get("error", "The report failed.")
        elif job["state"] == "done":
            payload["headers"] = job["outcome"]["headers"]
            payload["download"] = f"/jobs/{job_id}/download"
    return jsonify(payload)


@app.get("/jobs/<job_id>/download")
def job_download(job_id: str):
    """Hand back the finished report."""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return jsonify(error="Unknown or expired job."), 404
        if job["state"] != "done":
            return jsonify(error=f"Job is {job['state']}."), 409
        outcome = job["outcome"]
    return _file_response(outcome)


@app.get("/jobs/<job_id>/json")
def job_json(job_id: str):
    """Hand back the structured report (every section as text) as a JSON download."""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return jsonify(error="Unknown or expired job."), 404
        if job["state"] != "done":
            return jsonify(error=f"Job is {job['state']}."), 409
        outcome = job["outcome"]
    name = Path(outcome["download_name"]).stem + ".json"
    payload = json.dumps(
        {"format": job.get("format", ""), "report": outcome["report"]},
        indent=2,
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return send_file(
        io.BytesIO(payload),
        mimetype="application/json",
        as_attachment=True,
        download_name=name,
    )


@app.errorhandler(RequestEntityTooLarge)
def too_large(_error):
    """Return JSON rather than Werkzeug's HTML page, so the UI can show it."""
    return jsonify(error=f"That file is larger than the {MAX_UPLOAD_MB} MB limit."), 413


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", DEFAULT_PORT)), debug=True)
