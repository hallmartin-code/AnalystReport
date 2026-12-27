"""Configuration constants: client identity, firm branding, and one-pager style."""

from __future__ import annotations

import os
from pathlib import Path

from . import template as template_module

# --- Environment ------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Load .env here, not in the entry points, for two reasons. It is anchored to
# the project root rather than the current directory, so `python path\to\main.py`
# started from elsewhere (or gunicorn started from /) still finds the key —
# without that the Anthropic SDK has nothing to authenticate with and raises
# "Could not resolve authentication method". And it runs before the first
# os.getenv below: main.py and web/app.py both import this module, so anything
# they loaded afterwards was already too late for ANALYST_REPORT_*.
try:
    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")
except ModuleNotFoundError:  # pragma: no cover - optional convenience
    pass

# --- Client / firm identity -------------------------------------------------

# Leave CLIENT_NAME empty to have the company name detected from the deck, or
# override it per-run with `python main.py --client "Acme Corp"`.
CLIENT_NAME = ""
FIRM_NAME = "TEN Capital"
# Printed where a byline would go. The reports are written by a model and nobody
# signs them off, so they must not carry a person's name.
BYLINE = "AI-generated, not reviewed by an analyst"

# Model used for section synthesis. Override with ANALYST_REPORT_MODEL in .env.
LLM_MODEL = os.getenv("ANALYST_REPORT_MODEL", "claude-opus-5-6")

# Reasoning depth for the synthesis call: low | medium | high | xhigh | max.
LLM_EFFORT = os.getenv("ANALYST_REPORT_EFFORT", "high")

# --- Paths ------------------------------------------------------------------

INPUT_DIR = PROJECT_ROOT / "inputs"
EXTRAS_DIR = INPUT_DIR / "extras"
OUTPUT_DIR = PROJECT_ROOT / "output"
ASSETS_DIR = PROJECT_ROOT / "assets"
FIRM_LOGO = ASSETS_DIR / "TEN_Capital_logo_footer.png"
# House standard: the footer logo prints at 0.67in x 0.25in.
FIRM_LOGO_HEIGHT = 0.25

DECK_STEMS = ("pitchdeck",)
DECK_SUFFIXES = (".pdf", ".pptx")
GUIDELINE_STEMS = ("guideline",)
GUIDELINE_SUFFIXES = (".pdf", ".docx")

# --- Report structure (read from templates/report_template.json) -------------

TEMPLATE_PATH = Path(os.getenv("ANALYST_REPORT_TEMPLATE", template_module.TEMPLATE_PATH))
TEMPLATE = template_module.load(TEMPLATE_PATH)

MISSING = template_module.missing_marker(TEMPLATE)

# Header-level facts. These populate the navy header band, not a body section.
HEADER_KEYS = template_module.header_keys(TEMPLATE)

# (schema key, printed heading, column) -- column is "left", "right" or "footer".
SECTIONS: tuple[tuple[str, str, str], ...] = template_module.sections(TEMPLATE)

ALL_KEYS = template_module.keys(TEMPLATE)

# Word ceilings per section. The synthesis prompt asks the model to respect
# them and the renderer truncates to them when it has to shrink to one page.
SECTION_WORD_LIMITS: dict[str, int] = template_module.word_limits(TEMPLATE)

# Per-field extraction guidance, used to describe each JSON schema property.
FIELD_GUIDANCE: dict[str, str] = template_module.guidance(TEMPLATE)

# Analysis rules the synthesis prompt enforces.
ANALYSIS_RULES: list[str] = template_module.rules(TEMPLATE)


def section_keys(column: str) -> list[str]:
    """Return the schema keys assigned to a layout column."""
    return [key for key, _, col in SECTIONS if col == column]


def heading_for(key: str) -> str:
    """Return the printed heading for a schema key."""
    return next(title for k, title, _ in SECTIONS if k == key)


# --- Visual style -----------------------------------------------------------

NAVY = "#0A2342"
INK = "#1B1F27"
MUTED = "#5A6472"
GHOST = "#8A8F98"
RULE = "#C9D2DE"
BAND = "#F2F4F7"
ACCENT = "#1F6FB2"

BASE_FONT = "Helvetica"
BOLD_FONT = "Helvetica-Bold"
ITALIC_FONT = "Helvetica-Oblique"

# Geometry, in inches.
PAGE_MARGIN = 0.5
HEADER_HEIGHT = 0.95
FOOTER_BAND_HEIGHT = 2.10
COLUMN_GAP = 0.22
BAND_GAP = 0.16
DISCLAIMER = f"{BYLINE}. For informational purposes only. Not investment advice."
