// window.__TIMELINE__ (see ../airo.ts).
import * as s from "../../schema.ts";
import { RefusalWarning } from "../refusal.ts";

export const TIMELINE = s.object({
  snapshots: s.array(s.object({
    date: s.string,
    instrumentVersion: s.string,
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
    label: s.string,
    runs: s.array(s.string),
    n: s.number,
    calls: s.number,
    draws: s.number,
    protocols: s.array(s.string),
    panel: s.array(s.string),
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
  /** Refusal warnings for models that refused prompts in the newest date. */
  refusal_warnings: s.optional(s.array(RefusalWarning)),
  latest: s.string,
  grounding: s.string,
  models: s.array(s.object({
    label: s.string,
    color: s.string,
    legacy: s.boolean,
  })),
  categories: s.array(s.object({
    key: s.string,
    label: s.string,
    color: s.string,
    group: s.string,
  })),
  replicates: s.number,
  noise: s.nullable(s.object({
    date: s.string,
    label: s.string,
    draws: s.number,
    cells: s.number,
    median: s.number,
    p90: s.number,
    max: s.number,
  })),
  provenance: s.object({
    author: s.string,
    received: s.string,
    source_workbook: s.string,
    source_definitions: s.string,
    sheet: s.string,
    generated_by: s.string,
    status: s.string,
  }),
  questions: s.array(s.object({
    id: s.string,
    short: s.string,
    category: s.string,
    railLabel: s.string,
    text: s.string,
    severity: s.nullable(s.string),
    criteria: s.string,
    details: s.nullable(s.record(s.string)),
    value_kind: s.string,
    horizons: s.array(s.string),
    series: s.array(s.object({
      label: s.string,
      color: s.string,
      ps: s.record(s.array(s.nullable(s.number))),
      lo: s.record(s.array(s.nullable(s.number))),
      hi: s.record(s.array(s.nullable(s.number))),
      draws: s.record(s.array(s.nullable(s.array(s.number)))),
      legacy: s.boolean,
    })),
    median: s.record(s.array(s.nullable(s.number))),
    rerun: s.record(s.array(s.nullable(s.unknown))),
    // Per date, the models that returned no forecast for this question.
    declined: s.record(s.array(s.string)),
    color: s.optional(s.string),
    severityShort: s.optional(s.nullable(s.unknown)),
    valueKind: s.optional(s.string),
    variants: s.optional(s.record(s.record(s.array(s.nullable(s.number))))),
    variantModels: s.optional(s.record(s.record(s.array(s.nullable(s.record(s.number)))))),
  })),
  rungs: s.array(s.object({
    short: s.string,
    label: s.string,
    deaths: s.number,
  })),
  severityAxis: s.object({
    lo: s.number,
    hi: s.number,
  }),
  marks: s.array(s.object({
    label: s.string,
    v: s.number,
  })),
  variants: s.optional(s.array(s.object({
    id: s.string,
    text: s.nullable(s.string),
  }))),
});

export type Timeline = s.Infer<typeof TIMELINE>;
