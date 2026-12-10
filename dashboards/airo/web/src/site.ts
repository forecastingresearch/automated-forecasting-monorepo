// AIRO's text and links for the dashboard shell. Each statement names where
// the repository says it; paths are under dashboards/airo/.
import { formatDate, type Site } from "@fri/dashboard-ui/shell";

export const PAPER = "https://forecastingresearch.org/pdf/airo-working-paper.pdf";
const REPOSITORY = "https://github.com/forecastingresearch/automated-forecasting-monorepo";

/** The forecast featured at the top of Overview: a TIMELINE question id. */
export const FEATURED = "extinction:ai";
/** The question and the horizon a view opens on; the address leaves them out. */
export const DEFAULT_QUESTION = "catastrophe:ai";
export const DEFAULT_HORIZON = "2030";

export const SITE: Site = {
  id: "airo",
  // TIMELINE: six horizons per question (6mo, 12mo, 2028, 2030, 2050, 2100).
  description: "The probability of an AI-related catastrophe at six horizons, forecast by frontier AI models.",
  // experiments/airo.toml: cadence = ["tue", "fri"]. The longest gap is Friday to Tuesday.
  cadence: "Runs Tuesdays and Fridays",
  cadenceDays: 4,
  views: [
    { id: "overview", label: "Overview" },
    { id: "capability", label: "Capability" },
    { id: "policy", label: "Policy levers" },
  ],
  reports: [{ label: "Whitepaper", href: PAPER }],
  // The published file is redlines-data.zip; the page saves it as airo-data.zip, as before.
  download: { name: "airo-data.zip", href: "redlines-data.zip" },
  // redlines/export.py: BUNDLE_README, COLUMNS, DEBRIEF_COLUMNS, _bundle_members. code/run_unified.py: call_id.
  // experiments/airo.toml: no debrief since 2026-10-19.
  files: [
    { name: "README.md", has: "what each file and folder holds, every column, the runs the dashboard skips, and the build time." },
    {
      name: "forecasts.csv",
      // redlines/views/timeline.py public_timeline_rows; experiments/airo.toml `pooled`; code/run_unified.py: call_id ends in the prompt's id, and the published series is the experiment "airo".
      has: 'one row per call, question, horizon and scenario, with the probability. It holds every call, pilots and replaced runs included. The dashboard uses rows with panel_set filled, experiment empty or "airo", and one of the five prompts. The prompt is the last part of call_id: independent, recent, critical or two-step. A Baseline call has none. scenario is empty for an unconditional forecast.',
    },
    { name: "rationales.csv", has: "one row per call: the rationale the model wrote for that call, and the sources it named." },
    {
      name: "debriefs.csv",
      has: "one row per call and question, for calls from 16 Sep 2026 until the debrief left the instrument on 19 Oct 2026. It holds what the model said drove its numbers, the sources that mattered most and the assumption it is least sure of. The model was asked after its forecasts were accepted.",
    },
    { name: "raw/", has: "the run logs as JSON lines, with every search and page read under evidence." },
    { name: "questions/", has: "the question sets, each archived instrument version and the dated source definitions." },
    { name: "scenarios/", has: "the policy and capability scenario sets, and the Epoch Capabilities Index snapshots the models were chosen from." },
  ],
  join: "rationales.csv joins forecasts.csv on call_id. debriefs.csv joins on call_id and question_id. question_id matches the id field in questions/autoarc_ladder.json and questions/autoarc_crosscutting.json.",
  about: [
    // Faq.tsx, "What is AIRO?"; TIMELINE horizons.
    "AIRO tracks the probability of catastrophic events, as forecast by an ensemble of frontier AI models. It covers six horizons, from six months to 2100.",
    // experiments/airo.toml, "THE SPLIT SCHEDULE"; README.md, "What each run asks".
    "Every Tuesday and Friday the models forecast an AI catastrophe under five prompts. The same runs ask the severity ladders under the Baseline prompt. Every fourth week the Baseline prompt asks the whole survey instead: every question, and the policy and capability scenarios. Each figure names the date it was last updated.",
    // Faq.tsx, "Can AI really forecast catastrophic risks?" and "How do you elicit the forecasts?".
    "No one has yet established the accuracy of automated forecasts of catastrophic risks. Passing the coherence check does not establish forecasting accuracy.",
  ],
  method: method(null),
  // The address and the credit of the page's footer before the shell.
  contact: "airo@forecastingresearch.org",
  credit: "Developed with external researchers. Funded by a grant from Coefficient Giving.",
  // LICENSE-DATA: CC BY 4.0, with the third-party material it excludes.
  licence: { label: "CC BY 4.0", href: REPOSITORY + "/blob/main/dashboards/airo/LICENSE-DATA" },
  repository: REPOSITORY + "/tree/main/dashboards/airo",
};

/**
 * The Method list. `ruleB` is the date of the first run under Rule B
 * (timeline.ts tlRuleBStart), or null while the data has none: the list says
 * what the published runs did, and names the second rule once a run used it.
 */
function method(ruleB: string | null): string[] {
  const since = ruleB && formatDate(ruleB);
  return [
    // README.md, "The model panel is the top four runnable models by ECI"; Faq.tsx, "Which models are in the ensemble?".
    since
      ? `Each run asks the top four models on the Epoch Capabilities Index that can be run. Before ${since} that was at most one model per model family. From ${since} it is at most one per developer lab.`
      : "Each run asks the top four models on the Epoch Capabilities Index that can be run, at most one per model family.",
    // Faq.tsx, "How do you elicit the forecasts?"; README.md, "Since 2026-12 the published conditions carry a URL guard".
    "A model answers all the questions of a prompt in one session, with web search and page-reading tools. Since December 2026 the search tools drop the pages that publish answers to these questions, and refuse to read them. Those pages are LEAP's results and AIRO's forecasts.",
    // experiments/airo.toml, `pooled` ("a model's published number is the mean of its five calls on one day"); timeline.ts TL_CONDITIONS and TL_CONDITION_START; README.md, "What each run asks".
    "There are five prompts: Baseline, and Baseline with one added instruction (Independent, Recent, Critical, Two-step). A model's forecast is the mean of its answers under the prompts it was asked. From 21 Oct 2026 every question was asked under all five. Since December 2026 only the AI catastrophe question is. The other questions use the Baseline prompt alone.",
    // Faq.tsx, "Which models are in the ensemble?".
    since
      ? `Before ${since} the ensemble forecast is the median of the models' forecasts. From ${since} it is a weighted mean. A model's weight halves for every 5 index points it is below the top model.`
      : "The ensemble forecast is the median of the models' forecasts.",
    // Conditional.tsx COND_MEASURE; CONDITIONAL.method.ensemble; Faq.tsx, "Which models are in the ensemble?".
    "A policy or capability forecast is shown as a multiple of the same model's unconditional forecast. The ensemble forecast is the median of the models' multiples." +
      (since ? ` From ${since} it is their weighted geometric mean.` : ""),
    // TIMELINE loss questions' text; CONDITIONAL.method.loss.
    "Expected deaths is a lower bound computed from the deaths ladder: each band is valued at its lower threshold. Small probabilities at extreme thresholds can dominate it.",
    // Timeline.tsx, the methodology lines: the second is drawn once a run under Rule B exists.
    "The timeline chart marks a methodology update with a red line: the five prompts from 21 Oct 2026" + (since ? `, and the model choice and ensemble rule from ${since}.` : "."),
  ];
}

/** AIRO's text for the data on the page: the Method list follows the runs (see `method`). */
export const siteFor = (ruleB: string | null): Site => (ruleB ? { ...SITE, method: method(ruleB) } : SITE);
