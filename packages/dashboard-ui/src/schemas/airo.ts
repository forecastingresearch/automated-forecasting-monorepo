// AIRO's page data: one schema per window.__NAME__ (dashboards/airo/redlines/views/).
//
// Derived (December 2026) from what the Python builders emit, in three
// states: the tracked dashboards/airo/index.html (no run under the current
// instrument yet), the builders over a complete run (fixtures/*.current.json,
// tests/blob_fixtures.py), and the page as published on 2026-11-30. A field
// is `unknown` only where none of the three carries a value for it.
// Maintained by hand from here. The Python contract test
// (tests/test_blob_contracts.py) checks the builders against the JSON Schema
// printed from this file, so a builder change that breaks it fails CI.
// One file per blob under ./airo/, each exporting its schema and its type.
import { GRAPH4 } from "./airo/graph4.ts";
import { TIMELINE } from "./airo/timeline.ts";
import { GRAPH1 } from "./airo/graph1.ts";
import { GRAPH2 } from "./airo/graph2.ts";
import { DATABANK } from "./airo/databank.ts";
import { GRAPH3 } from "./airo/graph3.ts";
import { CONDITIONAL } from "./airo/conditional.ts";
import { CAPABILITY } from "./airo/capability.ts";
import { AXES } from "./airo/axes.ts";
import { OBSERVATIONAL } from "./airo/observational.ts";
import { CAUSAL } from "./airo/causal.ts";
import { METHOD } from "./airo/method.ts";
import { RATIONALES } from "./airo/rationales.ts";

export { GRAPH4, type Graph4 } from "./airo/graph4.ts";
export { TIMELINE, type Timeline } from "./airo/timeline.ts";
export { GRAPH1, type Graph1 } from "./airo/graph1.ts";
export { GRAPH2, type Graph2 } from "./airo/graph2.ts";
export { DATABANK, type Databank } from "./airo/databank.ts";
export { GRAPH3, type Graph3 } from "./airo/graph3.ts";
export { CONDITIONAL, type Conditional } from "./airo/conditional.ts";
export { CAPABILITY, type Capability } from "./airo/capability.ts";
export { AXES, type Axes } from "./airo/axes.ts";
export { OBSERVATIONAL, type Observational } from "./airo/observational.ts";
export { CAUSAL, type Causal } from "./airo/causal.ts";
export { METHOD, type Method } from "./airo/method.ts";
export { RATIONALES, type Rationales } from "./airo/rationales.ts";

/** The blobs in the order the page manifest lists them (dashboards/airo/web/demo/manifest.json). */
export const AIRO = { GRAPH4, TIMELINE, GRAPH1, GRAPH2, DATABANK, GRAPH3, CONDITIONAL, CAPABILITY, AXES, OBSERVATIONAL, CAUSAL, METHOD, RATIONALES };
