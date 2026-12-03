// window.__CAUSAL__ (see ../airo.ts).
import * as s from "../../schema.ts";

export const CAUSAL = s.object({
  source: s.object({
    bench: s.string,
    upstream: s.string,
    file: s.string,
    eci: s.string,
  }),
  design: s.string,
  headline: s.object({
    rho: s.number,
    p: s.number,
    n: s.number,
    baselineRho: s.number,
    baselineP: s.number,
    perRung: s.record(s.object({
      rho: s.number,
      p: s.number,
      n: s.number,
    })),
  }),
  excluded: s.array(s.object({
    id: s.string,
    label: s.string,
    why: s.string,
  })),
  best: s.object({
    label: s.string,
    recovered: s.number,
  }),
  worst: s.object({
    label: s.string,
    recovered: s.number,
  }),
  models: s.array(s.object({
    id: s.string,
    label: s.string,
    eci: s.number,
    inPanel: s.boolean,
    color: s.string,
    recovered: s.number,
    baseline: s.number,
    perRung: s.record(s.object({
      intervention: s.number,
      effect: s.number,
    })),
  })),
});

export type Causal = s.Infer<typeof CAUSAL>;
