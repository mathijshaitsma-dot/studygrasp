# StudyGrasp

Upload een college (PDF, PowerPoint, Word of een foto) en krijg per dia AI-uitleg als een docent, plus samenvattingen, overhoormodus, een tentamenmodus met herhaalplanning, en flashcards met spaced repetition.

- **Backend**: FastAPI — dunne app (`backend.py`), endpoints per domein in `routers/`, gedeelde logica in `core.py`, eigen multi-provider AI-laag (`ai_engine.py` — Gemini/Groq/OpenRouter/Mistral/GitHub Models met automatische fallback). Zie [ARCHITECTURE.md](ARCHITECTURE.md).
- **Frontend**: vanilla JS, geen build-stap (`frontend/`). Externe libs lokaal gevendord in `frontend/vendor/`.
- **Opslag**: lokale schijf, optioneel gespiegeld naar Supabase voor permanente/gedeelde cache (`cache_store.py`, zie [SUPABASE_SETUP.md](SUPABASE_SETUP.md)).

## Snel starten (Windows)

Dubbelklik **`Start StudyGrasp.bat`** — dat start backend (poort 8000) en frontend (poort 5173) en opent de app in je browser.

Handmatig:

```
venv\Scripts\python.exe -m uvicorn backend:app --port 8000
venv\Scripts\python.exe frontend\serve.py 5173
```

### Stemmen voor de docentmodus

Installeer de pakketten uit `requirements.txt` en voer op Windows eenmalig
`venv\Scripts\python.exe tools/install_lesson_voices.py` uit. Het script controleert
de vijf Piper-modellen en bewaart de bijbehorende modelkaarten met bron en licentie
in `cache/lesson-voices`. In Docker gebeurt dit tijdens de build. De lesstemmen
werken daarna zonder netwerkverbinding. Voor het maken van het lesplan is een
AI-verbinding nodig. In de docentmodus kies je zelf de taal en de stem.

Wil je kunnen kiezen uit meer stemmen, voer het script dan uit met `--all`: dat
haalt ook de alternatieve stemmen per taal op. Noem je losse stemnamen achter het
script (`install_lesson_voices.py nl_NL-ronnie-medium`), dan komen die erbij; zo
staan er in de Docker-image drie Nederlandse stemmen klaar. Stemmen met `-high` in de naam
klinken iets voller, maar rekenen op een gewone CPU trager dan realtime; ze staan
daarom in de lijst gemarkeerd. Met `tools/measure_voice_pace.py` meet je het tempo
van de geïnstalleerde stemmen op jouw machine.

### Environment-variabelen

Kopieer [`.env.example`](.env.example) naar `.env` en vul aan. Zonder `.env` draait alles lokaal, alleen zonder AI-providers (geen uitleg/quiz/flashcards mogelijk) en zonder Supabase (cache blijft lokaal, overleeft geen deploy zonder persistente schijf). Minstens één AI-provider-key is nodig om de kernfunctionaliteit te testen.

## Tests

```
venv\Scripts\python.exe -m pip install -r requirements.txt
venv\Scripts\python.exe -m pytest tests/ -v
```

Draait ook automatisch in GitHub Actions bij elke push/PR (`.github/workflows/tests.yml`). De tests raken geen echte AI-providers aan — ze dekken opslag, eigendom, rate-limiting en de herhaalplanning-logica.

## Meer documentatie

- [API_DOCS.md](API_DOCS.md) — alle endpoints.
- [SUPABASE_SETUP.md](SUPABASE_SETUP.md) — permanente gedeelde cache + freemium-metering inschakelen.

## Bekende beperkingen

- Nog geen accounts/inlog — "eigendom" van documenten/mappen loopt op een anonieme, niet-vervalsingsbestendige apparaat-id. Prima voor persoonlijk gebruik of een kleine groep, niet bedoeld als echte beveiliging.
- Nog geen betaalflow. Het eerste account wordt `owner` en is onbeperkt; latere
  accounts zijn `free` en vallen onder de freemium-quota (`ENABLE_QUOTA`).
- PPT/PPTX/DOCX-conversie vereist LibreOffice op de server.
