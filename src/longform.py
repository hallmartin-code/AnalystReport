"""Long-form analyst report: structure, schema, prompt and synthesis.

The one-pager and this module share an extractor and a client but nothing else.
Where the one-pager compresses a deck into a single page of quoted facts, this
produces the multi-page house report: risk-forward ordering, six tables, and an
analyst who re-underwrites the company's own numbers.

`templates/longform_template.json` is the single source of truth for the section
list, the tables, the voice and the sourcing rules. The JSON schema and the
prompt are both derived from it, so adding a section is a template edit.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from . import analyzer, config

TEMPLATE_PATH = config.PROJECT_ROOT / "templates" / "longform_template.json"

SYSTEM_PROMPT = (
    "You are a senior equity research analyst at TEN Capital writing a full-length "
    "investment analyst report on an early-stage company. You have the raw text of "
    "the company's pitch deck. Your job is not to summarize the deck: it is to "
    "independently re-underwrite the opportunity, stating the case against the deal "
    "before the case for it, and applying your own discount to the company's claims "
    "where the evidence does not support them. Company-specific facts come from the "
    "deck and are quoted verbatim. Where the deck does not support something, say so "
    "with the missing marker rather than speculating. Return ONLY valid JSON matching "
    "the supplied schema."
)


def load(path: str | Path | None = None) -> dict[str, Any]:
    """Load and validate the long-form structure template."""
    path = Path(path or TEMPLATE_PATH)
    data = json.loads(path.read_text(encoding="utf-8"))
    sections = data.get("sections")
    if not isinstance(sections, list) or not sections:
        raise ValueError(f"{path.name}: 'sections' must be a non-empty list.")
    seen: set[str] = set()
    for section in sections:
        for required in ("key", "heading", "type"):
            if not section.get(required):
                raise ValueError(f"{path.name}: section {section!r} lacks '{required}'.")
        for key in [section["key"]] + [s["key"] for s in section.get("subsections", [])]:
            if key in seen:
                raise ValueError(f"{path.name}: duplicate key {key!r}.")
            seen.add(key)
    return data


TEMPLATE = load()

MISSING = TEMPLATE["document"].get("missing_marker", config.MISSING)
HEADER_KEYS = ("company_name", "sector", "stage")


def slug(text: str) -> str:
    """Column heading -> JSON-safe property name."""
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


def prose_keys(section: dict[str, Any]) -> list[str]:
    """The text-valued keys a section contributes, in render order.

    A section with subsections also carries its own key, used for the framing
    line that precedes them.
    """
    kind = section["type"]
    keys: list[str] = []
    if kind in ("prose", "lead_bullets", "prose_with_table"):
        keys.append(section["key"])
    elif kind == "subsections":
        if section.get("guidance"):
            keys.append(section["key"])
        keys += [sub["key"] for sub in section["subsections"]]
    return keys


INTRO_WORDS = 45


def key_budgets(section: dict[str, Any]) -> dict[str, int]:
    """Split a section's word target across the fields that make it up.

    The target is a budget for the whole section. Handing the same number to
    each subsection is what produced a 22,000-word first draft: five Key Risks
    subsections each wrote the section's entire 650-word allowance.
    """
    keys = prose_keys(section)
    total = int(section.get("target_words") or 0)
    if not keys or not total:
        return {}
    if len(keys) == 1:
        return {keys[0]: total}

    budgets: dict[str, int] = {}
    body_keys = keys
    if keys[0] == section["key"]:
        budgets[keys[0]] = INTRO_WORDS
        total = max(total - INTRO_WORDS, len(keys) - 1)
        body_keys = keys[1:]
    share = max(int(total / len(body_keys)), 60)
    for key in body_keys:
        budgets[key] = share
    return budgets


def table_of(section: dict[str, Any]) -> dict[str, Any] | None:
    """The table spec attached to a section, if any."""
    return section.get("table")


def all_text_keys(template: dict[str, Any] | None = None) -> list[str]:
    """Every text-valued key across the report, in order."""
    template = template or TEMPLATE
    keys: list[str] = []
    for section in template["sections"]:
        keys += prose_keys(section)
        if section["type"] == "subsections" and not section.get("guidance"):
            continue
    return keys


def all_table_keys(template: dict[str, Any] | None = None) -> list[str]:
    """Every table key across the report, in order."""
    template = template or TEMPLATE
    return [
        table["key"]
        for section in template["sections"]
        if (table := table_of(section)) is not None
    ]


# --- Schema -----------------------------------------------------------------


def batches(template: dict[str, Any] | None = None) -> list[list[dict[str, Any]]]:
    """Sections grouped into one synthesis call each.

    The whole report in a single call exceeds the structured-output grammar
    limit, and a narrower call also writes better: each one carries only the
    sections it must fill, plus what the earlier calls already said.
    """
    template = template or TEMPLATE
    by_key = {section["key"]: section for section in template["sections"]}
    groups = template.get("batches") or [[s["key"] for s in template["sections"]]]
    return [[by_key[key] for key in group if key in by_key] for group in groups]


def build_schema(
    sections: list[dict[str, Any]] | None = None,
    template: dict[str, Any] | None = None,
    with_header: bool = True,
) -> dict[str, Any]:
    """JSON Schema constraining one synthesis call."""
    template = template or TEMPLATE
    sections = sections if sections is not None else template["sections"]
    properties: dict[str, Any] = {}
    if with_header:
        properties.update({
            "company_name": {"type": "string", "description": "Legal or trading name, from the deck."},
            "sector": {"type": "string", "description": "Sector / sub-sector."},
            "stage": {"type": "string", "description": "Financing stage and instrument."},
        })

    for section in sections:
        budgets = key_budgets(section)
        for key in prose_keys(section):
            if key == section["key"]:
                description = section.get("guidance", f"{section['heading']} section.")
                description = f"{section['heading']}. {description}"
            else:
                sub = next(s for s in section["subsections"] if s["key"] == key)
                description = f"{sub['heading']}. {sub.get('guidance', '')}"
            words = budgets.get(key)
            if words:
                description += f" Write about {words} words for THIS FIELD ONLY."
            properties[key] = {"type": "string", "description": description}

        table = table_of(section)
        if table:
            columns = table["columns"]
            properties[table["key"]] = {
                "type": "array",
                "description": f"{table.get('caption', table['key'])}. {table.get('guidance', '')}",
                "items": {
                    "type": "object",
                    "properties": {
                        slug(column): {"type": "string", "description": column}
                        for column in columns
                    },
                    "required": [slug(column) for column in columns],
                    "additionalProperties": False,
                },
            }

    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


# --- Prompt -----------------------------------------------------------------


def build_prompt(
    extracted_deck: dict[str, Any],
    client_name: str,
    extras: list[dict[str, Any]] | None = None,
    template: dict[str, Any] | None = None,
    sections: list[dict[str, Any]] | None = None,
    prior: dict[str, Any] | None = None,
) -> str:
    """Assemble the prompt for one synthesis call.

    `sections` limits what this call writes; `prior` carries what earlier calls
    already produced so later sections stay consistent with them.
    """
    template = template or TEMPLATE
    sections = sections if sections is not None else template["sections"]
    subject = client_name or "the company described in the deck"
    document = template["document"]

    outline: list[str] = []
    for section in template["sections"]:
        mark = ">>" if section in sections else "  "
        outline.append(f"{mark} {section['number']}. {section['heading']}")
        for sub in section.get("subsections", []):
            outline.append(f"       - {sub['heading']}")
        table = table_of(section)
        if table:
            outline.append(f"       [table] {' | '.join(table['columns'])}")

    assigned = ", ".join(f"{s['number']}. {s['heading']}" for s in sections)
    sourcing = template["sourcing"]
    parts = [
        f"Write part of a full-length TEN Capital analyst report on {subject}.",
        "",
        f"The whole report runs to about {document.get('target_words', 5000)} words. "
        "This call writes only the sections marked >> below; the others are written "
        "separately. Fill every key in the schema and nothing else.",
        "",
        f"YOUR SECTIONS FOR THIS CALL: {assigned}",
        "",
        "FULL REPORT STRUCTURE (for context):",
        "\n".join(outline),
        "",
        "VOICE:",
        "\n".join(f"- {line}" for line in template.get("voice", [])),
        "",
        "SOURCING:",
        f"- {sourcing['deck_first']}",
        f"- {sourcing['slide_citations']}",
        f"- {sourcing['outside_data_rule']}",
        f'- {sourcing["missing_rule"]} The missing marker is exactly "{MISSING}".',
        "",
        "FORMATTING WITHIN FIELDS:",
        "- Plain prose. Separate paragraphs with a blank line.",
        "- In a lead-bullet section, start each item on its own line with '- ' and put the "
        "bolded claim first, ended by a period.",
        "- No markdown headings and no nested bullets: the renderer owns all structure.",
        "",
        "=== SOURCE DECK ===",
        extracted_deck.get("full_text", ""),
    ]

    if prior:
        written = []
        for section in template["sections"]:
            for key in prose_keys(section):
                value = str(prior.get(key, "")).strip()
                if value and value != MISSING:
                    written.append(f"[{section['heading']}] {value}")
        if written:
            parts += [
                "",
                "=== SECTIONS ALREADY WRITTEN (do not repeat them; stay consistent "
                "with the figures and judgements they contain) ===",
                "\n\n".join(written)[:24000],
            ]

    tables = extracted_deck.get("tables") or []
    if tables:
        parts += ["", "=== TABLES EXTRACTED FROM THE DECK ===", json.dumps(tables)[:6000]]

    for extra in extras or []:
        parts += ["", f"=== SUPPLEMENTAL: {extra.get('name', 'document')} ===",
                  extra.get("full_text", "")[:20000]]

    return "\n".join(parts)


# --- Synthesis --------------------------------------------------------------


def normalize(parsed: dict[str, Any], client_name: str = "") -> dict[str, Any]:
    """Fill every expected key so the renderer always has something to lay out."""
    report: dict[str, Any] = {}
    for key in HEADER_KEYS:
        report[key] = str(parsed.get(key) or "").strip() or MISSING
    if client_name:
        report["company_name"] = client_name

    for section in TEMPLATE["sections"]:
        for key in prose_keys(section):
            report[key] = str(parsed.get(key) or "").strip() or MISSING
        table = table_of(section)
        if table:
            rows = parsed.get(table["key"]) or []
            report[table["key"]] = [
                {slug(column): str(row.get(slug(column), "")).strip() for column in table["columns"]}
                for row in rows
                if isinstance(row, dict)
            ]
    return report


def synthesize(
    extracted_deck: dict[str, Any],
    client_name: str = "",
    extras: list[dict[str, Any]] | None = None,
    model: str | None = None,
    client: Any | None = None,
    progress: Any | None = None,
) -> dict[str, Any]:
    """Synthesize the long-form report over several calls, one per batch.

    `progress(done, total, sections)` is called after each batch, so a caller
    can report movement through a multi-minute run.
    """
    client = analyzer.build_client(client)
    model = model or config.LLM_MODEL

    collected: dict[str, Any] = {}
    for index, group in enumerate(batches()):
        schema = build_schema(group, with_header=index == 0)
        prompt = build_prompt(
            extracted_deck, client_name, extras, sections=group, prior=collected
        )
        parsed = analyzer._parse(_request(client, model, prompt, schema))
        if parsed is None:
            parsed = analyzer._parse(
                _request(
                    client,
                    model,
                    prompt + "\n\nYour previous response was not valid JSON. Respond "
                    "with a single JSON object and nothing else.",
                    schema,
                )
            )
        if parsed is None:
            headings = ", ".join(section["heading"] for section in group)
            raise ValueError(f"The model returned invalid JSON for: {headings}")
        collected.update(parsed)
        if progress is not None:
            progress(index + 1, len(batches()), group)

    return normalize(collected, client_name)


def _request(client: Any, model: str, prompt: str, schema: dict[str, Any]) -> str:
    """One Messages call, streamed.

    A report this long at high effort can exceed the SDK's 10-minute
    non-streaming ceiling, which it refuses outright rather than risking a
    dropped connection. Streaming and collecting the final message avoids that
    without changing the result.
    """
    with client.messages.stream(
        model=model,
        max_tokens=32000,
        system=SYSTEM_PROMPT,
        output_config={
            "effort": config.LLM_EFFORT,
            "format": {"type": "json_schema", "schema": schema},
        },
        messages=[{"role": "user", "content": prompt}],
    ) as stream:
        response = stream.get_final_message()
    if response.stop_reason == "refusal":
        raise ValueError("The model declined to process this deck.")
    if response.stop_reason == "schema_enforcement_failed":
        # The text never matched the schema and may be cut off. Returning nothing
        # sends the caller to its one retry instead of parsing a fragment.
        return ""
    for block in response.content:
        if block.type == "text":
            return block.text
    return ""


def placeholder_report(client_name: str = "") -> dict[str, Any]:
    """A fully-populated report of placeholders, for layout checks without an API call."""
    report: dict[str, Any] = {key: MISSING for key in HEADER_KEYS}
    if client_name:
        report["company_name"] = client_name
    for section in TEMPLATE["sections"]:
        for key in prose_keys(section):
            report[key] = MISSING
        table = table_of(section)
        if table:
            report[table["key"]] = [
                {slug(column): MISSING for column in table["columns"]}
                for _ in range(max(2, int(table.get("min_rows", 2))))
            ]
    return report
