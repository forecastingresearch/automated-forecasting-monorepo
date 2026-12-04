// Graph 5's extension: later-scored models merged into the published blob.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { airo } from "@fri/dashboard-ui/schemas";
import { expect, it } from "vitest";
import { observationalDisplayData } from "../src/observational-extension.ts";

function published(): airo.Observational {
  const html = readFileSync(resolve(import.meta.dirname, "../../index.html"), "utf8");
  const match = html.match(/<!--OBSERVATIONAL_DATA-->\s*<script>\s*window\.__OBSERVATIONAL__\s*=\s*(.*?)\s*;\s*<\/script>\s*<!--\/OBSERVATIONAL_DATA-->/s);
  expect(match, "published observational data exists").toBeTruthy();
  return airo.OBSERVATIONAL.parse(JSON.parse(match![1]!), "OBSERVATIONAL");
}

it("preserves published inputs and merges complete panels once", () => {
  const base = published();
  const before = JSON.stringify(base);
  const merged = observationalDisplayData(base)!;
  expect(JSON.stringify(base), "does not mutate the snapshot").toBe(before);
  expect(merged.models).toHaveLength(43);
  expect(merged.nWithinNoise).toBe(9);
  expect(merged.models.filter((m) => m.color === "#0969da")).toHaveLength(9);
  expect(merged.best.id).toBe("openai/gpt-6-astra");
  for (const old of base.models) {
    const displayed = merged.models.find((m) => m.id === old.id)!;
    expect(displayed.rho).toBe(old.rho);
    expect(displayed.eci).toBe(old.eci);
  }
  expect(observationalDisplayData(merged)!.models).toHaveLength(43);
  expect(observationalDisplayData(null)).toBeNull();
});
