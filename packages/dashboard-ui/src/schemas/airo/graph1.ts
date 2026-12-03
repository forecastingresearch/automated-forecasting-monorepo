// window.__GRAPH1__ (see ../airo.ts).
import * as s from "../../schema.ts";

export const GRAPH1 = s.object({
  runs: s.array(s.string),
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
  latest: s.nullable(s.string),
  grounding: s.string,
  models: s.array(s.object({
    label: s.string,
    color: s.string,
  })),
  categories: s.array(s.object({
    key: s.string,
    label: s.string,
    color: s.string,
    group: s.string,
  })),
  humanCoverage: s.object({
    with: s.array(s.string),
    without: s.array(s.string),
    unplotted: s.record(s.record(s.array(s.string))),
    wanted: s.record(s.record(s.array(s.string))),
    have: s.record(s.record(s.array(s.string))),
    panels: s.record(s.string),
    plotted: s.boolean,
    note: s.string,
  }),
  questions: s.array(s.object({
    id: s.string,
    short: s.string,
    category: s.string,
    railLabel: s.string,
    color: s.nullable(s.string),
    severity: s.nullable(s.string),
    severityShort: s.nullable(s.string),
    valueKind: s.string,
    text: s.string,
    criteria: s.string,
    details: s.nullable(s.record(s.string)),
    horizons: s.array(s.string),
    horizonLabels: s.record(s.string),
    resolvesOn: s.record(s.string),
    series: s.array(s.object({
      label: s.string,
      color: s.string,
      ps: s.record(s.number),
      draws: s.record(s.array(s.number)),
      ci: s.record(s.array(s.number)),
      ciOr: s.optional(s.record(s.nullable(s.array(s.number)))),
      ciRatio: s.optional(s.record(s.array(s.number))),
      topShare: s.optional(s.number),
      repaired: s.optional(s.number),
    })),
    declined: s.array(s.string),
    median: s.record(s.number),
    ci: s.record(s.array(s.number)),
    replicates: s.number,
    human: s.array(s.object({
      panel: s.string,
      group: s.string,
      date: s.string,
      color: s.string,
      ps: s.record(s.number),
    })),
  })),
  rungs: s.array(s.object({
    short: s.string,
    label: s.string,
    deaths: s.number,
  })),
});

export type Graph1 = s.Infer<typeof GRAPH1>;
