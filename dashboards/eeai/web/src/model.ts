// What the page derives from window.__EEAI__ (eeai/build.py), with no DOM:
// the scenarios, the near and long terms, the settings in the address, the
// human panel's cells, the combining rule of the runs, number formats.
import type { eeai } from "@fri/dashboard-ui/schemas";
import { formatDate } from "@fri/dashboard-ui/shell";

export type Blob = eeai.Eeai;
export type Question = Blob["questions"][number];
export type Horizon = Question["horizons"][number];
export type Run = Question["series"][number];
export type HumanRow = NonNullable<Blob["human"]>[number];
/** One forecast: the median, and the 80% range where the survey asks for one. */
export interface Cell {
  p10?: number;
  p50?: number;
  p90?: number;
}
/** Forecasts by target year, then scenario. */
export type Forecasts = Partial<Record<string, Partial<Record<string, Cell>>>>;
/** A recorded outcome (horizons[].actual). */
export interface Outcome {
  date: string;
  value: number;
  vintage?: string;
  revisions?: Outcome[];
}

export interface Series {
  id: string;
  label: string;
  color: string;
}

export const SCEN: Series[] = [
  { id: "slow", label: "Slow progress", color: "var(--slow)" },
  { id: "moderate", label: "Moderate progress", color: "var(--moderate)" },
  { id: "rapid", label: "Rapid progress", color: "var(--rapid)" },
];
export const UNCOND: Series = { id: "unconditional", label: "Unconditional", color: "var(--uncond)" };

export const HUMAN_PANELS = [
  { id: "superforecaster", label: "Superforecasters" },
  { id: "full_panel", label: "Full human panel" },
];
// Fieldwork dates for the original survey, reported in section 2 of the FRI paper.
export const HUMAN_DATES = "Oct 2025–Feb 2026";

/** The featured question. */
export const GDP = "gdp";
/** The headline cards: their titles and definitions. */
export const HEADLINE: Record<string, [string, string]> = {
  gdp: ["Real GDP growth", "Annualized over the preceding five years"],
  lfpr: ["Labor force participation", "Share of U.S. civilian noninstitutional residents aged 16+ in the labor force"],
  wealth_inequality: ["Wealth inequality", "Share of U.S. wealth held by the top 10%"],
};

export type Term = "near" | "long";
export type Section = "headline" | "other";
export type Terms = Record<Term, string[]>;

/** One question's human cell, or undefined. */
export type Human = (question: string, hz: string, condition: string, cohort: string, stat?: string, option?: string) => HumanRow | undefined;

/**
 * The rule that combines the models' forecasts in the published runs.
 * `median`: every run uses the median. `change`: the date of the first run on
 * the weighted mean, when earlier runs use the median.
 */
export interface Rule {
  median: boolean;
  change?: string;
}

export interface Model {
  blob: Blob;
  rule: Rule;
  terms: Terms;
  /** The year of the latest run: the near term is the five years after it. */
  referenceYear: number;
  human: Human;
  /** The models of the latest run, in panel order. */
  order: string[];
  /** Headline questions first, then the rest: the page's order. */
  headline: Question[];
  other: Question[];
}

export function buildModel(blob: Blob): Model {
  const referenceYear = Number((blob.latest?.date ?? blob.human_extracted_on ?? new Date().toISOString()).slice(0, 4));
  const dates = [...new Set(blob.questions.flatMap((q) => q.horizons.map((z) => z.id)))].sort();
  const key = (...parts: string[]) => parts.join("|");
  const index = new Map((blob.human ?? []).map((r) => [key(r.question, r.horizon, r.condition, r.cohort, r.elicited_statistic, r.option), r]));
  const headline = Object.keys(HEADLINE).flatMap((id) => blob.questions.filter((q) => q.id === id));
  return {
    blob,
    rule: ruleOf(blob),
    referenceYear,
    terms: {
      near: dates.filter((year) => +year > referenceYear && +year <= referenceYear + 5),
      long: dates.filter((year) => year === "2030" || year === "2050"),
    },
    human: (question, hz, condition, cohort, stat = "p50", option = "") => index.get(key(question, hz, condition, cohort, stat, option)),
    order: blob.latest?.models ?? [],
    headline,
    other: blob.questions.filter((q) => !headline.includes(q)),
  };
}

function median(values: number[]): number {
  const sorted = [...values].sort((a, b) => a - b);
  const mid = sorted.length >> 1;
  return sorted.length % 2 ? sorted[mid]! : (sorted[mid - 1]! + sorted[mid]!) / 2;
}

/**
 * True when every ensemble value of a run is the median of its models' values.
 * The data names no rule for a run, so the page reads the rule from the run's
 * numbers (eeai/build.py, ensemble: the median, to four decimals, before the
 * weighted mean).
 */
function usesMedian(blob: Blob, runId: string): boolean {
  return blob.questions.every((q) =>
    q.series
      .filter((run) => run.run_id === runId)
      .every((run) =>
        Object.entries(run.ensemble as Forecasts).every(([hz, scenarios]) =>
          Object.entries(scenarios ?? {}).every(([sc, cell]) =>
            Object.entries(cell ?? {}).every(([p, value]) => {
              const values = Object.values(run.models as Record<string, Forecasts>).flatMap((forecasts) => forecasts[hz]?.[sc]?.[p as keyof Cell] ?? []);
              return !values.length || Math.abs(median(values) - value) < 1e-4;
            }),
          ),
        ),
      ),
  );
}

export function ruleOf(blob: Blob): Rule {
  const first = blob.runs.findIndex((run) => !usesMedian(blob, run.run_id));
  if (first < 0) return { median: blob.runs.length > 0 };
  return { median: false, change: first > 0 ? blob.runs[first]!.date : undefined };
}

/** The page's settings, read from its address. Defaults are left out of the address. */
export interface Settings {
  /** Conditional on AI progress (the three scenarios), or unconditional. */
  split: boolean;
  term: Term;
  /** The target year the cards show and a History view follows. */
  year: string | undefined;
  /** The sections shown as History rather than Current. */
  history: Set<Section>;
}

export function settings(params: URLSearchParams, terms: Terms): Settings {
  const term: Term = params.get("horizon") === "near" ? "near" : "long";
  const year = params.get("year");
  const history = (params.get("history") ?? "").split(",").filter((s): s is Section => s === "headline" || s === "other");
  return { split: params.get("shown") !== "uncond", term, year: year && terms[term].includes(year) ? year : terms[term].at(-1), history: new Set(history) };
}

/**
 * The address an old link (#split=0&term=near&horizon=2028&history=hero)
 * stands for, or null when the hash holds none of its settings. As the old
 * page did, a year with no term picks the near term unless it is 2050.
 */
export function legacyAddress(hash: string, terms: Terms): string | null {
  const old = new URLSearchParams(hash.replace(/^#/, ""));
  if (!["split", "term", "horizon", "history"].some((k) => old.has(k))) return null;
  const year = old.get("horizon");
  const said = old.get("term");
  const term: Term = said === "near" || said === "long" ? said : year && terms.near.includes(year) && year !== "2050" ? "near" : "long";
  const params = new URLSearchParams();
  if (old.get("split") === "0") params.set("shown", "uncond");
  if (term === "near") params.set("horizon", "near");
  if (year && terms[term].includes(year) && year !== terms[term].at(-1)) params.set("year", year);
  const sections = (old.get("history") ?? "").split(",").flatMap((a) => (a === "hero" ? ["headline"] : a === "grid" ? ["other"] : []));
  if (sections.length) params.set("history", sections.join(","));
  const query = params.toString();
  return "/forecasts" + (query ? "?" + query : "");
}

/** The section a question's card is in. */
export const sectionOf = (q: Question): Section => (q.id in HEADLINE ? "headline" : "other");

/** The target year a question shows: the chosen year if it asks about it, else its last in the term. */
export function horizonOf(model: Model, q: Question, s: Settings): string | undefined {
  const visible = q.horizons.filter((z) => model.terms[s.term].includes(z.id));
  return visible.find((z) => z.id === s.year)?.id ?? visible.at(-1)?.id;
}

/** The date a forecast is about, as its chip says: a five-year span for annualized growth. */
export function whenOf(q: Question, hz: string): string {
  if (q.unit === "% per year") return `${+hz - 5} to ${hz}`;
  const text = q.horizons.find((z) => z.id === hz)?.text ?? "";
  return text.startsWith("the beginning of") ? `Beginning of ${hz}` : hz;
}

/** The ensemble forecast for a target year and scenario. */
export const val = (q: Question, hz: string, sc: string, p: keyof Cell = "p50"): number | undefined => (q.ensemble as Forecasts)[hz]?.[sc]?.[p];

/** A value in the question's unit and decimals; `bare` leaves out the % sign. */
export function fmt(q: Pick<Question, "unit" | "decimals">, v: number | null | undefined, bare = false): string {
  if (v == null) return "–";
  const n = v.toLocaleString("en-US", { minimumFractionDigits: q.decimals, maximumFractionDigits: q.decimals });
  if (q.unit.includes("US$")) return "$" + n;
  return q.unit.startsWith("%") && !bare ? n + "%" : n;
}

/** A miss, signed, to one more decimal than the values beside it (so 2.5 against 2.5 can read −0.07). */
export const missText = (q: Question, d: number) => (d >= 0 ? "+" : "−") + fmt({ ...q, decimals: q.decimals ? q.decimals + 1 : 0 }, Math.abs(d), true);

/** "(1.2 to 3.4)" for an 80% range, or "" without both ends. */
export const rangeText = (q: Question, p10?: number | null, p90?: number | null) => (p10 != null && p90 != null ? `(${fmt(q, p10, true)} to ${fmt(q, p90, true)})` : "");

/** "last updated 11 Nov 2026": the date of the run a figure is from. */
export const updated = (date: string) => "last updated " + formatDate(date);

/** The run whose forecast for a date the page shows: the latest that asked about it. */
export const runFor = (q: Question, hz: string): Run | undefined => q.series.filter((r) => r.ensemble[hz]).at(-1);

/** A miss can be scored for the unconditional forecast, and for the scenario FRI records as realized. */
export function scoreable(blob: Blob, id: string, latest = false): boolean {
  return id === UNCOND.id || id === (latest ? blob.latest_realized_scenario : blob.realized_scenario);
}

/** The outcome recorded for a target year, if any. */
export const outcomeOf = (z: Horizon) => (z.actual ?? null) as Outcome | null;

/** Where history.csv's series end: the baseline's as-of date or source. */
export function baselineText(blob: Blob): string {
  const baseline = blob.baseline;
  if (typeof baseline?.as_of === "string") return "baseline as of " + formatDate(baseline.as_of);
  return baseline?.source === "survey" ? "baseline from the original survey" : "baseline as-of date unavailable";
}
