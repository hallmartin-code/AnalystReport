"""Loader for the report structure template.

`templates/report_template.json` is the single source of truth for which fields
exist, which zone they occupy, how long they may be, and how the model should
analyze each one. `config` derives its section tables from here, `analyzer`
takes its per-field guidance from here, and `renderer` takes headings and word
budgets from here — so editing the template changes the report without touching
code.

This module must not import `config`: the dependency runs the other way.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"
TEMPLATE_PATH = TEMPLATE_DIR / "report_template.json"

BODY_ZONES = ("left", "right", "footer")


def load(path: str | Path | None = None) -> dict[str, Any]:
    """Load and validate the structure template."""
    path = Path(path or TEMPLATE_PATH)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise FileNotFoundError(
            f"Report template not found at {path}. Restore it from version control "
            "or point ANALYST_REPORT_TEMPLATE at a copy."
        ) from error
    _validate(data, path)
    return data


def _validate(data: dict[str, Any], path: Path) -> None:
    """Fail loudly on a malformed template rather than rendering a broken page."""
    fields = data.get("fields")
    if not isinstance(fields, list) or not fields:
        raise ValueError(f"{path.name}: 'fields' must be a non-empty list.")

    zone_ids = {zone["id"] for zone in data.get("zones", []) if isinstance(zone, dict)}
    seen: set[str] = set()
    for field in fields:
        for required_key in ("key", "label", "zone", "type"):
            if not field.get(required_key):
                raise ValueError(f"{path.name}: field {field!r} is missing '{required_key}'.")
        key, zone = field["key"], field["zone"]
        if key in seen:
            raise ValueError(f"{path.name}: duplicate field key {key!r}.")
        seen.add(key)
        if zone_ids and zone not in zone_ids:
            raise ValueError(f"{path.name}: field {key!r} names unknown zone {zone!r}.")

    if not any(field["zone"] in BODY_ZONES for field in fields):
        raise ValueError(f"{path.name}: no fields are assigned to a body zone.")


# --- Derived views ----------------------------------------------------------


def fields(template: dict[str, Any]) -> list[dict[str, Any]]:
    """All analyzed fields, in template order."""
    return list(template["fields"])


def fields_in(template: dict[str, Any], zone: str) -> list[dict[str, Any]]:
    """Analyzed fields assigned to `zone`, in template order."""
    return [field for field in template["fields"] if field["zone"] == zone]


def keys(template: dict[str, Any]) -> tuple[str, ...]:
    """Every analyzed field key, in template order."""
    return tuple(field["key"] for field in template["fields"])


def header_keys(template: dict[str, Any]) -> tuple[str, ...]:
    """Keys that populate the header band rather than a body section."""
    return tuple(field["key"] for field in template["fields"] if field["zone"] == "header")


def sections(template: dict[str, Any]) -> tuple[tuple[str, str, str], ...]:
    """Body sections as (key, printed heading, zone) triples."""
    return tuple(
        (field["key"], field["label"], field["zone"])
        for field in template["fields"]
        if field["zone"] in BODY_ZONES
    )


def word_limits(template: dict[str, Any]) -> dict[str, int]:
    """Per-field word ceilings for body sections."""
    return {
        field["key"]: int(field.get("max_words", 60))
        for field in template["fields"]
        if field["zone"] in BODY_ZONES
    }


def guidance(template: dict[str, Any]) -> dict[str, str]:
    """Per-field analysis guidance, used to describe each schema property."""
    return {field["key"]: field.get("guidance", "") for field in template["fields"]}


def rules(template: dict[str, Any]) -> list[str]:
    """The analysis rules the prompt enforces."""
    return list(template.get("rules", []))


def missing_marker(template: dict[str, Any]) -> str:
    """The string rendered where the source does not support a field."""
    return template.get("document", {}).get("missing_marker", "[DATA NOT FOUND]")


def placeholder_report(template: dict[str, Any], company_name: str = "") -> dict[str, str]:
    """A report dict filled with the template's placeholders, not real content.

    Used to render the blank template preview and to sanity-check layout.
    """
    report = {
        field["key"]: field.get("placeholder") or missing_marker(template)
        for field in template["fields"]
    }
    if company_name:
        report["company_name"] = company_name
    return report


# --- Human-readable emission ------------------------------------------------


def to_markdown(template: dict[str, Any]) -> str:
    """Render the template as a structure document, for review and hand-off."""
    document = template.get("document", {})
    lines: list[str] = [
        f"# {template.get('template_name', 'Report Template')}",
        "",
        f"Template version {template.get('template_version', '?')} · "
        f"generated from `templates/report_template.json` — do not edit this file by hand.",
        "",
        template.get("description", ""),
        "",
        "## Document",
        "",
        "| Property | Value |",
        "| --- | --- |",
    ]
    for label, key in (
        ("Page size", "page_size"),
        ("Orientation", "orientation"),
        ("Margin (in)", "margin_in"),
        ("Maximum pages", "max_pages"),
        ("Title", "title_pattern"),
        ("Filename", "filename_pattern"),
        ("Missing-data marker", "missing_marker"),
    ):
        lines.append(f"| {label} | `{document.get(key, '')}` |")

    lines += ["", "## Zones", "", "| Zone | Placement | Style |", "| --- | --- | --- |"]
    for zone in template.get("zones", []):
        lines.append(
            f"| **{zone.get('label', zone['id'])}** (`{zone['id']}`) "
            f"| {zone.get('placement', '')} | {zone.get('style', '')} |"
        )

    lines += ["", "## Analyzed fields", ""]
    for zone in template.get("zones", []):
        zone_fields = fields_in(template, zone["id"])
        if not zone_fields:
            continue
        lines += [
            f"### {zone.get('label', zone['id'])}",
            "",
            "| Field | Key | Type | Max words | What to extract | Where it usually lives |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for field in zone_fields:
            lines.append(
                f"| {field['label']} | `{field['key']}` | {field['type']} "
                f"| {field.get('max_words', '—')} | {field.get('guidance', '')} "
                f"| {field.get('source_hint', '')} |"
            )
        lines.append("")

    lines += ["## Field placeholders", "", "```"]
    for field in template["fields"]:
        lines.append(f"[{field['label']}]")
        lines.append(field.get("placeholder", missing_marker(template)))
        lines.append("")
    lines += ["```", ""]

    fixed = template.get("fixed_fields", [])
    if fixed:
        lines += [
            "## Fixed fields (not analyzed)",
            "",
            "| Field | Source | Note |",
            "| --- | --- | --- |",
        ]
        for field in fixed:
            lines.append(
                f"| {field.get('label', field['key'])} | `{field.get('source', '')}` "
                f"| {field.get('note', '')} |"
            )
        lines.append("")

    if rules(template):
        lines += ["## Analysis rules", ""]
        lines += [f"{index}. {rule}" for index, rule in enumerate(rules(template), start=1)]
        lines.append("")

    formatting = template.get("formatting", {})
    if formatting:
        lines += ["## Formatting", "", "```json", json.dumps(formatting, indent=2), "```", ""]

    return "\n".join(lines).rstrip() + "\n"
