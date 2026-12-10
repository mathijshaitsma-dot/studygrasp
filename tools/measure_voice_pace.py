r"""Meet het spreektempo van elke geïnstalleerde docentstem en reken de ijking uit.

Een Piper-model heeft zijn eigen tempo: zonder correctie ratelt de ene stem door een
college terwijl de andere sleept. Dit script spreekt per stem dezelfde proeftekst in,
meet het tempo en print de factor die de stem op het doeltempo van `WORDS_PER_MINUTE`
zet. Neem de uitkomst over in `VOICE_PACE` in lesson_voice.py en schrijf er de datum
bij. Draai het opnieuw na het toevoegen van een stem of het wijzigen van de ijking.

    venv\Scripts\python.exe tools/measure_voice_pace.py
"""
import io
import sys
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import lesson_voice as lv  # noqa: E402

PROBE = {
    "nl": ("Kijk eerst naar de formule bovenaan de dia. Daar staat dat de weerstand van een vat "
           "afhangt van de vierde macht van de radius. Halveer je de radius, dan wordt de weerstand "
           "zestien keer zo groot. Daarom knijpt een kleine vernauwing de doorbloeding al flink af."),
    "en": ("Look at the formula at the top of the slide first. It says that the resistance of a vessel "
           "depends on the fourth power of the radius. Halve the radius and the resistance becomes "
           "sixteen times larger. That is why a small narrowing already restricts the blood flow."),
    "fr": ("Regarde d'abord la formule en haut de la diapositive. Elle dit que la résistance d'un "
           "vaisseau dépend de la puissance quatre du rayon. Si tu divises le rayon par deux, la "
           "résistance devient seize fois plus grande."),
    "de": ("Schau zuerst auf die Formel oben auf der Folie. Dort steht, dass der Widerstand eines "
           "Gefäßes von der vierten Potenz des Radius abhängt. Halbierst du den Radius, wird der "
           "Widerstand sechzehnmal so groß."),
    "es": ("Mira primero la fórmula en la parte superior de la diapositiva. Dice que la resistencia "
           "de un vaso depende de la cuarta potencia del radio. Si reduces el radio a la mitad, la "
           "resistencia se vuelve dieciséis veces mayor."),
}


def measure(language: str, voice: str) -> tuple[float, float, float]:
    """(woorden per minuut, duur, synthesetijd) bij ijkfactor 1,0."""
    original = dict(lv.VOICE_PACE)
    lv.VOICE_PACE[voice] = 1.0                     # meet de stem zoals hij zelf praat
    try:
        started = time.perf_counter()
        wav, _, _ = lv.synthesize(PROBE[language], language, voice)
        synth = time.perf_counter() - started
    finally:
        lv.VOICE_PACE.clear()
        lv.VOICE_PACE.update(original)
    with wave.open(io.BytesIO(wav)) as stream:
        seconds = stream.getnframes() / stream.getframerate()
    return len(PROBE[language].split()) / seconds * 60, seconds, synth


if __name__ == "__main__":
    print(f"{'stem':34s} {'wpm':>5s} {'doel':>5s} {'factor':>7s} {'nu':>6s} {'rtf':>5s}")
    for language in lv.CATALOG:
        for voice in lv.installed_voices(language):
            wpm, seconds, synth = measure(language, voice)
            target = lv.WORDS_PER_MINUTE[language]
            current = lv.VOICE_PACE.get(voice, lv.DEFAULT_PACE)
            flag = "  <-- trager dan realtime" if synth > seconds else ""
            print(f"{voice:34s} {wpm:5.0f} {target:5d} {wpm / target:7.2f} {current:6.2f} "
                  f"{synth / seconds:5.2f}{flag}")
