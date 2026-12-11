"""Docentmodus: één doorlopend college over de dia's, met aanwijzingen op het bord.

Per dia maakt de AI een lesplan: een paar scenes die elkaar opvolgen. Elke scene
bestaat uit wat de docent zégt (narration), wat hij op het bord zet (note) en wat hij
aanwijst (marks). Aanwijzen gaat op twee manieren: met een nummer uit de lijst met
onderdelen van de dia — tekstregels én figuren, rechtstreeks uit de PDF, dus het
potlood staat exact op de goede plek, ook bij een gedraaide pagina — of met een eigen
kader (box_2d) om één detail ín een figuur. Een aanwijzing zonder geldig kader gooien
we weg: liever niets aanwijzen dan de verkeerde regel onderstrepen. `at` zegt bij welke
zin van de uitleg het potlood begint te tekenen, zodat het aanwijzen samenvalt met het
woord.

De uitleg van de vorige dia gaat mee als context: zo begint een dia niet elke keer bij
nul, maar bouwt het college verder, precies zoals een docent dat doet.
"""
import json
import re
from typing import Literal

import fitz
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

import auth
import core
import lesson_voice
from routers import lesson_speech

router = APIRouter()

PLAN_VERSION = "lesson-v18"
LANGUAGE_NAMES = {"nl": "Dutch (Nederlands)", "en": "English", "fr": "French (français)",
                  "de": "German (Deutsch)", "es": "Spanish (español)"}
MAX_PREVIOUS_CHARS = 1200
MAX_TARGETS = 80
PAGE_NUMBER = re.compile(r"[0-9ivxIVX]+[.)]?")


class LessonRequest(BaseModel):
    file_hash: str
    page_index: int = Field(ge=0)
    language: str = Field(default="nl-NL", max_length=80)
    # Alleen om de juiste opname vast vooruit te maken; het lesplan zelf is voor elke
    # voordracht hetzelfde en wordt dus niet per stijl apart bewaard.
    style: str = Field(default="", max_length=16)


class Mark(BaseModel):
    anchor: int = -1
    anchor_end: int = -1
    # [ymin, xmin, ymax, xmax] op een schaal van 0 tot 1000: precies de notatie waarin
    # de visuele modellen getraind zijn om coördinaten te geven. Met fracties (0-1) in
    # leesvolgorde zaten de kaders er regelmatig naast.
    box_2d: list[int] = Field(default_factory=list, max_length=4)
    kind: Literal["underline", "circle", "arrow", "none"] = "underline"
    at: int = 0


class Scene(BaseModel):
    narration: str = Field(min_length=1, max_length=1200)
    # Dezelfde zinnen, maar gespeld zoals de stem ze moet uitspreken. Een Nederlandse
    # stem leest "cardiac output" met Nederlandse klanken en dan is het onverstaanbaar;
    # "kardiek autpoet" klinkt wél als de term. Het scherm toont narration.
    spoken: str = Field(default="", max_length=1400)
    note: str = Field(min_length=1, max_length=120)
    # Wat de docent erbij op zijn kladblok schrijft: een formule, een getal, een
    # ezelsbruggetje — niet wat al op de dia staat.
    board: list[str] = Field(default_factory=list, max_length=3)
    # Verplicht, met kind "none" als uitweg. Als optionele lijst liet het model het
    # aanwijzen gewoon weg, en dan praat de docent zonder iets te laten zien.
    marks: list[Mark] = Field(min_length=1, max_length=3)


class Lesson(BaseModel):
    scenes: list[Scene] = Field(min_length=1, max_length=6)


def text_targets(page):
    """De aanwijsbare onderdelen van een dia: tekstregels én figuren.

    Door de figuren mee te nummeren hoeft het model geen coördinaten te verzinnen —
    het wijst een nummer aan en het kader klopt per definitie. Dat scheelt precies de
    fout waarbij een cirkel naast de afbeelding belandt.
    """
    bounds = page.rect
    targets = []
    blocks = page.get_text("dict", flags=fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES)["blocks"]
    for block in blocks:
        for line in block.get("lines", []):
            text = "".join(span["text"] for span in line["spans"]).strip()
            rect = (fitz.Rect(line["bbox"]) * page.rotation_matrix) & bounds
            if text and not rect.is_empty and not _page_number(text, rect, bounds):
                box = [rect.x0 / bounds.width, rect.y0 / bounds.height,
                       rect.x1 / bounds.width, rect.y1 / bounds.height]
                # Dia's met een ingesloten afbeelding leveren dezelfde regel soms twee
                # keer op. Twee nummers voor één regel kosten plek in de lijst en laten
                # het model naar hetzelfde wijzen alsof het iets anders is.
                if any(t["text"] == text[:500] and _box_same(t["box"], box) > 0.9
                       for t in targets):
                    continue
                targets.append({"text": text[:500], "box": box, "figure": False})
    figures = []
    for info in page.get_image_info():
        rect = (fitz.Rect(info["bbox"]) * page.rotation_matrix) & bounds
        area = rect.get_area() / max(1.0, bounds.get_area())
        if 0.02 < area < 0.96:                 # geen logo's, geen volledige achtergrond
            figures.append(rect)
    # Grafieken in dia's zijn meestal gétekend, niet geplakt: zonder deze regel heeft zo'n
    # dia geen enkel figuur om aan te wijzen en praat de docent over een grafiek terwijl
    # het potlood een tekstregel onderstreept.
    for rect in _drawing_clusters(page):
        rect = rect & bounds
        area = rect.get_area() / max(1.0, bounds.get_area())
        if 0.02 < area < 0.8 and not any(overlap(rect, other) > 0.6 for other in figures):
            figures.append(rect)
    figure_targets = []
    lines = [fitz.Rect(t["box"][0] * bounds.width, t["box"][1] * bounds.height,
                       t["box"][2] * bounds.width, t["box"][3] * bounds.height) for t in targets]
    for rect in sorted(figures, key=lambda r: -r.get_area()):
        # Een balk áchter de titel is geen figuur: wie die omcirkelt, trekt een streep
        # dwars over de dia. Tekst die bijna de hele vorm vult, verraadt zo'n balk —
        # losse labels in een echte figuur vullen er maar een fractie van.
        covered = sum((rect & line).get_area() for line in lines)
        if covered > 0.55 * max(1.0, rect.get_area()):
            continue
        # Een voet- of kopbalk loopt van rand tot rand en is maar een paar procent
        # hoog. Daar valt niets in aan te wijzen; een cirkel eromheen is een streep
        # dwars over de dia.
        if (rect.height < 0.06 * bounds.height and rect.width > 0.7 * bounds.width) or \
           (rect.width < 0.06 * bounds.width and rect.height > 0.7 * bounds.height):
            continue
        # Dia's stapelen vaak meerdere afbeeldingen op dezelfde plek. Twee nummers voor
        # hetzelfde plaatje leveren twee cirkels over elkaar op; houd de grootste.
        if any(overlap(rect, kept["rect"]) > 0.6 for kept in figure_targets):
            continue
        box = [rect.x0 / bounds.width, rect.y0 / bounds.height,
               rect.x1 / bounds.width, rect.y1 / bounds.height]
        figure_targets.append({"text": _figure_label(box), "rect": rect, "figure": True, "box": box})
    # Figuren staan achteraan, maar zijn juist het belangrijkst om te kunnen
    # aanwijzen: bij een dia vol tekstregels mogen zij er niet af vallen.
    return targets[:max(8, MAX_TARGETS - len(figure_targets))] + figure_targets[:MAX_TARGETS // 2]


def _figure_label(box) -> str:
    """"[FIGURE 3-97% across, 37-93% down]" — met plek erbij, want twee figuren op
    dezelfde dia zijn anders niet uit elkaar te houden in een lijst met labels."""
    left, top, right, bottom = (int(round(v * 100)) for v in box)
    return f"[FIGURE {left}-{right}% across, {top}-{bottom}% down]"


def _page_number(text: str, rect, bounds) -> bool:
    """Het dianummer onderaan: een nummer in de lijst dat niemand ooit wil aanwijzen."""
    return (len(text) <= 5 and PAGE_NUMBER.fullmatch(text) is not None
            and rect.y0 / bounds.height > 0.88)


def _drawing_clusters(page) -> list:
    """Samenhangende tekeningen op de dia (een grafiek, een schema, een tabelkader).

    Een dia heeft vaak een achtergrondvlak of een kader om de hele pagina. Dat raakt
    alles, dus zonder die eruit te filteren smelt de hele dia samen tot één cluster:
    twee losse schema's naast elkaar zijn dan niet meer te onderscheiden en er valt
    niets aan te wijzen.
    """
    try:
        page_area = max(1.0, page.rect.get_area())
        drawings = [d for d in page.get_drawings()
                    if fitz.Rect(d["rect"]).get_area() <= 0.5 * page_area]
        clusters = page.cluster_drawings(drawings=drawings)
    except Exception:                          # oudere MuPDF, of een pagina die niet wil
        try:
            clusters = page.cluster_drawings()
        except Exception:
            return []
    return [rect * page.rotation_matrix for rect in clusters]


def overlap(first, second) -> float:
    """Deel van het kleinste kader dat binnen het andere valt (0 = los, 1 = bedekt)."""
    shared = (first & second).get_area()
    smallest = min(first.get_area(), second.get_area())
    return shared / smallest if smallest > 0 else 0.0


def _box_same(first, second) -> float:
    """Hoe sterk twee kaders samenvallen (0 = los, 1 = gelijk), als deel van hun totaal.

    Niet `_box_overlap`: een pijltje ín een eerder omcirkelde figuur telt daar als
    volledig overlappend, terwijl het juist een nieuw detail aanwijst.
    """
    wide = max(0.0, min(first[2], second[2]) - max(first[0], second[0]))
    high = max(0.0, min(first[3], second[3]) - max(first[1], second[1]))
    shared = wide * high
    union = ((first[2] - first[0]) * (first[3] - first[1])
             + (second[2] - second[0]) * (second[3] - second[1]) - shared)
    return shared / union if union > 0 else 0.0


def _box_overlap(first, second) -> float:
    """Zelfde maat als `overlap`, maar op kaders in fracties."""
    wide = max(0.0, min(first[2], second[2]) - max(first[0], second[0]))
    high = max(0.0, min(first[3], second[3]) - max(first[1], second[1]))
    shared = wide * high
    smallest = min((first[2] - first[0]) * (first[3] - first[1]),
                   (second[2] - second[0]) * (second[3] - second[1]))
    return shared / smallest if smallest > 0 else 0.0


def _valid_box(box) -> bool:
    return (len(box) == 4 and all(isinstance(v, (int, float)) for v in box)
            and 0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1)


def _own_box(mark: Mark) -> list[float] | None:
    """Het eigen kader van het model, omgerekend naar [links, boven, rechts, onder]."""
    if len(mark.box_2d) != 4:
        return None
    top, left, bottom, right = (max(0.0, min(1000.0, float(v))) / 1000 for v in mark.box_2d)
    box = [round(left, 4), round(top, 4), round(right, 4), round(bottom, 4)]
    return box if _valid_box(box) else None


def _mark_boxes(mark: Mark, targets: list[dict]) -> list[list[float]]:
    """De kaders van één aanwijzing: één per tekstregel, of het eigen kader."""
    own = _own_box(mark)
    if 0 <= mark.anchor < len(targets):
        target = targets[mark.anchor]
        # Wijst het model één detail ín een figuur aan, dan is dat eigen kader veel
        # scherper dan de hele plaat. Alleen overnemen als het er echt in ligt: zo
        # vangen we een kader dat ernaast is gegokt op met de figuur zelf.
        if target.get("figure") and own and _box_overlap(own, target["box"]) > 0.6:
            return [own]
        last = mark.anchor_end if mark.anchor <= mark.anchor_end < len(targets) else mark.anchor
        last = min(last, mark.anchor + 3)            # geen halve dia onderstrepen
        boxes = [targets[i]["box"] for i in range(mark.anchor, last + 1)]
        if mark.kind in ("circle", "arrow") and len(boxes) > 1:
            boxes = [[min(b[0] for b in boxes), min(b[1] for b in boxes),
                      max(b[2] for b in boxes), max(b[3] for b in boxes)]]
        return [box for box in boxes if _valid_box(box)]
    return [own] if own else []


def _targets_help(has_targets: bool) -> str:
    """Hoe het model mag aanwijzen: met een nummer uit de lijst, of met een eigen kader."""
    # Een gescande of gefotografeerde dia heeft geen tekstlaag: dan is er niets te
    # nummeren en moet het model elk kader zelf aanwijzen.
    box_rule = ("""  A box_2d is [ymin, xmin, ymax, xmax] on a 0 to 1000 scale over the whole image, with y
  measured downward from the top. Look carefully and keep the box tight around what you name.
""")
    return ("""  The numbered list below holds every part of the slide you can point at: each text line, and
  each figure as "[FIGURE 3-97% across, 37-93% down]", which also says where on the slide that
  picture sits, so two pictures are never mixed up.
  Set anchor to the number of the part you mean (anchor_end as well when a sentence runs over
  several lines). Only numbers that are really in that list exist; when what you want to point
  at is not in it, leave anchor at -1 and give a box_2d instead — a mark with neither is thrown
  away, and then you point at nothing. Use kind "underline" for a text line, kind "circle" for a figure or a region,
  and kind "arrow" for a small detail inside a figure. A "[FIGURE ...]" number covers that whole
  picture: ring it at most once in this whole slide, in the scene where you introduce it.
  Everywhere else — one part of a figure, one curve, one axis, one label, one cell of a table —
  give your own box_2d around just that part.
""" + box_rule) if has_targets else ("""  This slide has no selectable parts (it is a picture of a page), so the numbered list is empty:
  leave anchor at -1 and give your own box_2d for everything you point at, including a line of
  text you want to underline. Use kind "underline" for a line of text, kind "circle" for a figure
  or a region, and kind "arrow" for a small detail.
""" + box_rule)


def build_plan_prompt(*, language: str, file_name: str, page_label: str, page_index: int,
                      total_pages: int, previous_summary: str, incremental: bool,
                      has_targets: bool = True) -> str:
    name = LANGUAGE_NAMES[lesson_voice.language_key(language)]
    position = ("This is the opening slide of the lecture; welcome the student in one short clause "
                "and start teaching immediately." if page_index == 0 else
                "The lecture is already running; continue it without greeting the student again.")
    if page_index + 1 >= total_pages:
        position += (" This is the last slide: close with one or two sentences that tie the lecture "
                     "together, without listing everything again.")
    else:
        position += (f" {total_pages - page_index - 1} more slides follow, so never round the lecture "
                     "off here; end the last scene looking ahead, not looking back.")
    build_up = ("\nThis slide repeats almost all of the previous slide and only reveals a little more. "
                "Give one bridging sentence and then teach only what is new.\n" if incremental else "")
    previous = (f"\nWhat you already taught on the previous slide (build on it, never repeat it):\n"
                f"{previous_summary}\n" if previous_summary else "")
    targets_help = _targets_help(has_targets)
    return f"""You are the lecturer for "{file_name}", talking a single student through {page_label} {page_index + 1} of {total_pages}.
Speak {name} the way a good teacher speaks out loud, not the way a textbook is written.
{position}{build_up}{previous}
Plan the moment as 1 to 6 scenes that follow each other. A title or section slide gets one short
scene; a slide with one idea gets two or three; a dense slide with a formula or a graph may get up
to six. Never pad: if the slide holds little, say little.

A graph, diagram or drawing on this slide is never left for the student to work out alone: every
figure gets at least one scene of its own that teaches it, and on a slide where text and a figure
say the same thing the figure comes first. Walk it the way you would at the board — what is on each
axis, what the curve or the arrow does, what one point means, what changes when something shifts —
and point at the part you are naming while you say it. Only a decorative picture (a logo, a photo of
a person, a university banner) may be passed over. Never end a slide while a figure on it has not
been taught.

For every scene write:
- narration: exactly what you say out loud, 2 to 5 sentences. Teach instead of describing: name the
  thing you are pointing at, say what it means, why it works that way, and what it lets the student
  do or conclude. Use a concrete example or a number when it clarifies. Vary sentence length, use
  everyday words for hard ideas, and let each scene follow on from the previous one with a real
  connection ("that is exactly why...", "so if you halve this..."). Address the student directly.
  This is also the text the student reads along with on screen, so every word keeps its ordinary
  spelling, a foreign term included ("shear stress", never "sjier stres"): respelling belongs in
  spoken and nowhere else.
  Write what should be heard: no markdown, no bullet points, no headings, no stage directions,
  no "on this slide you see", no repeated welcomes, no reading the slide out loud word for word.
  Never announce the slide's title or say where a line is printed ("the title at the top
  says..."): begin with the idea itself, the way a teacher does who knows the slide.
  Write numbers, symbols, formulas, units and abbreviations as a speaker says them
  ("the fourth power of the radius", "one hundred and twenty millimetres of mercury").
  Spell {name} with its own letters and accents (ä ö ü ß, é è ê ç, ñ, ï): never write
  them as ae, oe, ue, ss or a bare vowel, because the voice reads exactly what is there.
- spoken: narration again, letter for letter, with one kind of change and no other. The voice can
  only read {name} spelling, so a word from ANOTHER language comes out unintelligible. Respell only
  those words, the way someone would have to write them in {name} to say them right ("cardiac
  output" -> "kardiek autpoet", "shear stress" -> "sjier stres"). Every {name} word stays untouched,
  including a {name} word that was borrowed long ago and is said the {name} way (viscositeit, flow,
  elastance): changing even one letter of those makes the voice mispronounce a word it had right.
  Same sentences, same order, same punctuation. Leave spoken empty when there is no foreign word.
- note: 2 to 6 words, like what a teacher writes on the blackboard while saying this. No sentence.
- board: what you write on your own notepad beside the slide while you say this, 0 to 3 very short
  lines, in {name}. This is your own handwriting, not a copy of the slide: a formula a step further,
  the units, a number worth remembering, a comparison, a rule of thumb, or the one word a student
  should take away. A line is at most 40 characters, holds no markdown, and writes a Greek letter as
  the letter itself (η, Δ, π), a sign as the sign itself (≠, ≈, ×, ↑) and a subscript the way you
  would write it by hand (v_gem, R_totaal). Leave it empty in a
  scene where you add nothing of your own; most slides are worth one or two lines in all.
- marks: 1 to 3 things you point at with your pencil while you talk, in the order you point at them.
  Pointing is half of teaching, so nearly every scene marks something.
{targets_help}  Never draw the same box twice: a second ring around something you already ringed is
  thrown away and then that scene points at nothing. Staying with the same figure is fine —
  point at another part of it, with your own box_2d around just that part.
  `at` is the zero-based number of the sentence in your narration during which the pencil draws:
  point at something only while you are actually talking about it, so name it in that sentence.
  kind "none" means "I point at nothing here". It is only allowed when the slide holds nothing
  but a title or a section name. On every other slide each scene points at something real —
  a line, a figure, or your own box around the part you are talking about.

Vary how a scene opens. Over a whole lecture the same few openings ("Now that we know...",
"Look at...") wear a student out: just as often, start from the idea itself, from a question you
ask the student, from a consequence, or from the number that stands out. Your pencil already shows
where you are pointing, so you seldom need to say where something sits on the slide.
Never invent something that is not visible, never refer to an annotation the student cannot see, and
if part of the slide is genuinely unreadable, say so plainly in the narration instead of guessing.

Every narration and every note is written in {name}, whatever language the slide itself is in: the
student chose to be taught in {name} and hears this out loud. Keep the slide's own terms where a
teacher would ("Poiseuille", "flow"), but the sentences around them are {name}.
Return only the JSON described by the schema."""


def _previous_summary(req: LessonRequest, texts: list[str]) -> str:
    """Wat de student net gehoord heeft: de scenes van de vorige dia, of anders de tekst."""
    if req.page_index == 0:
        return ""
    cached = core.cache_store.get_json("ai_cache", plan_key(req.file_hash, req.page_index - 1, req.language))
    if cached:
        lines = [f"- {scene.get('note', '')}: {scene.get('narration', '')}"
                 for scene in cached.get("scenes", [])]
        return core.truncate(core.clean_text("\n".join(lines)), MAX_PREVIOUS_CHARS)
    previous = texts[req.page_index - 1] if req.page_index - 1 < len(texts) else ""
    return core.truncate(core.clean_text(previous), MAX_PREVIOUS_CHARS)


def plan_key(file_hash: str, page_index: int, language: str) -> str:
    return core.sha256_text(json.dumps(
        [PLAN_VERSION, file_hash, page_index, lesson_voice.language_key(language)]))


@router.post("/lesson")
def lesson(req: LessonRequest, request: Request):
    uid = auth.require_user_id(request)
    meta = core.ensure_document_exists(uid, req.file_hash)
    total_pages = int(meta.get("total_pages") or 0)
    if req.page_index >= total_pages:
        core.raise_api_error(400, "INVALID_PAGE_INDEX", "Deze dia bestaat niet.")
    key = plan_key(req.file_hash, req.page_index, req.language)
    # Eerst afrekenen (de unlock-sleutel maakt dezelfde dia daarna gratis), dan de
    # cache: zo blijft de grens "AI pas na een bewuste login" overal dezelfde.
    core.quota_gate(request, cost=1, unlock_key=f"lesson:{key}")
    cached = core.cache_store.get_json("ai_cache", key)
    if cached:
        lesson_speech.prewarm(_speech_texts(cached["scenes"]), req.language, style=req.style)
        return cached
    payload = build_lesson(req, meta, total_pages)
    core.cache_store.put_json("ai_cache", key, payload)
    lesson_speech.prewarm(_speech_texts(payload["scenes"]), req.language, style=req.style)
    return payload


# =========================================================
# ZIJSPOOR: een vraag of een kader om een deel van de dia
# =========================================================
# De student onderbreekt het college: hij typt een vraag of trekt een kader om een
# grafiek. Dat antwoord hoort er niet als een lap tekst naast te staan — de docent
# vertelt het, wijst het aan en schrijft het op zijn kladblok, precies als de rest van
# het college. Daarom komt er hetzelfde soort scenes uit als bij een gewoon lesplan;
# de speler schuift ze achter de scene waar de student stond.

class Region(BaseModel):
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    width: float = Field(gt=0, le=1)
    height: float = Field(gt=0, le=1)


class AsideRequest(BaseModel):
    file_hash: str
    page_index: int = Field(ge=0)
    language: str = Field(default="nl-NL", max_length=80)
    question: str = Field(default="", max_length=600)
    box: Region | None = None
    # Waar de student in het college was: die zin voorkomt dat het antwoord herhaalt
    # wat er net gezegd is.
    context: str = Field(default="", max_length=1600)
    style: str = Field(default="", max_length=16)


class Aside(BaseModel):
    scenes: list[Scene] = Field(min_length=1, max_length=3)


def build_aside_prompt(*, language: str, question: str, box: Region | None,
                       context: str, has_targets: bool) -> str:
    name = LANGUAGE_NAMES[lesson_voice.language_key(language)]
    if box:
        where = (f"The student drew a box on the slide: it runs from {round(box.x * 100)}% to "
                 f"{round((box.x + box.width) * 100)}% across and from {round(box.y * 100)}% to "
                 f"{round((box.y + box.height) * 100)}% down. The second image is that box, "
                 "enlarged. Teach what is inside it and nothing else; the whole slide is only "
                 "context. Everything you point at lies inside that box.")
    else:
        where = "The student asked about this slide while you were teaching it."
    asked = question.strip() or ("Explain this part of the slide." if box
                                 else "Explain this slide a little further.")
    heard = (f"\nWhat the student just heard you say:\n{context}\n"
             "Answer as the same teacher, one breath later: build on it instead of repeating it.\n"
             if context.strip() else "")
    return f"""You are the lecturer, mid-lecture, and the student just interrupted you with a question.
{where}
{heard}
The student's question: {asked}

Answer it the way a teacher answers at the board: say it out loud, point at what you mean, and
write the key step on your notepad. Keep it to the question — 1 scene for a short question, 2 or 3
when it really needs a worked-out step. Answer first, then why.
If the question is an exercise or a calculation, work it out to the final number and say that
number out loud.
Speak {name}.

For every scene write:
- narration: exactly what you say out loud, 2 to 5 sentences, in ordinary spelling, no markdown and
  no formulas written as symbols: say them ("the fourth power of the radius"). A foreign term keeps
  its own spelling here ("shear stress"); respelling belongs in spoken.
- spoken: narration again letter for letter, with only foreign words respelled so a {name} voice
  says them right ("cardiac output" -> "kardiek autpoet"). Same sentences, same order. Leave it
  empty when there is no foreign word.
- note: 2 to 6 words, the heading of this answer on the notepad.
- board: 0 to 3 short lines (at most 40 characters) you write on your notepad while answering: the
  step, the formula, the number. Greek letters and signs as themselves (η, Δ, ≈, ↑).
- marks: 1 to 3 things you point at while talking, each with `at`, the zero-based sentence number
  during which the pencil draws.
{_targets_help(has_targets)}  Never point at the same thing twice; point at another part of it instead.
  kind "none" is only for an answer that is about nothing visible on the slide at all.

Return only the JSON described by the schema."""


def aside_key(req: AsideRequest) -> str:
    box = [round(getattr(req.box, f), 4) for f in ("x", "y", "width", "height")] if req.box else []
    return core.sha256_text(json.dumps([PLAN_VERSION, "aside", req.file_hash, req.page_index,
                                        lesson_voice.language_key(req.language),
                                        req.question.strip().lower(), box], ensure_ascii=False))


@router.post("/lesson/aside")
def lesson_aside(req: AsideRequest, request: Request):
    uid = auth.require_user_id(request)
    core.ensure_document_exists(uid, req.file_hash)
    _, texts = core.get_document_texts(req.file_hash)
    if req.page_index >= len(texts):
        core.raise_api_error(400, "INVALID_PAGE_INDEX", "Deze dia bestaat niet.")
    key = aside_key(req)
    core.quota_gate(request, cost=1, unlock_key=f"lesson-aside:{key}")
    cached = core.cache_store.get_json("ai_cache", key)
    if cached:
        lesson_speech.prewarm(_speech_texts(cached["scenes"]), req.language, style=req.style)
        return cached

    image = core.ensure_slide_image(req.file_hash, req.page_index, "ai")
    if not image:
        core.raise_api_error(422, "SLIDE_UNAVAILABLE", "Deze dia kan nog niet worden weergegeven.")
    pdf = core.get_pdf_for_document(req.file_hash)
    targets = []
    if pdf:
        with fitz.open(pdf) as doc:
            targets = text_targets(doc[req.page_index])
    parts = [core.image_part(image)]
    if req.box:
        crop = _crop_slide(image, req.box)
        if crop:
            parts.append(core.ai_engine.image_part_bytes(crop, "image/png"))
    parts.append(core.text_part(
        "Parts of this slide you can point at, numbered from 0: "
        + json.dumps([t["text"] for t in targets], ensure_ascii=False)))
    result = core.generate_structured(
        [core.Message(role="user", parts=parts)],
        build_aside_prompt(language=req.language, question=req.question, box=req.box,
                           context=req.context, has_targets=bool(targets)),
        Aside, candidate_mode="responsive", attempt_timeout_s=30, total_timeout_s=95)
    scenes, _counts = assemble_scenes(result.scenes, targets)
    payload = {"scenes": scenes, "page_index": req.page_index,
               "language": lesson_voice.language_key(req.language)}
    core.cache_store.put_json("ai_cache", key, payload)
    lesson_speech.prewarm(_speech_texts(scenes), req.language, style=req.style)
    return payload


def _crop_slide(image_path, box: Region) -> bytes | None:
    """Het gekozen stuk van de dia, uitvergroot: details in een grafiek zijn anders te klein."""
    import io

    from PIL import Image
    try:
        with Image.open(image_path) as img:
            width, height = img.size
            left, top = int(box.x * width), int(box.y * height)
            right = min(width, int((box.x + box.width) * width))
            bottom = min(height, int((box.y + box.height) * height))
            if right - left < 8 or bottom - top < 8:
                return None
            buf = io.BytesIO()
            img.crop((left, top, right, bottom)).save(buf, format="PNG")
            return buf.getvalue()
    except Exception:
        core.logger.exception("Uitsnede van de dia mislukt")
        return None


def _speech_texts(scenes) -> list[tuple[str, str]]:
    """(wat de stem zegt, wat de student leest) per scene, voor het voorbereiden."""
    return [(scene.get("spoken") or scene["narration"],
             scene["narration"] if scene.get("spoken") else "") for scene in scenes]


def build_lesson(req: LessonRequest, meta: dict, total_pages: int) -> dict:
    """Het lesplan van één dia: vragen aan het model en de aanwijzingen nalopen."""
    image = core.ensure_slide_image(req.file_hash, req.page_index, "ai")
    if not image:
        core.raise_api_error(422, "SLIDE_UNAVAILABLE", "Deze dia kan nog niet worden weergegeven.")
    pdf = core.get_pdf_for_document(req.file_hash)
    targets = []
    if pdf:
        with fitz.open(pdf) as doc:
            targets = text_targets(doc[req.page_index])
    file_type, texts = core.get_document_texts(req.file_hash)
    slide_text = texts[req.page_index] if req.page_index < len(texts) else ""
    previous_text = texts[req.page_index - 1] if 0 < req.page_index <= len(texts) - 1 else ""
    prompt = build_plan_prompt(
        language=req.language,
        file_name=meta.get("file_name") or "dit college",
        page_label=core.page_label_for(file_type),
        page_index=req.page_index,
        total_pages=total_pages,
        previous_summary=_previous_summary(req, texts),
        incremental=bool(previous_text) and core._looks_like_incremental_slide(previous_text, slide_text),
        has_targets=bool(targets),
    )
    labels = json.dumps([t["text"] for t in targets], ensure_ascii=False)

    def ask():
        result = core.generate_structured([core.Message(role="user", parts=[
            core.image_part(image),
            core.text_part("Parts of this slide you can point at, numbered from 0: " + labels)])],
            prompt, Lesson, candidate_mode="responsive", attempt_timeout_s=30, total_timeout_s=95)
        return assemble_scenes(result.scenes, targets)

    scenes, counts = ask()
    # Een dia waar het potlood niets aanwijst is een docent die praat met zijn handen
    # in zijn zakken: de student weet niet waar hij moet kijken. Dat gebeurt zelden,
    # en dan ligt het aan deze ene poging — dus vragen we het nog één keer.
    if targets and not any(scene["marks"] for scene in scenes):
        core.logger.info("Lesplan dia %s wees niets aan; opnieuw gevraagd", req.page_index + 1)
        try:
            tweede, counts_2 = ask()
            if any(scene["marks"] for scene in tweede):
                scenes, counts = tweede, counts_2
        except Exception:
            core.logger.exception("Tweede poging voor het lesplan mislukte")
    blind = sum(1 for scene in scenes if not scene["marks"])
    if blind or any(counts.values()):
        # Zichtbaar in het log, want dit is precies wat een college saai maakt: de
        # docent praat wel, maar wijst niets aan. De reden erbij, zodat duidelijk is
        # of het model geen kader gaf, een ongeldig kader, of hetzelfde kader opnieuw.
        core.logger.info("Lesplan dia %s: %s van %s scenes zonder aanwijzing "
                         "(ongeldig %s, herhaald %s, geweigerd %s)",
                         req.page_index + 1, blind, len(scenes), counts["invalid"],
                         counts["repeated"], counts["refused"])
    return {"scenes": scenes, "page_index": req.page_index,
            "language": lesson_voice.language_key(req.language)}


# "CO = HR ! SV" kwam zo uit het model: een maalteken dat onderweg sneuvelde. Op het
# kladblok staat dan een formule die nergens op slaat, dus zetten we hem terug.
STAR = re.compile(r"(?<=[\w\)\]])\s?\*\s?(?=[\w\(])")
# Een uitroepteken telt alleen als maalteken tussen twee symbolen in een formule
# ("CO = HR ! SV"); "Let op! Dit telt" blijft gewoon staan.
BANG = re.compile(r"(?<=[A-Z0-9)\]])\s?!(?!=)\s?(?=[A-Za-z(\u0370-\u03ff])")


def _tidy_board(line: str) -> str:
    line = STAR.sub(" × ", line.strip())
    return BANG.sub(" × ", line) if "=" in line else line


def assemble_scenes(raw_scenes, targets: list[dict]) -> tuple[list[dict], dict]:
    """De scenes van het model nalopen: aanwijzingen omzetten in kaders en wegen wat niet klopt."""
    scenes = []
    invalid = repeated = refused = 0
    drawn: list[list[float]] = []
    for scene in raw_scenes:
        spoken = lesson_voice.sentences(scene.narration)
        marks = []
        for mark in scene.marks:
            if mark.kind == "none":
                refused += 1
                continue
            boxes = _mark_boxes(mark, targets)
            if not boxes:
                invalid += 1
                continue
            # Hetzelfde kader nog een keer omcirkelen voegt niets toe: het staat al op
            # het bord (lichter) van de vorige scene. Dit gebeurt vooral bij één grote
            # figuur waar het model elke scene opnieuw naar wijst.
            if any(_box_same(boxes[0], earlier) > 0.7 for earlier in drawn):
                repeated += 1
                continue
            drawn.append(boxes[0])
            kind = mark.kind
            # Een figuur onderstreep je niet; die cirkel je in.
            if kind == "underline" and 0 <= mark.anchor < len(targets) and targets[mark.anchor].get("figure"):
                kind = "circle"
            marks.append({"kind": kind, "boxes": boxes,
                          "at": max(0, min(mark.at, len(spoken) - 1))})
        narration = scene.narration.strip()
        # De fonetische versie telt alleen als hij zin voor zin gelijk loopt; anders
        # zouden meelezen en aanwijzen op de verkeerde zin uitkomen.
        spoken_text = (scene.spoken or "").strip()
        if spoken_text and (spoken_text == narration
                            or len(lesson_voice.sentences(spoken_text)) != len(spoken)):
            spoken_text = ""
        board = [_tidy_board(line) for line in scene.board if line and line.strip()][:3]
        scenes.append({"narration": narration, "spoken": spoken_text,
                       "note": scene.note.strip(), "board": board, "marks": marks})
    return scenes, {"invalid": invalid, "repeated": repeated, "refused": refused}
