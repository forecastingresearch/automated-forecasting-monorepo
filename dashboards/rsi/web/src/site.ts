// RSI's text and links for the dashboard shell.
import type { Site } from "@fri/dashboard-ui/shell";

export const REPORT = "https://forecastingresearch.org/research/recursive-self-improvement";
const REPOSITORY = "https://github.com/forecastingresearch/automated-forecasting-monorepo";

export const SITE: Site = {
  id: "rsi",
  description: "How close recursive self-improvement is, forecast each week by frontier AI models.",
  cadence: "Runs weekly, Friday",
  cadenceDays: 7,
  views: [{ id: "forecasts", label: "Forecasts" }],
  reports: [{ label: "Report", href: REPORT }],
  download: { name: "rsi-forecasts.csv" },
  files: [
    {
      name: "rsi-forecasts.csv",
      has:
        "one row per run, condition, model and question: the probability or P10, P50 and P90, the section rationale and the method. Each condition's ensemble forecast is a row with the model name ensemble. Each paired run before 8 Dec 2026 also has a row for the median across its two condition ensembles.",
    },
  ],
  about: [
    "RSI asks frontier AI models the 19-question survey from FRI's report on recursive self-improvement: how far AI research is automated, how fast AI capability grows, and what follows.",
    "From 8 Dec 2026 each weekly run asks up to four models, at most one per lab, chosen by the Epoch Capabilities Index. Each model sees the previous week's ensemble forecast and researches each question with full web access, which includes FRI's own pages. It explains which evidence moved or confirmed its forecast.",
    "Before 8 Dec 2026 each model answered twice, with full web access and with forecastingresearch.org blocked. Those forecasts are unchanged.",
  ],
  method: [
    "From 8 Dec 2026 the ensemble forecast is a weighted mean of the models' forecasts. A model's weight halves for every 5 points its Epoch Capabilities Index score is below the top model's.",
    "Before 8 Dec 2026 each condition's ensemble forecast is the median of the models' forecasts.",
    "The ensemble forecast of a paired run is the median of its two condition ensembles.",
    "Week-on-week change compares runs exactly seven days apart.",
    "A model summarizes the week's rationales into the weekly summary.",
  ],
  repository: REPOSITORY + "/tree/main/dashboards/rsi",
};
