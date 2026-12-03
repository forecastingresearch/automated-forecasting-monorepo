// window.__GRAPH4__ (see ../airo.ts).
import * as s from "../../schema.ts";

export const GRAPH4 = s.object({
  preliminary: s.boolean,
  world: s.string,
  rho: s.number,
  bandLabel: s.string,
  corpusLabel: s.string,
  base: s.number,
  domainMax: s.number,
  nModels: s.number,
  nQuestions: s.number,
  models: s.array(s.object({
    key: s.string,
    label: s.string,
    eci: s.number,
    color: s.string,
    n: s.number,
    brier: s.number,
    bss: s.number,
    meanPred: s.number,
    meanObs: s.number,
    sims: s.string,
    pts: s.array(s.object({
      pred: s.number,
      obs: s.number,
      n: s.number,
    })),
    architecture: s.string,
    excluded: s.boolean,
    inPanel: s.boolean,
  })),
  scatter: s.array(s.object({
    eci: s.number,
    bss: s.number,
    label: s.string,
    color: s.string,
    meanPred: s.number,
    meanObs: s.number,
    bssCiv: s.number,
    bssStar: s.nullable(s.number),
    architecture: s.string,
    excluded: s.boolean,
    inPanel: s.boolean,
  })),
  // The panel ensemble (redlines/views/graph4.py): null in every published
  // page so far, because the benches' inputs are not on the build machine;
  // typed from the builder for the fields the scatter reads.
  ensemble: s.nullable(s.object({
    label: s.string,
    eci: s.number,
    bss: s.nullable(s.number),
    bssCiv: s.optional(s.nullable(s.number)),
    bssStar: s.optional(s.nullable(s.number)),
    members: s.array(s.string),
    absent: s.optional(s.array(s.string)),
  })),
  rhoClean: s.number,
  nModelsClean: s.number,
  excludedArchitectures: s.array(s.string),
});

export type Graph4 = s.Infer<typeof GRAPH4>;
