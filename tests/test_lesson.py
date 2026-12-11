"""Docentmodus: lesplan, aanwijzingen en de lokale docentstem."""
import fitz
import pytest

import lesson_voice
from routers import lesson, lesson_speech


@pytest.fixture()
def plan_calls(monkeypatch):
    """Vervangt de AI door een vast lesplan en houdt het aantal aanroepen bij."""
    calls = []

    def generate(*args, **kwargs):
        calls.append(True)
        return lesson.Lesson(scenes=[
            lesson.Scene(narration="Eerste zin. Tweede zin.", note="Kern",
                         marks=[lesson.Mark(anchor=0, kind="underline", at=1)]),
            lesson.Scene(narration="Context", note="Detail",
                         marks=[lesson.Mark(anchor=-1, box_2d=[900, 900, 100, 100], kind="circle")]),
        ])
    monkeypatch.setattr(lesson.core, "generate_structured", generate)
    monkeypatch.setattr(lesson.lesson_speech, "prewarm", lambda *a, **k: None)
    return calls


@pytest.fixture()
def fake_voice(monkeypatch):
    """Eén geïnstalleerde stem en een synthese die geen model nodig heeft."""
    calls = []

    def synthesize(text, language="nl", voice=None, style=None, display=None):
        calls.append((text, language, voice, lesson_voice.style_key(style), display or ""))
        shown = display or text
        return b"RIFF-test-wave", [[0, 0, len(shown)]], "nl_NL-pim-medium"

    monkeypatch.setattr(lesson_voice, "installed_voices",
                        lambda language=None: ["nl_NL-pim-medium", "nl_NL-ronnie-medium"])
    monkeypatch.setattr(lesson_voice, "synthesize", synthesize)
    return calls


def test_rotated_anchor():
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=200)
        page.insert_text((30, 45), "Titel")
        page.set_rotation(90)
        box = lesson.text_targets(page)[0]["box"]
        assert .7 < box[0] < .85 and box[1] < .1


def test_two_drawings_stay_two_figures_behind_a_background():
    """Een achtergrondvlak raakt alles; zonder filter is de hele dia één figuur."""
    with fitz.open() as doc:
        page = doc.new_page(width=800, height=600)
        page.draw_rect(fitz.Rect(0, 0, 800, 600), color=(1, 1, 1), fill=(1, 1, 1))  # achtergrond
        page.draw_rect(fitz.Rect(60, 80, 300, 300), color=(0, 0, 0), width=2)       # schema links
        page.draw_circle(fitz.Point(600, 200), 90, color=(0, 0, 0), width=2)        # schema rechts
        page.draw_rect(fitz.Rect(0, 560, 800, 585), color=(0.8, 0, 0), fill=(0.8, 0, 0))  # voetbalk
        figures = [t for t in lesson.text_targets(page) if t["figure"]]
    assert len(figures) == 2                       # de voetbalk telt niet mee
    assert all(box[3] < 0.9 for box in (f["box"] for f in figures))


def test_the_same_line_is_only_offered_once():
    """Een ingesloten afbeelding levert dezelfde regel soms dubbel op."""
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=200)
        page.insert_text((30, 45), "Cardiac output")
        page.insert_text((30, 45), "Cardiac output")
        texts = [t["text"] for t in lesson.text_targets(page)]
    assert texts.count("Cardiac output") == 1


def test_lesson_uses_owned_slide_and_reuses_plan(client, uploaded_doc, make_account, plan_calls):
    file_hash, headers = uploaded_doc
    body = {"file_hash": file_hash, "page_index": 0}
    response = client.post("/lesson", json=body, headers=headers)
    assert response.status_code == 200, response.text
    scenes = response.json()["scenes"]
    # Een tekstregel levert een kader op; een ongeldig eigen kader wordt genegeerd.
    assert scenes[0]["marks"][0]["kind"] == "underline" and len(scenes[0]["marks"][0]["boxes"]) == 1
    assert scenes[1]["marks"] == []
    # `at` kan nooit buiten de zinnen van de uitleg vallen.
    assert scenes[0]["marks"][0]["at"] == 1
    assert client.post("/lesson", json=body, headers=headers).json() == response.json()
    assert len(plan_calls) == 1
    assert client.post("/lesson", json=body, headers=make_account()).status_code >= 400
    assert client.post("/lesson", json={**body, "page_index": 1}, headers=headers).status_code == 400


def test_lesson_marks_follow_anchor_range_and_sentence_count():
    targets = [{"text": "een", "box": [0.1, 0.1, 0.5, 0.15]},
               {"text": "twee", "box": [0.1, 0.16, 0.6, 0.21]},
               {"text": "drie", "box": [0.1, 0.22, 0.4, 0.27]}]
    spanning = lesson.Mark(anchor=0, anchor_end=2, kind="underline")
    assert len(lesson._mark_boxes(spanning, targets)) == 3          # één streep per regel
    ringed = lesson.Mark(anchor=0, anchor_end=2, kind="circle")
    assert lesson._mark_boxes(ringed, targets) == [[0.1, 0.1, 0.6, 0.27]]   # één kader eromheen
    assert lesson._mark_boxes(lesson.Mark(anchor=9, kind="underline"), targets) == []
    assert lesson._mark_boxes(lesson.Mark(box_2d=[900, 100, 100, 900]), targets) == []   # omgekeerd
    # [ymin, xmin, ymax, xmax] op 0-1000 wordt [links, boven, rechts, onder] in fracties.
    assert lesson._mark_boxes(lesson.Mark(box_2d=[300, 100, 600, 800]), targets) == [[0.1, 0.3, 0.8, 0.6]]


def test_lesson_points_inside_a_figure_with_its_own_box():
    figure = {"text": "[FIGURE]", "figure": True, "box": [0.2, 0.5, 0.9, 0.9]}
    targets = [{"text": "een", "box": [0.1, 0.1, 0.5, 0.15]}, figure]
    # Een detail ín de figuur: het eigen kader is scherper dan de hele plaat.
    detail = lesson.Mark(anchor=1, box_2d=[660, 560, 695, 590], kind="arrow")
    assert lesson._mark_boxes(detail, targets) == [[0.56, 0.66, 0.59, 0.695]]
    # Een kader dat naast de figuur is gegokt valt terug op de figuur zelf.
    beside = lesson.Mark(anchor=1, box_2d=[50, 50, 120, 150], kind="circle")
    assert lesson._mark_boxes(beside, targets) == [figure["box"]]
    # Bij een tekstregel blijft de regel uit de PDF leidend.
    text = lesson.Mark(anchor=0, box_2d=[660, 560, 695, 590], kind="underline")
    assert lesson._mark_boxes(text, targets) == [targets[0]["box"]]


def test_lesson_prompt_mentions_language_and_continuity():
    opening = lesson.build_plan_prompt(language="nl-NL", file_name="Hemodynamica", page_label="dia",
                                       page_index=0, total_pages=31, previous_summary="", incremental=False)
    assert "Dutch" in opening and "opening slide" in opening
    middle = lesson.build_plan_prompt(language="de-DE", file_name="X", page_label="dia", page_index=5,
                                      total_pages=31, previous_summary="- Weerstand", incremental=True)
    assert "German" in middle and "only what is new" in middle and "- Weerstand" in middle
    last = lesson.build_plan_prompt(language="en-GB", file_name="X", page_label="dia", page_index=30,
                                    total_pages=31, previous_summary="", incremental=False)
    assert "last slide" in last
    # De taal moet ook achteraan staan: een dia vol Engelse tekst sleepte het model
    # anders mee, en dan kreeg een Nederlandse student ineens een Engels college.
    assert middle.rindex("German") > middle.rindex("Return only the JSON") - 400
    # Halverwege juist niet afsluiten; dat deed het model uit zichzelf.
    assert "more slides follow" in middle


def test_prompt_explains_pointing_on_a_scanned_slide():
    """Een gefotografeerde dia heeft geen tekstlaag, dus geen genummerde onderdelen."""
    scanned = lesson.build_plan_prompt(language="nl-NL", file_name="X", page_label="dia", page_index=1,
                                       total_pages=9, previous_summary="", incremental=False,
                                       has_targets=False)
    assert "no selectable parts" in scanned and "leave anchor at -1" in scanned
    assert "The numbered list below holds" not in scanned
    normal = lesson.build_plan_prompt(language="nl-NL", file_name="X", page_label="dia", page_index=1,
                                      total_pages=9, previous_summary="", incremental=False)
    assert "The numbered list below holds" in normal and "no selectable parts" not in normal


def test_a_mark_without_anchor_or_box_is_thrown_away():
    """Liever niets aanwijzen dan de verkeerde regel onderstrepen."""
    targets = [{"box": [0.1, 0.1, 0.9, 0.2], "text": "titel"}]
    verzonnen = lesson.Mark(anchor=7, kind="underline")
    assert lesson._mark_boxes(verzonnen, targets) == []
    eigen = lesson.Mark(anchor=7, box_2d=[100, 100, 200, 900], kind="circle")
    assert len(lesson._mark_boxes(eigen, targets)) == 1


def test_speech_text_speaks_symbols_units_and_abbreviations():
    spoken = lesson_voice.speech_text("**Let op**: R ≈ 8ηL/(π r⁴) bij 120 mmHg, bijv. 5 ml/min.", "nl")
    assert "is ongeveer" in spoken and "tot de vierde" in spoken
    assert "millimeter kwik" in spoken and "milliliter per minuut" in spoken
    assert "bijvoorbeeld" in spoken and "**" not in spoken and "èta" in spoken
    assert lesson_voice.speech_text("1.200 N en 5-10 kg", "nl").startswith("1200 newton en 5 tot 10 kilogram")
    assert "Zum Beispiel" in lesson_voice.speech_text("Z.B. 20 mmHg", "de")
    assert "for example" in lesson_voice.speech_text("Flow is approx. 5 L/min, e.g. here", "en")
    assert lesson_voice.speech_text("Geen leesteken", "nl").endswith(".")


def test_sentences_keep_original_positions():
    text = "Eerste zin. Tweede zin met 5 mmHg!\nDerde?"
    spans = lesson_voice.sentences(text)
    assert [text[start:start + length] for start, length in spans] == [
        "Eerste zin.", "Tweede zin met 5 mmHg!", "Derde?"]
    long_text = ", ".join(["een flink stuk tekst zonder punt"] * 12)
    assert len(lesson_voice.sentences(long_text)) > 1          # knipt bij een komma


def test_language_and_voice_resolution(monkeypatch):
    assert lesson_voice.language_key("nl-NL") == "nl"
    assert lesson_voice.language_key("Nederlands") == "nl"
    assert lesson_voice.language_key("sv-SE") == "en"
    monkeypatch.setattr(lesson_voice, "installed_voices", lambda language=None: ["nl_NL-pim-medium"])
    assert lesson_voice.resolve_voice("nl-NL", "bestaat-niet") == "nl_NL-pim-medium"
    monkeypatch.setattr(lesson_voice, "installed_voices", lambda language=None: [])
    assert lesson_voice.resolve_voice("nl-NL") is None


def test_lesson_audio_is_cached_and_returns_marks(client, auth_headers, fake_voice):
    body = {"text": "Testzin voor de docentstem.", "language": "nl-NL"}
    for _ in range(2):
        response = client.post("/lesson/audio", json=body, headers=auth_headers)
        assert response.status_code == 200 and response.content == b"RIFF-test-wave"
        assert response.headers["content-type"] == "audio/wav"
        assert response.headers["x-speech-marks"] == f"[[0,0,{len(body['text'])}]]"
    assert len(fake_voice) == 1                                 # tweede keer uit de cache


def test_spoken_text_and_shown_text_are_cached_apart(client, auth_headers, fake_voice):
    """Een Engelse term gaat fonetisch naar de stem, maar staat gewoon op het scherm."""
    body = {"text": "Dat heet de kardiek autpoet.", "display": "Dat heet de cardiac output.",
            "language": "nl-NL", "style": "lively"}
    response = client.post("/lesson/audio", json=body, headers=auth_headers)
    assert response.status_code == 200
    # De markeringen wijzen naar de tekst die de student ziet, niet naar de uitspraak.
    assert response.headers["x-speech-marks"] == f"[[0,0,{len(body['display'])}]]"
    assert fake_voice[-1][3] == "lively" and fake_voice[-1][4] == body["display"]
    # Zonder schermtekst is het een andere opname, met een eigen plek in de cache.
    client.post("/lesson/audio", json={"text": body["text"], "language": "nl-NL"},
                headers=auth_headers)
    assert len(fake_voice) == 2


def test_lesson_audio_without_voice_is_honest(client, auth_headers, monkeypatch):
    monkeypatch.setattr(lesson_voice, "installed_voices", lambda language=None: [])
    response = client.post("/lesson/audio", json={"text": "Hoi", "language": "nl-NL"}, headers=auth_headers)
    assert response.status_code == 422 and response.json()["error_code"] == "TTS_UNAVAILABLE"


def test_lesson_voices_lists_installed_only(client, auth_headers, fake_voice):
    voices = client.get("/lesson/voices", headers=auth_headers).json()["voices"]
    assert voices["nl"][0] == {"id": "nl_NL-pim-medium", "label": lesson_voice.VOICE_LABELS["nl_NL-pim-medium"],
                               "default": True, "heavy": False, "lively": False}
    assert voices["nl"][1]["default"] is False
    # Ronnie varieert het meest in toonhoogte; daar begint een levendig college mee.
    assert voices["nl"][1]["lively"] is True


def test_read_aloud_falls_back_to_local_voice(client, auth_headers, fake_voice, monkeypatch):
    """Microsoft blokkeert edge-tts; voorlezen moet dan lokaal doorgaan, met timing."""
    from routers import media

    def broken(*args, **kwargs):
        raise RuntimeError("403 van Microsoft")
    monkeypatch.setattr(media, "_tts_synth", broken)
    body = {"text": "Voorleestekst voor de studeermodus.", "language": "nl-NL"}
    marks = client.post("/tts-marks", json=body, headers=auth_headers).json()["marks"]
    assert marks and marks[0]["c"] == 0 and marks[0]["w"].startswith("Voorleestekst")
    audio = client.post("/tts", json=body, headers=auth_headers)
    assert audio.status_code == 200 and audio.headers["content-type"] == "audio/wav"
    assert len(fake_voice) == 1                                 # audio en timing uit één synthese


def test_figures_survive_a_crowded_slide_and_say_where_they_are():
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=1200)
        for i in range(120):                       # meer tekstregels dan de lijst aankan
            page.insert_text((20, 12 + i * 9), f"regel {i}")
        page.draw_rect(fitz.Rect(250, 500, 380, 700), color=(0, 0, 0), fill=(0.6, 0.6, 0.9))
        targets = lesson.text_targets(page)
        figures = [t for t in targets if t["figure"]]
        assert len(targets) <= lesson.MAX_TARGETS
        assert figures, "een figuur mag nooit wegvallen omdat de dia veel tekst heeft"
        # Het label zegt waar de figuur staat, zodat twee figuren uit elkaar te houden zijn.
        assert figures[0]["text"].startswith("[FIGURE 6") and "down]" in figures[0]["text"]


def test_thousands_separator_follows_the_language():
    assert lesson_voice.speech_text("Er zijn 1.200 vaten.", "nl").startswith("Er zijn 1200")
    # In het Engels is de punt een decimaalteken: 3.141 blijft 3.141.
    assert "3.141" in lesson_voice.speech_text("Pi is 3.141 here.", "en")
    assert "1200" in lesson_voice.speech_text("There are 1,200 cells.", "en")


def test_read_aloud_skips_the_dead_cloud_voice_after_one_failure(monkeypatch):
    from routers import media
    tried = []

    def failing(text, voice):
        tried.append(text)
        raise RuntimeError("403")

    monkeypatch.setattr(media, "_tts_synth", failing)
    monkeypatch.setattr(media, "_local_tts", lambda text, language: ("pad.wav", []))
    monkeypatch.setattr(media, "_edge_blocked_until", 0.0)
    assert media._speech("Hallo", "nl-NL")[1] == "audio/wav"
    assert media._speech("Hallo", "nl-NL")[1] == "audio/wav"
    # De tweede keer wacht niemand meer op de handshake die toch mislukt.
    assert len(tried) == 1


def test_a_question_during_the_lecture_comes_back_as_spoken_scenes(
        client, uploaded_doc, plan_calls, monkeypatch):
    """Een vraag levert scenes op, geen lap tekst: de docent vertelt het antwoord."""
    def generate(*args, **kwargs):
        return lesson.Aside(scenes=[lesson.Scene(
            narration="Dat komt door de weerstand. Kijk maar.", note="Weerstand",
            board=["R ~ 1 / r⁴"], marks=[lesson.Mark(anchor=0, kind="underline", at=1)])])
    monkeypatch.setattr(lesson.core, "generate_structured", generate)
    file_hash, headers = uploaded_doc
    response = client.post("/lesson/aside", headers=headers, json={
        "file_hash": file_hash, "page_index": 0, "question": "Waarom is dat zo?"})
    assert response.status_code == 200, response.text
    scene = response.json()["scenes"][0]
    assert scene["board"] == ["R ~ 1 / r⁴"]
    assert scene["marks"] and scene["marks"][0]["kind"] == "underline"


def test_a_selected_region_is_sent_along_enlarged(client, uploaded_doc, plan_calls, monkeypatch,
                                                 tmp_path):
    """Bij een kader gaat de uitsnede mee: details in een grafiek zijn anders te klein."""
    from PIL import Image
    slide = tmp_path / "dia.png"
    Image.new("RGB", (800, 600), "white").save(slide)
    monkeypatch.setattr(lesson.core, "ensure_slide_image", lambda *a, **k: slide)
    seen = {}

    def generate(contents, prompt, *args, **kwargs):
        seen["images"] = sum(1 for part in contents[0].parts if getattr(part, "image_bytes", None)
                             or getattr(part, "image_path", None))
        seen["prompt"] = prompt
        return lesson.Aside(scenes=[lesson.Scene(
            narration="Hier staat de curve.", note="Curve",
            marks=[lesson.Mark(anchor=-1, box_2d=[100, 100, 300, 300], kind="circle")])])
    monkeypatch.setattr(lesson.core, "generate_structured", generate)
    file_hash, headers = uploaded_doc
    response = client.post("/lesson/aside", headers=headers, json={
        "file_hash": file_hash, "page_index": 0,
        "box": {"x": 0.1, "y": 0.5, "width": 0.4, "height": 0.3}})
    assert response.status_code == 200, response.text
    assert seen["images"] == 2                       # de hele dia én de uitsnede
    assert "10% to 50% across" in seen["prompt"]


def test_the_lecture_may_not_skip_a_figure():
    prompt = lesson.build_plan_prompt(language="nl-NL", file_name="college", page_label="dia",
                                      page_index=3, total_pages=10, previous_summary="",
                                      incremental=False)
    assert "every\nfigure gets at least one scene of its own" in prompt


def test_a_lost_multiplication_sign_is_put_back():
    """Het model leverde "CO = HR ! SV"; zo staat er onzin op het kladblok."""
    assert lesson._tidy_board("CO = HR ! SV ↑") == "CO = HR × SV ↑"
    assert lesson._tidy_board("Q = A*v") == "Q = A × v"
    assert lesson._tidy_board("Let op! Dit telt") == "Let op! Dit telt"


def test_a_slide_that_points_at_nothing_is_asked_again(client, uploaded_doc, monkeypatch):
    """Een dia zonder één aanwijzing is een docent met zijn handen in zijn zakken."""
    beurten = []

    def generate(*args, **kwargs):
        beurten.append(True)
        if len(beurten) == 1:                       # eerste poging: alles geweigerd
            return lesson.Lesson(scenes=[lesson.Scene(
                narration="Zin een.", note="Kop", marks=[lesson.Mark(kind="none")])])
        return lesson.Lesson(scenes=[lesson.Scene(
            narration="Zin een.", note="Kop", marks=[lesson.Mark(anchor=0, kind="underline")])])
    monkeypatch.setattr(lesson.core, "generate_structured", generate)
    monkeypatch.setattr(lesson.lesson_speech, "prewarm", lambda *a, **k: None)
    file_hash, headers = uploaded_doc
    response = client.post("/lesson", json={"file_hash": file_hash, "page_index": 0},
                           headers=headers)
    assert response.status_code == 200, response.text
    assert len(beurten) == 2
    assert response.json()["scenes"][0]["marks"]
