// window.__DATABANK__ (see ../airo.ts).
import * as s from "../../schema.ts";

export const DATABANK = s.object({
  rows: s.array(s.object({
    kind: s.string,
    question: s.string,
    category: s.string,
    severity: s.nullable(s.string),
    horizon: s.string,
    median: s.number,
    n_models: s.number,
    byHorizon: s.record(s.object({
      median: s.number,
      n: s.number,
      models: s.record(s.number),
    })),
    declined: s.array(s.string),
    status: s.string,
    resolves: s.nullable(s.string),
    super: s.nullable(s.number),
    superSource: s.nullable(s.string),
    source: s.string,
    // Only when the table holds more than one run date (the split schedule).
    asOf: s.optional(s.string),
    // Canary rows only (deferred to v2; the build passes include_canaries=False).
    parent: s.optional(s.string),
    criteria: s.optional(s.nullable(s.string)),
    res_source: s.optional(s.nullable(s.string)),
    coupling: s.optional(s.nullable(s.number)),
    coupling_to: s.optional(s.nullable(s.string)),
  })),
  instrumentInfo: s.object({
    version: s.string,
    available: s.boolean,
    runDate: s.nullable(s.string),
    countingWindows: s.record(s.array(s.object({
      start: s.string,
      end: s.string,
      timezone: s.string,
      harm_years: s.number,
    }))),
  }),
  horizons: s.array(s.object({
    key: s.string,
    label: s.string,
  })),
  counts: s.object({
    bottomLine: s.number,
    canary: s.number,
  }),
});

export type Databank = s.Infer<typeof DATABANK>;
