// Het potlood van de docentmodus.
//
// Een rechthoek laten oplichten is geen aanwijzen. Een docent zet een streep onder de
// regel waar hij het over heeft, cirkelt een figuur in, zet een pijl bij een detail —
// met de hand, dus nooit twee keer precies hetzelfde, en terwijl hij praat. Dat doet
// dit bestand:
//
// * De lijnen worden getekend uit punten met een kleine, maar vaste afwijking: dezelfde
//   dia levert altijd hetzelfde potloodspoor op (geen onrust bij terugspoelen), maar
//   geen enkele streep is kaarsrecht.
// * Elke streep krijgt drie lijnen over elkaar: een lichte witte halo (leesbaar op een
//   donkere dia), de hoofdlijn, en een dunne grafietlijn er net naast voor de korrel.
//   Geen SVG-filters: die hertekenen elke frame en maken de animatie stroperig.
// * Het tekenen volgt de audioklok. Pauzeren zet het potlood stil, terugspoelen tekent
//   opnieuw mee, en een hogere afspeelsnelheid tekent sneller — automatisch, want we
//   lezen `currentTime` in plaats van een eigen timer bij te houden.
// * Wat de docent eerder aanwees blijft lichter op het bord staan, zoals aantekeningen
//   die zich opbouwen tijdens een college.
const NS = "http://www.w3.org/2000/svg";
const VIEW_W = 1000;          // alle coördinaten in promille van de breedte van de dia
const DRAW_SPEED = 950;       // eenheden per seconde: ongeveer het tempo van een hand
const MIN_STROKE_MS = 260;
const MAX_STROKE_MS = 1500;
const LIFT_MS = 90;           // het potlood even optillen tussen twee strepen
const START_DELAY_MS = 140;   // je wijst net ná het woord, niet ervoor

// Vaste pseudo-ruis: hetzelfde kader geeft altijd dezelfde streep.
function noise(seed) {
  let state = (Math.abs(Math.round(seed * 9973)) % 2147483647) || 7;
  return () => {
    state = (state * 1103515245 + 12345) % 2147483648;
    return state / 2147483648;
  };
}

function clamp(value, low, high) { return Math.min(high, Math.max(low, value)); }

function smooth(points) {
  // Elk punt wordt het stuurpunt van een bocht die eindigt op het midden naar het
  // volgende punt. Daardoor loopt de lijn er vloeiend doorheen in plaats van als een
  // veelhoek met knikken — en een cirkel is dus echt rond.
  const round = (v) => v.toFixed(1);
  let d = `M ${round(points[0][0])} ${round(points[0][1])}`;
  for (let i = 1; i < points.length - 1; i++) {
    const [x, y] = points[i];
    const [nx, ny] = points[i + 1];
    d += ` Q ${round(x)} ${round(y)} ${round((x + nx) / 2)} ${round((y + ny) / 2)}`;
  }
  const last = points[points.length - 1];
  return d + ` L ${round(last[0])} ${round(last[1])}`;
}

function underline(box, vh, rand) {
  const [left, top, right, bottom] = box;
  const x0 = left * VIEW_W - 3 - rand() * 4;
  const x1 = right * VIEW_W + 4 + rand() * 7;
  const height = Math.max(6, (bottom - top) * vh);
  // Vlak onder de woorden: lager en de streep loopt door de regel eronder heen.
  const base = bottom * vh + Math.min(5, height * 0.12) + 1;
  const tilt = (rand() - 0.65) * 4;                 // meestal iets omhoog naar het eind
  const points = [];
  const steps = 5;
  for (let i = 0; i <= steps; i++) {
    const ratio = i / steps;
    points.push([x0 + (x1 - x0) * ratio,
      base + tilt * ratio + (rand() - 0.5) * 2.2 * Math.sin(ratio * Math.PI)]);
  }
  points.push([x1 + 5 + rand() * 4, base + tilt - 2 - rand() * 3]);   // uitloop van de hand
  return [smooth(points)];
}

function circle(box, vh, rand) {
  const [left, top, right, bottom] = box;
  const cx = (left + right) / 2 * VIEW_W;
  const cy = (top + bottom) / 2 * vh;
  // Ruim om een klein detail, strak om een grote figuur: anders loopt de cirkel om
  // een halve dia buiten het beeld en ring je lucht in plaats van inhoud.
  const width = (right - left) * VIEW_W;
  const height = (bottom - top) * vh;
  const rx = Math.min(VIEW_W / 2 - 4, Math.max(16, width / 2 + Math.min(16, width * 0.07)));
  const ry = Math.min(vh / 2 - 4, Math.max(14, height / 2 + Math.min(16, height * 0.1) + 4));
  const from = -2.3 + (rand() - 0.5) * 0.4;
  const turns = 1.12 + rand() * 0.12;               // net iets meer dan rond
  const points = [];
  const steps = Math.ceil(turns * 22);
  for (let i = 0; i <= steps; i++) {
    const angle = from + (turns * Math.PI * 2) * (i / steps);
    const wobble = 1 + (rand() - 0.5) * 0.07;
    points.push([clamp(cx + Math.cos(angle) * rx * wobble, 3, VIEW_W - 3),
                 clamp(cy + Math.sin(angle) * ry * wobble, 3, vh - 3)]);
  }
  return [smooth(points)];
}

function arrow(box, vh, rand) {
  const [left, top, right, bottom] = box;
  const fromRight = left < 0.18;                    // genoeg ruimte om te komen?
  const tipX = fromRight ? right * VIEW_W + 7 : left * VIEW_W - 7;
  const tipY = (top + bottom) / 2 * vh;
  const reach = 90 + rand() * 40;
  const startX = tipX + (fromRight ? reach : -reach);
  const startY = Math.min(vh - 10, tipY + 55 + rand() * 30);
  const lead = smooth([[startX, startY],
    [startX + (tipX - startX) * 0.55, startY + (tipY - startY) * 0.3 + (rand() - 0.5) * 8],
    [tipX, tipY]]);
  const back = Math.atan2(startY - tipY, startX - tipX);
  const head = [0.42, -0.42].map(spread => {
    const angle = back + spread;
    const length = 20 + rand() * 7;
    return `M ${tipX.toFixed(1)} ${tipY.toFixed(1)} L ` +
      `${(tipX + Math.cos(angle) * length).toFixed(1)} ${(tipY + Math.sin(angle) * length).toFixed(1)}`;
  });
  return [lead, ...head];
}

const SHAPES = { underline, circle, arrow };

export function pencilBoard(audio) {
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("class", "lesson-ink");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("viewBox", `0 0 ${VIEW_W} ${VIEW_W * 0.75}`);
  const past = document.createElementNS(NS, "g");
  past.setAttribute("class", "ink-past");
  const current = document.createElementNS(NS, "g");
  current.setAttribute("class", "ink-now");
  const pencil = document.createElementNS(NS, "g");
  pencil.setAttribute("class", "ink-pencil");
  pencil.innerHTML = '<polygon class="ink-tip" points="0,0 17,-6 17,6"/>' +
    '<rect class="ink-wood" x="16" y="-6" width="12" height="12"/>' +
    '<rect class="ink-body" x="27" y="-6.5" width="52" height="13" rx="1.5"/>' +
    '<rect class="ink-ferrule" x="78" y="-6.5" width="9" height="13"/>' +
    '<rect class="ink-eraser" x="86" y="-5.5" width="7" height="11" rx="2.5"/>';
  pencil.style.display = "none";
  svg.append(past, current, pencil);

  let height = VIEW_W * 0.75;
  let marks = [];
  let frame = 0;
  let thumb = null;             // piepklein afdrukje van de dia, om de helderheid te peilen
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");

  function fit(image) {
    // De viewBox krijgt exact de verhouding van de dia: cirkels blijven rond en een
    // streep is overal even dik, ongeacht het formaat van het venster.
    const ratio = image?.naturalWidth ? image.naturalHeight / image.naturalWidth : 0.75;
    height = Math.round(VIEW_W * ratio);
    svg.setAttribute("viewBox", `0 0 ${VIEW_W} ${height}`);
    sample(image);
    return height;
  }

  function sample(image) {
    // Grafiet op een zwarte dia is onzichtbaar. We kijken daarom hoe donker de dia is
    // onder elke aanwijzing, en schrijven daar met wit potlood. Eén keer per dia, op
    // een afdrukje van 80 pixels breed: dat kost niets en is nauwkeurig genoeg.
    thumb = null;
    if (!image?.naturalWidth) return;
    try {
      const w = 80;
      const h = Math.max(1, Math.round(w * image.naturalHeight / image.naturalWidth));
      const canvas = document.createElement("canvas");
      canvas.width = w;
      canvas.height = h;
      const context = canvas.getContext("2d", { willReadFrequently: true });
      context.drawImage(image, 0, 0, w, h);
      thumb = context.getImageData(0, 0, w, h);
    } catch { thumb = null; }   // andere herkomst: dan maar het gewone grafiet
  }

  function isDark(box) {
    if (!thumb || !box) return false;
    const [left, top, right, bottom] = box;
    const x0 = clamp(Math.floor(left * thumb.width), 0, thumb.width - 1);
    const x1 = clamp(Math.ceil(right * thumb.width), x0 + 1, thumb.width);
    const y0 = clamp(Math.floor(top * thumb.height), 0, thumb.height - 1);
    const y1 = clamp(Math.ceil(bottom * thumb.height), y0 + 1, thumb.height);
    let sum = 0;
    let count = 0;
    for (let y = y0; y < y1; y++) {
      for (let x = x0; x < x1; x++) {
        const i = (y * thumb.width + x) * 4;
        // Gewogen grijswaarde: het oog ziet groen het sterkst.
        sum += 0.2126 * thumb.data[i] + 0.7152 * thumb.data[i + 1] + 0.0722 * thumb.data[i + 2];
        count++;
      }
    }
    return count > 0 && sum / count < 108;
  }

  function strokeGroup(d) {
    const group = document.createElementNS(NS, "g");
    for (const role of ["ink-halo", "ink-line", "ink-grain"]) {
      const path = document.createElementNS(NS, "path");
      path.setAttribute("class", role);
      path.setAttribute("d", d);
      group.append(path);
    }
    return group;
  }

  function build(mark, startMs) {
    const rand = noise((mark.boxes?.[0]?.[0] ?? 0.3) + (mark.boxes?.[0]?.[1] ?? 0.7) * 3 + (mark.at ?? 0));
    const shape = SHAPES[mark.kind] || underline;
    const node = document.createElementNS(NS, "g");
    node.setAttribute("class", isDark(mark.boxes?.[0]) ? "ink-mark on-dark" : "ink-mark");
    const strokes = [];
    const boxes = mark.kind === "underline" ? mark.boxes : mark.boxes.slice(0, 1);
    for (const box of boxes) {
      for (const d of shape(box, height, rand)) {
        const group = strokeGroup(d);
        node.append(group);
        strokes.push({ group, paths: [...group.children], length: 0 });
      }
    }
    current.append(node);
    let at = startMs;
    for (const stroke of strokes) {
      stroke.length = stroke.paths[1].getTotalLength() || 1;
      stroke.duration = reduced.matches ? 0
        : Math.min(MAX_STROKE_MS, Math.max(MIN_STROKE_MS, stroke.length / DRAW_SPEED * 1000));
      stroke.start = at;
      at += stroke.duration + LIFT_MS;
      for (const path of stroke.paths) {
        path.style.strokeDasharray = String(stroke.length);
        path.style.strokeDashoffset = String(stroke.length);
      }
    }
    return { node, strokes, endsAt: at };
  }

  function paint() {
    cancelAnimationFrame(frame);
    if (!marks.length) return;
    const now = audio.currentTime * 1000;
    let tip = null;
    let pending = false;
    for (const mark of marks) {
      for (const stroke of mark.strokes) {
        const ratio = stroke.duration <= 0
          ? (now >= stroke.start ? 1 : 0)
          : Math.min(1, Math.max(0, (now - stroke.start) / stroke.duration));
        // Zacht aanzetten en afremmen; in het midden gewoon doortekenen.
        const eased = ratio * ratio * (3 - 2 * ratio);
        for (const path of stroke.paths) {
          path.style.strokeDashoffset = String(stroke.length * (1 - eased));
        }
        if (ratio > 0 && ratio < 1) {
          tip = stroke.paths[1].getPointAtLength(stroke.length * eased);
          pending = true;
        } else if (ratio === 0) {
          pending = true;
        }
      }
    }
    if (tip) {
      pencil.setAttribute("transform", `translate(${tip.x.toFixed(1)} ${tip.y.toFixed(1)}) rotate(-32)`);
      pencil.style.display = "";
    } else {
      pencil.style.display = "none";
    }
    if (pending && !audio.paused) frame = requestAnimationFrame(paint);
  }

  for (const event of ["play", "playing", "pause", "seeking", "seeked", "ratechange", "loadedmetadata"]) {
    audio.addEventListener(event, paint);
  }

  return {
    layer: svg,
    fit(image) {
      // Een nieuwe dia kan een andere verhouding hebben én lichter of donkerder zijn;
      // allebei bepalen hoe de streep eruitziet, dus tekenen we hem opnieuw.
      fit(image);
      if (this.last) this.redraw();
    },
    // Aanwijzingen van één scene; `timing` zijn de zinstijden van de audio.
    show(sceneMarks, timing) {
      cancelAnimationFrame(frame);
      marks = [];
      current.replaceChildren();
      pencil.style.display = "none";
      this.last = { sceneMarks: sceneMarks || [], timing: timing || [] };
      let after = 0;
      for (const mark of this.last.sceneMarks) {
        if (!mark?.boxes?.length) continue;
        const sentence = this.last.timing[Math.min(mark.at ?? 0, this.last.timing.length - 1)];
        const startMs = Math.max(after, (sentence ? sentence[0] : 0) + START_DELAY_MS);
        const built = build(mark, startMs);
        marks.push(built);
        after = built.endsAt;
      }
      paint();
    },
    redraw() {
      if (this.last) this.show(this.last.sceneMarks, this.last.timing);
    },
    // De scene is uit: laat staan wat is aangewezen, maar lichter.
    keep() {
      cancelAnimationFrame(frame);
      pencil.style.display = "none";
      for (const mark of marks) {
        for (const stroke of mark.strokes) {
          for (const path of stroke.paths) path.style.strokeDashoffset = "0";
        }
        past.append(mark.node);
      }
      marks = [];
      this.last = null;
    },
    clear() {
      cancelAnimationFrame(frame);
      marks = [];
      this.last = null;
      past.replaceChildren();
      current.replaceChildren();
      pencil.style.display = "none";
    },
    stop() { cancelAnimationFrame(frame); },
  };
}
