// The page's data as the Python builders make it, in two states:
//   "tracked"  the thirteen blobs of the tracked dashboards/airo/index.html
//              (no run under the current instrument yet);
//   "current"  the same with the blobs a complete run changes
//              (packages/dashboard-ui/fixtures/NAME.current.json, made by
//              packages/dashboard-ui/tests/blob_fixtures.py).
import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";
import type { Schema } from "@fri/dashboard-ui";
import { airo } from "@fri/dashboard-ui/schemas";
import { type AiroData, airoData, type Blobs } from "../src/data.ts";

export type State = "tracked" | "current";
const root = resolve(import.meta.dirname, "../../../..");

export function pageBlobs(html: string): Map<string, unknown> {
  const blobs = new Map<string, unknown>();
  for (const match of html.matchAll(/<!--([A-Z][A-Z0-9_]*)_DATA-->\s*<script>\s*window\.__\1__\s*=\s*(.*?)\s*;\s*<\/script>\s*<!--\/\1_DATA-->/gs)) {
    blobs.set(match[1]!, JSON.parse(match[2]!));
  }
  return blobs;
}

const tracked = pageBlobs(readFileSync(resolve(root, "dashboards/airo/index.html"), "utf8"));

/** Every blob, parsed strictly against its schema. */
export function blobs(state: State): Blobs {
  const out: Record<string, unknown> = {};
  for (const name of Object.keys(airo.AIRO) as (keyof Blobs)[]) {
    const file = resolve(root, "packages/dashboard-ui/fixtures", `${name}.${state}.json`);
    const value = existsSync(file) ? JSON.parse(readFileSync(file, "utf8")) : tracked.get(name);
    out[name] = (airo.AIRO[name] as Schema<unknown>).parse(value, name);
  }
  return out as Blobs;
}

export const data = (state: State): AiroData => airoData(blobs(state));
