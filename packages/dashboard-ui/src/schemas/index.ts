// Every blob a dashboard page reads, by its window.__NAME__ name.
import type { Schema } from "../schema.ts";
import { AIRO } from "./airo.ts";
import { EEAI } from "./eeai.ts";
import { SURVEY } from "./survey.ts";

export * as airo from "./airo.ts";
export * as eeai from "./eeai.ts";
export { RefusalWarning } from "./refusal.ts";
export * as survey from "./survey.ts";

export const BLOBS: Record<string, Schema<unknown>> = { SURVEY, EEAI, ...AIRO };

/** Which dashboard's page carries which blobs (packages/ops/dashboard_projects.py). */
export const DASHBOARDS: Record<string, string[]> = {
  rsi: ["SURVEY"],
  eeai: ["EEAI"],
  airo: Object.keys(AIRO),
};
