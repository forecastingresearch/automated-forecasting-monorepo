// The Timeline's derivations (src/timeline.ts), on hand-built questions: what
// reaches the chart and its tooltip from a stored snapshot.
import { describe, expect, it } from "vitest";
import { TL_RULE_B_START, tlForecastMatrix, tlIsRuleB, tlModelMedians, tlPublicQuestion, tlRuleBLineDay, tlVariants } from "../src/timeline.ts";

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

  it("shows a prompt one model was refused with its answers and no ensemble value", () => {
    const at = (v: number | null) => ({ "2030": [v] });
    const q = {
      median: at(5),
      series: ["A", "B"].map((label) => ({ label, ps: at(5) })),
      variants: { none: at(4), independent: at(null) },
      variantModels: { none: { "2030": [{ A: 3, B: 5 }] }, independent: { "2030": [{ B: 7 }] } },
    };
    const matrix = tlForecastMatrix(q, "2030", 0, [{ date: "2026-12-25" }]);
    expect(matrix.rows.map((r) => [r.id, r.median])).toEqual([
      ["none", 4],
      ["independent", null],
    ]);
    expect(matrix.rows[1]!.answers).toEqual({ B: 7 });
    expect(matrix.models).toEqual([
      { label: "A", median: 3 },
      { label: "B", median: 6 },
    ]);
  });

  it("hides the Rule B line before Dec 11 and places it at the midpoint between last pre-cutoff and first post-cutoff runs", () => {
    const day = (date: string) => Date.parse(date + "T00:00:00Z") / 864e5;
    expect(TL_RULE_B_START).toBe("2026-12-11");
    expect(tlIsRuleB({ panel: ["eci_topk"] })).toBe(false);
    expect(tlIsRuleB({ panel: ["eci_top4_1perlab"] })).toBe(true);
    // No runs or all runs before Dec 11 (including the pre-cutover Dec 8 run): marker hidden.
    expect(tlRuleBLineDay([])).toBeNull();
    expect(tlRuleBLineDay([{ date: "2026-12-04", panel: ["eci_topk"] }])).toBeNull();
    expect(
      tlRuleBLineDay([
        { date: "2026-12-04", panel: ["eci_topk"] },
        { date: "2026-12-08", panel: ["eci_topk"] },
      ]),
    ).toBeNull();
    // Once Dec 11 lands: exact midpoint between Dec 8 (last Rule A run) and Dec 11 (first Rule B run).
    expect(
      tlRuleBLineDay([
        { date: "2026-12-04", panel: ["eci_topk"] },
        { date: "2026-12-08", panel: ["eci_topk"] },
        { date: "2026-12-11", panel: ["eci_top4_1perlab"] },
      ]),
    ).toBe((day("2026-12-08") + day("2026-12-11")) / 2);
    // Later Rule B runs keep the marker anchored between Dec 8 and Dec 11.
    expect(
      tlRuleBLineDay([
        { date: "2026-12-08", panel: ["eci_topk"] },
        { date: "2026-12-11", panel: ["eci_top4_1perlab"] },
        { date: "2026-12-15", panel: ["eci_top4_1perlab"] },
      ]),
    ).toBe((day("2026-12-08") + day("2026-12-11")) / 2);
    // Only post-cutoff runs: line sits on the first post-cutoff run.
    expect(tlRuleBLineDay([{ date: "2026-12-11", panel: ["eci_top4_1perlab"] }])).toBe(day("2026-12-11"));
  });
});
