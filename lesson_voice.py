"""Lokale docentstem voor StudyGrasp: een voordracht waar je uren naar kunt luisteren.

Microsoft heeft de gratis edge-tts-websocket dichtgezet (403 op elke stem), dus de
docentmodus kan niet op een cloudstem leunen. De stem draait daarom volledig lokaal
op Piper (ONNX op de CPU, geen netwerk, geen key, geen limiet). Een neuraal model
alléén klinkt nog als een voorleesrobot; dit bestand doet het werk dat het verschil
maakt tussen voorlezen en uitleggen:

* `speech_text` schrijft symbolen, formules, eenheden en afkortingen uit zoals een
  docent ze zegt. Zonder dat spelt espeak-ng "mmHg" letter voor letter en leest het
  "R ∝ 1/r⁴" als een reeks tekens.
* `sentences` knipt de uitleg in zinnen. Elke zin gaat los door het model, zodat het
  tempo per zin kan meebewegen (langzamer bij een formule, vlotter bij een korte
  verbindingszin) en we exact weten op welke seconde hij klinkt.
* De stilte tussen twee zinnen volgt het leesteken ervoor: een punt is een adempauze,
  een dubbele punt een aankondiging, een alinea een nieuwe gedachte.
* De tijdmarkeringen die terugkomen zijn de klok waarop het potlood tekent en de
  transcriptie meeleest.

Houd `ENGINE` bij elke hoorbare wijziging bij: het zit in de cachesleutel, dus
anders blijven studenten de oude opname horen.
"""
import io
import json
import os
import re
import threading
import wave
import zlib
from functools import lru_cache
from pathlib import Path

ENGINE = "piper-v3"
# Gepinde revisie van rhasspy/piper-voices; staat ook in de cachesleutel.
REVISION = "3aa81dc90fa03bbac332095ba85e1f705d495d13"
VOICE_DIR = Path(os.environ.get(
    "LESSON_VOICE_DIR", Path(__file__).resolve().parent / "cache/lesson-voices"))

# Per taal de docentstem die standaard klinkt (eerste) plus alternatieven. Alleen de
# eerste van elke taal hoort bij de basisinstallatie (en bij de Docker-image); de rest
# haalt `tools/install_lesson_voices.py --all` erbij. De API biedt uitsluitend de
# stemmen aan die daadwerkelijk op schijf staan, dus een halve installatie kan nooit
# een stem beloven die niet klinkt.
#
# De standaardstem is altijd een "medium"-model. Dat is bewust: een "high"-model
# klinkt een tikje voller, maar synthetiseert op een gewone CPU langzamer dan
# realtime (gemeten: ruim 1,8 keer de duur van de opname). Een college zou dan op
# iedere dia stilvallen. High-modellen staan er wél als keuze in, want zodra een
# dia een keer is ingesproken komt hij uit de cache.
CATALOG: dict[str, tuple[str, ...]] = {
    "nl": ("nl_NL-pim-medium", "nl_NL-ronnie-medium", "nl_BE-nathalie-medium"),
    "en": ("en_GB-alba-medium", "en_GB-cori-high", "en_US-ryan-high"),
    "fr": ("fr_FR-siwis-medium", "fr_FR-tom-medium"),
    "de": ("de_DE-thorsten-medium", "de_DE-thorsten-high", "de_DE-kerstin-medium"),
    "es": ("es_ES-davefx-medium", "es_AR-daniela-high"),
}
# Modellen die trager dan realtime synthetiseren: de speler waarschuwt erbij.
HEAVY_VOICES = frozenset(name for names in CATALOG.values() for name in names
                         if name.endswith("-high"))
CORE_VOICES: tuple[str, ...] = tuple(voices[0] for voices in CATALOG.values())
ALL_VOICES: tuple[str, ...] = tuple(v for voices in CATALOG.values() for v in voices)
# Hoe de stem in de keuzelijst heet: de naam van de spreker plus waar hij vandaan
# komt, want het accent is het eerste dat een student opmerkt.
VOICE_LABELS = {
    "nl_NL-pim-medium": "Pim · Nederlands (man)",
    "nl_NL-ronnie-medium": "Ronnie · Nederlands (man)",
    "nl_BE-nathalie-medium": "Nathalie · Vlaams (vrouw)",
    "en_GB-alba-medium": "Alba · Scottish English (female)",
    "en_GB-cori-high": "Cori · British English (female)",
    "en_US-ryan-high": "Ryan · American English (male)",
    "fr_FR-siwis-medium": "Siwis · français (femme)",
    "fr_FR-tom-medium": "Tom · français (homme)",
    "de_DE-thorsten-medium": "Thorsten · Deutsch (Mann)",
    "de_DE-thorsten-high": "Thorsten · Deutsch (Mann, hoge kwaliteit)",
    "de_DE-kerstin-medium": "Kerstin · Deutsch (Frau)",
    "es_ES-davefx-medium": "David · español de España (hombre)",
    "es_AR-daniela-high": "Daniela · español de Argentina (mujer)",
}

# Doeltempo van een docent, in woorden per minuut. Een nieuwslezer zit hoger; wie een
# uur wil blijven luisteren en mee wil denken, wil dit tempo.
WORDS_PER_MINUTE = {"nl": 155, "en": 160, "fr": 165, "de": 155, "es": 165}
# Elke stem praat van zichzelf anders snel: zonder correctie ratelt de ene stem (220
# woorden per minuut) en sleept de andere. Deze factoren vermenigvuldigen het tempo
# uit de modelconfiguratie en zijn gemeten met `tools/measure_voice_pace.py`, zodat
# iedere stem op hetzelfde doeltempo uitkomt. Meet opnieuw na het toevoegen van een
# stem; een onbekende stem valt terug op de veilige middenwaarde.
VOICE_PACE = {                       # gemeten op 2026-12-10
    "nl_NL-pim-medium": 1.00,
    "nl_NL-ronnie-medium": 1.01,
    "nl_BE-nathalie-medium": 1.08,
    "en_GB-alba-medium": 1.13,
    "en_GB-cori-high": 1.13,
    "en_US-ryan-high": 1.10,
    "fr_FR-siwis-medium": 1.11,
    "fr_FR-tom-medium": 1.10,
    "de_DE-thorsten-medium": 1.15,
    "de_DE-thorsten-high": 1.13,
    "de_DE-kerstin-medium": 1.10,
    "es_ES-davefx-medium": 1.12,
    "es_AR-daniela-high": 1.10,
}
DEFAULT_PACE = 1.10
# Stilte na een zin, op het leesteken waarmee hij eindigt (milliseconden).
# Twee manieren van vertellen. "rustig" is de docent die rustig uitlegt; "levendig"
# praat iets vlotter, laat kortere stiltes vallen en varieert per zin in toonhoogte,
# zodat het verhaal niet in één toon wegzakt. De variatie is afgeleid van de zin zelf,
# dus dezelfde zin klinkt altijd hetzelfde en de cache blijft kloppen.
STYLES = {
    "calm": {"pace": 1.0, "pause": 1.0, "swing": 0.0, "lift": 0.0},
    "lively": {"pace": 0.95, "pause": 0.76, "swing": 0.09, "lift": 0.12},
}
DEFAULT_STYLE = "calm"
# Gemeten op 2026-12-11: de stem met het grootste toonhoogtebereik per taal (Ronnie
# varieert bijna twee keer zo veel als Pim). Een vlakke stem leest je in slaap, dus
# bij "levendig" begint de app met deze stem — tenzij de student er zelf een koos.
LIVELY_VOICES = {"nl": "nl_NL-ronnie-medium", "en": "en_GB-alba-medium"}
PAUSE_MS = {".": 300, "!": 320, "?": 340, ":": 260, ";": 230, ",": 170, "…": 420, "": 280}
PARAGRAPH_PAUSE_MS = 520
LEAD_IN_MS = 60
TAIL_MS = 180
JOIN_FADE_MS = 8
PEAK_TARGET = 0.89

_inference_lock = threading.Lock()


def language_key(language: str | None) -> str:
    """"nl-NL", "Nederlands" of "nl" → "nl". Onbekend → "en"."""
    code = (language or "").strip().lower().replace("_", "-")
    named = {"nederlands": "nl", "english": "en", "engels": "en", "deutsch": "de", "duits": "de",
             "français": "fr", "francais": "fr", "frans": "fr", "español": "es", "espanol": "es",
             "spaans": "es"}
    if code in named:
        return named[code]
    short = code[:2]
    return short if short in CATALOG else "en"


def installed_voices(language: str | None = None) -> list[str]:
    """De stemmen die echt op schijf staan, in de volgorde van de catalogus."""
    wanted = CATALOG[language_key(language)] if language else ALL_VOICES
    return [name for name in wanted if (VOICE_DIR / f"{name}.onnx").exists()
            and (VOICE_DIR / f"{name}.onnx.json").exists()]


def resolve_voice(language: str | None, voice: str | None = None,
                  style: str | None = None) -> str | None:
    """De te gebruiken stem: de gevraagde als die bestaat, anders de eerste beschikbare.

    Koos de student zelf geen stem en luistert hij levendig, dan begint de app met de
    stem die het meest in toonhoogte varieert — dezelfde keuze die de speler toont,
    zodat het vooruit inspreken niet de verkeerde stem in de cache zet.
    """
    available = installed_voices(language)
    if voice and voice in available:
        return voice
    if not voice and style_key(style) == "lively":
        lively = lively_voice(language)
        if lively:
            return lively
    return available[0] if available else None


# =========================================================
# TEKST → SPREEKTEKST
# =========================================================
# De AI krijgt in zijn opdracht al mee dat hij moet schrijven zoals hij spreekt. Dit
# is het vangnet daaronder: één symbool dat erdoorheen glipt ("≈", "r⁴", "mmHg") haalt
# anders een hele uitleg onderuit, omdat espeak-ng het teken voor teken spelt.

GREEK = {
    "α": {"nl": "alfa", "en": "alpha", "de": "Alpha", "fr": "alpha", "es": "alfa"},
    "β": {"nl": "bèta", "en": "beta", "de": "Beta", "fr": "bêta", "es": "beta"},
    "γ": {"nl": "gamma", "en": "gamma", "de": "Gamma", "fr": "gamma", "es": "gamma"},
    "Δ": {"nl": "delta", "en": "delta", "de": "Delta", "fr": "delta", "es": "delta"},
    "δ": {"nl": "delta", "en": "delta", "de": "Delta", "fr": "delta", "es": "delta"},
    "η": {"nl": "èta", "en": "eta", "de": "Eta", "fr": "êta", "es": "eta"},
    "θ": {"nl": "thèta", "en": "theta", "de": "Theta", "fr": "thêta", "es": "theta"},
    "λ": {"nl": "lambda", "en": "lambda", "de": "Lambda", "fr": "lambda", "es": "lambda"},
    "μ": {"nl": "mu", "en": "mu", "de": "My", "fr": "mu", "es": "mu"},
    "µ": {"nl": "mu", "en": "mu", "de": "My", "fr": "mu", "es": "mu"},
    "π": {"nl": "pi", "en": "pi", "de": "Pi", "fr": "pi", "es": "pi"},
    "ρ": {"nl": "rho", "en": "rho", "de": "Rho", "fr": "rhô", "es": "rho"},
    "σ": {"nl": "sigma", "en": "sigma", "de": "Sigma", "fr": "sigma", "es": "sigma"},
    "τ": {"nl": "tau", "en": "tau", "de": "Tau", "fr": "tau", "es": "tau"},
    "φ": {"nl": "fi", "en": "phi", "de": "Phi", "fr": "phi", "es": "fi"},
    "ω": {"nl": "omega", "en": "omega", "de": "Omega", "fr": "oméga", "es": "omega"},
    "Ω": {"nl": "ohm", "en": "ohms", "de": "Ohm", "fr": "ohms", "es": "ohmios"},
}
SYMBOLS = {
    "×": {"nl": "keer", "en": "times", "de": "mal", "fr": "fois", "es": "por"},
    "·": {"nl": "keer", "en": "times", "de": "mal", "fr": "fois", "es": "por"},
    "÷": {"nl": "gedeeld door", "en": "divided by", "de": "geteilt durch", "fr": "divisé par", "es": "dividido por"},
    "±": {"nl": "plus of min", "en": "plus or minus", "de": "plus minus", "fr": "plus ou moins", "es": "más o menos"},
    "≈": {"nl": "is ongeveer", "en": "is approximately", "de": "ist etwa", "fr": "vaut environ", "es": "es aproximadamente"},
    "≤": {"nl": "is kleiner dan of gelijk aan", "en": "is less than or equal to", "de": "ist kleiner oder gleich", "fr": "est inférieur ou égal à", "es": "es menor o igual que"},
    "≥": {"nl": "is groter dan of gelijk aan", "en": "is greater than or equal to", "de": "ist größer oder gleich", "fr": "est supérieur ou égal à", "es": "es mayor o igual que"},
    "≠": {"nl": "is niet gelijk aan", "en": "is not equal to", "de": "ist ungleich", "fr": "est différent de", "es": "no es igual a"},
    "∝": {"nl": "is proportioneel met", "en": "is proportional to", "de": "ist proportional zu", "fr": "est proportionnel à", "es": "es proporcional a"},
    "∞": {"nl": "oneindig", "en": "infinity", "de": "unendlich", "fr": "l'infini", "es": "infinito"},
    "√": {"nl": "de wortel van", "en": "the square root of", "de": "die Wurzel aus", "fr": "la racine de", "es": "la raíz de"},
    "∑": {"nl": "de som van", "en": "the sum of", "de": "die Summe von", "fr": "la somme de", "es": "la suma de"},
    "∫": {"nl": "de integraal van", "en": "the integral of", "de": "das Integral von", "fr": "l'intégrale de", "es": "la integral de"},
    "→": {"nl": "geeft", "en": "gives", "de": "ergibt", "fr": "donne", "es": "da"},
    "⇒": {"nl": "dus", "en": "therefore", "de": "also", "fr": "donc", "es": "por lo tanto"},
    "↑": {"nl": "stijgt", "en": "increases", "de": "steigt", "fr": "augmente", "es": "aumenta"},
    "↓": {"nl": "daalt", "en": "decreases", "de": "sinkt", "fr": "diminue", "es": "disminuye"},
    "°": {"nl": "graden", "en": "degrees", "de": "Grad", "fr": "degrés", "es": "grados"},
    "%": {"nl": "procent", "en": "percent", "de": "Prozent", "fr": "pour cent", "es": "por ciento"},
    "‰": {"nl": "promille", "en": "per mille", "de": "Promille", "fr": "pour mille", "es": "por mil"},
    "&": {"nl": "en", "en": "and", "de": "und", "fr": "et", "es": "y"},
}
# Wiskundige machten: superscript en de ^-notatie.
POWERS = {
    "2": {"nl": "kwadraat", "en": "squared", "de": "zum Quadrat", "fr": "au carré", "es": "al cuadrado"},
    "3": {"nl": "tot de derde", "en": "cubed", "de": "hoch drei", "fr": "au cube", "es": "al cubo"},
}
POWER_OF = {"nl": "tot de macht", "en": "to the power of", "de": "hoch", "fr": "puissance", "es": "elevado a"}
ORDINAL_POWER = {
    "nl": {"4": "tot de vierde", "5": "tot de vijfde", "6": "tot de zesde"},
    "en": {"4": "to the fourth power", "5": "to the fifth power", "6": "to the sixth power"},
    "de": {"4": "hoch vier", "5": "hoch fünf", "6": "hoch sechs"},
    "fr": {"4": "puissance quatre", "5": "puissance cinq", "6": "puissance six"},
    "es": {"4": "a la cuarta", "5": "a la quinta", "6": "a la sexta"},
}
SUPERSCRIPT = {"⁰": "0", "¹": "1", "²": "2", "³": "3", "⁴": "4", "⁵": "5", "⁶": "6", "⁷": "7", "⁸": "8", "⁹": "9"}
FRACTIONS = {
    "½": {"nl": "een half", "en": "one half", "de": "ein halb", "fr": "un demi", "es": "un medio"},
    "⅓": {"nl": "een derde", "en": "one third", "de": "ein Drittel", "fr": "un tiers", "es": "un tercio"},
    "¼": {"nl": "een kwart", "en": "one quarter", "de": "ein Viertel", "fr": "un quart", "es": "un cuarto"},
    "¾": {"nl": "driekwart", "en": "three quarters", "de": "drei Viertel", "fr": "trois quarts", "es": "tres cuartos"},
}
PER = {"nl": "per", "en": "per", "de": "pro", "fr": "par", "es": "por"}
# Eenheden die in studiemateriaal het meest voorkomen. Alleen uitgeschreven als er
# een getal vóór staat, zodat gewone woorden ("min", "s") niet worden verbouwd.
UNITS = {
    "mmHg": {"nl": "millimeter kwik", "en": "millimetres of mercury", "de": "Millimeter Quecksilbersäule", "fr": "millimètres de mercure", "es": "milímetros de mercurio"},
    "kPa": {"nl": "kilopascal", "en": "kilopascals", "de": "Kilopascal", "fr": "kilopascals", "es": "kilopascales"},
    "Pa": {"nl": "pascal", "en": "pascals", "de": "Pascal", "fr": "pascals", "es": "pascales"},
    "km": {"nl": "kilometer", "en": "kilometres", "de": "Kilometer", "fr": "kilomètres", "es": "kilómetros"},
    "cm": {"nl": "centimeter", "en": "centimetres", "de": "Zentimeter", "fr": "centimètres", "es": "centímetros"},
    "mm": {"nl": "millimeter", "en": "millimetres", "de": "Millimeter", "fr": "millimètres", "es": "milímetros"},
    "µm": {"nl": "micrometer", "en": "micrometres", "de": "Mikrometer", "fr": "micromètres", "es": "micrómetros"},
    "nm": {"nl": "nanometer", "en": "nanometres", "de": "Nanometer", "fr": "nanomètres", "es": "nanómetros"},
    "m": {"nl": "meter", "en": "metres", "de": "Meter", "fr": "mètres", "es": "metros"},
    "kg": {"nl": "kilogram", "en": "kilograms", "de": "Kilogramm", "fr": "kilogrammes", "es": "kilogramos"},
    "mg": {"nl": "milligram", "en": "milligrams", "de": "Milligramm", "fr": "milligrammes", "es": "miligramos"},
    "µg": {"nl": "microgram", "en": "micrograms", "de": "Mikrogramm", "fr": "microgrammes", "es": "microgramos"},
    "g": {"nl": "gram", "en": "grams", "de": "Gramm", "fr": "grammes", "es": "gramos"},
    "ms": {"nl": "milliseconden", "en": "milliseconds", "de": "Millisekunden", "fr": "millisecondes", "es": "milisegundos"},
    "min": {"nl": "minuten", "en": "minutes", "de": "Minuten", "fr": "minutes", "es": "minutos"},
    "s": {"nl": "seconden", "en": "seconds", "de": "Sekunden", "fr": "secondes", "es": "segundos"},
    "h": {"nl": "uur", "en": "hours", "de": "Stunden", "fr": "heures", "es": "horas"},
    "ml": {"nl": "milliliter", "en": "millilitres", "de": "Milliliter", "fr": "millilitres", "es": "mililitros"},
    "mL": {"nl": "milliliter", "en": "millilitres", "de": "Milliliter", "fr": "millilitres", "es": "mililitros"},
    "L": {"nl": "liter", "en": "litres", "de": "Liter", "fr": "litres", "es": "litros"},
    "Hz": {"nl": "hertz", "en": "hertz", "de": "Hertz", "fr": "hertz", "es": "hercios"},
    "kJ": {"nl": "kilojoule", "en": "kilojoules", "de": "Kilojoule", "fr": "kilojoules", "es": "kilojulios"},
    "J": {"nl": "joule", "en": "joules", "de": "Joule", "fr": "joules", "es": "julios"},
    "kW": {"nl": "kilowatt", "en": "kilowatts", "de": "Kilowatt", "fr": "kilowatts", "es": "kilovatios"},
    "W": {"nl": "watt", "en": "watts", "de": "Watt", "fr": "watts", "es": "vatios"},
    "mV": {"nl": "millivolt", "en": "millivolts", "de": "Millivolt", "fr": "millivolts", "es": "milivoltios"},
    "V": {"nl": "volt", "en": "volts", "de": "Volt", "fr": "volts", "es": "voltios"},
    "mA": {"nl": "milliampère", "en": "milliamps", "de": "Milliampere", "fr": "milliampères", "es": "miliamperios"},
    "N": {"nl": "newton", "en": "newtons", "de": "Newton", "fr": "newtons", "es": "newtons"},
    "mol": {"nl": "mol", "en": "moles", "de": "Mol", "fr": "moles", "es": "moles"},
    "mmol": {"nl": "millimol", "en": "millimoles", "de": "Millimol", "fr": "millimoles", "es": "milimoles"},
    "K": {"nl": "kelvin", "en": "kelvin", "de": "Kelvin", "fr": "kelvins", "es": "kelvin"},
}
# Een noemer staat altijd in het enkelvoud: "meter per seconde", niet "per seconden".
DENOMINATOR = {
    "nl": {"seconden": "seconde", "minuten": "minuut", "milliseconden": "milliseconde"},
    "de": {"Sekunden": "Sekunde", "Minuten": "Minute", "Stunden": "Stunde",
           "Millisekunden": "Millisekunde", "Mole": "Mol"},
}
ABBREVIATIONS = {
    "nl": {"bijv.": "bijvoorbeeld", "bv.": "bijvoorbeeld", "d.w.z.": "dat wil zeggen", "o.a.": "onder andere",
           "m.b.t.": "met betrekking tot", "t.o.v.": "ten opzichte van", "i.p.v.": "in plaats van",
           "etc.": "enzovoort", "enz.": "enzovoort", "ca.": "circa", "nl.": "namelijk", "fig.": "figuur",
           "m.a.w.": "met andere woorden", "a.d.h.v.": "aan de hand van", "incl.": "inclusief", "excl.": "exclusief"},
    "en": {"e.g.": "for example", "i.e.": "that is", "etc.": "and so on", "vs.": "versus", "approx.": "approximately",
           "fig.": "figure", "cf.": "compare", "resp.": "respectively"},
    "de": {"z.B.": "zum Beispiel", "d.h.": "das heißt", "bzw.": "beziehungsweise", "usw.": "und so weiter",
           "ca.": "circa", "Abb.": "Abbildung", "vgl.": "vergleiche", "u.a.": "unter anderem"},
    "fr": {"p.ex.": "par exemple", "c.-à-d.": "c'est-à-dire", "etc.": "et cetera", "env.": "environ",
           "fig.": "figure", "cf.": "voir", "càd": "c'est-à-dire"},
    "es": {"p.ej.": "por ejemplo", "es decir,": "es decir,", "etc.": "etcétera", "aprox.": "aproximadamente",
           "fig.": "figura", "cf.": "compárese"},
}
_EMOJI = re.compile("[" "\U0001F300-\U0001FAFF" "\U00002700-\U000027BF" "\U0001F000-\U0001F2FF"
                    "\U0000FE00-\U0000FE0F" "\U00002B00-\U00002BFF" "]", re.UNICODE)
_MARKDOWN_BULLET = re.compile(r"(?m)^\s*(?:[-*•–]|\d+[.)])\s+")
_MARKDOWN_HEAD = re.compile(r"(?m)^\s*#{1,6}\s*")


def _latex_to_words(text: str, lang: str) -> str:
    """Grove LaTeX-opruiming: alleen wat in gesproken uitleg nog kan opduiken."""
    text = re.sub(r"\$\$?|\\\(|\\\)|\\\[|\\\]", " ", text)
    text = re.sub(r"\\(?:frac|dfrac|tfrac)\s*\{([^{}]*)\}\s*\{([^{}]*)\}",
                  lambda m: f"{m.group(1)} {{OVER}} {m.group(2)}", text)
    text = re.sub(r"\\sqrt\s*\{([^{}]*)\}", lambda m: f"{SYMBOLS['√'][lang]} {m.group(1)}", text)
    words = {"cdot": "·", "times": "×", "div": "÷", "pm": "±", "approx": "≈", "leq": "≤", "le": "≤",
             "geq": "≥", "ge": "≥", "neq": "≠", "ne": "≠", "propto": "∝", "infty": "∞", "sum": "∑",
             "int": "∫", "rightarrow": "→", "Rightarrow": "⇒", "to": "→", "alpha": "α", "beta": "β",
             "gamma": "γ", "Delta": "Δ", "delta": "δ", "eta": "η", "theta": "θ", "lambda": "λ",
             "mu": "μ", "pi": "π", "rho": "ρ", "sigma": "σ", "tau": "τ", "phi": "φ", "omega": "ω",
             "Omega": "Ω", "circ": "°", "percent": "%"}
    text = re.sub(r"\\([a-zA-Z]+)", lambda m: words.get(m.group(1), m.group(1)), text)
    over = {"nl": "gedeeld door", "en": "divided by", "de": "geteilt durch",
            "fr": "divisé par", "es": "dividido por"}[lang]
    return text.replace("{OVER}", over).replace("{", " ").replace("}", " ")


def _expand_units(text: str, lang: str) -> str:
    """"120 mmHg" en "5 ml/min" uitschrijven; losse woorden blijven ongemoeid."""
    names = "|".join(sorted((re.escape(u) for u in UNITS), key=len, reverse=True))
    number = r"(?<![\w.,])(\d+(?:[.,]\d+)?)"

    def one(match):
        value, unit, power = match.group(1), match.group(2), match.group(3) or ""
        spoken = UNITS[unit][lang]
        if power:
            spoken += " " + (POWERS.get(power, {}).get(lang) or f"{POWER_OF[lang]} {power}")
        return f"{value} {spoken}"

    def pair(match):
        value, top, bottom = match.group(1), match.group(2), match.group(3)
        under = UNITS[bottom][lang]
        if lang in DENOMINATOR:
            under = DENOMINATOR[lang].get(under, under)
        elif under.endswith("s"):
            under = under[:-1]
        return f"{value} {UNITS[top][lang]} {PER[lang]} {under}"

    text = re.sub(rf"{number}\s*({names})\s*/\s*({names})\b", pair, text)
    return re.sub(rf"{number}\s*({names})([²³])?(?![\w])", one, text)


def speech_text(text: str, language: str | None = "nl") -> str:
    """Zet uitlegtekst om in iets dat een stem foutloos kan voordragen."""
    lang = language_key(language)
    out = (text or "").replace("\u00a0", " ").replace("\u200b", "")
    out = _MARKDOWN_HEAD.sub("", out)
    out = _MARKDOWN_BULLET.sub("", out)
    out = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", out)          # links/afbeeldingen
    out = re.sub(r"(\*\*|__|\*|_|`+|~~)", "", out)                 # nadruk en code
    out = _EMOJI.sub(" ", out)
    out = _latex_to_words(out, lang)
    for abbr, full in ABBREVIATIONS[lang].items():
        # Ongeacht hoofdletters ("Z.B." aan het begin van een zin), met behoud van
        # de hoofdletter zodat de zin ook in de transcriptie netjes blijft.
        out = re.sub(rf"(?<![\w]){re.escape(abbr)}",
                     lambda m: (full[:1].upper() + full[1:]) if m.group(0)[:1].isupper() else full,
                     out, flags=re.IGNORECASE)
    for sign, spoken in FRACTIONS.items():
        out = out.replace(sign, f" {spoken[lang]} ")
    # Machten: r⁴ en r^4 — eerst superscript naar ^notatie, dan uitschrijven.
    out = re.sub(r"([⁰¹²³⁴⁵⁶⁷⁸⁹]+)", lambda m: "^" + "".join(SUPERSCRIPT[c] for c in m.group(1)), out)
    out = _expand_units(out, lang)
    out = re.sub(r"\^\s*\{?(\d)\}?", lambda m: " " + (
        POWERS.get(m.group(1), {}).get(lang)
        or ORDINAL_POWER[lang].get(m.group(1))
        or f"{POWER_OF[lang]} {m.group(1)}") + " ", out)
    for sign, spoken in {**GREEK, **SYMBOLS}.items():
        out = out.replace(sign, f" {spoken[lang]} ")
    # Duizendscheiding weg (anders "1 punt 000"), en een bereik als bereik voorlezen.
    # Welk teken dat is, hangt van de taal af: in het Nederlands is "3.141" drieduizend
    # honderdeenenveertig, in het Engels is "3.141" pi. Alleen het scheidingsteken van
    # de taal zelf wordt weggehaald, zodat een kommagetal heel blijft.
    if lang in ("nl", "de", "es"):
        out = re.sub(r"(?<=\d)[.\u202f](?=\d{3}(?![\d]))", "", out)
    else:
        out = re.sub(r"(?<=\d)[,\u202f](?=\d{3}(?![\d]))", "", out)
    out = re.sub(r"(?<=\d)\s*[-–]\s*(?=\d)",
                 {"nl": " tot ", "en": " to ", "de": " bis ", "fr": " à ", "es": " a "}[lang], out)
    out = re.sub(r"\s*\|\s*", ", ", out)
    out = re.sub(r"\s+([,.;:!?)\]])", r"\1", out)
    out = re.sub(r"([(\[])\s+", r"\1", out)
    out = re.sub(r"[ \t]+", " ", out)
    out = re.sub(r" ?\n ?", "\n", out).strip()
    if out and out[-1] not in ".!?:…":
        out += "."
    return out


_SENTENCE_END = re.compile(r"""
    (?<=[.!?…:;])(?=\s)        # leesteken gevolgd door witruimte
  | (?<=\n)                    # of een harde regelovergang
""", re.VERBOSE)
_SOFT_SPLIT = re.compile(r"(?<=[,;])\s+")
MAX_SENTENCE_CHARS = 240


def _split_long(piece: str) -> list[str]:
    """Erg lange zinnen bij een komma knippen: fijnere markeringen, zelfde klank."""
    if len(piece) <= MAX_SENTENCE_CHARS:
        return [piece]
    parts, current = [], ""
    for chunk in _SOFT_SPLIT.split(piece):
        candidate = f"{current} {chunk}".strip() if current else chunk
        if current and len(candidate) > MAX_SENTENCE_CHARS:
            parts.append(current)
            current = chunk
        else:
            current = candidate
    if current:
        parts.append(current)
    return parts


def sentences(text: str) -> list[tuple[int, int]]:
    """De zinnen van `text` als (start, lengte) in de ORIGINELE tekst.

    De markeringen die de speler terugkrijgt verwijzen naar deze posities, zodat de
    transcriptie die de student ziet exact kan meelezen met wat hij hoort.
    """
    spans: list[tuple[int, int]] = []
    source = text or ""
    cursor = 0
    for raw in _SENTENCE_END.split(source):
        if not raw:
            continue
        for piece in _split_long(raw):
            start = source.find(piece, cursor)
            if start < 0:
                continue
            cursor = start + len(piece)
            stripped = piece.strip()
            if not stripped:
                continue
            offset = start + piece.index(stripped[0])
            spans.append((offset, len(stripped)))
    if not spans and source.strip():
        stripped = source.strip()
        spans.append((source.index(stripped[0]), len(stripped)))
    return spans


def _pause_after(sentence: str, next_sentence: str, gap: str) -> int:
    if "\n" in gap:
        return PARAGRAPH_PAUSE_MS
    end = sentence.strip()[-1:] if sentence.strip() else ""
    pause = PAUSE_MS.get(end, PAUSE_MS[""])
    # Een korte vervolgzin die duidelijk doorloopt krijgt minder lucht.
    if next_sentence and next_sentence[:1].islower():
        pause = int(pause * 0.6)
    return pause


def _sentence_pace(sentence: str, voice: str, first: bool) -> float:
    """Zinnen met cijfers of formules iets rustiger, korte bruggetjes iets vlotter."""
    factor = VOICE_PACE.get(voice, DEFAULT_PACE)
    if first:
        factor *= 1.02
    if re.search(r"\d|=|/", sentence):
        factor *= 1.05
    elif len(sentence) < 45:
        factor *= 0.98
    return round(min(1.3, max(0.8, factor)), 4)


def style_key(style: str | None) -> str:
    """De gevraagde voordracht, of de rustige als hij niet bestaat."""
    name = (style or "").strip().lower()
    return name if name in STYLES else DEFAULT_STYLE


def lively_voice(language: str | None) -> str | None:
    """De levendigste stem van deze taal, als die geïnstalleerd is."""
    name = LIVELY_VOICES.get(language_key(language))
    return name if name and name in installed_voices(language) else None


def _swing(sentence: str, index: int, total: int, style: dict) -> tuple[float, float, float]:
    """(toonhoogte, volume, tempo) van één zin, als factor rond 1.

    Mensen praten niet op één toon: een vraag gaat omhoog, een slotzin zakt, en
    daartussen varieert het per zin. We leiden die variatie af uit de zin zelf
    (crc32), zodat ze willekeurig klinkt maar altijd hetzelfde is.
    """
    swing = style["swing"]
    if swing <= 0:
        return 1.0, 1.0, 1.0
    seed = zlib.crc32(sentence.encode("utf-8"))
    spread = (seed % 1000) / 1000 - 0.5
    pitch = 1 + spread * swing
    tempo = 1 + ((seed // 1000) % 1000) / 1000 * 0.08 - 0.04
    end = sentence.strip()[-1:] if sentence.strip() else ""
    if end == "?":
        pitch *= 1.04                        # vraag eindigt hoger
        tempo *= 1.04                        # en krijgt de tijd om te landen
    elif end == "!":
        pitch *= 1.03
        tempo *= 0.96                        # uitroep juist kort en fel
    if index == 0:
        pitch *= 1.025                       # fris beginnen
    elif total > 1 and index == total - 1:
        pitch *= 0.97                        # en rustig afsluiten
    if len(sentence) < 50:
        tempo *= 0.97                        # korte zin: tik sneller
    return (round(min(1.12, max(0.9, pitch)), 4),
            round(min(1.1, max(0.9, 1 + spread * style["lift"])), 4),
            round(min(1.1, max(0.9, tempo)), 4))


def _shift_pitch(block, factor: float):
    """Zelfde duur, andere toonhoogte: uitrekken bij de synthese, hier weer inkorten."""
    import numpy as np
    if abs(factor - 1) < 0.002 or block.size < 8:
        return block
    target = max(1, int(round(block.size / factor)))
    source = np.arange(block.size, dtype="float32")
    wanted = np.linspace(0, block.size - 1, target, dtype="float32")
    return np.interp(wanted, source, block.astype("float32")).astype("int16")


# =========================================================
# SYNTHESE
# =========================================================

@lru_cache(maxsize=2)
def _load_voice(name: str):
    """Model in het geheugen. Twee stemmen blijven resident: wisselen van taal hoeft
    dan niet elke keer vier seconden te laden, en het geheugen blijft begrensd."""
    import onnxruntime as ort
    from piper_tts import PiperVoice
    from piper_tts.config import PiperConfig

    options = ort.SessionOptions()           # laat CPU over voor de UI en PDF-rendering
    options.intra_op_num_threads = min(4, os.cpu_count() or 1)
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    session = ort.InferenceSession(str(VOICE_DIR / f"{name}.onnx"), options,
                                   providers=["CPUExecutionProvider"])
    config = json.loads((VOICE_DIR / f"{name}.onnx.json").read_text("utf-8"))
    return PiperVoice(session=session, config=PiperConfig.from_dict(config))


def _silence(ms: int, rate: int):
    import numpy as np
    return np.zeros(int(rate * ms / 1000), dtype="int16")


def _fade_edges(block, rate: int):
    """Korte in- en uitloop per zin: zonder dit tikt elke las hoorbaar."""
    import numpy as np
    span = min(len(block) // 2, int(rate * JOIN_FADE_MS / 1000))
    if span <= 0:
        return block
    ramp = np.linspace(0.0, 1.0, span, dtype="float32")
    block = block.astype("float32")
    block[:span] *= ramp
    block[-span:] *= ramp[::-1]
    return block.astype("int16")


def synthesize(text: str, language: str | None = "nl", voice: str | None = None,
               style: str | None = None, display: str | None = None
               ) -> tuple[bytes, list[list[int]], str]:
    """(WAV-bytes, markeringen, gebruikte stem).

    Markeringen zijn [starttijd in ms, startteken, aantal tekens] per zin. Elke zin gaat
    los door het model: dat geeft controle over het tempo en over de stilte ertussen, en
    levert de exacte tijdlijn op waar het potlood en de transcriptie op meelopen.

    `display` is de tekst die de student te zien krijgt, als die afwijkt van wat er
    wordt uitgesproken: een Engelse term staat op het scherm als "cardiac output" en
    gaat als "kardiek autpoet" naar de stem, anders leest een Nederlandse stem hem
    onverstaanbaar voor. De markeringen wijzen dan naar de zinnen van `display`, zodat
    meelezen en aanwijzen blijven kloppen.
    """
    import numpy as np
    from piper_tts import SynthesisConfig

    lang = language_key(language)
    name = resolve_voice(lang, voice)
    if not name:
        raise FileNotFoundError(f"geen lesstem geïnstalleerd voor {lang}")
    source = (text or "").strip()
    spans = sentences(source)
    if not spans:
        raise ValueError("geen tekst om voor te dragen")
    shown = (display or "").strip()
    seen = sentences(shown) if shown else []
    # Alleen koppelen als het zin voor zin gelijk loopt; anders is meelezen erger dan
    # geen meelezen en houden we de uitgesproken tekst aan.
    if len(seen) != len(spans):
        shown, seen = source, spans
    mood = STYLES[style_key(style)]

    # Het slot zit om één zin, niet om de hele opname. Een lange voorleesbeurt in de
    # studeermodus (duizenden tekens) zou anders minutenlang de docentstem blokkeren,
    # waardoor het college midden in een dia stil zou vallen. Nu schuiven korte
    # aanvragen ertussen; de CPU blijft net zo goed bij één zin tegelijk.
    with _inference_lock:
        model = _load_voice(name)
    rate = model.config.sample_rate
    base = float(getattr(model.config, "length_scale", 1.0) or 1.0)
    blocks = [_silence(LEAD_IN_MS, rate)]
    marks: list[list[int]] = []
    samples = int(rate * LEAD_IN_MS / 1000)
    for index, (start, length) in enumerate(spans):
        raw = source[start:start + length]
        spoken = speech_text(raw, lang)
        if not spoken:
            continue
        pitch, volume, tempo = _swing(raw, index, len(spans), mood)
        # De zin wordt net zoveel langer ingesproken als hij straks korter wordt
        # gemaakt: de toonhoogte verschuift, de duur blijft kloppen.
        pace = base * _sentence_pace(raw, name, index == 0) * mood["pace"] * tempo * pitch
        with _inference_lock:
            audio = [chunk.audio_int16_array for chunk in model.synthesize(
                spoken, SynthesisConfig(length_scale=pace, normalize_audio=False,
                                        sentence_silence=0.12, volume=volume))]
        if not audio:
            continue
        block = _fade_edges(_shift_pitch(np.concatenate(audio), pitch), rate)
        marks.append([int(samples * 1000 / rate), seen[index][0], seen[index][1]])
        blocks.append(block)
        samples += len(block)
        following = spans[index + 1] if index + 1 < len(spans) else None
        if following:
            gap = source[start + length:following[0]]
            rest = _pause_after(raw, source[following[0]:following[0] + 12], gap)
            pause = _silence(int(rest * mood["pause"]), rate)
            blocks.append(pause)
            samples += len(pause)
    blocks.append(_silence(TAIL_MS, rate))
    track = np.concatenate(blocks)

    # Eén keer over het geheel normaliseren (niet per zin: dan zou het volume per zin
    # verspringen). De begrenzing voorkomt dat een fluisterzin wordt opgeblazen.
    peak = int(np.max(np.abs(track))) if track.size else 0
    if peak:
        gain = min(3.0, max(0.7, PEAK_TARGET * 32767 / peak))
        track = np.clip(track.astype("float32") * gain, -32768, 32767).astype("int16")
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(rate)
        stream.writeframes(track.tobytes())
    return buffer.getvalue(), marks, name
