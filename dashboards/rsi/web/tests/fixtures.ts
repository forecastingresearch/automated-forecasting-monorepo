// The page's data as the Python build makes it (packages/dashboard-ui/tests/blob_fixtures.py).
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { survey } from "@fri/dashboard-ui/schemas";

export type FixtureName = "SURVEY.empty" | "SURVEY.synthetic" | "SURVEY.history";

export function fixture(name: FixtureName): survey.Survey {
  const path = resolve(import.meta.dirname, "../../../../packages/dashboard-ui/fixtures", `${name}.json`);
  return survey.SURVEY.parse(JSON.parse(readFileSync(path, "utf8")), "SURVEY");
}
