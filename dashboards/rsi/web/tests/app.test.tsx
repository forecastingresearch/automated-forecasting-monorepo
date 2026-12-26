// The page, rendered from the data the Python build makes. The snapshots are
// the markup that was checked pixel for pixel against the plain-JS page this
// replaced; a change to them is a change a visitor sees.
import { loadBlob } from "@fri/dashboard-ui";
import { survey } from "@fri/dashboard-ui/schemas";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../src/App.tsx";
import { SurveyBlocks } from "../src/SurveyText.tsx";
import { fixture, type FixtureName } from "./fixtures.ts";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  delete (globalThis as Record<string, unknown>).__SURVEY__;
});

const show = (name: FixtureName) => render(<App survey={fixture(name)} />);
const dialog = () => document.querySelector<HTMLDialogElement>("#question-dialog")!;
const views = () => [...document.querySelectorAll("#question-views button")].map((button) => button.textContent);
const content = () => document.querySelector<HTMLElement>("#question-content")!;
const texts = (selector: string, root: ParentNode = document) => [...root.querySelectorAll(selector)].map((node) => node.textContent);

describe.each(["SURVEY.empty", "SURVEY.synthetic", "SURVEY.history"] as const)("the page for %s", (name) => {
  it("renders the markup that was verified against the page it replaced", async () => {
    const { container } = show(name);
    await expect(container.innerHTML.replaceAll("><", ">\n<")).toMatchFileSnapshot(`snapshots/${name}.html`);
  });

  it("lists every question of the instrument", () => {
    show(name);
    expect(texts("#questions h3")).toEqual(fixture(name).sections.map((section) => `${section.id}. ${section.title}`));
    expect(document.querySelectorAll("#questions tbody tr")).toHaveLength(19);
    expect(texts("#cards .label")).toEqual([
      "Public fast year",
      "AL5 share of AI R&D",
      "Internal lead over public models (ECI points)",
      "If a public fast year: caused by AI R&D automation",
    ]);
  });
});

describe("before the first run", () => {
  it("says so everywhere and offers nothing to download", () => {
    show("SURVEY.empty");
    expect(document.getElementById("updated")!.textContent).toBe("Awaiting the first Baseline run");
    expect(document.getElementById("example")!.hidden).toBe(true);
    expect(texts("#history p")).toEqual(["Forecast history will appear after the first run."]);
    expect(document.getElementById("implied")!.hidden).toBe(true);
    expect((document.getElementById("download") as HTMLButtonElement).disabled).toBe(true);
    expect(new Set(texts(".metric .number"))).toEqual(new Set(["—"]));
    fireEvent.click(document.querySelector("button.metric")!);
    expect(views()).toEqual(["Forecasts", "Definition"]);
    expect(content().textContent).toBe("Awaiting the first forecast for this question.");
  });
});

describe("the synthetic preview", () => {
  it("is labelled as an example", () => {
    show("SURVEY.synthetic");
    expect(document.getElementById("example")!.hidden).toBe(false);
    expect(document.getElementById("updated")!.textContent).toBe("Example values");
    expect(texts(".history-chart .chart-axis")).toEqual(["Example"]);
    expect(document.querySelector('[data-methodology-change="sees-last-forecast"]')).toBeNull();
    expect(texts("#implied strong")).toEqual(["Expert AGI by 2050 · 50%", "AI catastrophe by 2050 · 50%"]);
  });
});

describe("a model missing from a run", () => {
  const warning = { model: "Claude Opus 5.6", refused_prompts: 1, total_prompts: 1, reasons: ["bio"], provider: "Anthropic", refusal_count: 3 };
  const expectedText = "One model (Claude Opus 5.6) refused 1 of its 1 prompts in the most recent run. Learn more";
  const blob = (at: number) => {
    const copy = structuredClone(fixture("SURVEY.history"));
    copy.runs.at(at)!.refusal_warnings = [warning];
    return copy;
  };

  it("shows one standardized toast above the cards while that run is the latest, with Learn more modal", () => {
    render(<App survey={blob(-1)} />);
    const toasts = screen.getAllByRole("status");
    expect(toasts.map((node) => node.textContent)).toEqual([expectedText]);
    expect(document.querySelector("main")!.firstElementChild!.textContent).toBe(expectedText);
    fireEvent.click(screen.getByRole("button", { name: "Learn more" }));
    const modal = document.querySelector<HTMLDialogElement>(".ui-refusal-dialog")!;
    expect(modal.open).toBe(true);
    expect(modal.textContent).toContain("Claude Opus 5.6");
    expect(modal.textContent).toContain("bio");
    fireEvent.click(modal.querySelector(".ui-refusal-close")!);
    expect(modal.open).toBe(false);
  });

  it("merges paired arms without duplicating a model and shows separate toasts for multiple models", () => {
    const copy = structuredClone(fixture("SURVEY.history"));
    const latest = copy.runs.at(-1)!;
    const secondArm = { ...structuredClone(latest), web_access: "fri-blocked" };
    latest.refusal_warnings = [warning];
    secondArm.refusal_warnings = [
      { model: "Claude Opus 5.6", refused_prompts: 1, total_prompts: 1, reasons: ["cyber"] },
      { model: "GPT-6 Astra", refused_prompts: 1, total_prompts: 1, reasons: [] },
    ];
    copy.runs.push(secondArm);
    render(<App survey={copy} />);
    expect(screen.getAllByRole("status").map((node) => node.textContent)).toEqual([
      "One model (Claude Opus 5.6) refused 2 of its 2 prompts in the most recent run. Learn more",
      "One model (GPT-6 Astra) refused 1 of its 1 prompts in the most recent run. Learn more",
    ]);
  });

  it("is not shown once a later run has the full panel", () => {
    render(<App survey={blob(0)} />);
    expect(screen.queryAllByRole("status")).toEqual([]);
  });
});

describe("with a history of runs", () => {
  it("shows the latest run in the header, cards and table", () => {
    show("SURVEY.history");
    expect(document.getElementById("updated")!.textContent).toBe("Updated: 2026-11-27");
    const first = document.querySelector("button.metric")!;
    expect(first.getAttribute("aria-label")).toMatch(/^2027 · [\d.]+% \([+-][\d.]+ pp week-on-week\) · Open Q3\.1 · /);
    expect(first.getAttribute("aria-haspopup")).toBe("dialog");
    const row = [...document.querySelectorAll("#questions tbody tr")].find((tr) => tr.firstChild!.textContent === "Q3.2")!;
    expect(texts("td", row).slice(2)).toEqual(["38.5%", "30%–47%", "+5 pp"]);
    expect(row.querySelector(".delta-badge.delta-up")).not.toBeNull();
    expect(row.querySelector(".delta-bar-fill.delta-up")).not.toBeNull();
    const downRow = [...document.querySelectorAll("#questions tbody tr")].find((tr) => tr.firstChild!.textContent === "Q3.1")!;
    expect(downRow.querySelector(".delta-badge.delta-down")!.textContent).toBe("-10.75 pp");
    expect(downRow.querySelector(".delta-bar-fill.delta-down")).not.toBeNull();
  });

  it("expands and collapses the weekly summary dropdown and opens linked questions", () => {
    show("SURVEY.history");
    const section = document.getElementById("weekly-summary")!;
    const toggle = section.querySelector<HTMLButtonElement>(".weekly-summary-toggle")!;
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(document.getElementById("weekly-summary-body")).toBeNull();
    expect(toggle.textContent).toContain("Weekly summary · 2026-11-20 → 2026-11-27");
    expect(toggle.textContent).toContain("15 up");
    expect(toggle.textContent).toContain("4 down");
    expect(toggle.textContent).toContain("panel nudged 2030 fast-year odds up");

    // Pulled-out movers strip is visible immediately and opens the question dialog on click.
    const movers = section.querySelectorAll<HTMLButtonElement>(".mover-card");
    expect(movers).toHaveLength(4);
    expect(movers[0]!.textContent).toContain("Q3.1");
    expect(movers[0]!.textContent).toContain("-10.75 pp");
    fireEvent.click(movers[0]!);
    expect(dialog().open).toBe(true);
    expect(document.getElementById("question-id")!.textContent).toBe("Q3.1 · Fast years");
    fireEvent.click(screen.getByText("Close"));
    expect(dialog().open).toBe(false);

    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    const body = document.getElementById("weekly-summary-body")!;
    expect(body.textContent).toContain("incremental gains in autonomous coding agents");
    expect(texts(".weekly-summary-item strong", body)).toEqual([
      "Autonomous AI R&D benchmarks",
      "Fast-year trajectory through 2030",
    ]);
    expect(body.textContent).toContain("Synthesized from panel rationales by Example Alpha.");

    // Clicking a question chip opens that question's dialog, and chips display value + delta inline.
    const chip = within(body).getByRole("button", { name: /^Open Q3\.2/ });
    expect(chip.textContent).toContain("38.5%");
    expect(chip.textContent).toContain("+5 pp");
    expect(chip.getAttribute("title")).toBeNull();

    // Hovering or focusing a question chip shows its headline in the themed tooltip and dismisses cleanly.
    const chipTooltip = document.getElementById("weekly-summary-tooltip")!;
    expect(chipTooltip.getAttribute("role")).toBe("tooltip");
    expect(chipTooltip.classList.contains("forecast-tooltip")).toBe(true);
    expect(chipTooltip.hasAttribute("data-note")).toBe(true);
    expect(chipTooltip.hidden).toBe(true);

    fireEvent.pointerEnter(chip, { pointerType: "touch" });
    expect(chipTooltip.hidden).toBe(true);

    fireEvent.pointerEnter(chip, { pointerType: "mouse" });
    expect(chipTooltip.hidden).toBe(false);
    expect(chipTooltip.textContent).toBe("Fast year by 2030");
    expect(chip.getAttribute("aria-describedby")).toBe("weekly-summary-tooltip");

    fireEvent.pointerLeave(chip);
    expect(chipTooltip.hidden).toBe(true);
    expect(chip.getAttribute("aria-describedby")).toBeNull();

    const matches = vi.spyOn(chip, "matches").mockReturnValue(false);
    fireEvent.focus(chip);
    expect(chipTooltip.hidden).toBe(true);
    matches.mockReturnValue(true);
    fireEvent.focus(chip);
    expect(chipTooltip.hidden).toBe(false);
    expect(chipTooltip.textContent).toBe("Fast year by 2030");
    expect(chip.getAttribute("aria-describedby")).toBe("weekly-summary-tooltip");
    fireEvent.keyDown(document, { key: "Escape" });
    expect(chipTooltip.hidden).toBe(true);
    fireEvent.focus(chip);
    expect(chipTooltip.hidden).toBe(false);
    fireEvent.blur(chip);
    expect(chipTooltip.hidden).toBe(true);
    matches.mockRestore();

    // Clicking the chip dismisses the tooltip and opens the question dialog.
    fireEvent.pointerEnter(chip, { pointerType: "mouse" });
    expect(chipTooltip.hidden).toBe(false);
    fireEvent.click(chip);
    expect(chipTooltip.hidden).toBe(true);
    expect(dialog().open).toBe(true);
    expect(document.getElementById("question-id")!.textContent).toBe("Q3.2 · Fast years");
    fireEvent.click(screen.getByText("Close"));
    expect(dialog().open).toBe(false);

    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(document.getElementById("weekly-summary-body")).toBeNull();
  });

  it("handles zero-change weeks and missing prior runs gracefully in the weekly summary", () => {
    const noChange = fixture("SURVEY.history");
    const latestArm = noChange.runs.at(-1)!;
    const prevArms = noChange.runs.filter((run) => run.date === "2026-11-20");
    for (const arm of prevArms) arm.answers = structuredClone(latestArm.answers);
    render(<App survey={noChange} />);
    const section = document.getElementById("weekly-summary")!;
    expect(section.textContent).toContain("Unchanged (19)");
    expect(section.querySelector(".weekly-summary-movers")).toBeNull();

    cleanup();
    const noPrior = fixture("SURVEY.history");
    noPrior.runs = [structuredClone(noPrior.runs.at(-1)!)];
    noPrior.runs[0]!.weekly_summary!.prior_date = null;
    render(<App survey={noPrior} />);
    const solo = document.getElementById("weekly-summary")!;
    expect(solo.querySelector(".weekly-summary-tally")).toBeNull();
    expect(solo.querySelector(".weekly-summary-movers")).toBeNull();
  });

  it("lets visitors switch between weeks when multiple weekly summaries exist", () => {
    const data = fixture("SURVEY.history");
    const olderArm = data.runs.find((arm) => arm.date === "2026-11-20" && arm.web_access === "full-web")!;
    olderArm.weekly_summary = {
      date: "2026-11-20",
      prior_date: "2026-11-13",
      model: "example/alpha",
      model_label: "Example Alpha",
      headline: "Prior week summary headline.",
      overview: "Prior week overview text.",
      developments: [{ title: "Prior week topic", summary: "Prior week details.", questions: ["Q1.1"] }],
    };
    render(<App survey={data} />);
    const toggle = document.querySelector<HTMLButtonElement>(".weekly-summary-toggle")!;
    fireEvent.click(toggle);
    const picker = document.getElementById("weekly-summary-select") as HTMLSelectElement;
    expect([...picker.options].map((opt) => opt.textContent)).toEqual([
      "2026-11-20 → 2026-11-27",
      "2026-11-13 → 2026-11-20",
    ]);
    fireEvent.change(picker, { target: { value: olderArm.id } });
    expect(document.getElementById("weekly-summary-body")!.textContent).toContain("Prior week overview text.");
  });

  it("draws dots only (no connecting line), date hairlines, and one hover target per date", () => {
    show("SURVEY.history");
    const chart = document.querySelector(".history-chart")!;
    expect(chart.getAttribute("viewBox")).toBe("0 0 760 230");
    expect(chart.querySelector("polyline")).toBeNull();
    expect(chart.querySelectorAll(".chart-date-line")).toHaveLength(5);
    expect(texts(".chart-axis", chart)).toEqual(["2026-10-29", "2026-11-27"]);
    const targets = [...chart.querySelectorAll(".cluster-target")];
    expect(targets.map((rect) => rect.getAttribute("aria-label"))).toEqual([
      "2026-10-29 · Compare forecasts",
      "2026-11-06 · Compare forecasts",
      "2026-11-13 · Compare forecasts",
      "2026-11-20 · Compare forecasts",
      "2026-11-27 · Compare forecasts",
    ]);
    // Per run: a dark dot for the ensemble, plus grey dots only for paired runs (>1 arm).
    expect(chart.querySelectorAll(".chart-dot-ensemble")).toHaveLength(5);
    expect(chart.querySelectorAll(".chart-dot-arm")).toHaveLength(2 + 2);
    expect(chart.querySelectorAll("circle")).toHaveLength(5 + 4);
    expect(texts(".chart-legend span")).toEqual(["Ensemble forecast", "Condition ensembles (paired runs)", "Methodology change (Dec 8, 2026)"]);
    // Hovering a date renders the active dashed guide and focus halo ring (matching AIRO).
    expect(chart.querySelector(".chart-active-line")).toBeNull();
    expect(chart.querySelector(".chart-active-ring")).toBeNull();
    fireEvent.pointerEnter(targets[3]!);
    expect(chart.querySelectorAll(".chart-active-line")).toHaveLength(1);
    expect(chart.querySelectorAll(".chart-active-ring")).toHaveLength(1);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(chart.querySelector(".chart-active-line")).toBeNull();
    expect(chart.querySelector(".chart-active-ring")).toBeNull();
  });

  it("draws the red Dec 8 methodology-change line today, between Dec 4 and Dec 11+, and adapts label placement", () => {
    show("SURVEY.history");
    const marker = document.querySelector<SVGGElement>('g[data-methodology-change="sees-last-forecast"]');
    expect(marker).not.toBeNull();
    const line = marker!.querySelector("line")!;
    expect(line.getAttribute("stroke")).toBe("#cf222e");
    expect(line.getAttribute("stroke-dasharray")).toBe("4 3");
    const xBeforeCutover = Number(line.getAttribute("x1"));
    expect(xBeforeCutover).toBeGreaterThanOrEqual(56);
    expect(xBeforeCutover).toBeLessThanOrEqual(710);
    expect(marker!.querySelector("text")!.textContent).toBe("Methodology change");
    expect(marker!.querySelector("title")!.textContent).toBe("Ensemble sees prior forecast.");
    const tooltip = document.getElementById("forecast-tooltip")!;
    expect(tooltip.hidden).toBe(true);
    fireEvent.pointerEnter(marker!);
    expect(tooltip.hidden).toBe(false);
    expect(tooltip.textContent).toBe("Ensemble sees prior forecast.");
    expect(marker!.getAttribute("aria-describedby")).toBe("forecast-tooltip");
    fireEvent.keyDown(document, { key: "Escape" });
    expect(tooltip.hidden).toBe(true);
    fireEvent.focus(marker!);
    expect(tooltip.hidden).toBe(false);
    expect(tooltip.textContent).toBe("Ensemble sees prior forecast.");
    fireEvent.blur(marker!);
    expect(tooltip.hidden).toBe(true);
    expect(document.querySelector(".method")!.textContent).toContain("December 8, 2026");
    expect(document.querySelector(".method")!.textContent).toContain("red methodology-change line");

    // Once Friday Dec 11 lands, the red line sits strictly between Dec 4 and Dec 11.
    cleanup();
    const withDec11 = fixture("SURVEY.history");
    const templateArm = withDec11.runs[withDec11.runs.length - 1]!;
    const dec4Arm = structuredClone(templateArm);
    dec4Arm.id = "20261204T020000.000000Z";
    dec4Arm.date = "2026-12-04";
    dec4Arm.web_access = "full-web";
    delete dec4Arm.weekly_summary;
    const dec11Arm = structuredClone(templateArm);
    dec11Arm.id = "20261211T020000.000000Z";
    dec11Arm.date = "2026-12-11";
    dec11Arm.web_access = "sees-last-forecast";
    withDec11.runs.push(dec4Arm, dec11Arm);
    render(<App survey={withDec11} />);
    const dec11Marker = document.querySelector<SVGGElement>('g[data-methodology-change="sees-last-forecast"]')!;
    const dec11LineX = Number(dec11Marker.querySelector("line")!.getAttribute("x1"));
    const targets = [...document.querySelectorAll(".cluster-target")];
    const dec4X = Number(targets[targets.length - 2]!.getAttribute("x")) + 15;
    const dec11X = Number(targets[targets.length - 1]!.getAttribute("x")) + 15;
    expect(dec11LineX).toBeGreaterThan(dec4X);
    expect(dec11LineX).toBeLessThan(dec11X);
    expect(dec11Marker.querySelector("text")!.getAttribute("text-anchor")).toBe("end");

    // With later 2027 runs, the label flips to the right of the red line.
    cleanup();
    const withFuture = structuredClone(withDec11);
    const febArm = structuredClone(dec11Arm);
    febArm.id = "20270205T020000.000000Z";
    febArm.date = "2027-02-05";
    withFuture.runs.push(febArm);
    render(<App survey={withFuture} />);
    const futureText = document.querySelector<SVGTextElement>('g[data-methodology-change="sees-last-forecast"] text')!;
    expect(futureText.getAttribute("text-anchor")).toBe("start");

    // When nearby dots sit near the top of the chart, the label drops to the bottom band.
    cleanup();
    const highProb = structuredClone(withDec11);
    for (const run of highProb.runs) {
      if (run.date === "2026-12-04" || run.date === "2026-12-11") {
        run.answers["Q3.2"]!.probability = 88;
      }
    }
    render(<App survey={highProb} />);
    const lowLabelY = Number(document.querySelector<SVGTextElement>('g[data-methodology-change="sees-last-forecast"] text')!.getAttribute("y"));
    expect(lowLabelY).toBeGreaterThan(140);
  });

  it("compares the models of both historical paired runs and sees-last-forecast runs in the chart's tooltip", () => {
    show("SURVEY.history");
    const tooltip = document.getElementById("forecast-tooltip")!;
    const targets = document.querySelectorAll(".cluster-target");
    expect(tooltip.hidden).toBe(true);
    fireEvent.pointerEnter(targets[4]!);
    expect(tooltip.hidden).toBe(false);
    expect(texts(".label, strong", tooltip)).toEqual(["2026-11-27", "Ensemble · 38.5%"]);
    expect(texts("thead th", tooltip)).toEqual(["Model", "Sees last forecast"]);
    expect(texts("tbody th", tooltip)).toEqual(["Example Alpha", "example/beta", "Ensemble"]);
    // Historical paired run still renders both Full web access and FRI domain excluded columns.
    fireEvent.pointerEnter(targets[3]!);
    expect(texts(".label, strong", tooltip)).toEqual(["2026-11-20", "Median across ensembles · 33.5%"]);
    expect(texts("thead th", tooltip)).toEqual(["Model", "Full web access", "FRI domain excluded"]);
    fireEvent.pointerEnter(targets[0]!);
    expect(texts("strong, small", tooltip)).toEqual(["Historical ensemble · 20%", "AIRO five-prompt average per model, then median across models"]);
    fireEvent.pointerEnter(targets[1]!);
    expect(texts("thead th", tooltip)).toEqual(["Model", "Earlier run (access unrecorded)"]);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(tooltip.hidden).toBe(true);
  });

  it("opens a question from its card with forecasts, definition and rationales", () => {
    show("SURVEY.history");
    const card = document.querySelectorAll<HTMLElement>("button.metric")[1]!;
    fireEvent.click(card);
    expect(dialog().open).toBe(true);
    expect(document.getElementById("question-id")!.textContent).toBe("Q3.2 · Fast years");
    expect(views()).toEqual(["Forecasts", "Definition", "Rationales"]);
    expect(texts(".question-median .label, .question-median strong", content())).toEqual(["Ensemble forecast", "38.5%"]);
    expect(texts("details summary", content())).toEqual(["2026-10-29 · Historical forecasts"]);

    fireEvent.click(screen.getByText("Definition"));
    expect(texts("h3", content())).toEqual(["Answer format", "Resolution", "Section definitions"]);

    fireEvent.click(screen.getByText("Rationales"));
    expect(texts(".model-choices button", content())).toEqual(["Example Alpha", "example/beta"]);
    expect(texts(".rationale-columns h3", content())).toEqual(["Sees last forecast"]);
    const before = texts(".survey-text", content());
    fireEvent.click(within(content()).getByText("example/beta"));
    expect(texts(".survey-text", content())).not.toEqual(before);

    fireEvent.click(screen.getByText("Close"));
    expect(dialog().open).toBe(false);
    expect(document.activeElement).toBe(card);
  });

  it("shows a quantile question's interval", () => {
    show("SURVEY.history");
    fireEvent.click(document.querySelectorAll("button.metric")[2]!);
    expect(document.getElementById("question-id")!.textContent).toMatch(/^Q1\.1 · /);
    expect(texts(".question-median small", content())[0]).toMatch(/^P10–P90 · [\d.]+%–[\d.]+%$/);
  });

  it("opens a question from anywhere in its table row, and from the button in it", () => {
    show("SURVEY.history");
    const row = [...document.querySelectorAll("#questions tbody tr")].find((tr) => tr.firstChild!.textContent === "Q5.3")!;
    fireEvent.click(row.querySelectorAll("td")[2]!);
    expect(document.getElementById("question-id")!.textContent).toMatch(/^Q5\.3 · /);
    fireEvent.click(screen.getByText("Close"));
    expect(document.activeElement).toBe(row.querySelector(".question-trigger"));
    fireEvent.click(row.querySelector(".question-trigger")!);
    expect(dialog().open).toBe(true);
  });

  it("renders the survey's links, emphasis and lists in a definition", () => {
    const { container } = render(
      <SurveyBlocks text={"See [the report](https://example.org/r) for **AL5** and *fast year*.\n\n- first item\n- second **item**\n\nLast paragraph, 2 * 3 * 4 and [not a link](mailto:x)."} />,
    );
    expect(container.innerHTML).toBe(
      '<p>See <a href="https://example.org/r">the report</a> for <strong>AL5</strong> and <em>fast year</em>.</p>' +
        "<ul><li>first item</li><li>second <strong>item</strong></li></ul>" +
        "<p>Last paragraph, 2 <em> 3 </em> 4 and [not a link](mailto:x).</p>",
    );
    cleanup();
    show("SURVEY.history");
    fireEvent.click(document.querySelector("button.metric")!);
    fireEvent.click(screen.getByText("Definition"));
    expect(content().querySelectorAll("p").length).toBeGreaterThan(2);
    expect(content().innerHTML).not.toMatch(/\*\*|\]\(http/);
  });

  it("hides the click hint when a dialog opens", () => {
    show("SURVEY.history");
    const hint = document.getElementById("forecast-detail-hint")!;
    const card = document.querySelector("button.metric")!;
    fireEvent.pointerMove(card, { pointerType: "mouse", clientX: 50, clientY: 50 });
    expect(hint.hidden).toBe(false);
    fireEvent.click(card);
    expect(hint.hidden).toBe(true);
  });

  it("downloads the forecasts as CSV", async () => {
    const blobs: Blob[] = [];
    URL.createObjectURL = vi.fn((blob: Blob) => (blobs.push(blob), "blob:csv"));
    URL.revokeObjectURL = vi.fn();
    const names: string[] = [];
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      names.push(this.download);
    });
    show("SURVEY.history");
    fireEvent.click(document.getElementById("download")!);
    expect(names).toEqual(["rsi-forecasts.csv"]);
    const lines = (await blobs[0]!.text()).split("\r\n");
    expect(lines[0]).toBe('"run","date","web_access","model","question","probability","p10","p50","p90","section_rationale","method","question_rationales_by_prompt"');
    expect(lines.filter((line) => line.includes('"median-across-ensembles"')).length).toBe(18 + 19 + 19 + 19);
    cleanup();
    show("SURVEY.synthetic");
    fireEvent.click(document.getElementById("download")!);
    expect(names).toEqual(["rsi-forecasts.csv", "rsi-example.csv"]);
  });
});

describe("data published by an earlier frontend", () => {
  it("still renders without `conditions`, `web_access`, or `weekly_summary`", () => {
    const old = fixture("SURVEY.history");
    delete old.conditions;
    for (const run of old.runs) {
      delete run.web_access;
      delete run.weekly_summary;
    }
    render(<App survey={old} />);
    expect(document.getElementById("weekly-summary")).toBeNull();
    fireEvent.click(document.querySelectorAll("button.metric")[1]!);
    expect(texts("thead th", content().querySelector("table")!)).toEqual(["Model", "Earlier run (access unrecorded)"]);
  });

  it("is read through loadBlob, which reports a drifted field and still hands the page its data", async () => {
    const drifted = fixture("SURVEY.synthetic") as unknown as { runs: { date: unknown }[] };
    drifted.runs[0]!.date = 20261120;
    (globalThis as Record<string, unknown>).__SURVEY__ = drifted;
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    await expect(loadBlob("SURVEY", survey.SURVEY)).rejects.toThrow("SURVEY.runs[0].date: expected string, got 20261120");
    await expect(loadBlob("SURVEY", survey.SURVEY, { onInvalid: "warn" })).resolves.toBe(drifted);
    expect(error).toHaveBeenCalledOnce();
  });
});
