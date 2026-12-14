// Everything the page shows, derived from window.__SURVEY__. No DOM here: the
// views render what these functions return, and the tests check them alone.
import type { Cell } from "@fri/dashboard-ui";
import type { survey } from "@fri/dashboard-ui/schemas";

type Survey = survey.Survey;
export type Answer = survey.Answer;
export type Arm = survey.Arm;
export type Question = survey.Question;
export type Section = survey.Section;
export type SummaryItem = survey.SummaryItem;
export type WeeklySummary = survey.WeeklySummary;

/** One run: its web-access arms, and the median across them for each question. */
export interface Run {
  id: string;
  date: string | null;
  method?: string;
  arms: Arm[];
  answers: Record<string, Answer>;
  summary?: WeeklySummary;
}

export interface RunSummary {
  runId: string;
  summary: WeeklySummary;
}

export interface Model {
  sections: Section[];
  questions: Map<string, Question>;
  /** web_access value -> column heading. */
  labels: Record<string, string>;
  /** Every arm as published, for the download. */
  arms: Arm[];
  runs: Run[];
  latest: Run | undefined;
  /** The run exactly seven days before the latest, for week-on-week change. */
  weekAgo: Run | undefined;
  /** Weekly LLM summaries across runs, newest first. */
  summaries: RunSummary[];
  synthetic: boolean;
}

const WEEK_MS = 7 * 86_400_000;
const DAY_MS = 86_400_000;
const FIELDS = ["probability", "p10", "p50", "p90"] as const;

/** Date RSI switched from paired full-web/fri-blocked runs to single-arm sees-last-forecast runs. */
export const METHODOLOGY_CHANGE_DATE = "2026-12-08";

export function isSeesLastForecast(run: Pick<Run, "arms"> | null | undefined): boolean {
  return Boolean(run?.arms.some((arm) => arm.web_access === "sees-last-forecast"));
}

/**
 * Epoch ms for the Dec 8, 2026 methodology-change vertical line.
 * If a pre-change run exists on METHODOLOGY_CHANGE_DATE itself, offset slightly
 * after it so legacy dots sit cleanly to the left and new runs sit to the right.
 */
export function methodologyChangeTime(runs: readonly Pick<Run, "date" | "arms">[]): number {
  const base = Date.parse(METHODOLOGY_CHANGE_DATE);
  const legacyOnStart = runs.some((run) => run.date === METHODOLOGY_CHANGE_DATE && !isSeesLastForecast(run));
  return legacyOnStart ? base + 0.75 * DAY_MS : base;
}
const DEFAULT_LABELS: Record<string, string> = {
  "sees-last-forecast": "Sees last forecast",
  "full-web": "Full web access",
  "fri-blocked": "FRI domain excluded",
  legacy: "Earlier run (access unrecorded)",
};

export function median(numbers: number[]): number {
  const sorted = [...numbers].sort((a, b) => a - b);
  const middle = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[middle]! : (sorted[middle - 1]! + sorted[middle]!) / 2;
}

/** Only arms sharing a frozen run ID belong to the same ensemble comparison. */
export function groupRuns(arms: Arm[]): Run[] {
  const batches = new Map<string, Arm[]>();
  for (const arm of arms) {
    if (!batches.has(arm.id)) batches.set(arm.id, []);
    batches.get(arm.id)!.push(arm);
  }
  return Array.from(batches.values(), (batch) => {
    const first = batch[0]!;
    const answers: Record<string, Answer> = {};
    for (const [id, answer] of Object.entries(first.answers)) {
      const merged: Answer = {};
      for (const field of FIELDS) {
        if (!(field in answer)) continue;
        const values = batch.map((arm) => arm.answers[id]?.[field]).filter((value) => typeof value === "number");
        if (values.length) merged[field] = median(values);
      }
      answers[id] = merged;
    }
    const summary = batch.find((arm) => arm.weekly_summary)?.weekly_summary;
    return { id: first.id, date: first.date, method: first.method, arms: batch, answers, ...(summary ? { summary } : {}) };
  });
}

export function buildModel(blob: Survey): Model {
  const runs = groupRuns(blob.runs);
  const latest = runs.at(-1);
  const latestDate = latest?.date;
  const summaries: RunSummary[] = runs
    .filter((run): run is Run & { summary: WeeklySummary } => run.summary != null)
    .map((run) => ({ runId: run.id, summary: run.summary }))
    .reverse();
  return {
    sections: blob.sections,
    questions: new Map(blob.sections.flatMap((section) => section.questions.map((q) => [q.id, q] as const))),
    // Older published blobs remain renderable on frontend-only deployments.
    labels: blob.conditions ? { ...DEFAULT_LABELS, ...blob.conditions } : { legacy: DEFAULT_LABELS.legacy! },
    arms: blob.runs,
    runs,
    latest,
    weekAgo: latestDate ? runs.findLast((run) => run.date != null && Date.parse(latestDate) - Date.parse(run.date) === WEEK_MS) : undefined,
    summaries,
    synthetic: blob.synthetic,
  };
}

export const access = (arm: Arm): string => arm.web_access || "legacy";

export function accessLabel(model: Model, arm: Arm): string {
  const key = access(arm);
  return model.labels[key] ?? DEFAULT_LABELS[key] ?? key;
}

/** The headline number of an answer: its probability, or its median. */
export function point(answer: Answer | undefined): number | undefined {
  return answer?.probability ?? answer?.p50;
}

export function unit(model: Model, id: string): string {
  return /in percent|probability/.test(model.questions.get(id)?.answer ?? "") ? "%" : "";
}

export function format(model: Model, value: number | null | undefined, id: string | null): string {
  if (value == null || id == null) return "—";
  return value.toLocaleString("en-US", { maximumFractionDigits: 2 }) + unit(model, id);
}

/** "P10–P90" of a quantile answer; empty for a probability. */
export function interval(model: Model, answer: Answer | undefined, id: string | null): string {
  return answer?.p10 == null ? "" : format(model, answer.p10, id) + "–" + format(model, answer.p90, id);
}

/** "12% (5%–30%)" or "12%". */
export function withInterval(model: Model, answer: Answer | undefined, id: string): string {
  const range = interval(model, answer, id);
  return format(model, point(answer), id) + (range ? " (" + range + ")" : "");
}

/** Lowest to highest headline number among the latest run's models. */
export function modelRange(model: Model, id: string): string {
  if (!model.latest?.answers[id]) return "—";
  const values = model.latest.arms.flatMap((arm) => arm.models.map((m) => point(m.answers[id]))).filter((value) => value != null);
  return values.length ? format(model, Math.min(...values), id) + "–" + format(model, Math.max(...values), id) : "—";
}

export type DeltaDirection = "up" | "down" | "flat";

export interface QuestionDelta {
  id: string;
  label: string;
  sectionId: string;
  current: number;
  prior: number;
  delta: number;
  direction: DeltaDirection;
  isPercent: boolean;
  /** Comparable move size across mixed % and ECI/score questions. */
  magnitude: number;
  currentText: string;
  priorText: string;
  deltaText: string;
}

export interface WeekMovement {
  run: Run;
  prior: Run;
  byId: Map<string, QuestionDelta>;
  maxMagnitude: number;
  up: number;
  down: number;
  flat: number;
  /** Top non-zero movers (up to 4), ranked by magnitude with at most 2 per section when diverse. */
  movers: QuestionDelta[];
}

export function deltaDirection(delta: number): DeltaDirection {
  const rounded = Number(delta.toFixed(2));
  if (rounded > 0) return "up";
  if (rounded < 0) return "down";
  return "flat";
}

export function formatDelta(delta: number, isPercent: boolean): string {
  const rounded = Number(delta.toFixed(2)) || 0;
  return (rounded > 0 ? "+" : "") + rounded + (isPercent ? " pp" : "");
}

/** Prior run to compare against: matching priorDate if supplied, otherwise exactly 7 days earlier. */
export function priorRunFor(model: Model, run: Run | undefined, priorDate?: string | null): Run | undefined {
  if (!run) return undefined;
  const runIndex = model.runs.indexOf(run);
  const earlier = runIndex >= 0 ? model.runs.slice(0, runIndex) : model.runs;
  if (priorDate) {
    const matched = earlier.findLast((candidate) => candidate.date === priorDate);
    if (matched) return matched;
  }
  if (!run.date) return undefined;
  const target = Date.parse(run.date) - WEEK_MS;
  return earlier.findLast((candidate) => candidate.date != null && Date.parse(candidate.date) === target);
}

export function questionDelta(
  model: Model,
  id: string,
  run: Run | undefined = model.latest,
  prior: Run | undefined = model.weekAgo,
): QuestionDelta | undefined {
  const current = point(run?.answers[id]);
  const before = point(prior?.answers[id]);
  if (current == null || before == null) return undefined;
  const delta = current - before;
  const isPercent = unit(model, id) === "%";
  const magnitude = isPercent ? Math.abs(delta) / 20 : Math.abs(delta) / Math.max(Math.abs(before), 1);
  const q = model.questions.get(id);
  const sectionId = model.sections.find((section) => section.questions.some((item) => item.id === id))?.id ?? "";
  return {
    id,
    label: q?.label ?? id,
    sectionId,
    current,
    prior: before,
    delta,
    direction: deltaDirection(delta),
    isPercent,
    magnitude,
    currentText: format(model, current, id),
    priorText: format(model, before, id),
    deltaText: formatDelta(delta, isPercent),
  };
}

export function weekMovement(
  model: Model,
  run: Run | undefined,
  prior: Run | undefined,
  mentionedIds: readonly string[] = [],
  limit = 4,
): WeekMovement | undefined {
  if (!run || !prior) return undefined;
  const byId = new Map<string, QuestionDelta>();
  const ordered: QuestionDelta[] = [];
  let up = 0;
  let down = 0;
  let flat = 0;
  let maxMagnitude = 0;

  for (const section of model.sections) {
    for (const q of section.questions) {
      const entry = questionDelta(model, q.id, run, prior);
      if (!entry) continue;
      byId.set(q.id, entry);
      ordered.push(entry);
      if (entry.direction === "up") up++;
      else if (entry.direction === "down") down++;
      else flat++;
      if (entry.magnitude > maxMagnitude) maxMagnitude = entry.magnitude;
    }
  }
  if (!ordered.length) return undefined;

  const mentionRank = new Map<string, number>();
  mentionedIds.forEach((id, index) => {
    if (!mentionRank.has(id)) mentionRank.set(id, index);
  });
  const orderRank = new Map(ordered.map((entry, index) => [entry.id, index] as const));

  const nonZero = ordered.filter((entry) => entry.direction !== "flat").sort((a, b) => {
    const diff = b.magnitude - a.magnitude;
    if (Math.abs(diff) > 1e-9) return diff;
    const aMention = mentionRank.get(a.id) ?? Number.POSITIVE_INFINITY;
    const bMention = mentionRank.get(b.id) ?? Number.POSITIVE_INFINITY;
    if (aMention !== bMention) return aMention - bMention;
    return (orderRank.get(a.id) ?? 0) - (orderRank.get(b.id) ?? 0);
  });

  // Cap at 2 movers per section when multiple sections moved, then top up if needed.
  const movers: QuestionDelta[] = [];
  const sectionCounts = new Map<string, number>();
  const deferred: QuestionDelta[] = [];
  for (const entry of nonZero) {
    if (movers.length >= limit) break;
    const count = sectionCounts.get(entry.sectionId) ?? 0;
    if (count < 2) {
      movers.push(entry);
      sectionCounts.set(entry.sectionId, count + 1);
    } else {
      deferred.push(entry);
    }
  }
  for (const entry of deferred) {
    if (movers.length >= limit) break;
    movers.push(entry);
  }

  return { run, prior, byId, maxMagnitude, up, down, flat, movers };
}

export function weekChange(model: Model, id: string): string {
  const change = questionDelta(model, id);
  return change ? change.deltaText : "—";
}

/** Each model once, in the order the arms first name it. */
export function modelsOf(run: Run): { id: string; label: string }[] {
  const labels = new Map(run.arms.flatMap((arm) => arm.models.map((m) => [m.id, m.label] as const)));
  return Array.from(labels, ([id, label]) => ({ id, label }));
}

/** P(outcome) = P(fast year) × P(outcome | fast year) + (1 − P(fast year)) × P(outcome | none). */
export const IMPLIED = [
  { label: "Expert AGI by 2050", yes: "Q5.1", no: "Q5.2" },
  { label: "AI catastrophe by 2050", yes: "Q5.3", no: "Q5.4" },
] as const;

export function implied(model: Model): { label: string; yes: string; no: string; probability: number }[] {
  const answers = model.latest?.answers;
  const fastYear = answers?.["Q3.2"]?.probability;
  if (!answers || fastYear == null) return [];
  return IMPLIED.flatMap((row) => {
    const yes = answers[row.yes]?.probability;
    const no = answers[row.no]?.probability;
    if (yes == null || no == null) return [];
    return [{ ...row, probability: (fastYear / 100) * yes + (1 - fastYear / 100) * no }];
  });
}

/** The download: every model's and every ensemble's answers, one row per question. */
export function csvRows(model: Model): Cell[][] {
  const rows: Cell[][] = [
    ["run", "date", "web_access", "model", "question", "probability", "p10", "p50", "p90", "section_rationale", "method", "question_rationales_by_prompt"],
  ];
  for (const arm of model.arms) {
    const members: { id: string; answers: Record<string, Answer>; rationales?: Record<string, string>; question_rationales?: Record<string, Record<string, string>> }[] = [
      ...arm.models,
      { id: "ensemble", answers: arm.answers },
    ];
    for (const member of members) {
      for (const section of model.sections) {
        for (const q of section.questions) {
          const a = member.answers[q.id];
          if (!a) continue;
          rows.push([
            arm.id, arm.date, access(arm), member.id, q.id, a.probability, a.p10, a.p50, a.p90,
            member.rationales?.[section.id], arm.method || "Baseline",
            member.question_rationales ? JSON.stringify(member.question_rationales[q.id]) : "",
          ]);
        }
      }
    }
  }
  for (const run of model.runs.filter((r) => !r.method)) {
    for (const section of model.sections) {
      for (const q of section.questions) {
        const a = run.answers[q.id];
        if (!a) continue;
        rows.push([run.id, run.date, "all-conditions", "median-across-ensembles", q.id, a.probability, a.p10, a.p50, a.p90, "", "Median across condition ensembles", ""]);
      }
    }
  }
  return rows;
}
