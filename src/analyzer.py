"""LLM-backed synthesis of report sections from extracted deck text.

The single public entry point is `synthesize_report`. It sends the extracted
deck transcript plus the guideline's section list to the Claude API and returns
a dict keyed by report section. Structured outputs constrain the response to the
schema, so the result is parsed rather than scraped.
"""

from __future__ import annotations

import json
from typing import Any

from . import config

SYSTEM_PROMPT = (
    "You are a senior equity research analyst at TEN Capital. You have received raw text "
    "extracted from an investor pitch deck. Your job is to synthesize it into the sections "
    "of a professional one-pager investor analyst report. Be factual — only use information "
    'present in the source text. Where data is missing, output the string "[DATA NOT FOUND]". '
    "Return ONLY valid JSON with section names as keys."
)

# Length guidance per section, in words. Kept modest because the deliverable is
# a single page: the renderer can shrink type, but it cannot invent space.
_LIMITS = config.SECTION_WORD_LIMITS

def build_schema() -> dict[str, Any]:
    """Return the JSON Schema the model's response is constrained to.

    Property descriptions come from the structure template, so adding a field
    there adds it to the schema, the prompt and the rendered page at once.
    """
    properties = {
        key: {"type": "string", "description": config.FIELD_GUIDANCE.get(key, "")}
        for key in config.ALL_KEYS
    }
    return {
        "type": "object",
        "properties": properties,
        "required": list(config.ALL_KEYS),
        "additionalProperties": False,
    }


def build_prompt(
    extracted_deck: dict[str, Any],
    guideline_sections: list[str],
    client_name: str,
    extras: list[dict[str, Any]] | None = None,
) -> str:
    """Assemble the user turn: instructions, guideline structure, then source text."""
    guideline_block = (
        "\n".join(f"- {section}" for section in guideline_sections[:60])
        if guideline_sections
        else "- (no guideline headings were extracted; use standard initiation-report structure)"
    )
    length_block = "\n".join(
        f"- {key}: at most {words} words" for key, words in _LIMITS.items()
    )
    rules_block = "\n".join(f"- {rule}" for rule in config.ANALYSIS_RULES)
    subject = client_name or "the company described in the deck"

    parts = [
        f"Prepare a one-page investor analyst report on {subject} for {config.FIRM_NAME}.",
        "",
        "The report must follow the structure and tone conventions of the analyst guideline "
        "document, whose section headings are:",
        guideline_block,
        "",
        "Fill every field of the response schema. Rules:",
        rules_block,
        f'- Where a field is unsupported by the source, output exactly "{config.MISSING}".',
        "- Use only facts present in the SOURCE DECK (and SUPPLEMENTAL DOCUMENTS if provided).",
        "- Length ceilings, which the single-page format makes binding:",
        length_block,
        "",
        "=== SOURCE DECK "
        f"({extracted_deck.get('source', 'deck')}, {extracted_deck.get('slide_count', 0)} slides) ===",
        extracted_deck.get("full_text", ""),
    ]

    for extra in extras or []:
        parts += ["", f"=== SUPPLEMENTAL DOCUMENT ({extra['source']}) ===", extra["full_text"]]

    return "\n".join(parts)


def synthesize_report(
    extracted_deck: dict[str, Any],
    guideline_sections: list[str],
    client_name: str,
    extras: list[dict[str, Any]] | None = None,
    model: str | None = None,
    client: Any | None = None,
) -> dict[str, str]:
    """Synthesize the report sections for `client_name` from the extracted deck.

    Returns a dict whose keys are `config.ALL_KEYS` and whose values are the
    synthesized copy. Any field the model omits is filled with `[DATA NOT FOUND]`
    so the renderer always has something to lay out.
    """
    import anthropic

    client = client or anthropic.Anthropic()
    model = model or config.LLM_MODEL
    schema = build_schema()
    prompt = build_prompt(extracted_deck, guideline_sections, client_name, extras)

    raw = _request(client, model, prompt, schema)
    parsed = _parse(raw)
    if parsed is None:
        # One retry with a stricter instruction, per the malformed-JSON contract.
        retry_prompt = (
            prompt
            + "\n\nYour previous response was not valid JSON. Respond with a single JSON "
            "object and nothing else: no prose, no code fences, no trailing commentary."
        )
        parsed = _parse(_request(client, model, retry_prompt, schema))
    if parsed is None:
        raise ValueError("The model did not return valid JSON after a retry.")

    return normalize(parsed, client_name)


def _request(client: Any, model: str, prompt: str, schema: dict[str, Any]) -> str:
    """Make one Messages API call and return the first text block."""
    response = client.messages.create(
        model=model,
        max_tokens=16000,
        system=SYSTEM_PROMPT,
        output_config={
            "effort": config.LLM_EFFORT,
            "format": {"type": "json_schema", "schema": schema},
        },
        messages=[{"role": "user", "content": prompt}],
    )
    if response.stop_reason == "refusal":
        raise ValueError("The model declined to process this deck.")
    for block in response.content:
        if block.type == "text":
            return block.text
    return ""


def _parse(text: str) -> dict[str, Any] | None:
    """Parse a JSON object from the model's text, tolerating stray wrapping."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            return None
        try:
            value = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return None
    return value if isinstance(value, dict) else None


def normalize(parsed: dict[str, Any], client_name: str) -> dict[str, str]:
    """Coerce a parsed response to the full key set with clean string values."""
    report: dict[str, str] = {}
    for key in config.ALL_KEYS:
        value = parsed.get(key)
        if isinstance(value, list):
            value = "\n".join(f"- {item}" for item in value)
        elif value is not None and not isinstance(value, str):
            value = str(value)
        text = (value or "").strip()
        report[key] = text or config.MISSING

    if client_name:
        report["company_name"] = client_name
    elif report["company_name"] == config.MISSING:
        report["company_name"] = "Unnamed Company"
    return report


def check_api(model: str | None = None, client: Any | None = None) -> dict[str, Any]:
    """Verify the API key and model are usable, without spending tokens.

    Uses the Models endpoint rather than a Messages call, so a misconfigured key
    or an unavailable model is caught before a deck is ever processed.
    """
    import anthropic

    client = client or anthropic.Anthropic()
    model = model or config.LLM_MODEL
    info = client.models.retrieve(model)
    return {
        "model": info.id,
        "display_name": getattr(info, "display_name", ""),
        "max_input_tokens": getattr(info, "max_input_tokens", None),
        "max_tokens": getattr(info, "max_tokens", None),
    }


def placeholder_report(client_name: str = "") -> dict[str, str]:
    """Return an all-missing report, used by `--dry-run` to exercise rendering."""
    report = {key: config.MISSING for key in config.ALL_KEYS}
    report["company_name"] = client_name or "Sample Company"
    return report
