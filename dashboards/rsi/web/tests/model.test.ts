import { csvText } from "@fri/dashboard-ui";
import { describe, expect, it } from "vitest";
import {
  buildModel,
  csvRows,
  deltaDirection,
  format,
  formatDelta,
  groupRuns,
  implied,
  interval,
  isSeesLastForecast,
  median,
  METHODOLOGY_CHANGE_DATE,
  methodologyChangeTime,
  modelRange,
  modelsOf,
  priorRunFor,
  questionDelta,
  weekChange,
  weekMovement,
  withInterval,
} from "../src/model.ts";
import { fixture } from "./fixtures.ts";

const history = buildModel(fixture("SURVEY.history"));

describe("the model behind the page", () => {
  it("takes the median of an odd and an even count", () => {
    expect(median([3, 1, 2])).toBe(2);
    expect(median([4, 1, 3, 2])).toBe(2.5);
  });

  it("groups the arms of a paired run and takes the median across them", () => {
    expect(history.runs.map((run) => [run.id, run.date, run.arms.length])).toEqual([
      ["2026-10-29-airo", "2026-10-29", 1],
      ["20261106T093000.000000Z", "2026-11-06", 1],
      ["20261113T093000.000000Z", "2026-11-13", 2],
      ["20261120T093000.000000Z", "2026-11-20", 2],
      ["20261127T093000.000000Z", "2026-11-27", 1],
    ]);
    const paired = history.runs[3]!;
    const [web, blocked] = paired.arms.map((arm) => arm.answers["Q3.2"]!.probability!);
    expect(paired.answers["Q3.2"]).toEqual({ probability: (web! + blocked!) / 2 });
    const quantiles = paired.answers["Q1.1"]!;
    expect(quantiles.p50).toBe((paired.arms[0]!.answers["Q1.1"]!.p50! + paired.arms[1]!.answers["Q1.1"]!.p50!) / 2);
    expect(Object.keys(quantiles)).toEqual(["p10", "p50", "p90"]);
    // Latest single-arm sees-last-forecast run carries its weekly summary.
    expect(history.latest?.arms.map((arm) => arm.web_access)).toEqual(["sees-last-forecast"]);
    expect(history.summaries).toHaveLength(1);
    expect(history.summaries[0]!.summary.prior_date).toBe("2026-11-20");
  });

  it("never pools arms of different runs", () => {
    const runs = groupRuns(fixture("SURVEY.history").runs);
    expect(runs.flatMap((run) => run.arms.map((arm) => arm.id === run.id))).not.toContain(false);
    expect(runs.reduce((count, run) => count + run.arms.length, 0)).toBe(7);
  });

  it("finds the run exactly a week before the latest", () => {
    expect(history.weekAgo?.date).toBe("2026-11-20");
    expect(buildModel(fixture("SURVEY.synthetic")).weekAgo).toBeUndefined();
    expect(buildModel(fixture("SURVEY.empty")).latest).toBeUndefined();
  });

  it("formats a probability with its unit and a quantity without", () => {
    expect(format(history, 33.456, "Q3.2")).toBe("33.46%");
    expect(format(history, 1234.5, "Q4.1")).toBe("1,234.5");
    expect(format(history, undefined, "Q3.2")).toBe("—");
    expect(format(history, 5, null)).toBe("—");
    expect(interval(history, { p10: 1, p50: 2, p90: 3 }, "Q1.1")).toBe("1%–3%");
    expect(interval(history, { probability: 40 }, "Q3.2")).toBe("");
    expect(withInterval(history, { p10: 1, p50: 2, p90: 3 }, "Q4.1")).toBe("2 (1–3)");
    expect(withInterval(history, undefined, "Q4.1")).toBe("—");
  });

  it("gives the spread of the models and the change on the week", () => {
    const values = history.latest!.arms.flatMap((arm) => arm.models.map((m) => m.answers["Q3.2"]!.probability!));
    expect(modelRange(history, "Q3.2")).toBe(`${Math.min(...values)}%–${Math.max(...values)}%`);
    const delta = history.latest!.answers["Q3.2"]!.probability! - history.weekAgo!.answers["Q3.2"]!.probability!;
    expect(weekChange(history, "Q3.2")).toBe(`${delta > 0 ? "+" : ""}${delta} pp`);
    expect(weekChange(history, "Q4.1")).not.toContain("pp");
    const empty = buildModel(fixture("SURVEY.empty"));
    expect([modelRange(empty, "Q3.2"), weekChange(empty, "Q3.2")]).toEqual(["—", "—"]);
  });

  it("lists each model once across arms", () => {
    expect(modelsOf(history.latest!)).toEqual([
      { id: "example/alpha", label: "Example Alpha" },
      { id: "example/beta", label: "example/beta" },
    ]);
  });

  it("combines the conditional questions through the fast-year probability", () => {
    const answers = history.latest!.answers;
    const fast = answers["Q3.2"]!.probability! / 100;
    expect(implied(history)).toEqual([
      { label: "Expert AGI by 2050", yes: "Q5.1", no: "Q5.2", probability: fast * answers["Q5.1"]!.probability! + (1 - fast) * answers["Q5.2"]!.probability! },
      { label: "AI catastrophe by 2050", yes: "Q5.3", no: "Q5.4", probability: fast * answers["Q5.3"]!.probability! + (1 - fast) * answers["Q5.4"]!.probability! },
    ]);
    expect(implied(buildModel(fixture("SURVEY.empty")))).toEqual([]);
  });

  it("falls back to the legacy label when a publication has no conditions", () => {
    const old = fixture("SURVEY.history");
    delete old.conditions;
    for (const run of old.runs) delete run.web_access;
    expect(buildModel(old).labels).toEqual({ legacy: "Earlier run (access unrecorded)" });
  });

  it("downloads every model, every arm's ensemble, and the median across arms", () => {
    const rows = csvRows(history);
    expect(rows[0]).toEqual(["run", "date", "web_access", "model", "question", "probability", "p10", "p50", "p90", "section_rationale", "method", "question_rationales_by_prompt"]);
    const where = (run: string, model: string, question: string) => rows.filter((row) => row[0] === run && row[3] === model && row[4] === question);
    // The October delivery: per-question rationales, its own method, no cross-arm median.
    const [october] = where("2026-10-29-airo", "anthropic/claude-opus-5-5", "Q3.2");
    expect(october!.slice(9)).toEqual([undefined, "AIRO five-prompt average per model, then median across models", JSON.stringify({
      none: "Fictional rationale, none prompt.", independent: "Fictional rationale, independent prompt.", critical: "Fictional rationale, critical prompt.",
      recent: "Fictional rationale, recent prompt.", "two-step": "Fictional rationale, two-step prompt.",
    })]);
    expect(where("2026-10-29-airo", "median-across-ensembles", "Q3.2")).toEqual([]);
    expect(where("2026-10-29-airo", "ensemble", "Q3.5")).toEqual([]);
    // A paired run: each arm's models and ensemble, then one median row.
    const paired = "20261120T093000.000000Z";
    const pairedRun = history.runs.find((r) => r.id === paired)!;
    expect(where(paired, "example/alpha", "Q3.2").map((row) => row[2])).toEqual(["full-web", "fri-blocked"]);
    expect(where(paired, "ensemble", "Q3.2").map((row) => [row[2], row[10]])).toEqual([["full-web", "Baseline"], ["fri-blocked", "Baseline"]]);
    expect(where(paired, "median-across-ensembles", "Q3.2")).toEqual([
      [paired, "2026-11-20", "all-conditions", "median-across-ensembles", "Q3.2", pairedRun.answers["Q3.2"]!.probability, undefined, undefined, undefined, "", "Median across condition ensembles", ""],
    ]);
    // The new single-arm sees-last-forecast run:
    const single = "20261127T093000.000000Z";
    expect(where(single, "ensemble", "Q3.2").map((row) => row[2])).toEqual(["sees-last-forecast"]);
    expect(where("20261106T093000.000000Z", "ensemble", "Q1.1")[0]![2]).toBe("legacy");
    expect(csvText(rows).split("\r\n")).toHaveLength(rows.length);
  });

  it("identifies sees-last-forecast runs and places the Dec 8 methodology-change line cleanly", () => {
    const base = Date.parse(METHODOLOGY_CHANGE_DATE);
    const arm = (web_access: string) => ({ id: "r", date: "2026-12-08", web_access, answers: {}, models: [] });
    expect(isSeesLastForecast({ arms: [arm("full-web"), arm("fri-blocked")] })).toBe(false);
    expect(isSeesLastForecast({ arms: [arm("sees-last-forecast")] })).toBe(true);
    // Latest point before Dec 8: line sits exactly on Dec 8.
    expect(methodologyChangeTime([{ date: "2026-12-04", arms: [arm("full-web")] }])).toBe(base);
    // Pre-change run on Dec 8 itself: offset slightly after so legacy dots sit to the left.
    expect(methodologyChangeTime([{ date: "2026-12-08", arms: [arm("full-web")] }])).toBe(base + 0.75 * 86_400_000);
    // Sees-last-forecast run on Dec 8 itself: line sits right on Dec 8.
    expect(methodologyChangeTime([{ date: "2026-12-08", arms: [arm("sees-last-forecast")] }])).toBe(base);
  });

  it("computes directional deltas, prior-run lookup, and section-balanced top movers", () => {
    expect(deltaDirection(0.004)).toBe("flat");
    expect(deltaDirection(-0.004)).toBe("flat");
    expect(deltaDirection(0.5)).toBe("up");
    expect(deltaDirection(-1.2)).toBe("down");
    expect(formatDelta(-0.001, true)).toBe("0 pp");
    expect(formatDelta(4.714, true)).toBe("+4.71 pp");
    expect(formatDelta(-2.5, false)).toBe("-2.5");

    expect(priorRunFor(history, history.latest, "2026-11-20")?.date).toBe("2026-11-20");
    expect(priorRunFor(history, history.latest)?.date).toBe("2026-11-20");
    expect(priorRunFor(history, history.runs[0])).toBeUndefined();

    const q31 = questionDelta(history, "Q3.1")!;
    expect(q31.direction).toBe("down");
    expect(q31.deltaText).toBe("-10.75 pp");
    expect(q31.currentText).toBe("20.5%");
    expect(q31.priorText).toBe("31.25%");

    const movement = weekMovement(history, history.latest, history.weekAgo, ["Q3.2", "Q1.1"])!;
    expect(movement.down).toBe(4);
    expect(movement.up).toBe(15);
    expect(movement.flat).toBe(0);
    expect(movement.movers).toHaveLength(4);
    // Q3.1 has the largest absolute move (-10.75 pp), and Q3.2 breaks the +5 pp tie via mentionedIds.
    expect(movement.movers[0]!.id).toBe("Q3.1");
    expect(movement.movers[1]!.id).toBe("Q3.2");
    // No more than 2 movers from the same section when multiple sections moved.
    const counts = new Map<string, number>();
    for (const mover of movement.movers) counts.set(mover.sectionId, (counts.get(mover.sectionId) ?? 0) + 1);
    expect(Math.max(...counts.values())).toBeLessThanOrEqual(2);

    // Zero-change week yields empty movers and all-flat counts.
    const same = weekMovement(history, history.latest, history.latest)!;
    expect(same.up).toBe(0);
    expect(same.down).toBe(0);
    expect(same.flat).toBe(19);
    expect(same.movers).toEqual([]);

    // Missing prior run returns undefined cleanly.
    expect(weekMovement(history, history.latest, undefined)).toBeUndefined();
  });
});
