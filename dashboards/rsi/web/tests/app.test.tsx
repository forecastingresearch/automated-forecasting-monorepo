// The page, rendered from the data the Python build makes. The snapshots are
// the markup a visitor gets; a change to them is a change a visitor sees.
import { loadBlob } from "@fri/dashboard-ui";
import { survey } from "@fri/dashboard-ui/schemas";
import { navigate } from "@fri/dashboard-ui/shell";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../src/App.tsx";
import { SurveyBlocks } from "../src/SurveyText.tsx";
import { fixture, type FixtureName } from "./fixtures.ts";

/** The day after the history fixture's last run, so no update is late. */
const NOW = Date.parse("2026-11-28T12:00:00Z");

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  navigate("/", { replace: true });
  delete (globalThis as Record<string, unknown>).__SURVEY__;
});

const show = (name: FixtureName) => render(<App survey={fixture(name)} now={NOW} />);
const dialog = () => document.querySelector<HTMLDialogElement>("#question-dialog")!;
const views = () => [...document.querySelectorAll("#question-views button")].map((button) => button.textContent);
const content = () => document.querySelector<HTMLElement>("#question-content")!;
const texts = (selector: string, root: ParentNode = document) => [...root.querySelectorAll(selector)].map((node) => node.textContent);
/** The row of a headline card: 0 for 2027, 1 for 2030. */
const cardRow = (card: number, row: number) => document.querySelectorAll("#cards .forecast-card")[card]!.querySelectorAll(".row")[row]!;
const questionRow = (id: string) => [...document.querySelectorAll(".questions tbody tr")].find((tr) => tr.textContent!.startsWith(id + " · "))!;

describe.each(["SURVEY.empty", "SURVEY.synthetic", "SURVEY.history"] as const)("the page for %s", (name) => {
  it("renders the markup visitors get", async () => {
    const { container } = show(name);
    await expect(container.innerHTML.replaceAll("><", ">\n<")).toMatchFileSnapshot(`snapshots/${name}.html`);
  });

  it("lists every question of the instrument", () => {
    show(name);
    expect(texts(".questions h3")).toEqual(fixture(name).sections.map((section) => `${section.id}. ${section.title}`));
    expect(document.querySelectorAll(".questions tbody tr")).toHaveLength(19);
    expect(texts("#cards h3")).toEqual([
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
    expect(document.querySelector(".fresh b")!.textContent).toBe("No run yet");
    expect(document.querySelector("h1 .flag")).toBeNull();
    expect(document.getElementById("featured")).toBeNull();
    expect(texts("#history .definition")).toContain("Forecast history will appear after the first run.");
    expect(document.getElementById("implied")).toBeNull();
    expect(screen.getByRole("button", { name: "Download" })).toHaveProperty("disabled", true);
    expect(new Set(texts("#cards .row-value"))).toEqual(new Set(["—"]));
    fireEvent.click(cardRow(0, 0));
    expect(views()).toEqual(["Forecasts", "Definition"]);
    expect(content().textContent).toBe("Awaiting the first forecast for this question.");
  });
});

describe("the synthetic preview", () => {
  it("is labelled as example data", () => {
    show("SURVEY.synthetic");
    expect(document.querySelector("h1 .flag")!.textContent).toBe("Example data");
    expect(document.querySelector(".fresh .flag")).toBeNull();
    expect(texts(".history-chart .chart-axis")).toEqual(["Example"]);
    expect(document.querySelector('[data-methodology-change="sees-last-forecast"]')).toBeNull();
    expect(texts("#implied h3")).toEqual(["Expert AGI by 2050", "AI catastrophe by 2050"]);
    expect(texts("#implied .row-value")).toEqual(["50%", "50%"]);
  });
});

describe("with a history of runs", () => {
  it("shows the latest run in the header, the featured forecast, the cards and the table", () => {
    show("SURVEY.history");
    expect(document.querySelector(".fresh")!.textContent).toBe("Last run 27 Nov 2026·Runs weekly, Friday·2 models");
    expect(document.querySelector("#featured .value")!.textContent).toBe("38.5%");
    expect(document.querySelector("#featured .say")!.textContent).toBe("Up 5 points since 20 Nov 2026");
    expect(texts(".row-label, .row-value", cardRow(0, 0))).toEqual(["2027", "20.5%"]);
    expect(texts(".row-note", cardRow(1, 0))[0]).toMatch(/^[\d.]+%–[\d.]+%$/);
    // Index points have no bounded scale: no bars.
    expect(document.querySelectorAll("#cards .forecast-card")[2]!.querySelector(".bar")).toBeNull();
    expect(texts("td", questionRow("Q3.2")).slice(1)).toEqual(["38.5%", "30%–47%", "+5 pp"]);
  });

  it("says the method changed when a change lies inside the week", () => {
    const data = fixture("SURVEY.history");
    const last = data.runs.at(-1)!;
    const before = structuredClone(last);
    before.id = "20261204T020000.000000Z";
    before.date = "2026-12-04";
    const after = structuredClone(last);
    after.id = "20261211T020000.000000Z";
    after.date = "2026-12-11";
    after.answers["Q3.2"]!.probability = 40;
    data.runs.push(before, after);
    render(<App survey={data} now={Date.parse("2026-12-12")} />);
    expect(document.querySelector("#featured .say")!.textContent).toBe("Up 1.5 points since 4 Dec 2026 · Methodology change (8 Dec 2026)");
  });

  it("marks a late update", () => {
    render(<App survey={fixture("SURVEY.history")} now={Date.parse("2026-12-08T12:00:00Z")} />);
    expect(texts(".fresh .flag")).toEqual(["Update is late"]);
  });

  it("expands and collapses the weekly summary dropdown and opens linked questions", () => {
    show("SURVEY.history");
    const section = document.getElementById("weekly-summary")!;
    const toggle = section.querySelector<HTMLButtonElement>(".weekly-summary-toggle")!;
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(document.getElementById("weekly-summary-body")).toBeNull();
    expect(toggle.textContent).toContain("Weekly summary · 2026-11-20 → 2026-11-27");
    expect(toggle.textContent).toContain("panel nudged 2030 fast-year odds up");

    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    const body = document.getElementById("weekly-summary-body")!;
    expect(body.textContent).toContain("incremental gains in autonomous coding agents");
    expect(texts(".weekly-summary-item strong", body)).toEqual(["Autonomous AI R&D benchmarks", "Fast-year trajectory through 2030"]);
    expect(body.textContent).toContain("Synthesized from panel rationales by Example Alpha.");

    // Clicking a question chip opens that question's dialog.
    fireEvent.click(within(body).getByRole("button", { name: /^Open Q3\.2/ }));
    expect(dialog().open).toBe(true);
    expect(document.getElementById("question-id")!.textContent).toBe("Q3.2 · Fast years");
    fireEvent.click(document.getElementById("question-close")!);
    expect(dialog().open).toBe(false);

    fireEvent.click(toggle);
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(document.getElementById("weekly-summary-body")).toBeNull();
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
    render(<App survey={data} now={NOW} />);
    fireEvent.click(document.querySelector<HTMLButtonElement>(".weekly-summary-toggle")!);
    const picker = document.getElementById("weekly-summary-select") as HTMLSelectElement;
    expect([...picker.options].map((opt) => opt.textContent)).toEqual(["2026-11-20 → 2026-11-27", "2026-11-13 → 2026-11-20"]);
    fireEvent.change(picker, { target: { value: olderArm.id } });
    expect(document.getElementById("weekly-summary-body")!.textContent).toContain("Prior week overview text.");
  });

  it("draws dots only (no connecting line), date hairlines, and one hover target per date", () => {
    show("SURVEY.history");
    const chart = document.querySelector("#history .history-chart")!;
    expect(chart.getAttribute("viewBox")).toBe("0 0 760 230");
    expect(chart.querySelector("polyline")).toBeNull();
    expect(chart.querySelectorAll(".chart-date-line")).toHaveLength(5);
    expect(texts(".chart-axis", chart)).toEqual(["29 Oct 2026", "27 Nov 2026"]);
    const targets = [...chart.querySelectorAll(".cluster-target")];
    expect(targets.map((rect) => rect.getAttribute("aria-label"))).toEqual([
      "29 Oct 2026 · Compare forecasts",
      "6 Nov 2026 · Compare forecasts",
      "13 Nov 2026 · Compare forecasts",
      "20 Nov 2026 · Compare forecasts",
      "27 Nov 2026 · Compare forecasts",
    ]);
    // Per run: a dark dot for the ensemble, plus grey dots only for paired runs (>1 arm).
    expect(chart.querySelectorAll(".chart-dot-ensemble")).toHaveLength(5);
    expect(chart.querySelectorAll(".chart-dot-arm")).toHaveLength(2 + 2);
    expect(chart.querySelectorAll("circle")).toHaveLength(5 + 4);
    expect(texts("#history .chart-legend span")).toEqual(["Ensemble forecast", "Condition ensembles (paired runs)", "Methodology change (8 Dec 2026)"]);
    // Hovering a date renders the active dashed guide and focus halo ring (matching AIRO).
    expect(chart.querySelector(".chart-active-line")).toBeNull();
    fireEvent.pointerEnter(targets[3]!);
    expect(chart.querySelectorAll(".chart-active-line")).toHaveLength(1);
    expect(chart.querySelectorAll(".chart-active-ring")).toHaveLength(1);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(chart.querySelector(".chart-active-line")).toBeNull();
    expect(chart.querySelector(".chart-active-ring")).toBeNull();
  });

  it("shows the history as a table", () => {
    show("SURVEY.history");
    fireEvent.click(within(document.getElementById("history")!).getByText("Table"));
    expect(texts("#history tbody tr").at(-1)).toBe("27 Nov 2026" + "38.5%" + "Sees last forecast");
    expect(texts("#history tbody tr").at(-2)).toBe("20 Nov 2026" + "33.5%" + "Full web access and FRI domain excluded");
  });

  it("draws the red Dec 8 methodology-change line today, between Dec 4 and Dec 11+, and adapts label placement", () => {
    show("SURVEY.history");
    const today = document.querySelector<SVGGElement>('g[data-methodology-change="sees-last-forecast"]');
    expect(today).not.toBeNull();
    expect(Number(today!.querySelector("line")!.getAttribute("x1"))).toBeLessThanOrEqual(710);
    // The featured chart marks the change only between two of its runs.
    expect(document.querySelector("#featured svg")!.textContent).not.toContain("Methodology change");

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
    render(<App survey={withDec11} now={NOW} />);
    const marker = document.querySelector<SVGGElement>('g[data-methodology-change="sees-last-forecast"]');
    expect(marker).not.toBeNull();
    const line = marker!.querySelector("line")!;
    expect(line.getAttribute("stroke")).toBe("#cf222e");
    expect(line.getAttribute("stroke-dasharray")).toBe("4 3");
    expect(document.querySelector("#featured svg")!.textContent).toContain("Methodology change");
    expect(texts("#history .chart-legend span")).toContain("Methodology change (8 Dec 2026)");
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
    fireEvent.blur(marker!);
    expect(tooltip.hidden).toBe(true);
    const dec11Marker = marker!;
    const dec11LineX = Number(line.getAttribute("x1"));
    const targets = [...document.querySelectorAll("#history .cluster-target")];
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
    render(<App survey={withFuture} now={NOW} />);
    expect(document.querySelector<SVGTextElement>('g[data-methodology-change="sees-last-forecast"] text')!.getAttribute("text-anchor")).toBe("start");

    // When nearby dots sit near the top of the chart, the label drops to the bottom band.
    cleanup();
    const highProb = structuredClone(withDec11);
    for (const run of highProb.runs) {
      if (run.date === "2026-12-04" || run.date === "2026-12-11") run.answers["Q3.2"]!.probability = 88;
    }
    render(<App survey={highProb} now={NOW} />);
    const lowLabelY = Number(document.querySelector<SVGTextElement>('g[data-methodology-change="sees-last-forecast"] text')!.getAttribute("y"));
    expect(lowLabelY).toBeGreaterThan(140);
  });

  it("compares the models of both historical paired runs and sees-last-forecast runs in the chart's tooltip", () => {
    show("SURVEY.history");
    const tooltip = document.getElementById("forecast-tooltip")!;
    const targets = document.querySelectorAll("#history .cluster-target");
    expect(tooltip.hidden).toBe(true);
    fireEvent.pointerEnter(targets[4]!);
    expect(tooltip.hidden).toBe(false);
    expect(texts(".label, strong", tooltip)).toEqual(["27 Nov 2026", "Ensemble · 38.5%"]);
    expect(texts("thead th", tooltip)).toEqual(["Model", "Sees last forecast"]);
    expect(texts("tbody th", tooltip)).toEqual(["Example Alpha", "example/beta", "Ensemble"]);
    // Historical paired run still renders both Full web access and FRI domain excluded columns.
    fireEvent.pointerEnter(targets[3]!);
    expect(texts(".label, strong", tooltip)).toEqual(["20 Nov 2026", "Median across ensembles · 33.5%"]);
    expect(texts("thead th", tooltip)).toEqual(["Model", "Full web access", "FRI domain excluded"]);
    fireEvent.pointerEnter(targets[0]!);
    expect(texts("strong, small", tooltip)).toEqual(["Historical ensemble · 20%", "AIRO five-prompt average per model, then median across models"]);
    fireEvent.pointerEnter(targets[1]!);
    expect(texts("thead th", tooltip)).toEqual(["Model", "Earlier run (access unrecorded)"]);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(tooltip.hidden).toBe(true);
  });

  it("opens a question from its card with its value, history, forecasts, definition and rationales", () => {
    show("SURVEY.history");
    fireEvent.click(cardRow(0, 1));
    expect(dialog().open).toBe(true);
    expect(location.search).toBe("?question=Q3.2");
    expect(document.getElementById("question-id")!.textContent).toBe("Q3.2 · Fast years");
    expect(texts("#question-dialog .question-head .value, #question-dialog .question-head .meta")).toEqual(["38.5%", "Ensemble forecast · last updated 27 Nov 2026"]);
    expect(dialog().querySelectorAll(".history-chart .chart-dot-ensemble")).toHaveLength(5);
    expect(views()).toEqual(["Forecasts", "Definition", "Rationales"]);
    expect(texts("details summary", content())).toEqual(["20 Nov 2026", "13 Nov 2026", "6 Nov 2026", "29 Oct 2026 · Historical forecasts"]);

    fireEvent.click(screen.getByText("Definition"));
    expect(texts("h3", content())).toEqual(["Answer format", "Resolution", "Section definitions"]);

    fireEvent.click(screen.getByText("Rationales"));
    expect(texts(".model-choices button", content())).toEqual(["Example Alpha", "example/beta"]);
    expect(texts(".rationale-columns h3", content())).toEqual(["Sees last forecast"]);
    const before = texts(".survey-text", content());
    fireEvent.click(within(content()).getByText("example/beta"));
    expect(texts(".survey-text", content())).not.toEqual(before);

    fireEvent.click(document.getElementById("question-close")!);
    expect(dialog().open).toBe(false);
    expect(document.activeElement).toBe(document.querySelectorAll("#cards .details")[0]);
  });

  it("shows a quantile question's interval", () => {
    show("SURVEY.history");
    fireEvent.click(cardRow(1, 0));
    expect(document.getElementById("question-id")!.textContent).toMatch(/^Q1\.1 · /);
    expect(document.querySelector("#question-dialog .question-head .meta")!.textContent).toMatch(/· P10–P90 · [\d.]+%–[\d.]+%$/);
  });

  it("steps through all 19 questions without adding Back steps, and Back closes the dialog", async () => {
    show("SURVEY.history");
    const steps = history.length;
    fireEvent.click(questionRow("Q1.1").querySelector(".question-trigger")!);
    expect(history.length).toBe(steps + 1);
    expect(texts(".question-steps")).toEqual(["1 of 19NextQ1.2 · AL5 share, end of 2030"]);
    fireEvent.click(within(dialog()).getByText("Q1.2 · AL5 share, end of 2030"));
    expect(document.getElementById("question-id")!.textContent).toMatch(/^Q1\.2 · /);
    expect(location.search).toBe("?question=Q1.2");
    expect(history.length).toBe(steps + 1);
    fireEvent.click(within(dialog()).getByText("Q1.1 · AL5 share, end of 2027"));
    expect(location.search).toBe("?question=Q1.1");
    history.back();
    await waitFor(() => expect(dialog().open).toBe(false));
    expect(location.search).toBe("");
  });

  it("opens the question its address names", () => {
    navigate("/forecasts?question=Q4.2", { replace: true });
    show("SURVEY.history");
    expect(dialog().open).toBe(true);
    expect(document.getElementById("question-id")!.textContent).toMatch(/^Q4\.2 · /);
    fireEvent.click(document.getElementById("question-close")!);
    expect(location.pathname + location.search).toBe("/forecasts");
  });

  it("opens a question from anywhere in its table row, and from the button in it", async () => {
    show("SURVEY.history");
    const row = questionRow("Q5.3");
    fireEvent.click(row.querySelectorAll("td")[2]!);
    expect(document.getElementById("question-id")!.textContent).toMatch(/^Q5\.3 · /);
    fireEvent.click(document.getElementById("question-close")!);
    expect(document.activeElement).toBe(row.querySelector(".question-trigger"));
    await waitFor(() => expect(location.search).toBe(""));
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
    fireEvent.click(cardRow(0, 0));
    fireEvent.click(screen.getByText("Definition"));
    expect(content().querySelectorAll("p").length).toBeGreaterThan(2);
    expect(content().innerHTML).not.toMatch(/\*\*|\]\(http/);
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
    fireEvent.click(screen.getByRole("button", { name: "Download" }));
    expect(names).toEqual(["rsi-forecasts.csv"]);
    const lines = (await blobs[0]!.text()).split("\r\n");
    expect(lines[0]).toBe('"run","date","web_access","model","question","probability","p10","p50","p90","section_rationale","method","question_rationales_by_prompt"');
    expect(lines.filter((line) => line.includes('"median-across-ensembles"')).length).toBe(18 + 19 + 19 + 19);
    cleanup();
    show("SURVEY.synthetic");
    fireEvent.click(screen.getByRole("button", { name: "Download" }));
    expect(names).toEqual(["rsi-forecasts.csv", "rsi-example.csv"]);
  });
});

describe("the Data and About pages", () => {
  it("offer the download, the prompt and the llms.txt text", () => {
    navigate("/data", { replace: true });
    show("SURVEY.history");
    expect(document.querySelector(".nav [aria-current='page']")!.textContent).toBe("Data");
    expect(texts(".page h2")).toEqual(["Download", "Prompt", "Files", "llms.txt"]);
    expect(screen.getByText("Download rsi-forecasts.csv")).toBeTruthy();
    expect(texts(".files code")).toEqual(["rsi-forecasts.csv"]);
    const [prompt, llms] = texts("pre.text");
    expect(prompt!.split("\n")[0]).toBe("I attached rsi-forecasts.csv, downloaded from https://rsi.forecastingresearch.org/data.");
    expect(llms).toContain("> Runs weekly, Friday. Last run: 27 Nov 2026. Models in the latest run: Example Alpha, example/beta.");
  });

  it("states the method and the models in the latest run", () => {
    navigate("/about", { replace: true });
    show("SURVEY.history");
    expect(texts(".page h2")).toEqual(["What RSI is", "Models", "Method"]);
    expect(texts(".page .table td")).toEqual(["Example Alpha", "example/beta"]);
    expect(texts(".page li")[0]).toContain("Starting December 8, 2026, each weekly run asks up to four frontier LLMs");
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
    render(<App survey={old} now={NOW} />);
    expect(document.getElementById("weekly-summary")).toBeNull();
    fireEvent.click(cardRow(0, 1));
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
