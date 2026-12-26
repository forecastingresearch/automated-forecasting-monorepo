// window.__SURVEY__: the RSI survey page's data, built by
// dashboards/rsi/rsi_dashboard/__main__.py from the instrument and
// results.load_runs. Published data outlives the frontend that first drew it,
// so keys that older publications lack are optional here.
import * as s from "../schema.ts";
import { RefusalWarning } from "./refusal.ts";

/** One answer: a probability (0-100), or a P10/P50/P90 triple. */
export const Answer = s.object({
  probability: s.optional(s.number),
  p10: s.optional(s.number),
  p50: s.optional(s.number),
  p90: s.optional(s.number),
});

export const Question = s.object({
  id: s.string,
  label: s.string,
  prompt: s.string,
  answer: s.string,
  resolution: s.string,
});

export const Section = s.object({
  id: s.string,
  title: s.string,
  intro: s.string,
  questions: s.array(Question),
});

export const Model = s.object({
  id: s.string,
  label: s.string,
  answers: s.record(Answer),
  /** Section id -> the model's rationale for that section. */
  rationales: s.optional(s.record(s.string)),
  /**
   * The October 2026 delivery only: question id -> prompt name -> the
   * rationale the model gave under that prompt (five prompts per question).
   */
  question_rationales: s.optional(s.record(s.record(s.string))),
});

export const SummaryItem = s.object({
  title: s.string,
  summary: s.string,
  questions: s.optional(s.array(s.string)),
});

export const WeeklySummary = s.object({
  date: s.nullable(s.string),
  prior_date: s.optional(s.nullable(s.string)),
  model: s.string,
  model_label: s.string,
  headline: s.string,
  overview: s.string,
  developments: s.array(SummaryItem),
});

/** One web-access condition of one run; arms sharing an id are one paired run. */
export const Arm = s.object({
  id: s.string,
  /** A key of `conditions`. Absent on the earliest publications ("legacy"). */
  web_access: s.optional(s.string),
  /** ISO date; null only for the synthetic preview. */
  date: s.nullable(s.string),
  answers: s.record(Answer),
  models: s.array(Model),
  /** Set on a historical ensemble made another way; shown beside its numbers. */
  method: s.optional(s.string),
  /** Refusal warnings for models that refused prompts in this run. */
  refusal_warnings: s.optional(s.array(RefusalWarning)),
  /** Optional LLM synthesis of key developments from the panel's weekly rationales. */
  weekly_summary: s.optional(WeeklySummary),
});

export const SURVEY = s.object({
  instructions: s.optional(s.string),
  sections: s.array(Section),
  conditions: s.optional(s.record(s.string)),
  runs: s.array(Arm),
  synthetic: s.boolean,
});

export type Answer = s.Infer<typeof Answer>;
export type Question = s.Infer<typeof Question>;
export type Section = s.Infer<typeof Section>;
export type Model = s.Infer<typeof Model>;
export type SummaryItem = s.Infer<typeof SummaryItem>;
export type WeeklySummary = s.Infer<typeof WeeklySummary>;
export type Arm = s.Infer<typeof Arm>;
export type Survey = s.Infer<typeof SURVEY>;
