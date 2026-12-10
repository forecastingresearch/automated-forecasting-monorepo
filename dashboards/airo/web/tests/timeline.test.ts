// The Timeline's derivations (src/timeline.ts), on hand-built questions: what
// reaches the chart and its tooltip from a stored snapshot.
import { describe, expect, it } from "vitest";
import { tlFmtD, tlForecastMatrix, tlIsRuleB, tlMethodChanges, tlModelMedians, tlPublicQuestion, tlReading, tlRuleBLineDay, tlRuleBStart, tlVariants } from "../src/timeline.ts";

describe("timeline", () => {
  it("rejects shadow/unknown conditions in retained snapshots and aggregates", () => {
    const values = (v: number | null) => ({ "2030": [v] });
    const answers = (v: number) => ({ "2030": [{ A: v, B: v + 2 }] });
    const q = {
      horizons: ["2030"],
      median: values(99),
      rerun: values(null),
      variants: { none: values(2), independent: values(4), "ai-banned": values(99), "future-shadow": values(88) },
      variantModels: { none: answers(1), independent: answers(3), "ai-banned": answers(99), "future-shadow": answers(88) },
      series: ["A", "B"].map((label) => ({ label, ps: values(99), draws: { "2030": [[99]] as (number[] | null)[] }, lo: values(99), hi: values(99) })),
    };
    const snapshots = [{ date: "2026-10-21" }];
    expect(
      tlVariants(q, "2030", snapshots, [{ id: "ai-banned" }])
        .map((v) => v.id)
        .join(","),
    ).toBe("none,independent");
    const clean = tlPublicQuestion(q);
    expect(clean.median["2030"]![0]).toBe(3); // median of public-only model means 2,4
    expect(clean.series[0]!.ps["2030"]![0]).toBe(2);
    expect(clean.series[1]!.ps["2030"]![0]).toBe(4);
    expect(Object.keys(clean.variants).join(",")).toBe("none,independent");
    expect(Object.keys(clean.variantModels).join(",")).toBe("none,independent");
    expect(q.median["2030"]![0]).toBe(99); // do not mutate the stored snapshot
    expect(tlPublicQuestion(clean)).toBe(clean);
  });

  it("tooltip model medians summarize public conditions rather than pooled means", () => {
    const variantModels: Record<string, Record<string, { A: number }[]>> = Object.fromEntries(
      (
        [
          ["none", 1],
          ["independent", 2],
          ["recent", 90],
          ["ai-banned", 999],
        ] as const
      ).map(([id, value]) => [id, { "2030": [{ A: value }] }]),
    );
    const q = {
      series: [
        { label: "A", ps: { "2030": [40] } },
        { label: "B", ps: { "2030": [6] } },
      ],
      variantModels,
    };
    expect(tlModelMedians(q, "2030", 0)[0]!.value).toBe(2);
    expect(tlModelMedians(q, "2030", 0)[1]!.value).toBe(6);
    delete q.variantModels.recent;
    expect(tlModelMedians(q, "2030", 0)[0]!.value).toBe(1.5);
  });

  it("elicitation matrix keeps public cells, missing responses and legacy baseline aligned", () => {
    const snapshots = [{ date: "2026-10-01" }, { date: "2026-11-18" }];
    const q = {
      median: { "2030": [3, 50] },
      series: [
        { label: "A", ps: { "2030": [2, 99] } },
        { label: "B", ps: { "2030": [4, 99] } },
      ],
      variants: { none: { "2030": [null, 5] }, recent: { "2030": [null, 9] }, critical: { "2030": [null, 90] }, "news-shadow": { "2030": [null, 999] } },
      variantModels: {
        none: { "2030": [null, { A: 0, B: 10 }] },
        recent: { "2030": [null, { A: 9, B: null }] },
        critical: { "2030": [null, { A: 90 }] },
        "news-shadow": { "2030": [null, { A: 999, Secret: 999 }] },
      },
    };
    const matrix = tlForecastMatrix(q, "2030", 1, snapshots);
    expect(matrix.rows.map((r) => r.label)).toEqual(["Baseline", "Recent", "Critical"]);
    expect(matrix.models).toEqual([
      { label: "A", median: 9 },
      { label: "B", median: 10 },
    ]);
    expect(matrix.rows[0]!.answers.A).toBe(0);
    expect(matrix.rows[1]!.answers.B).toBe(null);
    expect(matrix.rows[0]!.median).toBe(5);
    const legacy = tlForecastMatrix(q, "2030", 0, snapshots);
    expect(legacy.rows).toHaveLength(1);
    expect(legacy.rows[0]!.label).toBe("Baseline");
    expect(legacy.rows[0]!.median).toBe(3);
    expect(legacy.models).toEqual([
      { label: "A", median: 2 },
      { label: "B", median: 4 },
    ]);
  });

  it("hides the Rule B line until a run is under Rule B, then places it midway between that run and the one before", () => {
    const day = (date: string) => Date.parse(date + "T00:00:00Z") / 864e5;
    expect(tlIsRuleB({ panel: ["eci_topk"] })).toBe(false);
    expect(tlIsRuleB({ panel: ["eci_top4_1perlab"] })).toBe(true);
    // No run under Rule B, whatever its date: no start and no line.
    expect(tlRuleBLineDay([])).toBeNull();
    expect(tlRuleBStart([{ date: "2026-12-11", panel: ["eci_topk"] }])).toBeNull();
    expect(
      tlRuleBLineDay([
        { date: "2026-12-08", panel: ["eci_topk"] },
        { date: "2026-12-11", panel: ["eci_topk"] },
      ]),
    ).toBeNull();
    // The first run under Rule B: the line is midway between it and the run before.
    expect(
      tlRuleBLineDay([
        { date: "2026-12-04", panel: ["eci_topk"] },
        { date: "2026-12-08", panel: ["eci_topk"] },
        { date: "2026-12-11", panel: ["eci_top4_1perlab"] },
      ]),
    ).toBe((day("2026-12-08") + day("2026-12-11")) / 2);
    // Later Rule B runs keep the line where it is.
    expect(
      tlRuleBLineDay([
        { date: "2026-12-08", panel: ["eci_topk"] },
        { date: "2026-12-11", panel: ["eci_top4_1perlab"] },
        { date: "2026-12-15", panel: ["eci_top4_1perlab"] },
      ]),
    ).toBe((day("2026-12-08") + day("2026-12-11")) / 2);
    // No run before it: the line sits on the first Rule B run.
    expect(tlRuleBLineDay([{ date: "2026-12-11", panel: ["eci_top4_1perlab"] }])).toBe(day("2026-12-11"));
    expect(tlRuleBStart([{ date: "2026-12-15", panel: ["eci_top4_1perlab"] }, { date: "2026-12-11", panel: ["eci_top4_1perlab"] }])).toBe("2026-12-11");
  });

  it("reads a question's own first and latest runs, and the dates its method changed", () => {
    const snapshots = ["2026-10-16", "2026-10-23", "2026-11-27", "2026-12-04", "2026-12-08", "2026-12-11"].map((date) => ({ date, panel: [date < "2026-12-11" ? "eci_topk" : "eci_top4_1perlab"] }));
    // One model's answers per run: under one prompt, then five, then one again from Dec 4.
    const draws = [[1], [1, 2, 3, 4, 5], [1, 2, 3, 4, 5], [2], [2], [2]];
    const q = { median: { "2030": [null, 1, 3, 2, 2.5, null] }, series: [{ draws: { "2030": draws } }] };
    expect(tlMethodChanges(q, "2030", snapshots)).toEqual(["2026-10-21", "2026-12-04", "2026-12-11"]);
    expect(tlReading(q, "2030", snapshots)).toEqual({
      runs: [
        { value: 1, date: "2026-10-23" },
        { value: 3, date: "2026-11-27" },
        { value: 2, date: "2026-12-04" },
        { value: 2.5, date: "2026-12-08" },
      ],
      first: { value: 1, date: "2026-10-23" },
      latest: { value: 2.5, date: "2026-12-08" },
      changes: ["2026-10-21", "2026-12-04", "2026-12-11"],
    });
    // A question still asked under every prompt has no change of its own; no run under Rule B, no Rule B date.
    const five = { series: [{ draws: { "2030": draws.map(() => [1, 2, 3, 4, 5]) } }] };
    expect(tlMethodChanges(five, "2030", snapshots.slice(0, 5))).toEqual(["2026-10-21"]);
    expect(tlReading({ median: {}, series: [] }, "2030", snapshots)).toBeNull();
  });

  it("writes a change in points", () => {
    expect([0.63, -0.12, 0.045, 0, null].map(tlFmtD)).toEqual(["+0.63 points", "−0.12 points", "+0.045 points", "±0.00 points", "—"]);
  });
});
