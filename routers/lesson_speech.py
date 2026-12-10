"""De docentstem: lokale synthese, gecachet, met tijdmarkeringen voor de speler."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

import auth
import core
import lesson_voice

router = APIRouter()
# Synthese is CPU-werk en wordt al geserialiseerd door de inference-lock in
# lesson_voice. Eén achtergrondwerker is daarom genoeg om de volgende scene voor te
# bereiden terwijl de student naar de huidige luistert, zonder de server te verstikken.
_warm_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lesson-voice")


class LessonSpeech(BaseModel):
    text: str = Field(min_length=1, max_length=1600)
    language: str = Field(default="nl-NL", max_length=80)
    voice: str | None = Field(default=None, max_length=80)
    # Wat er op het scherm staat, als dat afwijkt van wat er wordt gezegd (een Engelse
    # term wordt fonetisch ingesproken). De tijdmarkeringen horen bij déze tekst.
    display: str = Field(default="", max_length=1600)
    style: str = Field(default="", max_length=16)


def _cache_key(text: str, voice: str, style: str = "", display: str = "") -> str:
    """Sleutel van één opname. De rustige stijl zonder eigen schermtekst houdt bewust
    de oude vorm, zodat alles wat al is ingesproken in de cache blijft tellen."""
    extra = ""
    if lesson_voice.style_key(style) != lesson_voice.DEFAULT_STYLE:
        extra += f"|{lesson_voice.style_key(style)}"
    if display and display != text:
        extra += f"|toon:{core.sha256_text(display)[:16]}"
    return core.sha256_text(f"{lesson_voice.ENGINE}|{lesson_voice.REVISION}|{voice}{extra}|{text}")


def _marks_header(marks) -> dict[str, str]:
    # Zuiver ASCII (alleen getallen), want HTTP-headers zijn geen UTF-8. De speler
    # haalt de zinstekst zelf uit de narratie met deze posities.
    return {"X-Speech-Marks": json.dumps(marks, separators=(",", ":"))}


def cached(text: str, voice: str, style: str = "", display: str = ""):
    """(pad, markeringen) als deze zin al eerder is ingesproken, anders None."""
    key = _cache_key(text, voice, style, display)
    path = core.cache_store.blob_local_path("tts_cache", key + ".wav")
    marks = core.cache_store.get_json("tts_marks", key)
    if path is not None and marks is not None:
        return path, marks.get("marks", [])
    return None


def render(text: str, language: str, voice: str, style: str = "",
           display: str = "") -> tuple[bytes, list]:
    """Synthetiseer en cache. Blokkeert; roep dit nooit vanuit de event-loop aan.

    Het voorbereiden op de achtergrond en het echte afspelen vragen vaak exact dezelfde
    zin. Zonder claim zou de student de volle synthesetijd wachten terwijl dezelfde
    opname al werd gemaakt; nu lift de tweede aanvrager mee op de eerste.
    """
    claim = "lesson-voice-" + _cache_key(text, voice, style, display)
    event, claimed = core.claim_generation(claim)
    if not claimed:
        event.wait(timeout=120)
        hit = cached(text, voice, style, display)
        if hit:
            return Path(hit[0]).read_bytes(), hit[1]
        event, claimed = core.claim_generation(claim)   # de ander is mislukt: zelf doen
    try:
        data, marks, used = lesson_voice.synthesize(text, language, voice, style, display)
        key = _cache_key(text, used, style, display)
        core.cache_store.put_blob("tts_cache", key + ".wav", data, "audio/wav")
        core.cache_store.put_json("tts_marks", key, {"marks": marks})
        core.prune_derived_cache()
        return data, marks
    finally:
        if claimed:
            core.release_generation(claim)


def ensure(text: str, language: str, voice: str | None = None, style: str = "",
           display: str = ""):
    """(pad op schijf, markeringen) — spreekt de tekst in als dat nog niet gebeurd is.

    Ook het gewone voorlezen in de studeermodus loopt hierlangs, want de neurale
    cloudstem van Microsoft is dichtgezet; zie routers/media.py.
    """
    name = lesson_voice.resolve_voice(language, voice, style)
    if not name:
        raise FileNotFoundError(f"geen lesstem geïnstalleerd voor {language}")
    hit = cached(text, name, style, display)
    if hit:
        return hit
    _, marks = render(text, language, name, style, display)
    path = core.cache_store.blob_local_path("tts_cache", _cache_key(text, name, style, display) + ".wav")
    if path is None:
        raise RuntimeError("audio kon niet worden opgeslagen")
    return path, marks


def prewarm(texts, language: str, voice: str | None = None, limit: int = 3,
            style: str = "") -> None:
    """Spreek de eerste scenes van een dia alvast in, op de achtergrond.

    Het lesplan maken kost de AI een paar seconden; die tijd gebruiken we om de stem
    al te laten klinken. Daardoor begint de les direct in plaats van na de volle
    synthesetijd. Fouten zijn hier onschuldig: de speler vraagt het anders gewoon op
    het moment zelf opnieuw aan.
    """
    name = lesson_voice.resolve_voice(language, voice, style)
    if not name:
        return
    for item in list(texts)[:limit]:
        text, display = item if isinstance(item, tuple) else (item, "")
        if text and not cached(text, name, style, display):
            _warm_pool.submit(_warm_one, text, language, name, style, display)


def _warm_one(text: str, language: str, voice: str, style: str = "", display: str = "") -> None:
    try:
        if not cached(text, voice, style, display):
            render(text, language, voice, style, display)
    except Exception as error:   # pragma: no cover - voorbereiding mag nooit storen
        core.logger.info("Voorbereiden lesstem overgeslagen (%s)", type(error).__name__)


@router.get("/lesson/voices")
def lesson_voices(request: Request):
    """Welke docentstemmen er echt op deze server staan, per taal."""
    auth.require_user(request)
    voices = {}
    for language in lesson_voice.CATALOG:
        installed = lesson_voice.installed_voices(language)
        if installed:
            # "lively" markeert de stem die het meest in toonhoogte varieert: die kiest
            # de speler vanzelf bij een levendige voordracht.
            lively = lesson_voice.lively_voice(language)
            voices[language] = [{"id": name, "label": lesson_voice.VOICE_LABELS.get(name, name),
                                 "default": index == 0, "lively": name == lively,
                                 "heavy": name in lesson_voice.HEAVY_VOICES}
                                for index, name in enumerate(installed)]
    return {"voices": voices}


@router.post("/lesson/audio")
def lesson_audio(req: LessonSpeech, request: Request):
    user = auth.require_account(request)
    voice = lesson_voice.resolve_voice(req.language, req.voice, req.style)
    if not voice:
        core.raise_api_error(422, "TTS_UNAVAILABLE",
                             "Voor deze taal staat geen docentstem op de server.")
    hit = cached(req.text, voice, req.style, req.display)
    if hit:
        path, marks = hit
        return FileResponse(path, media_type="audio/wav", headers=_marks_header(marks))
    if not core.rate_limit.check("lesson-speech:" + user["id"], max_per_window=60):
        core.raise_api_error(429, "RATE_LIMITED", "Wacht even voordat je de stem opnieuw start.")
    try:
        data, marks = render(req.text, req.language, voice, req.style, req.display)
    except Exception as error:
        core.logger.warning("Docentstem %s mislukt (%s)", voice, type(error).__name__)
        core.raise_api_error(503, "TTS_UNAVAILABLE", "De docentstem is nu niet beschikbaar.",
                             core.debug_reason(error))
    return Response(data, media_type="audio/wav", headers=_marks_header(marks))
