// EEAI's text and links for the dashboard shell.
import { formatDate, type Site } from "@fri/dashboard-ui/shell";
import { baselineText, HUMAN_DATES, type Model, type Rule } from "./model.ts";

const STUDY = "https://forecastingresearch.org/research/economic-effects-of-ai";
const REPOSITORY = "https://github.com/forecastingresearch/automated-forecasting-monorepo";

export const SITE: Site = {
  id: "eeai",
  description: "Where the US economy is heading by 2030 and 2050, and how that depends on the pace of AI progress, forecast by frontier AI models.",
  // The only scheduled EEAI job refreshes the economic data (packages/ops/jobs.json).
  cadence: "No fixed schedule",
  views: [{ id: "forecasts", label: "Forecasts" }],
  reports: [{ label: "Study", href: STUDY }],
  download: { name: "eeai-data.zip", href: "eeai-data.zip" },
  files: [],
  about: [
    "EEAI asks a panel of frontier AI models FRI's Economic Effects of AI survey. It has 15 questions about the US economy, for 2027, 2028, 2029, 2030 and 2050. The question on AI-assisted work hours ends at 2030. 2030 and 2050 are the survey's dates; FRI added 2027 to 2029.",
    "Each question is asked unconditionally and under three AI progress scenarios: slow, moderate and rapid. Questions and scenario definitions are from the survey.",
    "The AI progress probabilities answer one survey question. A panel of experts picks, at the end of 2030, the scenario that best matches the world then. Each probability is the chance that the panel picks that scenario most often.",
    "Once an outcome is published, the question's Outcomes tab shows each forecast minus the outcome. It does so for the first release and the latest revision. A conditional forecast is scored only for the scenario FRI records as realized.",
  ],
  method: [],
  repository: REPOSITORY + "/tree/main/dashboards/eeai",
};

const ECI = "chosen by the Epoch Capabilities Index";
const WEIGHTED = "the ensemble forecast is a weighted mean of the models' forecasts. A model's weight halves for every 5 points its Epoch Capabilities Index score is below the top model's.";
const MEDIAN = "the ensemble forecast is the median of the models' forecasts.";
const sentence = (text: string) => text[0]!.toUpperCase() + text.slice(1);

/** The panel and the combining rule of the published runs (packages/forecaster panel.py, eeai/build.py). */
function ruleText({ median, change }: Rule): string[] {
  if (median) return [`Each run asks up to four models, one per model family, ${ECI}.`, sentence(MEDIAN)];
  if (!change) return [`Each run asks up to four models, at most one per lab, ${ECI}.`, sentence(WEIGHTED)];
  const date = formatDate(change);
  return [
    `From ${date} each run asks up to four models, at most one per lab, ${ECI}. Earlier runs asked up to four models, one per model family.`,
    `From ${date} ${WEIGHTED}`,
    `Before ${date} ${MEDIAN}`,
  ];
}

/** The site with the method of this publication's runs and the files its download holds (eeai/export.py). */
export function siteFor({ blob, rule }: Model): Site {
  const human = Boolean(blob.human?.length);
  const outcomes = blob.questions.some((q) => q.horizons.some((z) => z.actual));
  const keyed = [human && "human_forecasts.csv", outcomes && "resolutions.json"].filter(Boolean);
  const files = [
    { name: "README.md", has: "what each file holds and its columns" },
    {
      name: "forecasts.csv",
      has: "each model's forecasts, one row per run, model, question, target year, scenario and percentile; the ensemble forecast is not stored (README.md gives its rule; a weighted run's weights are in its run file)",
    },
    { name: "rationales.csv", has: "one rationale per run, model and question" },
    { name: "ai_progress.csv", has: "the scenario probabilities, the indicator weights and the two milestone probabilities" },
    human && {
      name: "human_forecasts.csv",
      has: "the original survey's superforecaster and full-panel aggregates (medians of answers; means for the AI progress probabilities; survey-weighted for superforecasters), with respondent counts",
    },
    { name: "questions.json", has: "the questions, scenarios and resolution rules" },
    { name: "history.csv", has: `the series each chart starts from (${baselineText(blob)})` },
    blob.baseline && { name: "baseline.json", has: "the source and as-of date of history.csv" },
    outcomes && { name: "resolutions.json", has: "the outcomes, with every revision" },
    blob.runs.length > 0 && { name: "runs/", has: "the run files, with each run's panel and every search and page read" },
  ];
  return {
    ...SITE,
    method: [
      ...ruleText(rule),
      "Each model answers the whole survey in one call and can search the web first.",
      "The 80% range combines the models' 10th and 90th percentiles by the same rule. The survey asks for them on five questions, for the unconditional and rapid progress forecasts only.",
      "Each target date shows the latest run that asked about it.",
      `Human forecasts are from the original survey, fielded ${HUMAN_DATES}. Each is a group's median answer, or its mean for the AI progress probabilities, with its number of respondents (n). Superforecaster figures use the survey's weights; the full human panel gives each respondent one vote. The full human panel is the survey's economists, AI experts, superforecasters and general public.`,
    ],
    files: files.filter((file): file is Site["files"][number] => Boolean(file)),
    join:
      "forecasts.csv and rationales.csv join on run_id, model_id and question_id; ai_progress.csv joins on run_id and model_id. question_id is id in questions.json" +
      (keyed.length ? ` and question (with horizon) in ${keyed.join(" and ")}` : "") +
      ". history.csv's series is each question's history field in questions.json.",
  };
}
