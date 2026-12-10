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

    def synthesize(text, language="nl", voice=None):
        calls.append((text, language, voice))
        return b"RIFF-test-wave", [[0, 0, len(text)]], "nl_NL-pim-medium"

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


def test_lesson_audio_without_voice_is_honest(client, auth_headers, monkeypatch):
    monkeypatch.setattr(lesson_voice, "installed_voices", lambda language=None: [])
    response = client.post("/lesson/audio", json={"text": "Hoi", "language": "nl-NL"}, headers=auth_headers)
    assert response.status_code == 422 and response.json()["error_code"] == "TTS_UNAVAILABLE"


def test_lesson_voices_lists_installed_only(client, auth_headers, fake_voice):
    voices = client.get("/lesson/voices", headers=auth_headers).json()["voices"]
    assert voices["nl"][0] == {"id": "nl_NL-pim-medium", "label": lesson_voice.VOICE_LABELS["nl_NL-pim-medium"],
                               "default": True, "heavy": False}
    assert voices["nl"][1]["default"] is False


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
