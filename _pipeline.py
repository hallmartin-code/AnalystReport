def _run_pipeline(
    deck_bytes: bytes,
    deck_suffix: str,
    deck_name: str,
    guideline_bytes: bytes | None,
    guideline_suffix: str,
    client_name: str,
) -> dict[str, Any]:
    """Extract once, synthesize both reports, render both, email the short one.

    A run produces two artefacts from a single extraction: the long-form Word
    report, which is what the browser downloads, and the one-pager, which is
    what lands in the desk inbox. The email carries the one-pager's sections in
    its body and the PDF as its attachment, so the inbox stays skimmable while
    the full analysis is a download away.

    Raises PipelineError for anything the caller should see as a clean failure.
    """
    started = time.time()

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
            long_report = longform.synthesize(
                extracted_deck=deck, client_name=client_name, model=config.LLM_MODEL
            )
            short_report = analyzer.synthesize_report(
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

        docx_path = workspace_path / "report.docx"
        long_result = docx_writer.render_docx(long_report, docx_path, report_date=date.today())
        docx_bytes = docx_path.read_bytes()

        pdf_path = workspace_path / "report.pdf"
        short_result = renderer.render_report(
            short_report, pdf_path, logo=deck.get("logo"), report_date=date.today()
        )
        pdf_bytes = pdf_path.read_bytes()

    company = (
        long_report.get("company_name")
        or short_report.get("company_name")
        or client_name
        or "Company"
    )
    stem = _slugify(company)
    download_name = f"{stem}_analyst_report.docx"
    pdf_name = f"{stem}_one_pager.pdf"

    missing = [
        key for key in config.ALL_KEYS
        if str(short_report.get(key, "")).strip() == config.MISSING
    ]
    long_missing = [
        key for key in longform.all_text_keys()
        if str(long_report.get(key, "")).strip() == config.MISSING
    ]

    # The email is the short read: one-pager sections in the body, one-pager PDF
    # attached. Best-effort, so a Resend failure never costs the finished report.
    delivery = mailer.send_report(
        pdf_bytes,
        pdf_name,
        short_report,
        {
            "slide_count": deck["slide_count"],
            "pages": short_result["pages"],
            "seconds": time.time() - started,
            "model": config.LLM_MODEL,
            "source": deck_name,
            "missing": missing,
            "guideline": "attached" if guideline_suffix else "",
            "long_form": (
                f"{long_result['words']:,} words · {long_result['sections']} sections · "
                f"{long_result['tables']} tables (downloaded separately)"
            ),
        },
    )
    if delivery.get("error"):
        app.logger.error("Report email failed: %s", delivery["error"])

    elapsed = time.time() - started
    app.logger.info(
        "Generated %s | slides=%s onepager_missing=%s longform_missing=%s "
        "words=%s in %.1fs",
        company,
        deck["slide_count"],
        len(missing),
        len(long_missing),
        long_result["words"],
        elapsed,
    )

    headers = {
        "X-Report-Company": company,
        "X-Report-Slides": str(deck["slide_count"]),
        "X-Report-Missing": str(len(long_missing)),
        "X-Report-Missing-Fields": ", ".join(long_missing),
        "X-Report-Pages": f"{long_result['words']:,} words",
        "X-Report-Format": "longform+email",
        "X-Report-Seconds": f"{elapsed:.0f}",
    }
    if delivery.get("sent"):
        headers["X-Report-Emailed"] = ", ".join(delivery.get("to", []))
    elif delivery.get("error"):
        headers["X-Report-Email-Error"] = delivery["error"][:200]
    if guideline_note:
        headers["X-Report-Note"] = guideline_note

    return {"bytes": docx_bytes, "download_name": download_name, "headers": headers}
