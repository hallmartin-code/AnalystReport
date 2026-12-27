# Investor Analyst Report Generator

Turns an investor pitch deck into either a one-page, institutional-style analyst report PDF
(11 sections) or a long-form Word report (17 sections), structured according to an
equity-research guideline document. Figures are quoted or calculated from the deck
and carry slide numbers (`[S4]` = slide 4); gaps are marked `[DATA NOT FOUND]`. Every report is
labelled as AI-generated and not reviewed by an analyst.

In the web app the report downloads automatically, and the results panel also has
**Download PDF** (or **Download Word**) and **Download JSON** buttons, so it can be fetched
again without rerunning. Finished reports are held in server memory for up to an hour for
this; a copy of every report is also emailed to TEN (see *Emailed results*).

```
inputs/pitchdeck.pdf ─┐
inputs/guideline.pdf ─┼─▶ extractor ─▶ analyzer (Claude) ─▶ renderer ─▶ output/<Client>_analyst_report.pdf
inputs/extras/*      ─┘
```

## Setup

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt   # Windows
# source .venv/bin/activate && pip install -r requirements.txt   # macOS/Linux

cp .env.example .env        # then paste your ANTHROPIC_API_KEY
```

Get the key from [console.anthropic.com/settings/keys](https://console.anthropic.com/settings/keys),
then confirm it reaches the API — this spends no tokens:

```bash
python main.py --check-api
# API reachable  Claude Opus 5.6 (claude-opus-5-6)
```

## Inputs

| Place at | What it is |
|---|---|
| `inputs/pitchdeck.pdf` or `.pptx` | The client's investor pitch deck (**required**) |
| `inputs/guideline.pdf` or `.docx` | Equity research / analyst report guideline (optional) |
| `inputs/extras/` | Supplemental client documents — financials, bios (optional) |

Without a guideline the generator falls back to a standard initiation-report structure.

## Run

```bash
python main.py                            # auto-discovers inputs/
python main.py --client "Acme Corp"       # name the client explicitly
python main.py --dry-run                  # render the layout, no API call
python main.py --deck path/to/deck.pptx --guideline path/to/guide.docx
```

Useful flags: `--format onepager|longform|both`, `--out PATH`, `--model claude-opus-5-6`,
`--no-logo`, `--extras DIR`, `--emit-template`, `--no-email`, `--check-api`.

Exit codes: `0` success, `1` input or synthesis failure, `2` rendered but spilled past one page.

## Web app

The same pipeline behind a browser upload form. Run it locally:

```bash
python web/app.py            # http://localhost:8010  (override with PORT=…)
```

| Route | Purpose |
|---|---|
| `GET /` | Upload form: deck (required), company name, guideline (optional) |
| `POST /generate` | Runs extractor → analyzer → renderer, streams the PDF back as a download |
| `GET /healthz` | Readiness probe; spends no tokens. `?deep=1` also pings the Anthropic API |
| `GET /favicon.ico` | Root-path icon, for clients that probe there instead of reading the link tags |

Uploads are processed in a temporary directory and deleted when the response is sent —
nothing is written to disk on the server. The response carries `X-Report-*` headers
(company, slides read, page count, which sections came back `[DATA NOT FOUND]`), which the
page shows after the download so the analyst sees coverage without opening the PDF.

The page is a single self-contained template, [`web/templates/index.html`](web/templates/index.html),
in TEN Capital's dark brand palette. It supports drag-and-drop, validates extension and size
before uploading, runs an elapsed-time counter during synthesis (40–120s is normal), and
reveals the password field only when `APP_PASSWORD` is set. Accepted extensions, the size
cap and the model name are all injected from `config` — nothing about the pipeline is
duplicated in the markup.

## Two report formats

The same extracted deck feeds two different deliverables.

| | One-pager | Long-form |
|---|---|---|
| Output | `.pdf`, exactly one page | `.docx`, multi-page |
| Structure | 11 sections | 17 sections with subsections |
| Tables | none | 6 (competitive, funding, SWOT, comparable exits, unit economics, capability) |
| Length | ~600 words | ~6,090 words |
| Sourcing | Deck only | Deck, plus named outside comparables and market data in three sections |
| Stance | States what the deck supports | Re-underwrites the deal and discounts the company's own claims |
| Use | Fast screen | Partner-ready analysis |

```bash
python main.py --format onepager   # default
python main.py --format longform
python main.py --format both
```

In the web app the format is a choice on the upload form.

### How the long-form report is built

`templates/longform_template.json` holds the structure, the voice rules and the
sourcing rules, the same way the one-pager's template does. Two things differ from the
one-pager and are worth knowing:

**It is synthesized in six calls, not one.** The whole report in a single structured
call exceeds the API's grammar-compilation limit, and a narrower call also writes better.
Each batch carries only the sections it must fill plus the text earlier batches already
produced, so later sections stay consistent with the figures and judgements in the
earlier ones. The call is streamed, since a 6,090-word report at high effort can exceed
the SDK's 10-minute non-streaming ceiling. Expect 3–6 minutes end to end.

**Outside data is permitted, but fenced.** Comparable exits and industry trends require
knowledge the deck does not contain, so the template allows outside data in exactly three
sections and requires a named source and year for every item, with an instruction to omit
rather than invent. Everywhere else the deck-only rule still holds and unsupported items
render as `[DATA NOT FOUND]`.

The Word document follows the TEN Capital document standard: Open Sans throughout, and a
centred footer carrying the document title, page number, the compiled-on credit and the
logo at 0.67in x 0.25in.

## Emailed results

Every finished report is emailed to the desk inbox through [Resend](https://resend.com),
with the one-pager PDF attached and the full analysis rendered inline (run summary, each
section, and which sections came back unsupported). This runs from both the CLI and the
web app.

```bash
RESEND_API_KEY=re_...                       # omit to disable delivery entirely
REPORT_EMAIL_TO=Info@tencapital.group       # comma-separate for several recipients
RESEND_FROM=TEN Capital Analyst <reports@tencapital.group>
EMAIL_REPORTS=0                             # kill switch that keeps the key in place
```

**The From domain must be verified at [resend.com/domains](https://resend.com/domains).**
Until `tencapital.group` is verified, Resend's sandbox sender (`onboarding@resend.dev`)
only delivers to the Resend account owner and rejects every other recipient — including
`Info@tencapital.group`. Verify the domain, then point `RESEND_FROM` at an address on it.

Delivery is best-effort by design: a Resend failure is logged and reported, never raised,
so a mail problem can never cost you a report you already paid a synthesis call for. The
CLI prints the outcome and takes `--no-email`; the web app returns `X-Report-Emailed` or
`X-Report-Email-Error` and shows either under the download confirmation. `GET /healthz`
reports the mail configuration without sending anything.

## Deploying to Railway

```bash
npm i -g @railway/cli
railway login
railway init                 # from this directory
railway variables --set ANTHROPIC_API_KEY=sk-ant-...
railway variables --set APP_PASSWORD=choose-a-shared-password
railway up                   # uploads and builds this directory
railway domain               # mint the public URL
```

`railway up` deploys the folder directly, so no GitHub remote is needed. To deploy from
GitHub instead, this folder must be its own repository (`git init` here) — it currently
sits inside the repository rooted at your home directory.

| File | Role |
|---|---|
| `railway.json` | Builder, start command, `/healthz` healthcheck, restart policy |
| `Procfile` | Same start command, for any Procfile-based host |
| `.python-version` | Pins Python 3.11 for the Nixpacks build |

Service variables:

| Variable | Required | Notes |
|---|---|---|
| `ANTHROPIC_API_KEY` | **yes** | Without it `/generate` returns 503 rather than failing mid-run |
| `APP_PASSWORD` | recommended | Any Railway URL is public; setting this adds a password field to the form |
| `ANALYST_REPORT_MODEL` | no | Defaults to `claude-opus-5-6` |
| `ANALYST_REPORT_EFFORT` | no | `low`–`max`, defaults to `high` |
| `MAX_UPLOAD_MB` | no | Defaults to 40 |
| `RESEND_API_KEY` | for email | Omit to skip delivery; the report still generates |
| `REPORT_EMAIL_TO` | no | Defaults to `Info@tencapital.group` |
| `RESEND_FROM` | for email | Must be on a domain verified at resend.com/domains |
| `EMAIL_REPORTS` | no | Set to `0` to disable delivery without removing the key |

Synthesis takes roughly 40–120 seconds per deck, so the gunicorn worker timeout is set to
600s. Keep it well above your slowest deck or Railway will kill the worker mid-report.

### Client name

`CLIENT_NAME` in `src/config.py` is intentionally left blank. When it is blank the
company name is taken from the deck itself; `--client` overrides both. Set it in
`config.py` only if you run the tool repeatedly for the same company.

## Output

`output/<Client_Name>_analyst_report.pdf` — US Letter, portrait, exactly one page:

- **Header band** (navy): logo extracted from the deck, company name, sector · stage,
  date, firm, and an "AI-generated, not reviewed by an analyst" line.
- **Left column**: Investment Thesis, Business Overview, Market Opportunity,
  Financial Snapshot, Key Metrics / KPIs.
- **Right column**: Team, Competitive Landscape, Use of Funds, Risks, Valuation / Deal Terms.
- **Footer band**: Analyst Commentary across the full width, plus the TEN Capital
  disclaimer, the key to the slide citations, and the logo.

Anything the deck does not support is rendered as `[DATA NOT FOUND]` in italic grey —
visible, never silently dropped. The CLI prints a per-section filled/missing table after
each run.

### How one page is guaranteed

`renderer.render_report` measures the content before it commits to a layout: the
commentary band grows or shrinks to its own copy (1.05″–2.9″), leftover column space is
distributed between sections, and the whole build is retried across seven progressively
tighter type profiles (9.0pt down to 6.2pt, with section word budgets trimmed at the
tightest steps) until the page count is 1.

## The report template

`templates/report_template.json` is the structure of the document — the single source of
truth for which fields exist, which zone each occupies, how long it may be, what the
model should extract for it, and where in a deck that information usually lives. It holds
no company data: every field carries a `{{PLACEHOLDER}}` instead.

The app reads it at runtime. `config` derives its section tables from it, `analyzer`
builds the JSON schema and prompt guidance from it, and `renderer` takes headings and
word budgets from it — so adding, reordering, renaming or re-columning a field is a
template edit, not a code change. A malformed template (duplicate keys, unknown zone,
missing label, no body fields) fails at import rather than producing a broken page.

```bash
python main.py --emit-template
```

regenerates two derived artefacts from the JSON, so they never drift:

| Artefact | What it is |
|---|---|
| `templates/REPORT_TEMPLATE.md` | The structure document — zones, field tables, placeholders, fixed fields, analysis rules, formatting spec |
| `templates/report_template_preview.pdf` | The blank one-pager, laid out exactly as a real report but filled with placeholders |

Point `ANALYST_REPORT_TEMPLATE` at another JSON file to run a different structure
without touching the default.

## Module map

| File | Responsibility |
|---|---|
| `templates/report_template.json` | **The document structure** — fields, zones, word budgets, extraction guidance, analysis rules, formatting spec |
| `src/template.py` | Loads and validates the template; emits the structure document and blank preview |
| `src/config.py` | Client/firm identity, model id, palette, geometry; section tables derived from the template |
| `web/app.py` | Flask front end over the same pipeline; `web/templates/index.html` is the upload page |
| `web/static/` | Public assets served at `/static/` — favicon set built from the TEN Capital circle mark |
| `src/longform.py` | Long-form structure, batched schema and prompt, streamed synthesis |
| `src/docx_writer.py` | Word renderer — headings, tables, Open Sans, house footer |
| `templates/longform_template.json` | **The long-form structure** — 17 sections, 6 tables, voice and sourcing rules |
| `src/mailer.py` | Resend delivery — subject, HTML and text bodies, PDF or Word attachment, best-effort send |
| `src/extractor.py` | PDF/PPTX/DOCX text, tables and logo extraction; guideline heading inference |
| `src/analyzer.py` | Prompt + JSON schema construction, the Claude call, response normalisation |
| `src/renderer.py` | ReportLab one-pager: geometry, styles, bands, fit loop |
| `main.py` | CLI: input discovery, orchestration, summary table |

Each module is independently exercisable, e.g.:

```bash
python -c "from src.extractor import extract_deck; d=extract_deck('inputs/pitchdeck.pdf'); print(d['slide_count'], len(d['tables']))"
python -c "from src import analyzer, renderer; renderer.render_report(analyzer.placeholder_report('Acme'), 'output/layout.pdf')"
```

## Model

Section synthesis uses `claude-opus-5-6` via the Messages API with structured outputs, so
the response is schema-validated rather than scraped from prose. Override with
`--model` or `ANALYST_REPORT_MODEL` in `.env`. On malformed JSON the analyzer retries
once with a stricter instruction before failing.

The system prompt constrains the model to facts present in the extracted deck text —
figures, percentages and dates are quoted verbatim or calculated from quoted figures, each with
its slide number, and unsupported fields return `[DATA NOT FOUND]` rather than being inferred. The one exception is the Risks section,
where the guideline calls for at least three material risks: inferred risks are allowed
there and are grouped under one `Inferred from the deck:` label, apart from stated ones.
