// window.__AXES__ (see ../airo.ts).
import * as s from "../../schema.ts";

// No published page or fixture carries an axes run (the panel is off the page
// and `questions`, `models` and each axis's forecast are empty everywhere), so
// the shapes below are read from the builder, redlines/views/axes.py
// (_cells, _forecast), not from data. Check them against the first real run.

/** A question as the rail lists it (axes.py: `_cells`, every key but byHorizon). */
const question = {
  id: s.string,
  name: s.optional(s.nullable(s.string)),
  short: s.string,
  heading: s.nullable(s.string),
  group: s.nullable(s.string),
  groupKey: s.nullable(s.string),
  severity: s.nullable(s.string),
  railLabel: s.nullable(s.string),
  color: s.nullable(s.string),
  valueKind: s.string,
  horizons: s.array(s.string),
};

/** One question at one horizon on one axis: per level, each model's value. */
const cell = s.object({
  valueKind: s.string,
  baselineMedian: s.nullable(s.number),
  humans: s.array(s.object({
    panel: s.string,
    group: s.string,
    date: s.nullable(s.string),
    p: s.nullable(s.number),
  })),
  baselines: s.array(s.object({
    label: s.string,
    color: s.nullable(s.string),
    p: s.nullable(s.number),
    n: s.nullable(s.number),
  })),
  levels: s.array(s.object({
    id: s.string,
    median: s.nullable(s.number),
    nModels: s.nullable(s.number),
    models: s.array(s.object({
      label: s.string,
      color: s.nullable(s.string),
      p: s.nullable(s.number),
      baseline: s.nullable(s.number),
      grounded: s.nullable(s.boolean),
    })),
  })),
});

/** The fields a forecast of the axis quantity may carry: whichever percentiles its elicitation asked for. */
const quantiles = {
  p5: s.optional(s.nullable(s.number)),
  p10: s.optional(s.nullable(s.number)),
  p25: s.optional(s.nullable(s.number)),
  p50: s.optional(s.nullable(s.number)),
  p75: s.optional(s.nullable(s.number)),
  p90: s.optional(s.nullable(s.number)),
  p95: s.optional(s.nullable(s.number)),
};

export const AXES = s.object({
  title: s.string,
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
  generatedAt: s.nullable(s.string),
  day: s.nullable(s.string),
  protocol: s.string,
  instrument: s.object({
    set: s.string,
    log: s.string,
    slug: s.string,
    title: s.string,
  }),
  conditioning: s.object({
    instruction: s.string,
    unconditional_forecast: s.string,
    definitions: s.string,
    horizon: s.string,
  }),
  leap: s.object({
    file: s.string,
    pulled: s.string,
  }),
  horizons: s.array(s.string),
  defaultHorizon: s.string,
  defaultQuestion: s.string,
  defaultAxis: s.string,
  questions: s.array(s.object(question)),
  models: s.array(s.object({
    label: s.string,
    color: s.string,
  })),
  axes: s.array(s.object({
    key: s.string,
    label: s.string,
    short: s.string,
    phrase: s.string,
    heading: s.string,
    kind: s.string,
    scale: s.string,
    fmt: s.string,
    xTitle: s.string,
    unit: s.string,
    targetDate: s.nullable(s.string),
    levels: s.array(s.object({
      id: s.string,
      value: s.number,
      unit: s.string,
      label: s.string,
      from: s.string,
    })),
    reference: s.object({
      kind: s.string,
      wave: s.optional(s.string),
      question: s.optional(s.string),
      fielded: s.optional(s.array(s.string)),
      percentiles: s.array(s.number),
      panels: s.optional(s.object({
        expert: s.object({
          n: s.number,
          p10: s.optional(s.number),
          p50: s.number,
          p90: s.optional(s.number),
          p5: s.optional(s.number),
          p25: s.optional(s.number),
          p75: s.optional(s.number),
          p95: s.optional(s.number),
        }),
        public: s.object({
          n: s.number,
          p10: s.optional(s.number),
          p50: s.number,
          p90: s.optional(s.number),
          p5: s.optional(s.number),
          p25: s.optional(s.number),
          p75: s.optional(s.number),
          p95: s.optional(s.number),
        }),
        superforecaster: s.object({
          n: s.number,
          p10: s.optional(s.number),
          p50: s.number,
          p90: s.optional(s.number),
          p5: s.optional(s.number),
          p25: s.optional(s.number),
          p75: s.optional(s.number),
          p95: s.optional(s.number),
        }),
      })),
      shown: s.string,
      pBefore2100: s.optional(s.object({
        expert: s.number,
        public: s.number,
        superforecaster: s.number,
      })),
      source: s.optional(s.string),
      dataDate: s.optional(s.nullable(s.string)),
      url: s.optional(s.nullable(s.string)),
      at: s.optional(s.string),
      p25: s.optional(s.number),
      p50: s.optional(s.number),
      p75: s.optional(s.number),
      pace: s.optional(s.number),
    }),
    leap: s.nullable(s.object({
      kind: s.string,
      wave: s.string,
      question: s.string,
      dimension: s.string,
      fielded: s.array(s.string),
      url: s.string,
      at: s.string,
      percentiles: s.array(s.number),
      panels: s.object({
        expert: s.object({
          n: s.number,
          p25: s.number,
          p50: s.number,
          p75: s.number,
        }),
        public: s.object({
          n: s.number,
          p25: s.number,
          p50: s.number,
          p75: s.number,
        }),
        superforecaster: s.object({
          n: s.number,
          p25: s.number,
          p50: s.number,
          p75: s.number,
        }),
      }),
      shown: s.string,
      scale: s.string,
    })),
    forecast: s.object({
      key: s.string,
      fields: s.array(s.string),
      percentiles: s.object({
        p10: s.optional(s.number),
        p50: s.number,
        p90: s.optional(s.number),
        p5: s.optional(s.number),
        p25: s.optional(s.number),
        p75: s.optional(s.number),
        p95: s.optional(s.number),
      }),
      models: s.array(s.object({
        label: s.string,
        color: s.nullable(s.string),
        n: s.number,
        ...quantiles,
      })),
      ensemble: s.nullable(s.object(quantiles)),
    }),
    elicit: s.object({
      key: s.string,
      text: s.string,
    }),
    instruction: s.string,
    assumption: s.string,
    source: s.object({
      panel: s.nullable(s.string),
      wave: s.string,
      status: s.string,
      documents: s.array(s.string),
      question_group: s.optional(s.string),
      question_group_id: s.optional(s.string),
      unit: s.optional(s.object({
        name: s.string,
        display: s.string,
        abbreviation: s.nullable(s.string),
        min: s.number,
        max: s.number,
      })),
    }),
    questions: s.array(s.object({
      ...question,
      byHorizon: s.record(cell),
    })),
  })),
  notes: s.object({
    design: s.string,
    levels: s.string,
    conditioning: s.string,
    target: s.string,
    cost: s.string,
  }),
});

export type Axes = s.Infer<typeof AXES>;
