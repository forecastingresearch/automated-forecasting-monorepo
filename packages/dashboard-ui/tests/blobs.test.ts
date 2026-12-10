// The schemas against real builder output: the tracked fixtures (made by
// tests/blob_fixtures.py from the RSI, EEAI and AIRO builds) and the thirteen
// blobs in AIRO's tracked page. The Python contract test checks the same schemas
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

  it("has a fixture for RSI's and EEAI's pages in each of their states, and for each AIRO blob a run changes", () => {
    const live = ["CAPABILITY", "CONDITIONAL", "DATABANK", "GRAPH1", "GRAPH2", "METHOD", "RATIONALES", "TIMELINE"];
    expect(fixtures.sort()).toEqual(
      [...live.map((name) => `${name}.current.json`), "EEAI.empty.json", "EEAI.synthetic.json", "SURVEY.empty.json", "SURVEY.history.json", "SURVEY.synthetic.json"].sort(),
    );
    // A complete run: every model and question the empty tracked page lacks.
    expect(read("TIMELINE.current.json").snapshots).toHaveLength(1);
    expect(read("GRAPH1.current.json").models).toHaveLength(4);
    expect(read("DATABANK.current.json").rows.length).toBeGreaterThan(50);
    expect(read("CONDITIONAL.current.json").questions.length).toBeGreaterThan(0);
    expect(Object.keys(read("RATIONALES.current.json").calls)).toHaveLength(4);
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
    const timeline = read("TIMELINE.current.json");
    timeline.questions[0].series[0].ps["2030"] = ["1.5"];
    expect(() => BLOBS.TIMELINE!.parse(timeline, "TIMELINE")).toThrow('TIMELINE.questions[0].series[0].ps.2030[0]: expected number, got "1.5"');
    const graph2 = read("GRAPH2.current.json");
    delete graph2.byHorizon["2030"].legs.deaths.causes[0].rungs;
    expect(() => BLOBS.GRAPH2!.parse(graph2, "GRAPH2")).toThrow("GRAPH2.byHorizon.2030.legs.deaths.causes[0].rungs: expected a value, got undefined");
  });

  it("accepts an RSI blob published before `conditions` and `web_access` existed", () => {
    const survey = read("SURVEY.history.json");
    delete survey.conditions;
    delete survey.instructions;
    for (const run of survey.runs) delete run.web_access;
    expect(() => BLOBS.SURVEY!.parse(survey, "SURVEY")).not.toThrow();
  });

  it("reads the October delivery's rationales as question -> prompt -> text, the shape RSI publishes", () => {
    const survey = read("SURVEY.history.json");
    const october = survey.runs[0];
    expect(october.id).toBe("2026-10-29-airo");
    for (const model of october.models) {
      expect(model.rationales).toBeUndefined();
      for (const byPrompt of Object.values<Record<string, string>>(model.question_rationales)) {
        expect(Object.keys(byPrompt).sort()).toEqual(["critical", "independent", "none", "recent", "two-step"]);
      }
    }
    expect(() => BLOBS.SURVEY!.parse(survey, "SURVEY")).not.toThrow();
    // Later runs carry one rationale per section instead, and no per-question ones.
    expect(survey.runs[2].models[0].question_rationales).toBeUndefined();
    expect(typeof survey.runs[2].models[0].rationales["1"]).toBe("string");
  });

  it("rejects per-question rationales in any other shape", () => {
    const drifted = (change: (rationales: Record<string, unknown>) => void) => {
      const survey = read("SURVEY.history.json");
      change(survey.runs[0].models[0].question_rationales);
      return () => BLOBS.SURVEY!.parse(survey, "SURVEY");
    };
    const at = "SURVEY.runs[0].models[0].question_rationales";
    expect(drifted((r) => (r["Q1.1"] = ["one", "two"]))).toThrow(`${at}.Q1.1: expected object, got array`);
    expect(drifted((r) => (r["Q1.1"] = "one"))).toThrow(`${at}.Q1.1: expected object, got "one"`);
    expect(drifted((r) => (r["Q1.1"] = { none: ["one"] }))).toThrow(`${at}.Q1.1.none: expected string, got array`);
    expect(drifted((r) => (r["Q1.1"] = { none: null }))).toThrow(`${at}.Q1.1.none: expected string, got null`);
  });

  it.each(Object.keys(BLOBS))("schemas/%s.schema.json is what the schema prints (npm run build)", (name) => {
    const tracked = JSON.parse(readFileSync(here(`../schemas/${name}.schema.json`), "utf8"));
    expect(tracked).toEqual({ $schema: "https://json-schema.org/draft/2020-12/schema", title: `window.__${name}__`, ...BLOBS[name]!.json() });
  });
});
