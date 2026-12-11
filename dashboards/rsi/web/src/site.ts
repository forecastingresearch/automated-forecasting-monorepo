// RSI's text and links for the dashboard shell.
import type { Site } from "@fri/dashboard-ui/shell";

export const REPORT = "https://forecastingresearch.org/research/recursive-self-improvement";
const REPOSITORY = "https://github.com/forecastingresearch/automated-forecasting-monorepo";

export const SITE: Site = {
  id: "rsi",
  description: "How close is recursive self-improvement? Forecasts by an ensemble of frontier LLMs.",
  cadence: "Runs weekly, Friday",
  cadenceDays: 7,
  views: [{ id: "forecasts", label: "Forecasts" }],
  reports: [{ label: "Full report", href: REPORT }],
  download: { name: "rsi-forecasts.csv" },
  files: [
    {
      name: "rsi-forecasts.csv",
      has:
        "one row per run, condition, model and question: the probability or P10, P50 and P90, the section rationale, the method and, for runs that recorded them, the question's rationales by prompt. Each condition's ensemble forecast is a row with the model name ensemble. A row with the model name median-across-ensembles is the median across a run's condition ensembles.",
    },
  ],
  about: [
    "RSI asks frontier AI models the 19-question survey from FRI's report on recursive self-improvement: how far AI research is automated, how fast AI capability grows, and what follows.",
  ],
  method: [
    // The live page's method text, one sentence per item. "The summary above" became "the weekly summary": this text is on the About page.
    "Starting December 8, 2026, each weekly run asks up to four frontier LLMs (at most one per lab, selected using the Epoch Capability Index and aggregated by ECI-weighted mean) to research and update each question given the previous week’s ensemble forecast, explaining which evidence moved or confirmed their judgments.",
    "An LLM synthesizes the panel’s weekly rationales into the weekly summary.",
    "Runs prior to December 8, 2026 (to the left of the red methodology-change line on the chart) used paired arms—answering under both full web access and with forecastingresearch.org excluded, combined by taking the median across condition ensembles—and those historical forecasts remain unchanged.",
  ],
  repository: REPOSITORY + "/tree/main/dashboards/rsi",
};
