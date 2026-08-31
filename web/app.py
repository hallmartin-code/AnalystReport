"""Flask front end: upload a pitch deck, get the one-page analyst report back.

Wraps the same pipeline the CLI uses (extractor -> analyzer -> renderer). Run
locally with `python web/app.py`; in production gunicorn serves `app:app`.
"""

from __future__ import annotations

import hmac
import io
import os
import sys
import tempfile
import time
import traceback
from datetime import date
from pathlib import Path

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
from src import analyzer, config, extractor, mailer, renderer  # noqa: E402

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
        },
    }
    if request.args.get("deep"):
        try:
            payload["api"] = analyzer.check_api(config.LLM_MODEL)
        except Exception as error:  # surfaced, not raised: this is a probe
            payload["ok"] = False
            payload["api_error"] = f"{type(error).__name__}: {error}"
    return jsonify(payload)


@app.post("/generate")
def generate():
    """Run the full pipeline on an uploaded deck and return the report PDF."""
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

    deck_suffix = Path(secure_filename(upload.filename)).suffix.lower()
    if deck_suffix not in config.DECK_SUFFIXES:
        return jsonify(
            error=f"Unsupported deck type '{deck_suffix}'. Upload a "
            f"{' or '.join(config.DECK_SUFFIXES)} file."
        ), 400

    guideline_upload = request.files.get("guideline")
    guideline_suffix = ""
    if guideline_upload and guideline_upload.filename:
        guideline_suffix = Path(secure_filename(guideline_upload.filename)).suffix.lower()
        if guideline_suffix not in config.GUIDELINE_SUFFIXES:
            return jsonify(
                error=f"Unsupported guideline type '{guideline_suffix}'. Upload a "
                f"{' or '.join(config.GUIDELINE_SUFFIXES)} file."
            ), 400

    client_name = (request.form.get("client") or "").strip()
    started = time.time()

    with tempfile.TemporaryDirectory() as workspace:
        workspace_path = Path(workspace)
        deck_path = workspace_path / f"pitchdeck{deck_suffix}"
        upload.save(deck_path)

        try:
            deck = extractor.extract_deck(deck_path)
        except Exception as error:
            return jsonify(error=f"Could not read the deck: {error}"), 400

        if not deck["full_text"].strip():
            return jsonify(
                error="No text could be extracted from this deck. If it is a scanned or "
                "image-only PDF, export a text-based version and try again."
            ), 400

        guideline_sections: list[str] = []
        guideline_note = ""
        if guideline_suffix:
            guideline_path = workspace_path / f"guideline{guideline_suffix}"
            guideline_upload.save(guideline_path)
            try:
                guideline_sections = extractor.extract_guideline(guideline_path)["sections"]
            except Exception as error:
                guideline_note = f"Guideline unreadable ({error}); default structure used."

        try:
            report = analyzer.synthesize_report(
                extracted_deck=deck,
                guideline_sections=guideline_sections,
                client_name=client_name,
                model=config.LLM_MODEL,
            )
        except Exception as error:
            app.logger.error("Synthesis failed: %s", traceback.format_exc())
            return jsonify(error=f"Synthesis failed: {type(error).__name__}: {error}"), 502

        out_path = workspace_path / "report.pdf"
        result = renderer.render_report(
            report, out_path, logo=deck.get("logo"), report_date=date.today()
        )
        pdf_bytes = out_path.read_bytes()

    company = report.get("company_name") or client_name or "Company"
    missing = [key for key in config.ALL_KEYS if report.get(key, "").strip() == config.MISSING]
    download_name = f"{_slugify(company)}_analyst_report.pdf"

    # Best-effort delivery: a Resend failure must not cost the analyst the PDF
    # they just waited on, so the outcome is reported, never raised.
    delivery = mailer.send_report(
        pdf_bytes,
        download_name,
        report,
        {
            "slide_count": deck["slide_count"],
            "pages": result["pages"],
            "seconds": time.time() - started,
            "model": config.LLM_MODEL,
            "source": secure_filename(upload.filename),
            "missing": missing,
            "guideline": "attached" if guideline_suffix else "",
        },
    )
    if delivery.get("error"):
        app.logger.error("Report email failed: %s", delivery["error"])
    app.logger.info(
        "Generated %s | slides=%s missing=%s pages=%s in %.1fs%s",
        company,
        deck["slide_count"],
        len(missing),
        result["pages"],
        time.time() - started,
        f" | {guideline_note}" if guideline_note else "",
    )

    response = send_file(
        io.BytesIO(pdf_bytes),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=download_name,
    )
    # Surfaced in the UI so the analyst sees coverage without opening the PDF.
    response.headers["X-Report-Company"] = company
    response.headers["X-Report-Slides"] = str(deck["slide_count"])
    response.headers["X-Report-Missing"] = str(len(missing))
    response.headers["X-Report-Missing-Fields"] = ", ".join(missing)
    response.headers["X-Report-Pages"] = str(result["pages"])
    response.headers["X-Report-Seconds"] = f"{time.time() - started:.0f}"
    if delivery.get("sent"):
        response.headers["X-Report-Emailed"] = ", ".join(delivery.get("to", []))
    elif delivery.get("error"):
        response.headers["X-Report-Email-Error"] = delivery["error"][:200]
    if guideline_note:
        response.headers["X-Report-Note"] = guideline_note
    return response


@app.errorhandler(RequestEntityTooLarge)
def too_large(_error):
    """Return JSON rather than Werkzeug's HTML page, so the UI can show it."""
    return jsonify(error=f"That file is larger than the {MAX_UPLOAD_MB} MB limit."), 413


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", DEFAULT_PORT)), debug=True)
