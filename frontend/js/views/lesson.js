// Docentmodus: het college als film.
//
// Per dia maakt de backend een lesplan van een paar scenes. Deze speler laat ze in
// elkaar overlopen: de stem praat, het potlood wijst aan wat op dat moment aan de orde
// is, de aantekeningen vullen zich op het bord en de transcriptie leest mee. Terwijl
// de student luistert wordt de volgende scene al ingesproken en — als "volgende dia
// automatisch" aanstaat — de volgende dia al voorbereid, zodat er geen stiltes vallen.
import { pencilBoard } from "../lesson-pencil.js";
import { api } from "../api.js";
import { el, icon, debounce, openModal } from "../util.js";
import { t, uiLocale } from "../i18n.js";

const LANGUAGES = { "nl-NL": "Nederlands", "en-GB": "English", "fr-FR": "Français",
                    "de-DE": "Deutsch", "es-ES": "Español" };
const SPEEDS = [0.8, 0.9, 1, 1.1, 1.25, 1.5];
const STYLES = ["lively", "calm"];
const KEYS = { language: "sc.lessonLanguage", voice: "sc.lessonVoice",
               speed: "sc.lessonSpeed", auto: "sc.lessonAuto",
               style: "sc.lessonStyle", subs: "sc.lessonSubtitles",
               paper: "sc.lessonPaper" };

function recall(key, fallback = null) {
  try { return localStorage.getItem(key) ?? fallback; } catch { return fallback; }
}
function remember(key, value) {
  try { localStorage.setItem(key, String(value)); } catch { /* privémodus */ }
}
function clock(seconds) {
  if (!Number.isFinite(seconds)) return "0:00";
  const total = Math.max(0, Math.round(seconds));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, "0")}`;
}

export function mountLesson(main, ctx) {
  let page = Math.max(0, ctx.page);
  let scenes = [];
  let index = 0;
  let revision = 0;
  let timing = [];
  let source = "";
  let audioRequest = null;
  let warm = null;              // de volgende scene wordt al ingesproken
  const clips = new Map();      // opnamen van deze dia, zodat opnieuw luisteren niets kost
  let ahead = null;             // {page, promise} — de volgende dia wordt al voorbereid
  let wantPlay = true;          // de student heeft de les lopen (of bewust gepauzeerd)
  let sentences = [];           // spans van de transcriptie, voor meelezen en klikken
  let voiceChoices = {};

  let language = Object.keys(LANGUAGES).find(code => code.startsWith(uiLocale().slice(0, 2))) || "nl-NL";
  const savedLanguage = recall(KEYS.language);
  if (savedLanguage && Object.hasOwn(LANGUAGES, savedLanguage)) language = savedLanguage;
  let voice = recall(KEYS.voice) || "";
  let speed = Number(recall(KEYS.speed, "1")) || 1;
  let auto = recall(KEYS.auto, "1") !== "0";
  let style = STYLES.includes(recall(KEYS.style, "")) ? recall(KEYS.style) : "lively";
  let subtitles = recall(KEYS.subs, "0") === "1";
  let paperOn = recall(KEYS.paper, "1") !== "0";
  let selecting = false;        // de student trekt een kader om een deel van de dia
  let drag = null;              // { rect, x0, y0, box } tijdens het slepen
  let asking = false;           // één vraag tegelijk
  let visited = false;          // al een dia geopend? dan is bladeren mogelijk

  const audio = el("audio", { preload: "auto", "aria-label": t("lesson_title") });
  const image = el("img", { alt: "", onload: () => pencil.fit(image) });
  const pencil = pencilBoard(audio);
  const board = el("div", { class: "lesson-board" }, image, pencil.layer);
  // Onder de dia, nooit eroverheen: een ondertitel die de dia bedekt, bedekt precies
  // waar het potlood naar wijst.
  const subtitle = el("p", { class: "lesson-subtitle", hidden: !subtitles, "aria-live": "off" });

  // ---------- bediening ----------
  const playButton = el("button", { class: "btn primary lesson-play", onclick: toggle },
    icon("play"), el("span", { class: "lesson-play-label" }, t("lesson_play")));
  const backButton = el("button", { class: "btn icon-btn", title: t("lesson_back"),
    "aria-label": t("lesson_back"), onclick: () => nudge(-5) }, "−5s");
  const forwardButton = el("button", { class: "btn icon-btn", title: t("lesson_forward"),
    "aria-label": t("lesson_forward"), onclick: () => nudge(5) }, "+5s");
  const previousScene = el("button", { class: "btn icon-btn", title: t("lesson_prev_scene"),
    "aria-label": t("lesson_prev_scene"), onclick: () => step(-1) }, icon("left"));
  const nextScene = el("button", { class: "btn icon-btn", title: t("lesson_next_scene"),
    "aria-label": t("lesson_next_scene"), onclick: () => step(1) }, icon("right"));
  const replay = el("button", { class: "btn icon-btn", title: t("lesson_replay"),
    "aria-label": t("lesson_replay"), onclick: () => playScene(index) }, icon("refresh"));
  const seek = el("input", { type: "range", class: "lesson-seek", min: 0, max: 1000, value: 0,
    step: 1, "aria-label": t("lesson_seek"), oninput: () => {
      if (Number.isFinite(audio.duration)) audio.currentTime = audio.duration * seek.value / 1000;
    } });
  const time = el("span", { class: "lesson-time" }, "0:00");
  const counter = el("span", { class: "lesson-counter" });
  const rate = el("select", { class: "lesson-rate", "aria-label": t("lesson_speed"),
    onchange: () => { speed = Number(rate.value); audio.playbackRate = speed; remember(KEYS.speed, speed); } },
    ...SPEEDS.map(value => el("option", { value, selected: value === speed }, value + "×")));
  const subsButton = el("button", { class: "btn icon-btn", "aria-pressed": String(subtitles),
    title: t("lesson_subtitles"), "aria-label": t("lesson_subtitles"),
    onclick: () => setSubtitles(!subtitles) }, icon(subtitles ? "eye" : "eye-off"));
  const fullButton = el("button", { class: "btn icon-btn", title: t("lesson_fullscreen"),
    "aria-label": t("lesson_fullscreen"), onclick: toggleFullscreen }, icon("focus"));
  const paperButton = el("button", { class: "btn icon-btn", "aria-pressed": String(paperOn),
    title: t("lesson_notepad"), "aria-label": t("lesson_notepad"),
    onclick: () => setPaper(!paperOn) }, icon("pencil"));
  const regionButton = el("button", { class: "btn icon-btn", "aria-pressed": "false",
    title: t("lesson_region"), "aria-label": t("lesson_region"),
    onclick: () => setSelecting(!selecting) }, icon("crop"));
  const styleSelect = el("select", { class: "lesson-rate", "aria-label": t("lesson_style"),
    onchange: () => {
      style = styleSelect.value;
      remember(KEYS.style, style);
      fillVoices();             // levendig luisteren begint bij de levendigste stem
      dropClips();              // dezelfde zin, andere voordracht: opnieuw inspreken
      playScene(index);
    } }, ...STYLES.map(value => el("option", { value, selected: value === style },
      t(value === "lively" ? "lesson_style_lively" : "lesson_style_calm"))));
  const bar = el("div", { class: "lesson-bar" }, playButton, backButton, forwardButton,
    seek, time, previousScene, counter, nextScene, replay, rate, styleSelect,
    regionButton, paperButton, subsButton, fullButton);

  function setPaper(on) {
    paperOn = on;
    remember(KEYS.paper, on ? "1" : "0");
    paperBox.hidden = !on;
    paperButton.setAttribute("aria-pressed", String(on));
  }

  function setSubtitles(on) {
    subtitles = on;
    remember(KEYS.subs, on ? "1" : "0");
    subtitle.hidden = !on;
    subsButton.setAttribute("aria-pressed", String(on));
    subsButton.firstChild.replaceWith(icon(on ? "eye" : "eye-off"));
    if (on) highlightSentence();
  }

  // Het hele lokaal gaat op volledig scherm, niet alleen de dia: zo blijven het
  // kladblok, de knoppen en de ondertiteling gewoon bereikbaar. Lukt echt volledig
  // scherm niet — een iPhone staat het voor een div niet toe, en in een ingebed
  // venster is het geblokkeerd — dan vult het lokaal het scherm met CSS. Voor de
  // student is dat hetzelfde; alleen de menubalk van de browser blijft staan.
  let cinema = false;

  function showFull(on) {
    cinema = on;
    root.classList.toggle("lesson-cinema", on);
    syncFullButton();
  }

  function syncFullButton() {
    const on = cinema || !!document.fullscreenElement;
    fullButton.setAttribute("aria-pressed", String(on));
    fullButton.title = on ? t("lesson_fullscreen_exit") : t("lesson_fullscreen");
    fullButton.setAttribute("aria-label", fullButton.title);
  }

  function toggleFullscreen() {
    if (document.fullscreenElement) { document.exitFullscreen?.(); return; }
    if (cinema) { showFull(false); return; }
    let asked = null;
    try { asked = root.requestFullscreen?.(); } catch { asked = null; }
    if (asked?.then) asked.then(() => showFull(false), () => showFull(true));
    else if (!asked) showFull(true);
  }

  function onFullscreenChange() {
    if (document.fullscreenElement === root) showFull(false);
    syncFullButton();
  }
  document.addEventListener("fullscreenchange", onFullscreenChange);

  // ---------- navigatie en instellingen ----------
  const title = el("strong", { class: "lesson-slide-title" });
  const previousPage = el("button", { class: "btn", onclick: () => loadPage(page - 1) },
    icon("left"), t("prev"));
  const nextPage = el("button", { class: "btn", onclick: () => loadPage(page + 1) },
    t("next"), icon("right"));
  const overviewButton = el("button", { class: "btn icon-btn", title: t("tip_overview"),
    "aria-label": t("tip_overview"), onclick: openOverview }, icon("grid"));

  // Alle dia's naast elkaar, zodat je niet door een college hoeft te klikken om bij
  // dia 18 te komen. Werkt ook terwijl een les of de stem nog laadt: springen onder-
  // breekt wat er loopt.
  function openOverview() {
    let close = () => {};
    const grid = el("div", { class: "grid-ov" },
      ...Array.from({ length: ctx.doc.total_pages }, (_, i) => {
        const thumb = el("img", { loading: "lazy", alt: "" });
        api.setSlideImage(thumb, ctx.hash, i).catch(() => {});
        return el("button", { class: i === page ? "on" : "",
          "aria-current": i === page ? "true" : null,
          onclick: () => { close(); if (i !== page) loadPage(i); } },
          thumb, el("span", { class: "n" }, i + 1));
      }));
    close = openModal(el("div", { class: "grid-wrap" },
      el("div", { class: "search-head" }, icon("grid"),
        el("span", { style: "flex:1;font-weight:600" },
          t("all_slides", { name: ctx.doc.file_name })),
        el("button", { class: "btn ghost icon-btn", title: t("close"), "aria-label": t("close"),
          onclick: () => close() }, icon("x", "sm"))),
      el("div", { class: "grid-scroll" }, grid)), { label: t("tip_overview") });
  }
  const languageSelect = el("select", { class: "field", "aria-label": t("lesson_language"),
    onchange: () => {
      language = languageSelect.value;
      remember(KEYS.language, language);
      voice = "";
      remember(KEYS.voice, "");
      fillVoices();
      loadPage(page);
    } }, ...Object.entries(LANGUAGES).map(([code, label]) =>
      el("option", { value: code, selected: code === language }, label)));
  const voiceSelect = el("select", { class: "field lesson-voice", "aria-label": t("lesson_voice"),
    onchange: () => {
      voice = voiceSelect.value;
      remember(KEYS.voice, voice);
      dropClips();              // de opnamen van deze dia zijn van de vorige stem
      playScene(index);
    } });
  const voiceRow = el("label", { class: "lesson-voice-row" }, icon("volume"), voiceSelect);
  const autoBox = el("input", { type: "checkbox", checked: auto, onchange: () => {
    auto = autoBox.checked;
    remember(KEYS.auto, auto ? "1" : "0");
  } });

  // ---------- paneel ----------
  const notes = el("div", { class: "lesson-notes" });
  const transcript = el("p", { class: "lesson-transcript" });
  const status = el("div", { class: "lesson-status", role: "status" });
  const chat = lessonChat(question => askAside({ question }), pauseForQuestion);
  const paperBox = el("div", { class: "lesson-paper-box", hidden: !paperOn },
    el("h2", { class: "lesson-panel-title" }, t("lesson_notes_title")),
    el("div", { class: "lesson-paper" }, notes));
  const panel = el("aside", { class: "lesson-panel" }, paperBox,
    el("h2", { class: "lesson-panel-title" }, t("lesson_transcript_title")), transcript,
    status, chat.form);
  const root = el("section", { class: "lesson-room" },
    el("div", { class: "lesson-nav" }, previousPage, title, nextPage, overviewButton,
      voiceRow, languageSelect,
      el("label", { class: "lesson-auto" }, autoBox, " ", t("lesson_continue"))),
    el("div", { class: "lesson-layout" },
      el("div", { class: "lesson-stage" }, board, subtitle, bar, audio), panel));
  main.append(root);

  // =========================================================
  // audio en scenes
  // =========================================================
  const rememberPage = debounce(p => api.saveProgress(ctx.hash, p).catch(() => {}), 800);

  function active(ticket) { return root.isConnected && revision === ticket; }

  function stopClip() {
    ++revision;
    audioRequest?.abort();
    audioRequest = null;
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
    if (source) URL.revokeObjectURL(source);
    source = "";
    timing = [];
  }

  function clearWarm() { warm?.controller.abort(); warm = null; }

  // De opname van elke scene van déze dia blijft in het geheugen staan (een paar MB),
  // zodat "opnieuw", een scene terug of verdergaan na een vraag meteen klinkt in
  // plaats van een nieuwe download van een megabyte.
  function dropClips() { clips.clear(); }

  function report(error, retry) {
    status.replaceChildren(document.createTextNode((error?.message || t("err_generic")) + " "),
      el("button", { class: "btn", onclick: retry }, t("retry")));
  }

  function speech(scene, signal) {
    // De stem krijgt de uitspraakversie als het model die meegaf; het scherm houdt
    // de gewone spelling, en de tijdmarkeringen horen bij die gewone spelling.
    return api.lessonAudio({
      text: scene.spoken || scene.narration,
      display: scene.spoken ? scene.narration : "",
      language, voice, style,
    }, signal);
  }

  function prepareNextScene() {
    const next = scenes[index + 1];
    if (!next || warm || !root.isConnected || clips.has(index + 1)) return;
    const controller = new AbortController();
    // Mislukken mag hier niets kosten: bij afspelen volgt een gewone poging met melding.
    warm = { scene: next, controller, clip: speech(next, controller.signal).catch(() => null) };
  }

  // De afbeelding alvast ophalen en het object-adres meteen weer vrijgeven: de bytes
  // blijven in de browsercache staan, dus de volgende dia staat er zonder wachten.
  function prefetchSlide(p) {
    if (p < 0 || p >= ctx.doc.total_pages) return;
    api.slideImageObjectUrl(ctx.hash, p)
      .then(url => URL.revokeObjectURL(url))
      .catch(() => {});
  }

  function prepareNextPage() {
    const target = page + 1;
    if (!auto || target >= ctx.doc.total_pages || ahead?.page === target) return;
    // Het lesplan van de volgende dia kost een AI-aanvraag; daarom alleen vooruit
    // werken als de student het college echt laat doorlopen.
    const plan = api.lesson({ file_hash: ctx.hash, page_index: target, language, style })
      .then(result => {
        const first = result.scenes[0];
        if (first) speech(first).catch(() => null);
        return result;
      })
      .catch(() => null);
    ahead = { page: target, plan };
  }

  async function playScene(i, { play = true } = {}) {
    if (!scenes[i]) return;
    stopClip();
    const ticket = revision;
    wantPlay = play;
    if (i !== index) pencil.keep();      // eerdere aanwijzingen blijven lichter staan
    index = i;
    renderNotes();
    renderTranscript(scenes[i].narration, []);
    subtitle.textContent = "";
    seek.value = "0";
    time.textContent = "0:00";
    updateControls();
    chat.form.hidden = false;
    status.textContent = t("tts_loading");
    const prepared = clips.has(i) ? null : (warm?.scene === scenes[i] ? warm : null);
    if (prepared) { warm = null; audioRequest = prepared.controller; }
    else {
      // Een al ingesproken scene laten staan: terugspringen naar iets wat we al
      // hebben, hoeft het vooruitwerken voor de volgende scene niet af te breken.
      if (!clips.has(i)) clearWarm();
      audioRequest = new AbortController();
    }
    try {
      let clip = clips.get(i) || (prepared ? await prepared.clip : null);
      if (!active(ticket)) return;
      if (!clip) clip = await speech(scenes[i], audioRequest.signal);
      if (!active(ticket)) return;
      clips.set(i, clip);
      timing = Array.isArray(clip.marks) ? clip.marks : [];
      source = URL.createObjectURL(clip.blob);
      audio.src = source;
      audio.playbackRate = speed;
      status.textContent = "";
      renderTranscript(scenes[i].narration, timing);
      // Meteen de eerste zin eronder, anders blijft de strook leeg tot de stem de
      // tweede zin bereikt — en zonder tijdmarkeringen de hele scene.
      subtitle.textContent = subtitles ? (sentences[0]?.node.textContent || scenes[i].narration) : "";
      pencil.show(scenes[i].marks || [], timing);
      if (i + 1 >= scenes.length) prepareNextPage();
      if (wantPlay) await audio.play();
    } catch (error) {
      if (!active(ticket) || error?.name === "AbortError") return;
      if (error?.name === "NotAllowedError") {               // autoplay geblokkeerd
        wantPlay = false;
        status.textContent = t("lesson_press_play");
        updateControls();
        return;
      }
      report(error, () => playScene(i));
    }
  }

  function step(direction) {
    const target = index + direction;
    if (scenes[target]) { playScene(target); return; }
    if (direction > 0 && page + 1 < ctx.doc.total_pages) loadPage(page + 1);
    else if (direction < 0 && page > 0) loadPage(page - 1, { last: true });
  }

  function nudge(seconds) {
    if (!Number.isFinite(audio.duration)) return;
    audio.currentTime = Math.min(audio.duration - 0.05, Math.max(0, audio.currentTime + seconds));
  }

  function toggle() {
    if (!audio.getAttribute("src")) { playScene(index); return; }
    if (audio.paused) { wantPlay = true; audio.play().catch(() => {}); }
    else { wantPlay = false; audio.pause(); }
  }

  // De student trekt een kader om een grafiek: dan legt de docent precies dát stuk uit.
  // Hetzelfde kader als in uitlegmodus, zodat het overal eender werkt.
  const regionHint = el("div", { class: "region-hint" }, t("region_hint"));

  function setSelecting(on) {
    selecting = on;
    board.classList.toggle("selecting", on);
    regionButton.setAttribute("aria-pressed", String(on));
    if (on) { board.append(regionHint); pauseForQuestion(); }
    else { regionHint.remove(); drag?.box.remove(); drag = null; }
  }

  board.addEventListener("pointerdown", event => {
    if (!selecting || drag || event.button !== 0) return;
    event.preventDefault();
    try { board.setPointerCapture(event.pointerId); } catch { /* synthetische events */ }
    const box = el("div", { class: "region-box" });
    board.append(box);
    drag = { rect: image.getBoundingClientRect(), x0: event.clientX, y0: event.clientY, box };
  });
  board.addEventListener("pointermove", event => {
    if (!drag) return;
    const { rect, x0, y0, box } = drag;
    const x = Math.max(rect.left, Math.min(event.clientX, rect.right));
    const y = Math.max(rect.top, Math.min(event.clientY, rect.bottom));
    box.style.left = `${Math.min(x0, x) - rect.left}px`;
    box.style.top = `${Math.min(y0, y) - rect.top}px`;
    box.style.width = `${Math.abs(x - x0)}px`;
    box.style.height = `${Math.abs(y - y0)}px`;
  });
  board.addEventListener("pointerup", event => {
    if (!drag) return;
    const { rect, x0, y0 } = drag;
    const x1 = Math.max(rect.left, Math.min(event.clientX, rect.right));
    const y1 = Math.max(rect.top, Math.min(event.clientY, rect.bottom));
    const chosen = {
      x: (Math.min(x0, x1) - rect.left) / rect.width,
      y: (Math.min(y0, y1) - rect.top) / rect.height,
      width: Math.abs(x1 - x0) / rect.width,
      height: Math.abs(y1 - y0) / rect.height,
    };
    const frame = drag.box;
    drag = null;                     // het kader blijft staan terwijl de docent nadenkt
    setSelecting(false);
    if (chosen.width >= 0.02 && chosen.height >= 0.02) {
      frame.classList.add("waiting");
      askAside({ box: chosen, frame });
    } else {
      frame.remove();
    }
  });
  board.addEventListener("pointercancel", () => setSelecting(false));

  // Een vraag of een kader levert geen lap tekst op maar gewone scenes: de docent
  // vertelt het antwoord, wijst het aan en schrijft het op zijn kladblok. Ze komen
  // achter de scene waar de student stond, zodat het college daarna gewoon doorloopt.
  async function askAside({ question = "", box = null, frame = null }) {
    if (asking || !scenes.length) return;
    asking = true;
    chat.busy(true);
    regionButton.disabled = true;   // één vraag tegelijk, ook via het kader
    pauseForQuestion();
    const at = index;
    const asked = question || t("region_default_q");
    const entry = chat.open(asked, !!box);
    status.textContent = t("lesson_asking");
    try {
      const context = [scenes[at]?.narration || "", chat.lastAnswer()].join(" ").trim().slice(0, 1500);
      const data = await api.lessonAside({
        file_hash: ctx.hash, page_index: page, language, style, question, box, context,
      });
      if (!root.isConnected || page !== data.page_index) return;
      const added = (data.scenes || []).map(scene =>
        ({ ...scene, aside: box ? t("lesson_your_region") : t("lesson_your_question") }));
      if (!added.length) throw new Error(t("err_generic"));
      scenes.splice(at + 1, 0, ...added);
      // De nummering van de scenes is verschoven, dus wat al ingesproken klaarstond
      // hoort nu bij een andere scene.
      clearWarm();
      dropClips();
      chat.answer(entry, added.map(scene => scene.narration).join(" "));
      status.textContent = "";
      playScene(at + 1);
    } catch (error) {
      if (!root.isConnected) return;
      chat.answer(entry, error?.message || t("err_generic"));
      status.textContent = "";
    } finally {
      asking = false;
      chat.busy(false);
      regionButton.disabled = false;
      frame?.remove();
    }
  }

  function pauseForQuestion() {
    wantPlay = false;
    audio.pause();
  }

  // =========================================================
  // weergave
  // =========================================================
  function renderNotes() {
    // Het kladblok vult zich terwijl de les vordert: alleen wat al gezegd is staat
    // erop. Onder elk kopje staat wat de docent er zelf bij schreef — een formule,
    // een getal, een ezelsbruggetje — in handschrift, buiten de dia om.
    notes.replaceChildren(...scenes.slice(0, index + 1).map((scene, i) => el("div",
      { class: scene.aside ? "lesson-note-block aside" : "lesson-note-block" },
      scene.aside ? el("span", { class: "lesson-aside-tag" }, scene.aside) : null,
      el("button", {
        class: "lesson-note", "aria-current": i === index ? "step" : null,
        onclick: () => playScene(i),
      }, scene.note),
      ...(scene.board || []).map(line => el("div", { class: "lesson-scribble" }, line)))));
  }

  function renderTranscript(text, marks) {
    sentences = [];
    if (!marks.length) {
      transcript.replaceChildren(text);
      return;
    }
    const parts = [];
    let cursor = 0;
    for (const [ms, start, length] of marks) {
      if (start > cursor) parts.push(text.slice(cursor, start));
      const span = el("span", { class: "lesson-sentence", role: "button", tabindex: "0",
        title: t("lesson_jump_sentence"),
        onclick: () => { audio.currentTime = ms / 1000 + 0.02; if (audio.paused) toggle(); },
        onkeydown: event => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); event.currentTarget.click(); } },
      }, text.slice(start, start + length));
      sentences.push({ node: span, at: ms });
      parts.push(span);
      cursor = start + length;
    }
    if (cursor < text.length) parts.push(text.slice(cursor));
    transcript.replaceChildren(...parts);
  }

  function highlightSentence() {
    if (!sentences.length) return;      // zonder tijdmarkeringen blijft de hele zin staan
    const ms = audio.currentTime * 1000;
    let current = 0;
    for (let i = 0; i < sentences.length; i++) {
      if (ms + 60 >= sentences[i].at) current = i; else break;
    }
    sentences.forEach((sentence, i) => sentence.node.classList.toggle("now", i === current));
    if (subtitles) subtitle.textContent = sentences[current].node.textContent;
  }

  function updateControls() {
    const playing = !audio.paused && !!audio.getAttribute("src");
    playButton.firstChild.replaceWith(icon(playing ? "pause" : "play"));
    playButton.lastChild.textContent = playing ? t("lesson_pause") : t("lesson_play");
    counter.textContent = scenes.length ? `${index + 1} / ${scenes.length}` : "";
    previousScene.disabled = index === 0 && page === 0;
    nextScene.disabled = index + 1 >= scenes.length && page + 1 >= ctx.doc.total_pages;
    previousPage.disabled = page === 0;
    nextPage.disabled = page + 1 >= ctx.doc.total_pages;
  }

  function fillVoices() {
    const code = language.slice(0, 2);
    const options = voiceChoices[code] || [];
    voiceRow.hidden = options.length < 2;
    // Wie niets koos en levendig luistert, krijgt de stem die het meest varieert:
    // dat scheelt precies het eentonige voorlezen waar je van wegdoezelt.
    const preferred = (style === "lively" && options.find(option => option.lively))
      || options.find(option => option.default);
    voiceSelect.replaceChildren(...options.map(option => el("option", {
      value: option.id, selected: option.id === voice || (!voice && option === preferred),
      title: option.heavy ? t("lesson_voice_heavy") : null,
    }, option.label + (option.heavy ? " ·" : ""))));
  }

  // =========================================================
  // dia's
  // =========================================================
  async function loadPage(p, { last = false } = {}) {
    if (p < 0 || p >= ctx.doc.total_pages) return;
    const usePrepared = ahead?.page === p ? ahead.plan : null;
    stopClip();
    const ticket = revision;
    clearWarm();
    ahead = null;
    chat.reset();
    chat.form.hidden = true;
    dropClips();
    page = ctx.page = p;
    // Waar het college gebleven is, telt net zo goed als waar je zelf las: anders
    // begint de volgende sessie weer bij de dia waar de studeermodus stopte.
    rememberPage(p);
    scenes = [];
    index = 0;
    sentences = [];
    title.textContent = `${t("slide_n", { n: p + 1 })} / ${ctx.doc.total_pages}`;
    image.alt = title.textContent;
    transcript.textContent = "";
    notes.replaceChildren();
    pencil.clear();
    updateControls();
    status.textContent = t("lesson_preparing");
    // De dia zelf is er binnen een oogwenk en komt dus meteen in beeld; het lesplan
    // mag er daarna bij komen.
    const slide = api.setSlideImage(image, ctx.hash, p);
    try {
      // Wie met de pijltjes of door het raster bladert, passeert dia's die hij niet
      // gaat beluisteren. Even wachten voor we de AI aan het werk zetten scheelt die
      // dia's een aanvraag, en de dia waar hij wél blijft hangen gaat er sneller door.
      if (!usePrepared && visited) {
        await new Promise(resolve => setTimeout(resolve, 250));
        if (!active(ticket)) return;
      }
      visited = true;
      const [plan] = await Promise.all([
        usePrepared ? usePrepared.then(result => result || api.lesson({ file_hash: ctx.hash, page_index: p, language, style }))
                    : api.lesson({ file_hash: ctx.hash, page_index: p, language, style }),
        slide,
      ]);
      if (!active(ticket)) return;
      scenes = plan.scenes || [];
      if (!scenes.length) { status.textContent = t("lesson_finished"); return; }
      prefetchSlide(p + 1);          // doorklikken toont de volgende dia dan meteen
      await playScene(last ? scenes.length - 1 : 0, { play: wantPlay });
    } catch (error) {
      if (active(ticket)) report(error, () => loadPage(p, { last }));
    }
  }

  // =========================================================
  // gebeurtenissen
  // =========================================================
  audio.addEventListener("playing", () => { prepareNextScene(); updateControls(); });
  audio.addEventListener("play", updateControls);
  audio.addEventListener("pause", updateControls);
  audio.addEventListener("loadedmetadata", () => { time.textContent = clock(audio.duration); });
  audio.addEventListener("timeupdate", () => {
    if (Number.isFinite(audio.duration) && audio.duration > 0) {
      seek.value = String(Math.round(audio.currentTime / audio.duration * 1000));
      time.textContent = `${clock(audio.currentTime)} / ${clock(audio.duration)}`;
    }
    highlightSentence();
  });
  audio.addEventListener("error", () => {
    // De opname zelf is stuk (afgebroken download, niet te decoderen). Zonder dit
    // blijft de speler stil op "stem laden" staan en lijkt de les vast te lopen.
    if (!root.isConnected || !audio.getAttribute("src")) return;
    report(new Error(t("lesson_audio_failed")), () => playScene(index));
  });
  audio.addEventListener("ended", () => {
    if (!root.isConnected) return;
    if (index + 1 < scenes.length) { playScene(index + 1); return; }
    if (auto && page + 1 < ctx.doc.total_pages) { loadPage(page + 1); return; }
    pencil.keep();
    status.textContent = t("lesson_finished");
    updateControls();
  });

  function onKey(event) {
    if (!root.isConnected || event.metaKey || event.ctrlKey || event.altKey) return;
    if (document.querySelector(".modal-scrim")) return;   // een dialoog heeft voorrang
    const node = document.activeElement;
    if (node && (node.tagName === "INPUT" || node.tagName === "TEXTAREA" || node.isContentEditable)) {
      if (node !== seek) return;
    }
    // Wie met het toetsenbord op een knop staat, bedient die knop: spatie hoort daar
    // bij de knop en niet bij de speler, anders kan een toetsenbordgebruiker geen
    // enkele knop in de balk meer indrukken.
    if (event.key === "Escape") {
      if (selecting) { event.preventDefault(); setSelecting(false); return; }
      if (cinema) { event.preventDefault(); showFull(false); return; }
    }
    // Spatie pauzeert en speelt af, ook vlak nadat de muis een knop aanraakte: die
    // knop houdt de focus, en anders zou spatie die knop nog eens indrukken.
    // preventDefault() hier voorkomt dat; met Enter blijft elke knop bedienbaar.
    if (event.key === " " && node?.tagName !== "SELECT") { event.preventDefault(); toggle(); return; }
    if (node && node !== seek && node !== document.body
        && ["BUTTON", "SELECT", "A", "SUMMARY"].includes(node.tagName)) return;
    else if (event.key === "ArrowLeft") { event.preventDefault(); event.shiftKey ? step(-1) : nudge(-5); }
    else if (event.key === "ArrowRight") { event.preventDefault(); event.shiftKey ? step(1) : nudge(5); }
    // Hele dia's verder: handig in een college van dertig dia's.
    else if (event.key === "PageDown") { event.preventDefault(); loadPage(page + 1); }
    else if (event.key === "PageUp") { event.preventDefault(); loadPage(page - 1); }
  }
  document.addEventListener("keydown", onKey);

  const observer = new MutationObserver(() => {
    if (root.isConnected) return;
    document.removeEventListener("keydown", onKey);
    document.removeEventListener("fullscreenchange", onFullscreenChange);
    if (document.fullscreenElement === root) document.exitFullscreen?.();
    clearWarm();
    stopClip();
    pencil.stop();
    chat.reset();
    observer.disconnect();
  });
  observer.observe(document.body, { childList: true, subtree: true });

  api.lessonVoices().then(result => {
    voiceChoices = result?.voices || {};
    fillVoices();
  }).catch(() => { voiceRow.hidden = true; });
  fillVoices();
  loadPage(page);
}

// Vragen blijven bij hun dia. De vraag gaat mee met de scene waarop de student
// pauzeerde; het antwoord komt terug als scenes die de docent uitspreekt, dus hier
// staat alleen wat er gevraagd en gezegd is, om terug te kunnen lezen.
function lessonChat(onAsk, pause) {
  let last = "";
  const messages = el("div", { class: "lesson-messages" });
  const input = el("input", { class: "field", placeholder: t("lesson_ask_ph"),
    "aria-label": t("exercise_ask"), required: true, onfocus: pause });
  const send = el("button", { class: "btn primary", type: "submit" }, t("smart_followup_send"));
  const form = el("form", { class: "lesson-chat" }, messages, input, send);
  form.addEventListener("submit", event => {
    event.preventDefault();
    const question = input.value.trim();
    if (!question) return;
    input.value = "";
    onAsk(question);
  });
  return {
    form,
    lastAnswer: () => last,
    busy(on) { send.disabled = input.disabled = on; },
    open(question, isRegion) {
      const answer = el("p", { class: "lesson-answer", role: "status" }, t("lesson_asking"));
      messages.append(el("div", { class: "lesson-exchange" },
        el("strong", {}, isRegion ? el("span", { class: "chip accent" }, t("region_chip")) : null,
          " ", question), answer));
      return answer;
    },
    answer(node, text) { node.textContent = text; last = text; },
    reset() { messages.replaceChildren(); input.value = ""; last = ""; this.busy(false); },
  };
}
