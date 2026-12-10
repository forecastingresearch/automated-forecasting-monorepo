// The page's data as the Python build makes it (packages/dashboard-ui/tests/blob_fixtures.py).
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { eeai } from "@fri/dashboard-ui/schemas";

export type FixtureName = "EEAI.empty" | "EEAI.synthetic";

export function fixture(name: FixtureName): eeai.Eeai {
  const path = resolve(import.meta.dirname, "../../../../packages/dashboard-ui/fixtures", `${name}.json`);
  return eeai.EEAI.parse(JSON.parse(readFileSync(path, "utf8")), "EEAI");
}

/**
 * The blob with each ensemble value of its runs from `first` on moved off the
 * median, as a weighted mean of unequal weights is.
 */
export function weightedFrom(blob: eeai.Eeai, first: number): eeai.Eeai {
  const runs = new Set(blob.runs.slice(first).map((run) => run.run_id));
  const copy = structuredClone(blob);
  for (const q of copy.questions)
    for (const run of q.series)
      if (runs.has(run.run_id)) for (const scenarios of Object.values(run.ensemble)) for (const cell of Object.values(scenarios)) cell.p50 += 0.01;
  return copy;
}
