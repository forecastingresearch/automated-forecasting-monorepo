// EEAI's charts, two views of one question on one frame (frame, endLabels,
// hover are shared). Plain DOM, drawn into a box that Chart.tsx owns.
//
// drawTimeline: a question's history, then the ensemble forecast at each
// horizon -- either the unconditional forecast (dashed, with its 80% band
// where the survey asks for one) or, split by AI progress, one line per
// scenario and no unconditional line. A date whose outcome is in the record
// (horizon.actual) keeps its forecast as a ring beside the outcome, tied to
// it by a stem: the length of the stem is the miss. A filled dot is a date
// still ahead; a ring is a date whose outcome is in. The survey
// asks for points, not paths: the lines only join the latest data to those
// points.
//
// drawHistory: how the forecast for ONE date has moved, run by run -- x is
// when the panel was asked, y what it said; the outcome, once the record has
// it, is a level line across.
import { formatDate } from "@fri/dashboard-ui/shell";
import {
  type Cell,
  type Forecasts,
  fmt,
  type Horizon,
  HUMAN_DATES,
  HUMAN_PANELS,
  type HumanRow,
  missText,
  type Model,
  outcomeOf,
  type Question,
  rangeText,
  type Run,
  runFor,
  SCEN,
  scoreable,
  type Series,
  type Term,
  UNCOND,
  updated,
  val,
} from "./model.ts";

const NS = "http://www.w3.org/2000/svg";

type Scale = (v: number) => number;
type Kid = Node | string | null | undefined | false;
type Attrs = Record<string, string | number | null | undefined | false>;

/** The box a chart is drawn into. A timeline leaves its time scale on it, for the zoom between terms. */
export type ChartBox = HTMLDivElement & { readTimeScale?: () => Scale };

export interface ChartOptions {
  model: Model;
  /** "hero" is the dialog's chart: each series is named at its end where the chart is 620px wide or more. Every chart is 150px high. */
  size: "hero" | "headline" | "mini";
  split: boolean;
  term: Term;
  /** A headline chart starts its history at 2000, the others at 2008. */
  headline: boolean;
  /** The target year a History view follows. */
  target: string | undefined;
  view: "now" | "history";
  /** The time scale of the timeline this one replaces: it eases from there. */
  previousScale?: Scale;
}

function h(tag: string, attrs: Attrs | null, ...kids: (Kid | Kid[])[]): HTMLElement {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs ?? {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = String(v);
    else el.setAttribute(k, String(v));
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid);
  return el;
}
function s(tag: string, attrs: Attrs, text?: string | number): SVGElement {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) if (v != null && v !== false) el.setAttribute(k, String(v));
  if (text != null) el.textContent = String(text);
  return el;
}

const yearOf = (d: string) => +d.slice(0, 4) + (+d.slice(5, 7) - 1) / 12;
const cellOf = (forecasts: unknown, hz: string, sc: string): Cell | undefined => (forecasts as Forecasts | undefined)?.[hz]?.[sc];

interface HumanPoint {
  sc: Series;
  panel: (typeof HUMAN_PANELS)[number];
  row: HumanRow;
}

function humanPoints(model: Model, q: Question, hz: string, series: Series[]): HumanPoint[] {
  const points: HumanPoint[] = [];
  for (const sc of series)
    for (const panel of HUMAN_PANELS) {
      const row = model.human(q.id, hz, sc.id, panel.id);
      if (row) points.push({ sc, panel, row });
    }
  return points;
}

function plotHumans(f: Frame, q: Question, x: number, points: HumanPoint[]) {
  for (const { sc, panel, row } of points) {
    const emphasized = panel.id === "superforecaster";
    const label = panel.label + " · " + sc.label + " · " + fmt(q, Number(row.value)) + " (n=" + row.respondents + ")";
    const dot = s("circle", {
      class: "human-point",
      "data-cohort": panel.id,
      "data-horizon": row.horizon,
      "aria-label": label,
      cx: x,
      cy: f.Y(Number(row.value)),
      r: emphasized ? 6 : 8.5,
      fill: emphasized ? sc.color : "none",
      stroke: emphasized ? "var(--ink)" : sc.color,
      "stroke-width": emphasized ? 2 : 1.5,
    });
    f.svg.append(dot);
  }
}

function niceTicks(lo: number, hi: number, n: number): number[] {
  const span = hi - lo || 1;
  const raw = span / n;
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((m) => m >= raw)!;
  const out: number[] = [];
  for (let t = Math.ceil(lo / step) * step; t <= hi + step * 1e-6; t += step) out.push(+t.toFixed(10));
  return out;
}

interface Frame {
  svg: SVGElement;
  X: Scale;
  Y: Scale;
  W: number;
  H: number;
  m: { l: number; r: number; t: number; b: number };
  hero: boolean;
  labels: boolean;
  x0: number;
  x1: number;
  path: (pts: number[][]) => string;
  surveyX: number;
  traces: { hit: SVGElement; band: SVGElement }[];
  tick: (x: number, text: string | number) => void;
  dot: (x: number, y: number, sc: Series, ring?: boolean) => void;
}

// The frame both views share: the svg, the scales, the y grid and the baseline.
function frame(box: HTMLElement, q: Question, size: ChartOptions["size"], x0: number, x1: number, ys: number[], surveyLane = false): Frame {
  const hero = size === "hero";
  const W = Math.max(240, box.clientWidth || 600);
  const H = 150;
  const labels = hero && W >= 620;
  const m = { l: hero ? 50 : 34, r: labels ? 178 : 14, t: 14, b: 26 };
  const axisLeft = m.l;
  const surveyX = axisLeft + 20;
  if (surveyLane) m.l += 50;
  let lo = Math.min(...ys);
  let hi = Math.max(...ys);
  const pad = (hi - lo || Math.abs(hi) || 1) * 0.12;
  lo -= pad;
  hi += pad;
  const X: Scale = (v) => m.l + ((v - x0) / (x1 - x0)) * (W - m.l - m.r);
  const Y: Scale = (v) => m.t + ((hi - v) / (hi - lo)) * (H - m.t - m.b);
  const svg = s("svg", { viewBox: `0 0 ${W} ${H}`, role: "img" });
  // Tick labels carry as many decimals as the step between them needs, so no two read the same.
  const ticks = niceTicks(lo, hi, hero ? 5 : 4);
  const gap = ticks.length > 1 ? ticks[1]! - ticks[0]! : 1;
  let decimals = 0;
  while (decimals < 4 && Math.abs(gap * 10 ** decimals - Math.round(gap * 10 ** decimals)) > 1e-6) decimals++;
  for (const t of ticks) {
    svg.append(s("line", { x1: axisLeft, x2: W - m.r, y1: Y(t), y2: Y(t), stroke: "var(--line-soft)" }));
    // Thousands are written short ($80k): the full figure does not fit beside a small chart.
    const label = gap >= 1000 ? fmt({ ...q, decimals: 0 }, t / 1000, true) + "k" : fmt({ ...q, decimals }, t, true);
    svg.append(s("text", { x: axisLeft - 8, y: Y(t) + 4, "text-anchor": "end" }, label));
  }
  svg.append(s("line", { x1: axisLeft, x2: W - m.r, y1: H - m.b, y2: H - m.b, stroke: "var(--line)" }));
  const path = (pts: number[][]) => pts.map((p, i) => (i ? "L" : "M") + X(p[0]!).toFixed(1) + " " + Y(p[1]!).toFixed(1)).join(" ");
  return {
    svg,
    X,
    Y,
    W,
    H,
    m,
    hero,
    labels,
    x0,
    x1,
    path,
    surveyX,
    traces: [],
    tick: (x, text) => svg.append(s("text", { class: "time-tick", x: X(x), y: H - 6, "text-anchor": "middle" }, text)),
    // (class "fc": a forecast mark; the page fades those in when a control redraws the chart)
    dot: (x, y, sc, ring) =>
      svg.append(
        s("circle", {
          class: "fc",
          cx: X(x),
          cy: Y(y),
          r: hero ? 4.5 : 3.5,
          fill: ring ? "var(--chart-ground)" : sc.color,
          stroke: ring ? sc.color : "var(--chart-ground)",
          "stroke-width": 2,
        }),
      ),
  };
}

interface End {
  sc: Series;
  x: number;
  y: number;
  v: number;
  ly?: number;
}

// Each series named at its last point (the hero chart, when it is wide enough).
function endLabels(f: Frame, q: Question, ends: End[]) {
  if (!f.labels) return;
  ends.sort((a, b) => a.y - b.y);
  for (let i = 1; i < ends.length; i++) ends[i]!.ly = Math.max(ends[i]!.y, (ends[i - 1]!.ly ?? ends[i - 1]!.y) + 17);
  for (const e of ends)
    f.svg.append(s("text", { class: "end", x: e.x + 23, y: (e.ly ?? e.y) + 4, "font-weight": e.sc.id === "unconditional" ? 600 : 400 }, `${e.sc.label} ${fmt(q, e.v)}`));
}

// Hover: a crosshair on the nearest stop ({x, ...}) and a tooltip of rows(stop).
const tipRow = (label: string, text: string) => h("div", { class: "tip-row" }, h("i", null, label), h("span", { class: "mono" }, text));

// A value, and under it its 80% range and a note such as "n=36", each on its own line.
function tipNumber(q: Question, value: number | null | undefined, range: string, note?: string | false, bold = false) {
  const detail = (range || note) && h("small", null, range && h("span", { class: "tip-range" }, range), note);
  return h("span", { class: "mono tip-number" }, h(bold ? "b" : "span", { class: "tip-value" }, fmt(q, value)), detail);
}
// Who said what: the ensemble forecast and each model's own median, a column per series shown.
// `run.models` is one run's {model: {horizon: {scenario: {p50}}}}; `order` lists the models as the panel ranks them.
// `date` is the line beside "Model forecasts", e.g. "last updated 11 Nov 2026".
function breakdown(model: Model, q: Question, series: Series[], hz: string, run?: Pick<Run, "ensemble" | "models">, date?: string, detail?: (sc: Series) => string) {
  const models = run?.models ?? {};
  const rank = (label: string) => model.order.indexOf(label) + 1 || 99;
  const labels = Object.keys(models)
    .filter((label) => series.some((sc) => cellOf(models[label], hz, sc.id)?.p50 != null))
    .sort((a, b) => rank(a) - rank(b));
  const label = (text: string, bold = false) => h(bold ? "b" : "span", { class: "tip-label" }, text);
  const grid = h("div", { class: "who", style: `grid-template-columns: auto repeat(${series.length}, minmax(0, auto))` });
  if (series.length > 1) grid.append(h("span", null), ...series.map((sc) => h("i", null, h("u", { style: `background: ${sc.color}` }), sc.label.replace(" progress", ""))));
  const number = (cell: Cell | undefined, note?: string, bold?: boolean) => tipNumber(q, cell?.p50, rangeText(q, cell?.p10, cell?.p90), note, bold);
  const group = (text: string, date?: string) => h("span", { class: "source-group" }, text, date && h("small", { class: "forecast-date" }, date));
  const hasEnsemble = series.some((sc) => cellOf(run?.ensemble, hz, sc.id)?.p50 != null);
  if (hasEnsemble || labels.length) grid.append(group("Model forecasts", date));
  if (hasEnsemble) grid.append(label("Ensemble forecast", true), ...series.map((sc) => number(cellOf(run?.ensemble, hz, sc.id), detail?.(sc), true)));
  for (const m of labels) grid.append(label(m), ...series.map((sc) => number(cellOf(models[m], hz, sc.id))));
  const panels = HUMAN_PANELS.filter((panel) => series.some((sc) => model.human(q.id, hz, sc.id, panel.id)));
  if (panels.length) grid.append(group("Human forecasts", HUMAN_DATES));
  for (const panel of panels) {
    const at = (sc: Series, stat?: string) => model.human(q.id, hz, sc.id, panel.id, stat);
    grid.append(
      label(panel.label, panel.id === "superforecaster"),
      ...series.map((sc) => {
        const row = at(sc);
        const lo = at(sc, "p10");
        const hi = at(sc, "p90");
        return tipNumber(q, row && Number(row.value), rangeText(q, lo && Number(lo.value), hi && Number(hi.value)), row && "n=" + row.respondents);
      }),
    );
  }
  return grid;
}

type Observation = [x: number, median: number | undefined, low: number | undefined, high: number | undefined];

// The survey elicits a central 80% interval for some conditional forecasts.
// Keep the interval on its own series. A single observation gets a whisker.
function conditionalRange(f: Frame, sc: Series, observations: Observation[], anchor?: number[]) {
  const band = s("g", { "data-range": sc.id, visibility: "hidden", "pointer-events": "none" });
  const pts: number[][] = observations.filter((p) => p[1] != null).map((p) => [p[0], p[1]!]);
  if (!pts.length) return;
  let prev: { x: number; low: number; high: number } | null = null;
  for (const [x, median, low, high] of observations) {
    if (median == null || low == null || high == null) {
      prev = null;
      continue;
    }
    if (prev)
      band.append(
        s("path", {
          d:
            f.path([
              [prev.x, prev.low],
              [x, low],
              [x, high],
              [prev.x, prev.high],
            ]) + " Z",
          fill: sc.color,
          opacity: 0.16,
        }),
      );
    band.append(s("line", { x1: f.X(x), x2: f.X(x), y1: f.Y(low), y2: f.Y(high), stroke: sc.color, "stroke-width": 5, opacity: 0.45, "stroke-linecap": "round" }));
    prev = { x, low, high };
  }
  f.svg.prepend(band);
  if (anchor) pts.unshift(anchor);
  if (pts.length === 1) pts.push(pts[0]!); // round caps give a lone median a hover target
  const hit = s("path", { d: f.path(pts), fill: "none", stroke: "transparent", "stroke-width": 14, "stroke-linecap": "round", "pointer-events": "stroke", "data-series": sc.id });
  f.traces.push({ hit, band });
}

function hover<T extends { x?: number }>(f: Frame, box: HTMLElement, stops: T[], rows: (stop: T) => Kid[], surveyStop: T | null = null) {
  const { svg, X, W, H, m } = f;
  const cross = s("line", { y1: m.t, y2: H - m.b, stroke: "var(--ink-faint)", "stroke-dasharray": "3 3", visibility: "hidden" });
  const leftEdge = surveyStop ? f.surveyX - 20 : m.l;
  const hit = s("rect", { x: leftEdge, y: 0, width: W - leftEdge - m.r, height: H, fill: "transparent" });
  svg.append(cross, hit, ...f.traces.map((t) => t.hit));
  const tip = h("div", { class: "tip", hidden: "" });
  const hide = () => {
    tip.hidden = true;
    cross.setAttribute("visibility", "hidden");
    for (const { band } of f.traces) band.setAttribute("visibility", "hidden");
  };
  const show = (ev: PointerEvent) => {
    const target = ev.target as Element;
    if (target !== hit && !target.hasAttribute("data-series")) {
      hide();
      return;
    }
    for (const trace of f.traces) trace.band.setAttribute("visibility", target === trace.hit ? "visible" : "hidden");
    const r = svg.getBoundingClientRect();
    const k = W / r.width;
    const px = (ev.clientX - r.left) * k;
    const xv = f.x0 + ((px - m.l) / (W - m.l - m.r)) * (f.x1 - f.x0);
    const st = surveyStop && (!stops.length || px < m.l) ? surveyStop : stops.reduce((a, b) => (Math.abs(b.x! - xv) < Math.abs(a.x! - xv) ? b : a));
    const stopX = st === surveyStop ? f.surveyX : X(st.x!);
    cross.setAttribute("x1", String(stopX));
    cross.setAttribute("x2", String(stopX));
    cross.setAttribute("visibility", "visible");
    tip.replaceChildren(...rows(st).filter((kid): kid is Node | string => kid != null && kid !== false && kid !== ""));
    tip.hidden = false;
    const left = stopX / k;
    const tw = tip.offsetWidth;
    // Beside the crosshair and inside the chart. A tooltip wider than a small chart passes its edges, but stays in the window.
    const [min, max] = tw <= r.width ? [0, r.width - tw] : [8 - r.left, document.documentElement.clientWidth - 8 - r.left - tw];
    tip.style.left = Math.max(min, Math.min(max, left + 14 > max ? left - tw - 10 : left + 10)) + "px";
    tip.style.top = "6px";
  };
  svg.addEventListener("pointermove", show as EventListener);
  svg.addEventListener("pointerdown", show as EventListener);
  svg.addEventListener("pointerleave", hide);
  box.replaceChildren(svg, tip);
}

const empty = (box: HTMLElement, text: string) => box.replaceChildren(h("p", { class: "chart-empty" }, text));

export function drawChart(box: ChartBox, q: Question, opts: ChartOptions) {
  delete box.readTimeScale;
  if (opts.view !== "history") return drawTimeline(box, q, opts);
  if (!opts.target) return empty(box, "No forecast targets in this window.");
  drawHistory(box, q, opts, opts.target);
}

// Project the new timeline through the previous time scale, then ease it into
// place. Translate individual marks so circles and labels keep their shape.
function zoomTimeline(box: ChartBox, f: Frame, previous: Scale) {
  const scale = (previous(f.x1) - previous(f.x0)) / (f.X(f.x1) - f.X(f.x0));
  const shift = previous(f.x0) - scale * f.X(f.x0);
  if (Math.abs(scale - 1) < 0.001 && Math.abs(shift) < 0.1) return;
  const timing = { duration: 440, easing: "cubic-bezier(.22,.68,.2,1)" };
  const svg = f.svg;
  let animation: Animation | undefined;
  for (const el of svg.querySelectorAll("circle, .time-tick, text.end, path:not([data-series]), line.fc")) {
    // (not every browser, and not the test DOM, animates SVG elements)
    if (typeof el.animate !== "function") return;
    const coord = el.getAttribute("cx") ?? el.getAttribute("x") ?? el.getAttribute("x1");
    const from = coord == null ? `matrix(${scale},0,0,1,${shift},0)` : `translateX(${(scale - 1) * Number(coord) + shift}px)`;
    animation = el.animate([{ transform: from }, { transform: "none" }], timing);
  }
  if (!animation) return;
  const running = animation;
  svg.classList.add("zooming");
  box.readTimeScale = () => {
    const progress = running.effect?.getComputedTiming().progress ?? 0;
    return (year) => previous(year) * (1 - progress) + f.X(year) * progress;
  };
  running.onfinish = () => {
    svg.classList.remove("zooming");
    if (svg.parentNode === box) box.readTimeScale = () => f.X;
  };
}

type HistoryPoint = [year: number, value: number, date: string];
interface DateStop {
  x: number;
  hist?: HistoryPoint;
  hz?: Horizon;
}

function drawTimeline(box: ChartBox, q: Question, opts: ChartOptions) {
  const { model } = opts;
  const { referenceYear } = model;
  const hero = opts.size === "hero";
  const horizons = q.horizons.filter((z) => model.terms[opts.term].includes(z.id));
  const ahead = horizons.filter((z) => !z.actual);
  const settled = horizons.filter((z) => z.actual);
  const series = opts.split ? SCEN : [UNCOND];
  const history: HistoryPoint[] = q.history.map(([d, v]) => [yearOf(d as string), v as number, d as string]);
  const near = opts.term === "near";
  const start = opts.headline ? 2000 : 2008;
  const historyStart = history.length ? Math.min(Math.max(start, history[0]![0]), history.at(-1)![0]) : referenceYear;
  const x0 = Math.min(historyStart, referenceYear, ...horizons.map((z) => +z.id));
  const hist = history.filter((p) => p[0] >= x0);
  const last = hist[hist.length - 1];
  const x1 = (near ? referenceYear + 5 : Math.max(...horizons.map((z) => +z.id), last ? last[0] : 0)) + (hero ? 0.6 : 0.8);
  const ys = hist.map((p) => p[1]).concat(settled.map((z) => outcomeOf(z)!.value));
  for (const z of horizons)
    for (const sc of series)
      for (const p of ["p10", "p50", "p90"] as const) {
        const v = val(q, z.id, sc.id, p);
        if (v != null) ys.push(v);
      }
  const humans = horizons.map((z) => ({ horizon: z, points: humanPoints(model, q, z.id, series) }));
  for (const { points } of humans) for (const { row } of points) ys.push(Number(row.value));
  if (!ys.length) return empty(box, "No observations or forecasts in this window.");
  const f = frame(box, q, opts.size, x0, x1, ys);
  const { svg, X, Y } = f;
  svg.setAttribute("aria-label", `${q.short}: published series and ensemble forecast by target year` + (humans.some(({ points }) => points.length) ? ", with human survey medians" : ""));
  const step = [1, 2, 5, 10, 20, 50].find((n) => (x1 - x0) / n <= (f.W - f.m.l - f.m.r) / 40) || 100;
  for (let yr = Math.ceil(x0 / step) * step; yr <= x1; yr += step) f.tick(yr, yr);
  const band = opts.split ? [] : ahead.filter((z) => val(q, z.id, "unconditional", "p10") != null && val(q, z.id, "unconditional", "p90") != null);
  if (band.length && last) {
    const up = [[last[0], last[1]]].concat(band.map((z) => [+z.id, val(q, z.id, "unconditional", "p90")!]));
    const dn = band.map((z) => [+z.id, val(q, z.id, "unconditional", "p10")!]).reverse();
    svg.append(s("path", { class: "fc", d: f.path(up.concat(dn)) + " Z", fill: "var(--range)" }));
  }
  if (hist.length > 1) svg.append(s("path", { d: f.path(hist.map((p) => [p[0], p[1]])), fill: "none", stroke: "var(--ink)", "stroke-width": hero ? 2 : 1.6, "stroke-linejoin": "round" }));
  if (last) svg.append(s("circle", { cx: X(last[0]), cy: Y(last[1]), r: hero ? 4 : 3, fill: "var(--ink)", stroke: "var(--chart-ground)", "stroke-width": 2 }));
  for (const z of settled) {
    const actual = outcomeOf(z)!;
    svg.append(s("circle", { cx: X(yearOf(actual.date)), cy: Y(actual.value), r: 3, fill: "var(--ink)" }));
  }
  const ends: End[] = [];
  for (const { horizon, points } of humans) plotHumans(f, q, X(+horizon.id), points);
  for (const sc of series) {
    const un = sc.id === "unconditional";
    for (const z of settled) {
      const actual = outcomeOf(z)!;
      const v = val(q, z.id, sc.id);
      const xa = yearOf(actual.date);
      if (v == null) continue;
      const p10 = val(q, z.id, sc.id, "p10");
      const p90 = val(q, z.id, sc.id, "p90");
      if (un && p10 != null && p90 != null) svg.append(s("line", { class: "fc", x1: X(xa), x2: X(xa), y1: Y(p10), y2: Y(p90), stroke: "var(--range)", "stroke-width": 7, "stroke-linecap": "round" }));
      if (scoreable(model.blob, sc.id)) svg.append(s("line", { class: "fc", x1: X(xa), x2: X(xa), y1: Y(actual.value), y2: Y(v), stroke: sc.color, "stroke-width": 1.5, opacity: 0.6 }));
      f.dot(xa, v, sc, true);
    }
    if (opts.split) {
      const values = (z: Horizon): Observation => [+z.id, val(q, z.id, sc.id), val(q, z.id, sc.id, "p10"), val(q, z.id, sc.id, "p90")];
      for (const z of settled) conditionalRange(f, sc, [values(z)]);
      conditionalRange(f, sc, ahead.map(values), last && [last[0], last[1]]);
    }
    const pts = ahead.map((z) => [+z.id, val(q, z.id, sc.id)]).filter((p): p is number[] => p[1] != null);
    const end = pts.at(-1);
    if (!end) continue;
    svg.append(s("path", { class: "fc", d: f.path(last ? [[last[0], last[1]]].concat(pts) : pts), fill: "none", stroke: sc.color, "stroke-width": 2, "stroke-dasharray": un ? "6 5" : null, "stroke-linecap": "round" }));
    for (const p of pts) f.dot(p[0]!, p[1]!, sc);
    ends.push({ sc, y: Y(end[1]!), x: X(end[0]!), v: end[1]! });
  }
  endLabels(f, q, ends);
  // The stops: a data point, or a date asked about (its outcome's point, once there is one).
  const byDate = new Map<number, DateStop>(hist.map((p) => [p[0], { x: p[0], hist: p }]));
  for (const hz of horizons) {
    const x = +hz.id;
    byDate.set(x, { ...byDate.get(x), x, hz });
  }
  box.readTimeScale = () => X;
  const kind = opts.split ? "" : " · unconditional";
  hover(f, box, [...byDate.values()], (st) => {
    if (!st.hz) return [h("b", null, st.hist![2].slice(0, 4)), tipRow("Published series", fmt(q, st.hist![1]))];
    const z = st.hz;
    const run = runFor(q, z.id);
    const actual = outcomeOf(z);
    const date = run && updated(run.date);
    if (!actual) return [h("b", null, `Forecast for ${z.id}${kind}`), st.hist && tipRow("Published series", fmt(q, st.hist[1])), breakdown(model, q, series, z.id, run, date)];
    return [
      h("b", null, `${z.id}: forecast and outcome${kind}`),
      tipRow("Outcome", fmt(q, actual.value)),
      actual.vintage && tipRow("Source vintage", actual.vintage),
      breakdown(model, q, series, z.id, run, date, (sc) => {
        const v = val(q, z.id, sc.id);
        return v != null && scoreable(model.blob, sc.id) ? `(${missText(q, v - actual.value)})` : "";
      }),
    ];
  });
  if (opts.previousScale) zoomTimeline(box, f, opts.previousScale);
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
type RunStop = Partial<Run> & { x?: number; survey?: boolean };

function drawHistory(box: ChartBox, q: Question, opts: ChartOptions, target: string) {
  const { model } = opts;
  const z = q.horizons.find((horizon) => horizon.id === target)!;
  const actual = outcomeOf(z);
  const series = opts.split ? SCEN : [UNCOND];
  const at = (r: Run, sc: Series, p: keyof Cell = "p50") => cellOf(r.ensemble, z.id, sc.id)?.[p];
  const runs = q.series
    .filter((r) => (!z.resolution_rule || (r.rule_versions?.[z.id] ?? 1) === z.resolution_rule.version) && series.some((sc) => at(r, sc) != null))
    .map((r) => ({ ...r, x: Date.parse(r.at) / 864e5 }));
  const points = humanPoints(model, q, z.id, series);
  if (!runs.length && !points.length && !actual) return empty(box, `No forecast for ${z.id} yet.`);
  const first = runs[0]?.x ?? 0;
  const last = runs.at(-1)?.x ?? first;
  const span = last - first;
  const pad = span ? span * 0.06 : 1;
  const ys = actual ? [actual.value] : [];
  for (const r of runs)
    for (const sc of series)
      for (const p of ["p10", "p50", "p90"] as const) {
        const v = at(r, sc, p);
        if (v != null) ys.push(v);
      }
  for (const { row } of points) ys.push(Number(row.value));
  const f = frame(box, q, opts.size, first - pad, last + pad, ys, points.length > 0);
  const { svg, X, Y } = f;
  svg.setAttribute("aria-label", `${q.short}: ensemble forecast for ${z.id} by run`);
  // A run's label is its date -- with the year once the runs span one, and the time when two share a day.
  const days = runs.map((r) => r.date);
  const clock = new Set(days).size < days.length;
  const years = span > 300;
  const name = (r: Run) =>
    `${+r.date.slice(8, 10)} ${MONTHS[+r.date.slice(5, 7) - 1]}` + (years ? ` ${r.date.slice(0, 4)}` : "") + (clock && days.filter((d) => d === r.date).length > 1 ? ` ${r.at.slice(11, 16)}` : "");
  let edge = -Infinity;
  for (const r of runs) {
    const w = name(r).length * 6.6 + 14; // about the label's width at 12px
    if (X(r.x) - w / 2 < edge) continue;
    f.tick(r.x, name(r));
    edge = X(r.x) + w / 2;
  }
  const band = opts.split ? [] : runs.filter((r) => at(r, UNCOND, "p10") != null && at(r, UNCOND, "p90") != null);
  if (band.length > 1)
    svg.append(s("path", { class: "fc", fill: "var(--range)", d: f.path(band.map((r) => [r.x, at(r, UNCOND, "p90")!]).concat(band.map((r) => [r.x, at(r, UNCOND, "p10")!]).reverse())) + " Z" }));
  else
    for (const r of band)
      svg.append(s("line", { class: "fc", x1: X(r.x), x2: X(r.x), y1: Y(at(r, UNCOND, "p10")!), y2: Y(at(r, UNCOND, "p90")!), stroke: "var(--range)", "stroke-width": 9, "stroke-linecap": "round" }));
  if (actual) {
    svg.append(s("line", { x1: f.m.l, x2: f.W - f.m.r, y1: Y(actual.value), y2: Y(actual.value), stroke: "var(--ink)", "stroke-width": 1.6 }));
    svg.append(s("text", { class: "end", x: f.m.l + 6, y: Y(actual.value) - 6 }, `Outcome ${fmt(q, actual.value)}`));
  }
  const ends: End[] = [];
  for (const sc of series) {
    if (opts.split) conditionalRange(f, sc, runs.map((r): Observation => [r.x, at(r, sc), at(r, sc, "p10"), at(r, sc, "p90")]));
    const pts = runs.filter((r) => at(r, sc) != null).map((r) => [r.x, at(r, sc)!]);
    const end = pts.at(-1);
    if (!end) continue;
    if (pts.length > 1)
      svg.append(s("path", { class: "fc", d: f.path(pts), fill: "none", stroke: sc.color, "stroke-width": 2, "stroke-dasharray": sc.id === "unconditional" ? "6 5" : null, "stroke-linecap": "round", "stroke-linejoin": "round" }));
    for (const p of pts) f.dot(p[0]!, p[1]!, sc);
    ends.push({ sc, y: Y(end[1]!), x: X(end[0]!), v: end[1]! });
  }
  endLabels(f, q, ends);
  if (points.length) {
    plotHumans(f, q, f.surveyX, points);
    svg.append(s("text", { x: f.surveyX, y: f.H - 6, "text-anchor": "middle" }, "Survey"));
  }
  if (!runs.length && !points.length) return box.replaceChildren(svg);
  const surveyStop: RunStop | null = points.length ? { survey: true } : null;
  hover<RunStop>(
    f,
    box,
    runs,
    (r) =>
      r.survey
        ? [h("b", null, `Original survey · forecast for ${z.id}`), breakdown(model, q, series, z.id)]
        : [
            h("b", null, formatDate(r.date!) + (clock ? ` ${r.at!.slice(11, 16)}` : "") + ` · forecast for ${z.id}` + (opts.split ? "" : " · unconditional")),
            breakdown(model, q, series, z.id, r as Run),
            actual && tipRow("Outcome", fmt(q, actual.value)),
          ],
    surveyStop,
  );
}
