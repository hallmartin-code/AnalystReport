"""CLI entry point: pitch deck + guideline -> one-page investor analyst report.

    python main.py                       # uses inputs/pitchdeck.* and inputs/guideline.*
    python main.py --client "Acme Corp"  # override the detected company name
    python main.py --dry-run             # render the layout without calling the API
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from datetime import date
from pathlib import Path

from rich.console import Console
from rich.table import Table

from src import analyzer, config, docx_writer, extractor, longform, mailer, renderer
from src import template as template_module

console = Console()


def find_input(directory: Path, stems: tuple[str, ...], suffixes: tuple[str, ...]) -> Path | None:
    """Return the first file in `directory` matching any stem/suffix pair."""
    for stem in stems:
        for suffix in suffixes:
            candidate = directory / f"{stem}{suffix}"
            if candidate.is_file():
                return candidate
    return None


def slugify(name: str) -> str:
    """Turn a company name into a filesystem-safe report filename stem."""
    slug = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")
    return slug or "Company"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        prog="analyst-report",
        description="Generate a one-page investor analyst report from a pitch deck.",
    )
    parser.add_argument("--client", default=config.CLIENT_NAME, help="Client company name")
    parser.add_argument("--deck", type=Path, help="Path to the pitch deck (.pdf or .pptx)")
    parser.add_argument("--guideline", type=Path, help="Path to the guideline (.pdf or .docx)")
    parser.add_argument("--extras", type=Path, default=config.EXTRAS_DIR, help="Supplemental docs")
    parser.add_argument("--out", type=Path, help="Output PDF path")
    parser.add_argument("--model", default=config.LLM_MODEL, help="Anthropic model id")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Skip the API call and render a placeholder report (layout check).",
    )
    parser.add_argument("--no-logo", action="store_true", help="Do not place a logo in the header")
    parser.add_argument(
        "--format",
        choices=("onepager", "longform", "both"),
        default="onepager",
        help="onepager: one-page PDF (default). longform: multi-page Word "
             "report. both: produce each.",
    )
    parser.add_argument(
        "--no-email",
        action="store_true",
        help="Skip emailing the report, even when RESEND_API_KEY is configured.",
    )
    parser.add_argument(
        "--emit-template",
        action="store_true",
        help="Write the structure document and a blank preview PDF from the template, then exit.",
    )
    parser.add_argument(
        "--check-api",
        action="store_true",
        help="Verify the Anthropic API key and model, then exit. Spends no tokens.",
    )
    return parser.parse_args(argv)


def check_api(model: str) -> int:
    """Verify the API key and model; print what the key can reach."""
    import os

    if not os.getenv("ANTHROPIC_API_KEY"):
        console.print(
            "[yellow]ANTHROPIC_API_KEY is not set.[/yellow] Copy .env.example to .env and "
            "paste the key from https://console.anthropic.com/settings/keys — or rely on an "
            "`ant auth login` profile if you have one."
        )
    try:
        info = analyzer.check_api(model)
    except Exception as error:
        console.print(f"[bold red]API check failed:[/bold red] {type(error).__name__}: {error}")
        return 1
    console.print(
        f"[bold green]API reachable[/bold green]  {info['display_name'] or info['model']} "
        f"([cyan]{info['model']}[/cyan])"
    )
    console.print(
        f"context: {info['max_input_tokens']:,} in · {info['max_tokens']:,} out"
        if info["max_input_tokens"] and info["max_tokens"]
        else ""
    )
    return 0


def emit_template() -> int:
    """Write REPORT_TEMPLATE.md and a blank preview PDF from the JSON template."""
    template = config.TEMPLATE
    directory = template_module.TEMPLATE_DIR

    markdown_path = directory / "REPORT_TEMPLATE.md"
    markdown_path.write_text(template_module.to_markdown(template), encoding="utf-8")

    preview = template_module.placeholder_report(template)
    result = renderer.render_report(preview, directory / "report_template_preview.pdf")

    console.print(f"[bold]Structure document[/bold]  {markdown_path}")
    console.print(f"[bold]Blank preview[/bold]       {result['path']} ({result['pages']} page)")
    console.print(
        f"\n{len(config.ALL_KEYS)} analyzed fields "
        f"({len(config.HEADER_KEYS)} header, {len(config.SECTIONS)} sections) "
        f"from [cyan]{config.TEMPLATE_PATH.name}[/cyan] v{template.get('template_version', '?')}"
    )
    return 0 if result["pages"] == 1 else 2


def main(argv: list[str] | None = None) -> int:
    """Run extraction, synthesis and rendering; return a process exit code."""
    # .env is loaded by src.config at import time, anchored to the project root.
    args = parse_args(argv)
    started = time.time()

    if args.emit_template:
        return emit_template()

    if args.check_api:
        return check_api(args.model)

    deck_path = args.deck or find_input(config.INPUT_DIR, config.DECK_STEMS, config.DECK_SUFFIXES)
    if deck_path is None or not deck_path.is_file():
        console.print(
            "[bold red]No pitch deck found.[/bold red] Place a file at "
            f"[cyan]{config.INPUT_DIR / 'pitchdeck.pdf'}[/cyan] (or .pptx), or pass --deck PATH."
        )
        return 1

    guideline_path = args.guideline or find_input(
        config.INPUT_DIR, config.GUIDELINE_STEMS, config.GUIDELINE_SUFFIXES
    )

    console.print(f"[bold]Reading deck[/bold]  {deck_path.name}")
    try:
        deck = extractor.extract_deck(deck_path)
    except Exception as error:
        console.print(f"[bold red]Could not read the deck:[/bold red] {error}")
        return 1

    guideline_sections: list[str] = []
    if guideline_path and guideline_path.is_file():
        console.print(f"[bold]Reading guideline[/bold]  {guideline_path.name}")
        try:
            guideline = extractor.extract_guideline(guideline_path)
            guideline_sections = guideline["sections"]
        except Exception as error:
            console.print(f"[yellow]Guideline unreadable ({error}); using default structure.[/yellow]")
    else:
        console.print("[yellow]No guideline document found; using default report structure.[/yellow]")

    extras = extractor.extract_extras(args.extras)
    if extras:
        console.print(f"[bold]Supplemental docs[/bold]  {', '.join(e['source'] for e in extras)}")

    if args.format in ("longform", "both"):
        code = _run_longform(args, deck, extras)
        if code or args.format == "longform":
            return code

    if args.dry_run:
        console.print("[yellow]Dry run: skipping synthesis, rendering placeholders.[/yellow]")
        report = analyzer.placeholder_report(args.client)
    else:
        console.print(f"[bold]Synthesizing sections[/bold]  model={args.model}")
        try:
            report = analyzer.synthesize_report(
                extracted_deck=deck,
                guideline_sections=guideline_sections,
                client_name=args.client,
                extras=extras,
                model=args.model,
            )
        except Exception as error:
            console.print(f"[bold red]Synthesis failed:[/bold red] {error}")
            return 1

    out_path = args.out or config.OUTPUT_DIR / f"{slugify(report['company_name'])}_analyst_report.pdf"
    result = renderer.render_report(
        report,
        out_path,
        logo=None if args.no_logo else deck.get("logo"),
        report_date=date.today(),
    )

    _print_summary(report, deck, guideline_sections, result)
    if result["pages"] > 1:
        console.print(
            f"[bold red]Warning:[/bold red] content did not fit one page "
            f"({result['pages']} pages). Shorten the longest sections and re-run."
        )
        return 2

    console.print(f"\n[bold green]Report written[/bold green]  {result['path']}")

    # A dry run renders placeholders, not analysis: never mail that to the desk.
    if not args.no_email and not args.dry_run:
        _deliver(Path(result["path"]), report, deck, result, started)
    return 0


def _run_longform(args, deck: dict, extras: list) -> int:
    """Synthesize and write the multi-page Word report. Returns an exit code."""
    started = time.time()
    if args.dry_run:
        console.print("[yellow]Dry run: rendering long-form placeholders.[/yellow]")
        report = longform.placeholder_report(args.client)
    else:
        console.print(f"[bold]Synthesizing long-form report[/bold]  model={args.model}")
        try:
            def _tick(done: int, total: int, group: list) -> None:
                names = ", ".join(section["heading"] for section in group)
                console.print(f"  [{done}/{total}] {names}")

            report = longform.synthesize(
                extracted_deck=deck,
                client_name=args.client,
                extras=extras,
                model=args.model,
                progress=_tick,
            )
        except Exception as error:
            console.print(f"[bold red]Long-form synthesis failed:[/bold red] {error}")
            return 1

    out_path = config.OUTPUT_DIR / f"{slugify(report['company_name'])}_analyst_report.docx"
    result = docx_writer.render_docx(report, out_path, report_date=date.today())
    console.print(f"[bold green]Long-form written[/bold green]  {result['path']}")
    console.print(
        f"                  {result['words']:,} words · {result['sections']} sections · "
        f"{result['tables']} tables"
    )

    if not args.no_email and not args.dry_run:
        _deliver_longform(Path(result["path"]), report, deck, result, started)
    return 0


def _deliver_longform(path: Path, report: dict, deck: dict, result: dict, started: float) -> None:
    """Email the Word report, quoting the sections a partner reads first."""
    highlights = [
        (section["heading"], report.get(section["key"], ""))
        for section in longform.TEMPLATE["sections"]
        if section["key"] in ("executive_summary", "key_risks", "conclusion")
    ]
    delivery = mailer.send_report(
        path.read_bytes(),
        path.name,
        report,
        {
            "slide_count": deck["slide_count"],
            "pages": f"{result['words']:,} words",
            "seconds": time.time() - started,
            "source": "long-form report",
            "missing": [],
        },
        body_sections=highlights,
    )
    if delivery.get("sent"):
        console.print(f"[bold green]Emailed[/bold green]         {', '.join(delivery['to'])}")
    elif delivery.get("error"):
        console.print(f"[bold red]Email failed[/bold red]    {delivery['error']}")


def _deliver(pdf_path: Path, report: dict, deck: dict, result: dict, started: float) -> None:
    """Email the finished report, reporting the outcome without failing the run."""
    delivery = mailer.send_report(
        pdf_path.read_bytes(),
        pdf_path.name,
        report,
        {
            "slide_count": deck["slide_count"],
            "pages": result["pages"],
            "seconds": time.time() - started,
            "source": Path(deck.get("path", "")).name or "CLI run",
            "missing": [
                key
                for key in config.ALL_KEYS
                if report.get(key, "").strip() == config.MISSING
            ],
        },
    )
    if delivery.get("sent"):
        console.print(f"[bold green]Emailed[/bold green]         {', '.join(delivery['to'])}")
    elif delivery.get("error"):
        console.print(f"[bold red]Email failed[/bold red]    {delivery['error']}")
    else:
        console.print(f"[dim]Email skipped   {delivery.get('skipped', '')}[/dim]")


def _print_summary(report: dict[str, str], deck: dict, guideline_sections: list[str], result) -> None:
    """Print a per-section fill/missing summary so gaps are visible at a glance."""
    table = Table(title=None, show_edge=False, pad_edge=False)
    table.add_column("Section", style="bold")
    table.add_column("Status")
    table.add_column("Words", justify="right")

    for key in config.ALL_KEYS:
        value = report.get(key, config.MISSING)
        missing = value.strip() == config.MISSING
        label = key.replace("_", " ").title()
        status = "[yellow]DATA NOT FOUND[/yellow]" if missing else "[green]filled[/green]"
        table.add_row(label, status, "0" if missing else str(len(value.split())))

    console.print()
    console.print(table)
    console.print(
        f"\nSlides read: {deck['slide_count']} · tables: {len(deck['tables'])} · "
        f"guideline headings: {len(guideline_sections)} · "
        f"logo: {'yes' if deck.get('logo') else 'no'} · "
        f"type profile: {result['profile']} · pages: {result['pages']}"
    )


if __name__ == "__main__":
    sys.exit(main())
