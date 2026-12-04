// window.__OBSERVATIONAL__ (see ../airo.ts).
import * as s from "../../schema.ts";

export const OBSERVATIONAL = s.object({
  source: s.object({
    bench: s.string,
    upstream: s.string,
    run: s.array(s.string),
    pairs: s.string,
    eci: s.string,
  }),
  run: s.object({
    due: s.string,
    resolves: s.string,
    responses: s.number,
    models: s.number,
    reps: s.number,
  }),
  pairs: s.object({
    scored: s.number,
    positive: s.number,
    control: s.number,
    probe: s.number,
    total: s.number,
  }),
  noise: s.object({
    ceiling: s.number,
    lo: s.number,
    hi: s.number,
    splitHalf: s.number,
    band: s.number,
  }),
  bar: s.number,
  controlZone: s.number,
  rho: s.number,
  rhoP: s.number,
  nPass: s.number,
  best: s.object({
    label: s.string,
    rho: s.number,
  }),
  excluded: s.array(s.unknown),
  models: s.array(s.object({
    id: s.string,
    label: s.string,
    eci: s.number,
    eciSource: s.string,
    inPanel: s.boolean,
    color: s.string,
    responses: s.number,
    pairsScored: s.number,
    coherence: s.number,
    direction: s.object({
      k: s.number,
      n: s.number,
      p: s.number,
    }),
    controlShift: s.number,
    pass: s.boolean,
    rho: s.number,
    rhoPos: s.number,
    posInBand: s.number,
    sanity: s.object({
      pair: s.string,
      a: s.string,
      b: s.string,
      pba: s.number,
      pbna: s.number,
    }),
    pos: s.array(s.object({
      pair: s.string,
      a: s.string,
      b: s.string,
      measured: s.number,
      implied: s.number,
      hw: s.number,
    })),
    ctrl: s.array(s.object({
      pair: s.string,
      a: s.string,
      b: s.string,
      shift: s.number,
      measured: s.number,
    })),
    probe: s.array(s.object({
      pair: s.string,
      a: s.string,
      b: s.string,
      delta: s.number,
    })),
  })),
});

export type Observational = s.Infer<typeof OBSERVATIONAL>;
