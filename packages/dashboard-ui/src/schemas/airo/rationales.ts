// window.__RATIONALES__ (see ../airo.ts).
import * as s from "../../schema.ts";

export const RATIONALES = s.object({
  calls: s.record(s.object({
    condition: s.nullable(s.string),
    promptVariant: s.nullable(s.string),
    promptLabel: s.string,
    promptInstruction: s.nullable(s.string),
    promptId: s.nullable(s.string),
    forecasts: s.record(s.record(s.number)),
    model: s.string,
    modelId: s.string,
    run: s.string,
    elicitedAt: s.string,
    date: s.string,
    instrument: s.string,
    protocol: s.string,
    rationale: s.string,
    sources: s.array(s.string),
    // Per question id: the explanation a model gave after its forecasts
    // (redlines/export.py's debrief columns). Empty in every sample so far.
    debriefs: s.record(s.object({
      rationale: s.optional(s.nullable(s.string)),
      weakest_link: s.optional(s.nullable(s.string)),
      key_sources: s.optional(s.nullable(s.array(s.union(s.string, s.object({
        url: s.optional(s.nullable(s.string)),
        contribution: s.optional(s.nullable(s.string)),
      }))))),
    })),
  })),
  questions: s.record(s.record(s.array(s.string))),
  prompts: s.record(s.object({
    system: s.string,
    user: s.string,
  })),
  conditionOrder: s.array(s.string),
});

export type Rationales = s.Infer<typeof RATIONALES>;
