// window.__GRAPH2__ (see ../airo.ts).
import * as s from "../../schema.ts";

export const GRAPH2 = s.object({
  history: s.array(s.object({
    date: s.string,
    instrumentInfo: s.object({
      version: s.string,
      available: s.boolean,
      runDate: s.string,
      countingWindows: s.record(s.array(s.object({
        start: s.string,
        end: s.string,
        timezone: s.string,
        harm_years: s.number,
      }))),
    }),
    byHorizon: s.record(s.object({
      legs: s.object({
        deaths: s.object({
          causes: s.array(s.object({
            key: s.string,
            rungs: s.array(s.object({
              rung: s.string,
              value: s.number,
              median: s.number,
            })),
          })),
        }),
        damages: s.object({
          causes: s.array(s.object({
            key: s.string,
            rungs: s.array(s.object({
              rung: s.string,
              value: s.number,
              median: s.number,
            })),
          })),
        }),
      }),
    })),
  })),
  horizons: s.array(s.string),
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
  causeDefs: s.array(s.object({
    key: s.string,
    label: s.string,
    color: s.string,
    definition: s.string,
    container: s.boolean,
  })),
  audit: s.object({
    byConstraint: s.record(s.object({
      bad: s.number,
      n: s.number,
      rate: s.number,
      examples: s.array(s.string),
    })),
    bad: s.number,
    n: s.number,
    rate: s.nullable(s.number),
    rows: s.array(s.object({
      key: s.string,
      title: s.string,
      constraints: s.array(s.string),
      bad: s.number,
      n: s.number,
      rate: s.nullable(s.number),
      examples: s.array(s.string),
    })),
  }),
  horizonLabels: s.record(s.string),
  models: s.array(s.object({
    label: s.string,
    color: s.string,
  })),
  legs: s.array(s.object({
    key: s.string,
    label: s.string,
    unit: s.string,
    axis: s.object({
      lo: s.number,
      hi: s.number,
    }),
    rungs: s.array(s.object({
      rung: s.string,
      value: s.number,
      label: s.string,
      short: s.string,
    })),
  })),
  rungs: s.array(s.object({
    rung: s.string,
    deaths: s.number,
    damages: s.nullable(s.number),
    label: s.string,
  })),
  byHorizon: s.record(s.object({
    legs: s.object({
      deaths: s.object({
        causes: s.array(s.object({
          key: s.string,
          label: s.string,
          color: s.string,
          container: s.boolean,
          rungs: s.array(s.object({
            rung: s.string,
            value: s.number,
            label: s.string,
            short: s.string,
            qid: s.string,
            per_model: s.record(s.number),
            median: s.number,
            ci: s.nullable(s.array(s.number)),
          })),
        })),
        violations: s.array(s.object({
          model: s.string,
          cause: s.string,
          leg: s.string,
          horizon: s.string,
          broader: s.string,
          narrower: s.string,
          broaderLabel: s.string,
          narrowerLabel: s.string,
          p_broader: s.number,
          p_narrower: s.number,
        })),
        pairsChecked: s.number,
      }),
      damages: s.object({
        causes: s.array(s.object({
          key: s.string,
          label: s.string,
          color: s.string,
          container: s.boolean,
          rungs: s.array(s.object({
            rung: s.string,
            value: s.number,
            label: s.string,
            short: s.string,
            qid: s.string,
            per_model: s.record(s.number),
            median: s.number,
            ci: s.nullable(s.array(s.number)),
          })),
        })),
        violations: s.array(s.object({
          model: s.string,
          cause: s.string,
          leg: s.string,
          horizon: s.string,
          broader: s.string,
          narrower: s.string,
          broaderLabel: s.string,
          narrowerLabel: s.string,
          p_broader: s.number,
          p_narrower: s.number,
        })),
        pairsChecked: s.number,
      }),
    }),
    declines: s.record(s.number),
  })),
  container: s.string,
  notes: s.object({
    severity_axis: s.string,
    legs: s.string,
    cyber: s.string,
    container: s.string,
    rolling: s.string,
  }),
  ladder: s.object({
    criteria: s.string,
    details: s.object({
      perfect_knowledge: s.string,
      severity: s.string,
      dates: s.string,
    }),
  }),
  severityAxis: s.object({
    lo: s.number,
    hi: s.number,
  }),
  historical: s.object({
    caveat: s.string,
    events: s.array(s.object({
      id: s.string,
      kind: s.string,
      label: s.string,
      short: s.string,
      span: s.string,
      basis: s.string,
      deaths: s.nullable(s.object({
        low: s.number,
        central: s.number,
        high: s.number,
      })),
      damagesUsd: s.nullable(s.object({
        low: s.number,
        central: s.number,
        high: s.number,
      })),
      source: s.string,
      sourceTitle: s.string,
      url: s.string,
      note: s.string,
    })),
  }),
  coherence: s.object({
    enforced: s.boolean,
    note: s.string,
  }),
});

export type Graph2 = s.Infer<typeof GRAPH2>;
