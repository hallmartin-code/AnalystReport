@app.post("/generate")
def generate():
    """Validate the upload, then run the report as a background job.

    Every run synthesizes both reports and takes about five minutes, well past
    the platform proxy's patience for a single request, so the browser gets a
    job id and polls for it.
    """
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
    arguments = (
        upload.read(),
        deck_suffix,
        deck_name,
        guideline_bytes,
        guideline_suffix,
        client_name,
    )

    _purge_jobs()
    job_id = uuid.uuid4().hex
    with _JOBS_LOCK:
        _JOBS[job_id] = {"state": "running", "created": time.time()}

    def worker() -> None:
        try:
            update = {"state": "done", "outcome": _run_pipeline(*arguments)}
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
