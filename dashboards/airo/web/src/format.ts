// Numbers and labels every panel formats the same way.
export { thinTicks } from "@fri/dashboard-ui";

export const clamp = (v: number, lo: number, hi: number): number => Math.min(hi, Math.max(lo, v));

/** The first rounded axis top at or above `v` (in percent). */
export function niceMax(v: number): number {
  const steps = [0.5, 1, 2, 2.5, 3, 4, 5, 6, 8, 10, 12, 15, 20, 25, 30, 40, 50, 60, 80];
  for (const s of steps) if (s >= v) return s;
  return Math.ceil(v / 10) * 10;
}

// A linear probability axis (the default since 2026-09-08), auto-scaled to
// the plotted values: a rounded top and six ticks. Log is the view for the
// tails, which linear flattens into the baseline.
export function linearTop(values: (number | null | undefined)[]): number {
  const vs = values.filter((v): v is number => v != null && isFinite(v));
  return niceMax(Math.max(0.5, ...vs));
}
export function linearTicks(top: number): number[] {
  return Array.from({ length: 6 }, (_, i) => Number(((i * top) / 5).toPrecision(3)));
}
export const fmtTick = (t: number): string => String(Number(t.toPrecision(3)));

// The labels the data gives its horizons (DATABANK.horizons): "by end of 2030"
// for a year, "within 6 months" for a rolling horizon.
export function horizonLabel(h: string | number): string {
  const months = /^(\d+)mo$/.exec(String(h));
  if (months) return `within ${months[1]} months`;
  return /^\d{4}$/.test(String(h)) ? "by end of " + h : "by " + h;
}

// "within 6 months" -> "6 mo", "by end of 2030" -> "end 2030": labels a
// phone-width axis has room for.
export function shortHorizon(s: string | number): string {
  return String(s)
    .replace(/^within\s+/i, "")
    .replace(/\s*months?$/i, " mo")
    .replace(/^by end of\s+/i, "end ")
    .replace(/^by\s+/i, "");
}

// A small rotated square, for human reference markers and the panel ensemble.
// Kept distinct from the models' filled circles so the two layers never read
// as one series.
export const diamondPath = (cx: number, cy: number, r: number): string => `M ${cx} ${cy - r} L ${cx + r} ${cy} L ${cx} ${cy + r} L ${cx - r} ${cy} Z`;

// --- Values: percent for a probability, death-equivalents for an expected loss ---
type Value = number | null | undefined;
export const cFmtP = (v: Value): string => (v == null ? "—" : v >= 10 ? v.toFixed(1) + "%" : v >= 1 ? v.toFixed(2) + "%" : v.toFixed(3) + "%");
export const cFmtRatio = (r: Value): string => (r == null ? "—" : r >= 10 ? r.toFixed(0) + "×" : r.toFixed(2) + "×");
/** 2.44M, $24.4T: three significant figures with a magnitude suffix. */
export const cFmtBig = (v: Value, prefix = ""): string => {
  if (v == null) return "—";
  const units: [number, string][] = [
    [1e15, "Q"],
    [1e12, "T"],
    [1e9, "B"],
    [1e6, "M"],
    [1e3, "k"],
  ];
  for (const [cut, suf] of units) if (Math.abs(v) >= cut) return prefix + Number((v / cut).toPrecision(3)) + suf;
  return prefix + Number(v.toPrecision(3));
};
export const cFmtLoss = (v: Value): string => (v == null ? "—" : cFmtBig(v));
export const cFmtLossShort = cFmtLoss;
/** One formatter per value kind: a probability cell prints percent, a loss cell prints deaths. */
export const cFmtV = (kind: string | null | undefined, v: Value): string => (kind === "loss" ? cFmtLossShort(v) : cFmtP(v));
