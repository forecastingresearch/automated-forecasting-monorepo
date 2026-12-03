// The schemas against real builder output: the tracked fixtures (made by
// tests/blob_fixtures.py from the RSI and EEAI builds) and the thirteen blobs
// in AIRO's tracked page. The Python contract test checks the same schemas
// from the other side, against the builders as they run today.
import { readdirSync, readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { SchemaError } from "../src/schema.ts";
import { BLOBS, DASHBOARDS } from "../src/schemas/index.ts";

const here = (path: string) => new URL(path, import.meta.url);
const fixtures = readdirSync(here("../fixtures/")).filter((file) => file.endsWith(".json"));
const read = (file: string) => JSON.parse(readFileSync(here(`../fixtures/${file}`), "utf8"));

function pageBlobs(html: string): Map<string, unknown> {
  const blobs = new Map<string, unknown>();
  for (const match of html.matchAll(/<!--([A-Z][A-Z0-9_]*)_DATA-->\s*<script>\s*window\.__\1__\s*=\s*(.*?)\s*;\s*<\/script>\s*<!--\/\1_DATA-->/gs)) {
    blobs.set(match[1]!, JSON.parse(match[2]!));
  }
  return blobs;
}

describe("blob schemas", () => {
  it("covers every blob the three dashboards publish", () => {
    expect(Object.keys(BLOBS).sort()).toEqual(Object.values(DASHBOARDS).flat().sort());
    expect(DASHBOARDS.airo).toHaveLength(13);
  });

  it.each(fixtures)("accepts the builder's %s", (file) => {
    const name = file.split(".")[0]!;
    expect(() => BLOBS[name]!.parse(read(file), name)).not.toThrow();
  });

  it("has a fixture for RSI's page in each of its states and for EEAI's", () => {
    expect(fixtures.sort()).toEqual(["EEAI.synthetic.json", "SURVEY.empty.json", "SURVEY.history.json", "SURVEY.synthetic.json"]);
  });

  const airo = pageBlobs(readFileSync(here("../../../dashboards/airo/index.html"), "utf8"));
  const manifest = JSON.parse(readFileSync(here("../../../dashboards/airo/web/demo/manifest.json"), "utf8"));

  it("names AIRO's blobs as its page manifest does", () => {
    expect(DASHBOARDS.airo).toEqual(manifest.blobs);
    expect([...airo.keys()]).toEqual(manifest.blobs);
  });

  it.each(DASHBOARDS.airo!)("accepts AIRO's tracked %s", (name) => {
    expect(() => BLOBS[name]!.parse(airo.get(name), name)).not.toThrow();
  });

  it("rejects a blob whose shape has drifted, naming where", () => {
    const survey = read("SURVEY.history.json");
    survey.runs[2].models[0].answers["Q3.2"].probability = "40";
    expect(() => BLOBS.SURVEY!.parse(survey, "SURVEY")).toThrow('SURVEY.runs[2].models[0].answers.Q3.2.probability: expected number, got "40"');
    const eeai = read("EEAI.synthetic.json");
    delete eeai.questions[0].id;
    expect(() => BLOBS.EEAI!.parse(eeai, "EEAI")).toThrow(SchemaError);
    expect(() => BLOBS.GRAPH3!.parse({ ...(airo.get("GRAPH3") as object), bare: null }, "GRAPH3")).toThrow("GRAPH3.bare: expected object, got null");
  });

  it("accepts an RSI blob published before `conditions` and `web_access` existed", () => {
    const survey = read("SURVEY.history.json");
    delete survey.conditions;
    delete survey.instructions;
    for (const run of survey.runs) delete run.web_access;
    expect(() => BLOBS.SURVEY!.parse(survey, "SURVEY")).not.toThrow();
  });

  it.each(Object.keys(BLOBS))("schemas/%s.schema.json is what the schema prints (npm run build)", (name) => {
    const tracked = JSON.parse(readFileSync(here(`../schemas/${name}.schema.json`), "utf8"));
    expect(tracked).toEqual({ $schema: "https://json-schema.org/draft/2020-12/schema", title: `window.__${name}__`, ...BLOBS[name]!.json() });
  });
});
