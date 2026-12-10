// The Timeline panel's pure helpers: formatters, the published prompt
// conditions, and the derivations its chart, tooltip and table read. No DOM.

type Value = number | null | undefined;
type Cells = Record<string, (number | null)[]>;
/** Per date, each model's answer under one condition (null: not asked that date). */
type ModelCells = Record<string, (Record<string, number | null> | null)[]>;

// Three decimals under 0.1, so a forecast of 0.004% does not read "0.00%".
const tlDecimals = (v: number): number => (v < 0.1 ? 3 : v < 10 ? 2 : 1);
export const tlFmt = (v: Value): string => (v == null ? "—" : v.toFixed(tlDecimals(v)) + "%");
/** Zero on an axis that ends at `top`, with the decimals of `top`: "0.000%" under "0.002%". */
export const tlZero = (top: number): string => (0).toFixed(tlDecimals(top)) + "%";
/** The size of a change in percentage points, without its sign: "0.63". */
export const tlPoints = (d: number): string => Math.abs(d).toFixed(d !== 0 && Math.abs(d) < 0.1 ? 3 : 2);
export const tlFmtD = (d: Value): string => (d == null ? "—" : (d > 0 ? "+" : d < 0 ? "−" : "±") + tlPoints(d) + " points");
// Death-equivalents for the expected-loss rows: 2.44M, $24.4T.
export const tlFmtBig = (v: Value, prefix?: string): string => {
  if (v == null) return "—";
  const p = prefix || "";
  const units: [number, string][] = [
    [1e15, "Q"],
    [1e12, "T"],
    [1e9, "B"],
    [1e6, "M"],
    [1e3, "k"],
  ];
  for (const [cut, suf] of units) if (Math.abs(v) >= cut) return p + Number((v / cut).toPrecision(3)) + suf;
  return p + Number(v.toPrecision(3));
};
// One formatter per row kind.
export const tlFmtFor = (q: { value_kind?: string } | null | undefined): ((v: Value) => string) => (q && q.value_kind === "loss" ? tlFmtBig : tlFmt);

// Colors belong to prompt conditions, never to models or their array order.
// This is an explicit publication allowlist, not a fallback color registry.
// Shadow/unknown conditions in retained snapshots must never reach the UI.
export const TL_CONDITION_START = "2026-10-21";
// The panel tag of a run under Rule B: the top four models by Epoch ECI, at
// most one per lab, combined as a mean weighted by ECI gap (half-life 5
// points). The data says which runs used it; the page marks the first.
export const TL_RULE_B_PANEL_SET = "eci_top4_1perlab";

export const tlIsRuleB = (snapshot: { panel?: readonly string[] } | null | undefined): boolean =>
  Boolean(snapshot?.panel?.includes(TL_RULE_B_PANEL_SET));

type Run = { date: string; panel?: readonly string[] };

/** The date of the first run under Rule B, or null while the data has none. */
export function tlRuleBStart(snapshots: readonly Run[]): string | null {
  return (
    snapshots
      .filter(tlIsRuleB)
      .map((s) => s.date)
      .sort()[0] ?? null
  );
}

const utcDay = (date: string): number => Date.parse(date + "T00:00:00Z") / 864e5;

/**
 * X-axis day (days since epoch) of the Rule B methodology line, or null while
 * no run is under Rule B. The line sits midway between the first Rule B run
 * and the last run before it.
 */
export function tlRuleBLineDay(snapshots: readonly Run[]): number | null {
  const start = tlRuleBStart(snapshots);
  if (!start) return null;
  const before = snapshots.filter((s) => s.date < start).map((s) => utcDay(s.date));
  return before.length ? (Math.max(...before) + utcDay(start)) / 2 : utcDay(start);
}

interface Dated {
  value: number;
  date: string;
}
/**
 * One question at one horizon: its runs with an ensemble forecast, oldest
 * first, the first and the latest of them, and the method changes (see
 * tlMethodChanges). Null without a run. A question the newest run did not ask
 * keeps the date of its own latest run.
 */
export function tlReading(
  q: { median: Record<string, Value[]>; series: readonly { draws: Record<string, (number[] | null)[]> }[] },
  horizon: string,
  snapshots: readonly Run[],
): { runs: Dated[]; first: Dated; latest: Dated; changes: string[] } | null {
  const median = q.median[horizon] || [];
  const runs = snapshots.flatMap((s, i) => (median[i] != null ? [{ value: median[i]!, date: s.date }] : []));
  if (!runs.length) return null;
  return { runs, first: runs[0]!, latest: runs.at(-1)!, changes: tlMethodChanges(q, horizon, snapshots) };
}

/**
 * The dates the method behind one question's series changed, for the line
 * under a change figure (changeSince keeps the ones inside the figure's span):
 * the five prompts, the first run that asked the question under one prompt
 * again (the split schedule, experiments/airo.toml), and the first run under
 * Rule B.
 */
export function tlMethodChanges(q: { series: readonly { draws: Record<string, (number[] | null)[]> }[] }, horizon: string, snapshots: readonly Run[]): string[] {
  const changes = [TL_CONDITION_START];
  let several = false;
  for (const [i, snapshot] of snapshots.entries()) {
    if (snapshot.date < TL_CONDITION_START) continue;
    // A model's draws on a date are its answers under each prompt it was asked.
    const prompts = Math.max(0, ...q.series.map((s) => s.draws[horizon]?.[i]?.length ?? 0));
    if (prompts > 1) several = true;
    else if (prompts === 1 && several) {
      changes.push(snapshot.date);
      break;
    }
  }
  const ruleB = tlRuleBStart(snapshots);
  if (ruleB) changes.push(ruleB);
  return changes;
}

export const TL_CONDITIONS: Record<string, { label: string; color: string }> = {
  none: { label: "Baseline", color: "#0969da" },
  independent: { label: "Independent", color: "#bc4c00" },
  recent: { label: "Recent", color: "#1a7f37" },
  critical: { label: "Critical", color: "#8250df" },
  "two-step": { label: "Two-step", color: "#bf3989" },
};

export interface TlSeries {
  label: string;
  ps: Cells;
}
export interface TlQuestion {
  series: readonly TlSeries[];
  median: Cells;
  variants?: Record<string, Cells>;
  variantModels?: Record<string, ModelCells>;
}
export interface TlVariant {
  id: string;
  label: string;
  color: string;
  vals: (number | null)[];
  models: (Record<string, number | null> | null)[];
  text: string | null | undefined;
}

/**
 * The public conditions a question was asked under at `horizon`, with their
 * medians from the methodology change on. `info` is the blob's `variants`
 * list (each condition's added instruction).
 */
export function tlVariants(
  q: Pick<TlQuestion, "variants" | "variantModels">,
  horizon: string,
  snapshots: readonly { date: string }[],
  info: readonly { id: string; text?: string | null }[] = [],
): TlVariant[] {
  const texts = Object.fromEntries(info.map((v) => [v.id, v]));
  return Object.entries(q.variants || {})
    .filter(([id]) => Object.hasOwn(TL_CONDITIONS, id))
    .map(([id, hs]) => ({
      id,
      ...TL_CONDITIONS[id]!,
      vals: (hs[horizon] || []).map((v, i) => (snapshots[i]!.date >= TL_CONDITION_START ? v : null)),
      models: q.variantModels?.[id]?.[horizon] || [],
      text: texts[id]?.text,
    }))
    .filter((v) => v.vals.some((val) => val != null));
}

// Tooltip model summaries use the median across public conditions. The chart's
// published ensemble continues to use its existing mean-within-model pooling.
export function tlModelMedians<S extends TlSeries>(q: { series: readonly S[]; variantModels?: Record<string, ModelCells> }, horizon: string, index: number): (S & { value: number })[] {
  return q.series
    .map((s) => {
      const values = Object.keys(TL_CONDITIONS)
        .map((id) => q.variantModels?.[id]?.[horizon]?.[index]?.[s.label])
        .filter((v): v is number => v != null)
        .sort((a, b) => a - b);
      const mid = Math.floor(values.length / 2);
      const value = values.length ? (values.length % 2 ? values[mid]! : (values[mid - 1]! + values[mid]!) / 2) : (s.ps[horizon] || [])[index];
      return { ...s, value };
    })
    .filter((s): s is S & { value: number } => s.value != null);
}

export interface TlMatrixRow {
  id: string;
  label: string;
  color: string;
  median: Value;
  answers: Record<string, Value>;
}
export interface TlMatrix {
  rows: TlMatrixRow[];
  models: { label: string; median: number }[];
}

// One matrix per elicitation, including the historical single-condition runs.
export function tlForecastMatrix(q: TlQuestion, horizon: string, index: number, snapshots: readonly { date: string }[]): TlMatrix {
  const legacy = snapshots[index]!.date < TL_CONDITION_START;
  const rows: TlMatrixRow[] = legacy
    ? [
        {
          id: "none",
          ...TL_CONDITIONS.none!,
          median: q.median[horizon]?.[index],
          answers: Object.fromEntries(q.series.map((s) => [s.label, s.ps[horizon]?.[index]])),
        },
      ]
    : tlVariants(q, horizon, snapshots)
        .filter((v) => v.vals[index] != null)
        .map((v) => ({ id: v.id, label: v.label, color: v.color, median: v.vals[index], answers: v.models[index] || {} }));
  const labels = [...new Set([...q.series.map((s) => s.label), ...rows.flatMap((r) => Object.keys(r.answers))])].filter((label) => rows.some((r) => r.answers[label] != null));
  const models = labels.map((label) => {
    const values = rows
      .map((r) => r.answers[label])
      .filter((v): v is number => v != null)
      .sort((a, b) => a - b);
    const mid = Math.floor(values.length / 2);
    return { label, median: values.length % 2 ? values[mid]! : (values[mid - 1]! + values[mid]!) / 2 };
  });
  return { rows, models };
}

export interface TlStoredQuestion {
  horizons: readonly string[];
  median: Cells;
  rerun: Record<string, unknown[]>;
  series: readonly (TlSeries & { draws: Record<string, (number[] | null)[]>; lo: Cells; hi: Cells })[];
  variants?: Record<string, Cells>;
  variantModels?: Record<string, ModelCells>;
}

// Old published snapshots may include a shadow in both condition dots and
// pooled model means. Repair the displayed aggregates from public condition
// answers on affected dates only; leave the immutable snapshot/downloads alone.
export function tlPublicQuestion<Q extends TlStoredQuestion>(q: Q): Q {
  const variants = q.variants || {};
  const hidden = Object.keys(variants).filter((id) => !Object.hasOwn(TL_CONDITIONS, id));
  if (!hidden.length) return q;
  const clean = JSON.parse(JSON.stringify(q)) as Q;
  for (const h of q.horizons) {
    for (let i = 0; i < (q.median[h] || []).length; i++) {
      if (!hidden.some((id) => variants[id]![h]?.[i] != null)) continue;
      for (const model of clean.series) {
        const values = Object.keys(TL_CONDITIONS)
          .map((id) => q.variantModels?.[id]?.[h]?.[i]?.[model.label])
          .filter((v): v is number => v != null);
        const mean = values.length ? Math.round((values.reduce((a, b) => a + b, 0) / values.length) * 1000) / 1000 : null;
        model.ps[h]![i] = mean;
        model.draws[h]![i] = values.length ? values : null;
        model.lo[h]![i] = values.length ? Math.min(...values) : null;
        model.hi[h]![i] = values.length ? Math.max(...values) : null;
      }
      const values = clean.series
        .map((s) => s.ps[h]![i])
        .filter((v): v is number => v != null)
        .sort((a, b) => a - b);
      const mid = Math.floor(values.length / 2);
      clean.median[h]![i] = values.length ? Math.round((values.length % 2 ? values[mid]! : (values[mid - 1]! + values[mid]!) / 2) * 1000) / 1000 : null;
      clean.rerun[h]![i] = null;
    }
  }
  for (const id of hidden) {
    delete clean.variants![id];
    delete clean.variantModels?.[id];
  }
  return clean;
}
