"""Emails each generated report to the desk inbox via Resend.

Delivery is deliberately best-effort: a send that fails must never cost the
caller the PDF it just paid a synthesis call for. Every entry point returns a
result dict — `{"sent": bool, "id": str, "error": str, "skipped": str}` — rather
than raising, and the caller decides how loudly to surface it.
"""

from __future__ import annotations

import base64
import html
import os
from datetime import date
from typing import Any

from . import config

DEFAULT_TO = "Info@tencapital.group"
# Must be an address on a Resend-verified domain; tencapital.group is verified.
DEFAULT_FROM = "TEN Capital Analyst <reports@tencapital.group>"


def is_enabled() -> bool:
    """True when a Resend key is present and delivery has not been switched off."""
    if os.getenv("EMAIL_REPORTS", "1").strip().lower() in {"0", "false", "no", "off"}:
        return False
    return bool((os.getenv("RESEND_API_KEY") or "").strip())


def recipients() -> list[str]:
    """Addresses the report is delivered to, comma-separated in REPORT_EMAIL_TO."""
    raw = (os.getenv("REPORT_EMAIL_TO") or DEFAULT_TO).strip()
    return [address.strip() for address in raw.split(",") if address.strip()]


def sender() -> str:
    """The From address. Its domain must be verified in Resend."""
    return (os.getenv("RESEND_FROM") or DEFAULT_FROM).strip()


def reply_to() -> list[str]:
    """Where replies should land.

    `reports@` is a sending identity on the verified domain, not necessarily a
    mailbox, so a reply to it could bounce. Replies default to the same desk
    inbox the reports are delivered to; REPORT_REPLY_TO overrides.
    """
    raw = (os.getenv("REPORT_REPLY_TO") or "").strip()
    if raw:
        return [address.strip() for address in raw.split(",") if address.strip()]
    return recipients()


def _content_type(filename: str) -> str:
    """Attachment MIME type, inferred from the extension."""
    if filename.lower().endswith(".docx"):
        return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    return "application/pdf"


def _default_sections(report: dict[str, Any]) -> list[tuple[str, str]]:
    """The one-pager's sections, used when the caller names none."""
    return [
        (heading, (report.get(key) or config.MISSING).strip())
        for key, heading, _zone in config.SECTIONS
    ]


def _summary_rows(meta: dict[str, Any]) -> list[tuple[str, str]]:
    """The run facts worth seeing above the fold, in display order."""
    rows = [
        ("Slides read", str(meta.get("slide_count", "—"))),
        ("Pages", str(meta.get("pages", "—"))),
        ("Synthesis", f"{meta.get('seconds', 0):.0f}s" if meta.get("seconds") else "—"),
        ("Model", meta.get("model", config.LLM_MODEL)),
        ("Source", meta.get("source", "—")),
    ]
    if meta.get("guideline"):
        rows.append(("Guideline", meta["guideline"]))
    return rows


def build_subject(report: dict[str, str], meta: dict[str, Any]) -> str:
    """Subject line: company, stage and coverage at a glance."""
    company = report.get("company_name") or "Unnamed company"
    missing = meta.get("missing") or []
    coverage = f" · {len(missing)} gap{'s' if len(missing) != 1 else ''}" if missing else ""
    return f"Analyst report — {company}{coverage}"


def build_text(
    report: dict[str, Any],
    meta: dict[str, Any],
    sections: list[tuple[str, str]] | None = None,
) -> str:
    """Plain-text alternative, for clients that will not render HTML."""
    lines = [
        build_subject(report, meta),
        "",
        f"{report.get('sector', '')} · {report.get('stage', '')}".strip(" ·"),
        "",
    ]
    lines += [f"{label}: {value}" for label, value in _summary_rows(meta)]
    missing = meta.get("missing") or []
    lines.append(
        "Unsupported by the deck: " + (", ".join(missing) if missing else "none")
    )
    lines.append("")
    for heading, value in (sections or _default_sections(report)):
        lines += [heading.upper(), value, ""]
    lines.append("The full analyst report PDF is attached.")
    lines.append(f"{config.FIRM_NAME} · {config.DISCLAIMER} [S4] = slide 4 of the deck.")
    return "\n".join(lines)


def build_html(
    report: dict[str, Any],
    meta: dict[str, Any],
    sections: list[tuple[str, str]] | None = None,
) -> str:
    """Brand-styled HTML body carrying the whole analysis, not just a link.

    Table-based and inline-styled on purpose: email clients strip <style>
    blocks, flexbox and grid.
    """
    esc = html.escape
    company = esc(report.get("company_name") or "Unnamed company")
    tag = esc(" · ".join(
        part for part in (report.get("sector"), report.get("stage"))
        if part and part != config.MISSING
    ))
    missing = meta.get("missing") or []

    facts = "".join(
        f'<tr><td style="padding:2px 16px 2px 0;color:#7E90A8;font-size:12px;">{esc(label)}</td>'
        f'<td style="padding:2px 0;color:#1B1F27;font-size:12px;font-weight:600;">{esc(value)}</td></tr>'
        for label, value in _summary_rows(meta)
    )

    coverage = (
        '<div style="margin:16px 0 0;padding:10px 12px;border-radius:6px;'
        'background:#FDF3E3;border-left:3px solid #F3A22A;color:#7A5A1E;'
        'font:400 12px/1.5 Helvetica,Arial,sans-serif;">'
        f'{len(missing)} section{"s" if len(missing) != 1 else ""} not supported by the deck: '
        f'{esc(", ".join(missing))}</div>'
        if missing
        else '<div style="margin:16px 0 0;padding:10px 12px;border-radius:6px;'
        'background:#EAF7F6;border-left:3px solid #35BEBB;color:#1D6360;'
        'font:400 12px/1.5 Helvetica,Arial,sans-serif;">'
        "Every section was supported by the deck.</div>"
    )

    blocks = []
    for heading, value in (sections or _default_sections(report)):
        is_missing = value == config.MISSING
        looks_bulleted = any(
            line.strip().startswith(("-", "*", "•")) for line in value.splitlines()
        )
        if is_missing:
            body = f'<em style="color:#8A8F98;">{esc(value)}</em>'
        elif looks_bulleted:
            items = "".join(
                f'<li style="margin:0 0 4px;">{esc(line.strip().lstrip("-*• "))}</li>'
                if line.strip().startswith(("-", "*", "•"))
                # A label above the bullets, e.g. "Inferred from the deck:".
                else f'<li style="margin:0 0 4px -18px;list-style:none;">{esc(line.strip())}</li>'
                for line in value.splitlines()
                if line.strip()
            )
            body = f'<ul style="margin:0;padding-left:18px;">{items}</ul>'
        else:
            body = "<br>".join(esc(line) for line in value.splitlines() if line.strip())
        blocks.append(
            '<tr><td style="padding:14px 0 0;">'
            f'<div style="font:600 11px/1.4 Helvetica,Arial,sans-serif;letter-spacing:.08em;'
            f'text-transform:uppercase;color:#0A2342;">{esc(heading)}</div>'
            '<div style="height:1px;background:#E3E8EF;margin:5px 0 7px;"></div>'
            f'<div style="font:400 13px/1.55 Helvetica,Arial,sans-serif;color:#1B1F27;">{body}</div>'
            "</td></tr>"
        )

    return f"""\
<!doctype html>
<html><body style="margin:0;padding:24px 12px;background:#F2F4F7;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:640px;margin:0 auto;background:#FFFFFF;border:1px solid #E3E8EF;border-radius:10px;overflow:hidden;">
  <tr><td style="background:#0A2342;padding:22px 26px;">
    <div style="font:700 19px/1.3 Helvetica,Arial,sans-serif;color:#FFFFFF;">{company}</div>
    <div style="font:400 12px/1.5 Helvetica,Arial,sans-serif;color:#B9C6D8;margin-top:5px;">{tag}</div>
  </td></tr>
  <tr><td style="padding:22px 26px 0;">
    <div style="font:600 11px/1.4 Helvetica,Arial,sans-serif;letter-spacing:.08em;text-transform:uppercase;color:#5A6472;">Run summary</div>
    <table role="presentation" cellpadding="0" cellspacing="0" style="margin-top:9px;font-family:Helvetica,Arial,sans-serif;">{facts}</table>
    {coverage}
  </td></tr>
  <tr><td style="padding:6px 26px 0;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{"".join(blocks)}</table></td></tr>
  <tr><td style="padding:22px 26px 24px;">
    <div style="height:1px;background:#E3E8EF;margin-bottom:14px;"></div>
    <div style="font:400 11px/1.6 Helvetica,Arial,sans-serif;color:#8A8F98;">
      The full analyst report PDF is attached.<br>
      {esc(config.FIRM_NAME)} · {esc(config.DISCLAIMER)} [S4] = slide 4 of the deck.
    </div>
  </td></tr>
</table>
</body></html>"""


def send_report(
    pdf_bytes: bytes,
    filename: str,
    report: dict[str, str],
    meta: dict[str, Any] | None = None,
    body_sections: list[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Email the report and its attachment. Never raises — returns an outcome dict.

    `body_sections` lets a caller choose what is quoted inline as (heading, text)
    pairs; the one-pager's own sections are used when it is omitted.
    """
    meta = dict(meta or {})
    meta.setdefault("model", config.LLM_MODEL)
    meta.setdefault("date", date.today().isoformat())

    if not is_enabled():
        reason = (
            "delivery disabled via EMAIL_REPORTS"
            if (os.getenv("RESEND_API_KEY") or "").strip()
            else "RESEND_API_KEY is not set"
        )
        return {"sent": False, "skipped": reason}

    to = recipients()
    if not to:
        return {"sent": False, "skipped": "REPORT_EMAIL_TO is empty"}

    try:
        import resend

        resend.api_key = os.environ["RESEND_API_KEY"].strip()
        response = resend.Emails.send(
            {
                "from": sender(),
                "to": to,
                "reply_to": reply_to(),
                "subject": build_subject(report, meta),
                "html": build_html(report, meta, body_sections),
                "text": build_text(report, meta, body_sections),
                "attachments": [
                    {
                        "filename": filename,
                        "content": base64.b64encode(pdf_bytes).decode("ascii"),
                        "content_type": _content_type(filename),
                    }
                ],
            }
        )
    except Exception as error:
        return {"sent": False, "error": f"{type(error).__name__}: {error}", "to": to}

    identifier = response.get("id") if isinstance(response, dict) else getattr(response, "id", "")
    return {"sent": True, "id": identifier or "", "to": to}
