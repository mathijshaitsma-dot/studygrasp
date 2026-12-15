"""Router: explain. Endpoints; gedeelde logica komt uit core."""
from fastapi import APIRouter, File, Form, UploadFile, Query, Request, BackgroundTasks
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from core import *  # noqa: F401,F403 (gedeelde helpers/modellen/config)
import auth
from core import _prefetch_pool, _valid_interactive_markdown, generation_age

router = APIRouter()

# Wacht een verzoek op een generatie die al loopt (meestal de prefetch van
# dezelfde dia), dan wachtten we vroeger tot 180 seconden zonder één byte te
# sturen. De client zag al die tijd alleen "AI is een uitleg aan het maken".
# Nu wachten we in korte slices met een heartbeat ertussen: de verbinding blijft
# aantoonbaar levend voor de stall-waakhond van de client, en na DEDUP_WAIT
# geven we het wachten op en genereren we het gewoon zelf.
DEDUP_WAIT_SECONDS = 6
DEDUP_HEARTBEAT_SECONDS = 2
REFRESH_WAIT_SECONDS = 24


def _usable_cached_explanation(cached: Optional[dict], req: ExplainRequest) -> bool:
    if not cached or not cached.get("markdown"):
        return False
    if not explanation_matches_language(cached["markdown"], req.language):
        return False
    if req.question or req.history:
        return True
    return _valid_interactive_markdown(cached["markdown"])




@router.post("/explain")
def explain(req: ExplainRequest, background_tasks: BackgroundTasks, request: Request):
    uid = auth.require_account(request)["id"]
    meta = ensure_document_exists(uid, req.file_hash)
    total_pages = int(meta.get("total_pages") or 0)
    if not total_pages:
        total_pages = len(get_document_texts(req.file_hash)[1])
    if req.page_index < 0 or req.page_index >= total_pages:
        raise_api_error(400, "INVALID_PAGE_INDEX", "Ongeldige page_index.",
                        {"page_index": req.page_index, "total_pages": total_pages})

    # Normale uitleg wordt gedeeld gecachet; een exacte vervolgvraag inclusief
    # chatcontext accountgebonden. Een herhaalde vraag opent daardoor direct,
    # zonder inhoud of modelkeuze te veranderen.
    cache_key = explanation_cache_key_for(req) or follow_up_cache_key_for(uid, req)

    # Lees de gedeelde cache eerst. Een cache_only-poll blijft altijd gratis;
    # bij een echte weergave kost ook een cache-hit éénmalig 1 credit voor dit
    # account. Daarna is exact deze uitleg voor dit account blijvend vrij.
    cached = None
    if cache_key and not req.force_refresh:
        cached = load_explanation_cache(cache_key)
        # Een eerdere provider kon interne metadata zoals "User Safety: safe"
        # als antwoord cachen. Behoud alle goede caches, maar laat zo'n foutstub
        # bij de eerstvolgende opening automatisch opnieuw genereren en
        # overschrijven. Vervolgvragen mogen wel legitiem zeer kort zijn.
        if not _usable_cached_explanation(cached, req):
            cached = None

    if req.cache_only:
        if cached and cached.get("markdown"):
            if req.stream:
                return cached_sse_response(cached)
            return {"ok": True, "markdown": cached["markdown"],
                    "model": cached.get("model"), "cached": True,
                    "used_vision": cached.get("used_vision", True)}
        return {"ok": True, "markdown": None, "cached": False}

    quota_gate(
        request,
        cost=1,
        unlock_key=f"explain:{cache_key}" if cache_key else None,
        force=req.force_refresh,
    )

    if cached and cached.get("markdown"):
        # De huidige uitleg kost geen AI-capaciteit meer: de volgende dia kan
        # dus meteen voorwarmen zonder de zichtbare respons te vertragen.
        if not req.question and not req.history:
            prefetch_ahead(uid, req, total_pages)
        if req.stream:
            return cached_sse_response(cached)
        return {"ok": True, "markdown": cached["markdown"],
                "model": cached.get("model"), "cached": True,
                "used_vision": cached.get("used_vision", True)}

    prepared = prepare_explain_inputs(uid, req)

    if req.stream:
        def stream_with_dedup() -> Iterator[str]:
            claimed = False
            next_prefetch_started = False

            def start_next_prefetch() -> None:
                nonlocal next_prefetch_started
                if next_prefetch_started or req.question or req.history:
                    return
                next_prefetch_started = True
                # Wacht alleen tot de huidige dia daadwerkelijk antwoord geeft;
                # daarna krijgt de volgende dia de volledige leestijd om klaar
                # te komen, zonder de eerste-tokenlatentie te beconcurreren.
                prefetch_ahead(uid, req, total_pages)

            try:
                if cache_key:
                    event, claimed = claim_generation(cache_key)
                    if not claimed:
                        # Deze dia wordt al gegenereerd (bijv. door prefetch): wacht op
                        # het event in plaats van dezelfde uitleg dubbel te genereren.
                        yield sse_event({"type": "start", "status": "waiting"})
                        # De zes seconden gelden vanaf de start van de prefetch,
                        # niet opnieuw vanaf het moment waarop de gebruiker de
                        # dia opent. Een al vijf seconden lopende taak krijgt dus
                        # nog hooguit één seconde voorrang.
                        remaining = (REFRESH_WAIT_SECONDS if req.force_refresh else
                                     max(0.0, DEDUP_WAIT_SECONDS - generation_age(cache_key)))
                        deadline = time.monotonic() + remaining
                        while remaining > 0 and not event.wait(timeout=min(DEDUP_HEARTBEAT_SECONDS, remaining)):
                            if time.monotonic() >= deadline:
                                break
                            yield sse_event({"type": "waiting"})
                            remaining = max(0.0, deadline - time.monotonic())
                        cached = None if req.force_refresh else load_explanation_cache(cache_key)
                        if _usable_cached_explanation(cached, req):
                            start_next_prefetch()
                            yield sse_event({"type": "delta", "text": cached["markdown"]})
                            yield sse_event({"type": "done", "model": cached.get("model"), "cached": True})
                            return
                        # De andere generatie is mislukt of duurde te lang: zelf proberen.
                        event, claimed = claim_generation(cache_key)
                        if req.force_refresh and not claimed:
                            yield sse_event({"type": "error", "code": "AI_GENERATION_BUSY",
                                             "message": "Er loopt nog een generatie voor deze dia. Probeer het opnieuw."})
                            return
                yield from stream_markdown(
                    prepared["contents"], prepared["system_instruction"],
                    cache_key if claimed else None,
                    prepared["used_vision"], interactive=True,
                    minimum_words=prepared["minimum_words"],
                    on_first_delta=start_next_prefetch,
                    explanation_language=req.language,
                )
            finally:
                if claimed:
                    release_generation(cache_key)

        return StreamingResponse(
            stream_with_dedup(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    start = time.perf_counter()
    claimed = False
    try:
        if cache_key:
            event, claimed = claim_generation(cache_key)
            if not claimed:
                remaining = (REFRESH_WAIT_SECONDS if req.force_refresh else
                             max(0.0, DEDUP_WAIT_SECONDS - generation_age(cache_key)))
                event.wait(timeout=remaining)
                cached = None if req.force_refresh else load_explanation_cache(cache_key)
                if _usable_cached_explanation(cached, req):
                    if not req.question and not req.history:
                        prefetch_ahead(uid, req, total_pages)
                    return {
                        "ok": True,
                        "markdown": cached["markdown"],
                        "model": cached.get("model"),
                        "cached": True,
                        "used_vision": cached.get("used_vision", True),
                    }
                event, claimed = claim_generation(cache_key)
                if req.force_refresh and not claimed:
                    raise_api_error(409, "AI_GENERATION_BUSY",
                                    "Er loopt nog een generatie voor deze dia. Probeer het opnieuw.")
        markdown, model_name = generate_markdown(
            prepared["contents"], prepared["system_instruction"], interactive=True,
            minimum_words=prepared["minimum_words"],
            explanation_language=req.language,
        )
        if cache_key and claimed:
            save_explanation_cache(cache_key, markdown, model_name, prepared["used_vision"])
        if not req.question and not req.history:
            prefetch_ahead(uid, req, total_pages)
    finally:
        if claimed:
            release_generation(cache_key)

    return {
        "ok": True,
        "markdown": markdown,
        "model": model_name,
        "cached": False,
        "used_vision": prepared["used_vision"],
        "duration_seconds": round(time.perf_counter() - start, 2),
    }




@router.post("/prefetch/{file_hash}/{page_index}")
def prefetch(
    file_hash: str,
    page_index: int,
    background_tasks: BackgroundTasks,
    request: Request,
    language: str = Query(default="auto"),
    detail_level: Literal["short", "short_plus", "normal", "normal_plus", "long"] = Query(default="normal"),
    mode: Literal["explain", "simple", "study"] = Query(default="explain"),
    audience_level: Literal["beginner", "intermediate", "advanced"] = Query(default="beginner"),
):
    """Genereer de uitleg van een dia alvast op de achtergrond, in een specifieke
    modus/niveau. Zo kan de frontend bv. de Kernpunten-versie (mode=study) van de
    huidige dia vast warmen zodra de gebruiker die modus gebruikt — dan is
    omschakelen instant i.p.v. seconden wachten."""
    if not ENABLE_SPECULATIVE_PREFETCH:
        return {"ok": True, "prefetched": False, "reason": "disabled"}
    identity = auth.require_user(request)
    if identity.get("guest"):
        return {"ok": True, "prefetched": False, "reason": "login-required"}
    # Eigen, ruime IP-noodrem in een aparte bucket: begrenst speculatief warmen
    # zonder van het quotum af te schrijven en zonder de échte /explain-aanvragen
    # van dezelfde gebruiker te verdringen. Zacht falen (geen 429): prefetch is
    # best-effort, dus we laten de klik gewoon zelf genereren als het te druk is.
    client_ip = request.client.host if request is not None and request.client else "unknown"
    if not rate_limit.check(f"prefetch:{client_ip}", max_per_window=PREFETCH_RATE_MAX_PER_MIN):
        return {"ok": True, "prefetched": False, "reason": "rate-limited"}

    ensure_document_exists(auth.require_user_id(request), file_hash)
    _, texts = get_document_texts(file_hash)
    if page_index < 0 or page_index >= len(texts):
        return {"ok": True, "prefetched": False, "reason": "buiten bereik"}

    base_req = ExplainRequest(
        file_hash=file_hash, page_index=page_index,
        language=language, detail_level=detail_level,
        mode=mode, audience_level=audience_level, stream=False,
    )
    background_tasks.add_task(prefetch_one_page, auth.require_user_id(request), base_req, page_index)
    return {"ok": True, "prefetched": True, "page_index": page_index}




@router.post("/summary")
def summarize(req: SummaryRequest, request: Request):
    uid = auth.require_user_id(request)
    ensure_document_exists(uid, req.file_hash)
    digest, file_type, total_pages = build_document_digest(req.file_hash)

    cache_key = sha256_text("|".join([
        "summary", PROMPT_VERSION, req.file_hash, req.language.strip().lower(),
    ]))

    cached = None if req.force_refresh else load_explanation_cache(cache_key)
    quota_gate(request, cost=2, unlock_key=f"summary:{cache_key}",
               force=req.force_refresh)
    if cached and cached.get("markdown"):
        if req.stream:
            def cached_stream():
                yield sse_event({"type": "delta", "text": cached["markdown"]})
                yield sse_event({"type": "done", "model": cached.get("model"), "cached": True})
            return StreamingResponse(cached_stream(), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        return {"ok": True, "markdown": cached["markdown"], "model": cached.get("model"), "cached": True}

    parts: list[Any] = []
    if len(digest) < 400:
        # Nauwelijks tekstlaag (gescand document / afbeeldingen): geef pagina-afbeeldingen mee.
        parts.extend(document_image_parts(req.file_hash, total_pages))
    meta = load_meta(uid, req.file_hash) or {}
    parts.append(text_part(
        f"Document: {meta.get('file_name', 'onbekend')} ({total_pages} pagina's).\n\n"
        f"Inhoud per pagina:\n\n{digest if digest else '(geen tekstlaag; gebruik de afbeeldingen)'}\n\n"
        "Schrijf nu de studiesamenvatting van dit hele document."
    ))
    contents = [Message(role="user", parts=parts)]
    system_instruction = build_summary_system(req.language)

    if req.stream:
        return StreamingResponse(
            stream_markdown(contents, system_instruction, cache_key),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    markdown, model_name = generate_markdown(contents, system_instruction)
    save_explanation_cache(cache_key, markdown, model_name)
    return {"ok": True, "markdown": markdown, "model": model_name, "cached": False}




@router.post("/ask-region")
def ask_region(req: RegionAskRequest, request: Request):
    uid = auth.require_user_id(request)
    ensure_document_exists(uid, req.file_hash)
    quota_gate(request, cost=1)
    _, texts = get_document_texts(req.file_hash)
    if req.page_index < 0 or req.page_index >= len(texts):
        raise_api_error(400, "INVALID_PAGE_INDEX", "Ongeldige page_index.")

    full_image = ensure_slide_image(req.file_hash, req.page_index, "ai")
    if not full_image:
        raise_api_error(404, "IMAGE_NOT_AVAILABLE", "Dia-afbeelding niet beschikbaar.")

    from PIL import Image
    with Image.open(full_image) as img:
        w, h = img.size
        left = int(req.box.x * w)
        top = int(req.box.y * h)
        right = min(w, int((req.box.x + req.box.width) * w))
        bottom = min(h, int((req.box.y + req.box.height) * h))
        if right - left < 8 or bottom - top < 8:
            raise_api_error(400, "REGION_TOO_SMALL", "Het geselecteerde gebied is te klein.")
        crop = img.crop((left, top, right, bottom))
        buf = io.BytesIO()
        crop.save(buf, format="PNG")
        crop_bytes = buf.getvalue()

    question = req.question.strip() or "Leg dit gemarkeerde deel van de dia uit."
    parts = [
        image_part(full_image),
        ai_engine.image_part_bytes(crop_bytes, "image/png"),
        text_part(
            "De eerste afbeelding is de volledige dia (context). De tweede afbeelding is het deel "
            "dat de student heeft gemarkeerd — daar gaat de vraag over.\n\n"
            f"Vraag van de student: {question}"
        ),
    ]
    contents = [Message(role="user", parts=parts)]

    system_instruction = f"""You are an outstanding university tutor. The student selected a specific region of a slide and asks about exactly that part.

RULES
- Answer ONLY about the marked region; use the full slide just as context.
- If the marked region is a QUESTION, EXERCISE or CALCULATION: solve it COMPLETELY and end with the final answer. This is the most important rule:
  * Actually carry out every step to the end — do the substitutions, the algebra and the arithmetic. NEVER stop at "now substitute and compute" or "by symmetry you can double it": perform that computation and reach the concrete final result.
  * Lay it out as numbered steps. Each step shows the real math (the expressions and how they transform), with a short reason why. Show the intermediate algebra so it is easy to follow.
  * State the final answer on its own line, in bold.
  * Be efficient — the math itself does the teaching: no filler, no restating the question, no long meta-commentary.
- Otherwise (a concept, term, formula or figure to explain): be compact and didactic — answer first, then a short explanation (usually 2-8 sentences).
- Math in LaTeX ($...$ / $$...$$). Be precise about what is visually there; do not guess. If something needed is missing, state the assumption briefly and continue to the final answer.
- {language_rule_for(req.language)}

Return pure markdown only."""

    if req.stream:
        return StreamingResponse(
            stream_markdown(contents, system_instruction, None),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    markdown, model_name = generate_markdown(contents, system_instruction)
    return {"ok": True, "markdown": markdown, "model": model_name}
