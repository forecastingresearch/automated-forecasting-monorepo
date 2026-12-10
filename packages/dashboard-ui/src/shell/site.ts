// What a dashboard tells the shell: its names, its pages, its files and the
// facts of its latest run. The shell draws the frame from these and nothing else.

/** Every FRI dashboard, for the picker and the footer. */
export const DASHBOARDS = [
  { id: "airo", acronym: "AIRO", title: "Automated AI Risk Outlook", origin: "https://airo.forecastingresearch.org", public: true },
  { id: "eeai", acronym: "EEAI", title: "Economic Effects of AI", origin: "https://eeai.forecastingresearch.org", public: false },
  { id: "rsi", acronym: "RSI", title: "Recursive Self-Improvement", origin: "https://rsi.forecastingresearch.org", public: true },
] as const;

export type DashboardId = (typeof DASHBOARDS)[number]["id"];

export const dashboard = (id: DashboardId) => DASHBOARDS.find((d) => d.id === id)!;

/** A dashboard's own text and links. Each dashboard writes one, in its site.ts. */
export interface Site {
  id: DashboardId;
  /** One sentence under the title. */
  description: string;
  /** When the forecasts run, e.g. "Runs weekly, Friday". */
  cadence: string;
  /** The longest gap between two scheduled runs, in days. A later last run is marked late. */
  cadenceDays?: number;
  /** The Forecasts page's views; the first is the default. One view draws no tabs. */
  views: { id: string; label: string }[];
  /** Companion documents. None: no nav item. One: its own label. Several: a Reports menu. */
  reports: { label: string; href: string }[];
  /** The download. `href` for a file published beside the page; without it the page makes the file. */
  download: { name: string; href?: string };
  /** What the download holds, one line per file: "`name` has ...". */
  files: { name: string; has: string }[];
  /** How the files join, if there are several. */
  join?: string;
  /** "What <acronym> is": paragraphs. */
  about: string[];
  /** "Method and scoring": list items. */
  method: string[];
  contact?: string;
  credit?: string;
  licence?: { label: string; href: string };
  repository: string;
}

/** One model in the latest run, as the models list shows it. */
export interface RunModel {
  label: string;
  /** A second column, e.g. the model's index score. */
  detail?: string;
}

/** Facts read from the published data. */
export interface RunFacts {
  /** ISO date of the latest run, or null before the first. */
  lastRun: string | null;
  /** The models in the latest run. */
  models: RunModel[];
  /** The data is made up to show the layout. */
  example: boolean;
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** "2026-11-20" -> "20 Nov 2026", read as a calendar date in no time zone. */
export function formatDate(iso: string): string {
  const [year, month, day] = iso.slice(0, 10).split("-").map(Number);
  return year && month && day ? `${day} ${MONTHS[month - 1]} ${year}` : iso;
}

/**
 * The line under a change figure: "Change since 2 Sep 2026", then the method
 * changes after `from` and up to `to`: " · Methodology update: 21 Oct 2026".
 */
export function changeSince(from: string, to: string, changes: string[]): string {
  const day = (iso: string) => iso.slice(0, 10);
  const dates = changes.filter((date) => day(from) < day(date) && day(date) <= day(to)).sort().map(formatDate);
  const updates = dates.length ? ` · Methodology update${dates.length > 1 ? "s" : ""}: ${dates.join(", ")}` : "";
  return `Change since ${formatDate(from)}` + updates;
}

/** Whole days from an ISO date to `now`. */
export function daysSince(iso: string, now: number): number {
  return Math.floor((now - Date.parse(iso.slice(0, 10))) / 86_400_000);
}
