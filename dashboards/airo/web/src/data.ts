// The page's data: the thirteen blobs `redlines assemble` splices into it,
// read once through @fri/dashboard-ui's loadBlob (main.tsx) and handed to
// every panel through context. A panel never reads window.__NAME__.
import type { airo } from "@fri/dashboard-ui/schemas";
import { createContext, useContext } from "react";
import { type ObservationalDisplay, observationalDisplayData } from "./observational-extension.ts";

/** Each blob as published, or null when the page does not carry it. */
export type Blobs = {
  GRAPH4: airo.Graph4 | null;
  TIMELINE: airo.Timeline | null;
  GRAPH1: airo.Graph1 | null;
  GRAPH2: airo.Graph2 | null;
  DATABANK: airo.Databank | null;
  GRAPH3: airo.Graph3 | null;
  CONDITIONAL: airo.Conditional | null;
  CAPABILITY: airo.Capability | null;
  AXES: airo.Axes | null;
  OBSERVATIONAL: airo.Observational | null;
  CAUSAL: airo.Causal | null;
  METHOD: airo.Method | null;
  RATIONALES: airo.Rationales | null;
};

export const NO_BLOBS: Blobs = {
  GRAPH4: null,
  TIMELINE: null,
  GRAPH1: null,
  GRAPH2: null,
  DATABANK: null,
  GRAPH3: null,
  CONDITIONAL: null,
  CAPABILITY: null,
  AXES: null,
  OBSERVATIONAL: null,
  CAUSAL: null,
  METHOD: null,
  RATIONALES: null,
};

/** What the panels read: the blobs under the short names the views use, shape-guarded once. */
export interface AiroData {
  /** TIMELINE: the forecast series over time. */
  TL: airo.Timeline | null;
  /** GRAPH1: the latest reading per question. */
  G1: airo.Graph1 | null;
  /** GRAPH2 as published. Definitions (rungs, causes, the ladder's criteria) are read from here … */
  G2_RAW: airo.Graph2 | null;
  /** … and the charts from here: null unless every horizon carries both ladders' curves. */
  G2: airo.Graph2 | null;
  /** GRAPH2's historical severity markers, or null when the blob carries none. */
  HIST: NonNullable<airo.Graph2["historical"]> | null;
  /** The deaths axis shared by the severity charts and the expected-deaths rows. */
  SEVERITY_AXIS: { lo: number; hi: number };
  /** DATABANK as published, and null unless it carries rows. */
  DB_RAW: airo.Databank | null;
  DB: airo.Databank | null;
  /** GRAPH3: null unless every drawn series has its decile points. */
  G3: airo.Graph3 | null;
  G4: airo.Graph4 | null;
  COND: airo.Conditional | null;
  CAP: airo.Capability | null;
  AX: airo.Axes | null;
  /** OBSERVATIONAL with the later-scored models merged in (observational-extension.ts). */
  OBS: ObservationalDisplay | null;
  CAUSAL: airo.Causal | null;
  METHOD: airo.Method | null;
  RATIONALES: airo.Rationales;
}

export function airoData(blobs: Blobs): AiroData {
  const g2 = blobs.GRAPH2;
  // A stale or partial blob draws nothing rather than throwing mid-render.
  const g2Complete =
    !!g2 && Array.isArray(g2.legs) && !!g2.byHorizon && Object.values(g2.byHorizon).every((h) => h.legs && Object.values(h.legs).every((side) => Array.isArray(side.causes)));
  const g3 = blobs.GRAPH3;
  const g3Complete = !!g3 && (["panel", "tools", "sup"] as const).every((key) => g3[key] && Array.isArray(g3[key].pts) && g3[key].pts.length > 0 && g3[key].split);
  const db = blobs.DATABANK;
  return {
    TL: blobs.TIMELINE,
    G1: blobs.GRAPH1,
    G2_RAW: g2,
    G2: g2Complete ? g2 : null,
    HIST: g2Complete && g2.historical && Array.isArray(g2.historical.events) && g2.historical.events.length ? g2.historical : null,
    SEVERITY_AXIS: g2?.severityAxis ?? { lo: 800, hi: 1.4e10 },
    DB_RAW: db,
    DB: db && Array.isArray(db.rows) ? db : null,
    G3: g3Complete ? g3 : null,
    G4: blobs.GRAPH4,
    COND: blobs.CONDITIONAL,
    CAP: blobs.CAPABILITY,
    AX: blobs.AXES,
    OBS: observationalDisplayData(blobs.OBSERVATIONAL),
    CAUSAL: blobs.CAUSAL,
    METHOD: blobs.METHOD,
    RATIONALES: blobs.RATIONALES ?? { calls: {}, questions: {}, prompts: {}, conditionOrder: [] },
  };
}

const Data = createContext<AiroData>(airoData(NO_BLOBS));
export const DataProvider = Data.Provider;
export const useData = (): AiroData => useContext(Data);
