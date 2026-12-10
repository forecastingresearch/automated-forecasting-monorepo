// The page, rendered from the data the Python build makes. The snapshots are
// the markup a visitor gets; a change to them is a change a visitor sees.
import { navigate } from "@fri/dashboard-ui/shell";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { App } from "../src/App.tsx";
import { fixture, type FixtureName, weightedFrom } from "./fixtures.ts";

afterEach(() => {
  cleanup();
  navigate("/", { replace: true });
});

const show = (name: FixtureName, address = "/forecasts") => {
  navigate(address, { replace: true });
  return render(<App blob={fixture(name)} />);
};
const texts = (selector: string, root: ParentNode = document) => [...root.querySelectorAll(selector)].map((node) => node.textContent);
const card = (id: string) => document.getElementById(id)!;
const pressed = (root: ParentNode = document.querySelector(".page")!) => texts('button[aria-pressed="true"]', root);
const dialog = () => document.querySelector<HTMLDialogElement>("#question-dialog")!;
const content = () => document.querySelector<HTMLElement>("#question-content")!;
const address = () => location.pathname + location.search;
/** The first control with this text: the Headline section's, where both sections have one. */
const press = (name: string) => fireEvent.click(screen.getAllByRole("button", { name })[0]!);

describe.each(["EEAI.empty", "EEAI.synthetic"] as const)("the page for %s", (name) => {
  it("renders the markup visitors get", async () => {
    const { container } = show(name);
    await expect(container.innerHTML.replaceAll("><", ">\n<")).toMatchFileSnapshot(`snapshots/${name}.html`);
  });
});

describe("the forecasts", () => {
  it("start conditional on AI progress, long-term, at 2050", () => {
    show("EEAI.synthetic");
    expect(pressed()).toEqual(["Conditional on AI progress", "Long-term", "Current", "Current", "Chart"]);
    expect(document.querySelector(".fresh")!.textContent).toBe("Last run 11 Nov 2026·No fixed schedule·2 models");
    expect(document.querySelector("h1 .flag")!.textContent).toBe("Example data");
    expect(texts("#featured .when, #featured .value, #featured .meta, #featured .say")).toEqual([
      "2045 to 2050",
      "2.6%",
      "Ensemble forecast · moderate progress · per year",
      "Slow 1.9% · Rapid 3.8%",
    ]);
    expect(texts(".page h2")).toEqual(["Real GDP growth 2045 to 2050", "Headline indicators", "Other indicators", "AI progress End of 2030"]);
    expect(texts(".row-label, .row-value", card("lfpr"))).toEqual(["Slow", "62.1%", "Moderate", "62.8%", "Rapid", "64.0%"]);
    // One chart for the featured forecast and one for each of the 15 questions.
    expect(document.querySelectorAll(".eeai-chart svg")).toHaveLength(16);
  });

  it("keep every setting in the address, with no Back step", () => {
    show("EEAI.synthetic");
    const steps = history.length;
    press("Unconditional");
    expect(address()).toBe("/forecasts?shown=uncond");
    expect(texts(".row-label", card("gdp"))).toEqual(["Ensemble forecast"]);
    expect(texts(".row-note", card("gdp"))[0]).toMatch(/^80% range: [\d.]+% to [\d.]+%$/);
    expect(texts(".section-legend")[0]).toContain("Ensemble forecast, unconditional");

    press("Near-term");
    expect(address()).toBe("/forecasts?shown=uncond&horizon=near");
    expect(texts(".when", card("gdp"))).toEqual(["2025 to 2030"]);

    press("History");
    expect(address()).toBe("/forecasts?shown=uncond&horizon=near&history=headline");
    expect(pressed()).toEqual(["Unconditional", "Near-term", "History", "Current", "Chart"]);
    fireEvent.change(screen.getByLabelText("Forecast for"), { target: { value: "2028" } });
    expect(address()).toBe("/forecasts?shown=uncond&horizon=near&history=headline&year=2028");
    expect(texts(".when", card("gdp"))).toEqual(["2023 to 2028"]);
    expect(texts(".section-head .sub")).toEqual(["Ensemble forecast by run"]);
    expect(card("gdp").querySelector(".eeai-chart svg")!.getAttribute("aria-label")).toBe("Real GDP growth: ensemble forecast for 2028 by run");

    // A new term starts at its last year.
    press("Long-term");
    expect(address()).toBe("/forecasts?shown=uncond&history=headline");
    expect(history.length).toBe(steps);
  });

  it("call the headline statistic the ensemble forecast on every page and in the dialog", () => {
    for (const where of ["/forecasts", "/forecasts?shown=uncond", "/forecasts?question=gdp", "/data", "/about"]) {
      show("EEAI.synthetic", where);
      const text = document.body.textContent!;
      expect(text).toContain("nsemble forecast");
      expect(text).not.toMatch(/model median|panel median|model panel|ensemble median|model ensemble|run of|method changed|methodology change/i);
      cleanup();
    }
  });

  it("show the probability of each AI progress scenario, with n beside the human figures", () => {
    show("EEAI.synthetic");
    const progress = card("ai-progress");
    expect(texts(".when", progress)).toEqual(["End of 2030"]);
    expect(texts("figcaption", progress)).toEqual([
      "Ensemble forecastlast updated 11 Nov 2026",
      "SuperforecastersOct 2025–Feb 2026 · n=38",
      "Full human panelOct 2025–Feb 2026 · n=555",
    ]);
    // The ensemble's shares are printed as stored: they sum to 100.
    expect([...progress.querySelectorAll(".scenario-bar")].map((bar) => bar.getAttribute("aria-label"))).toEqual([
      "Ensemble forecast. Slow progress 21.65%, Moderate progress 57.6%, Rapid progress 20.75%",
      "Superforecasters. Slow progress 45.0%, Moderate progress 42.4%, Rapid progress 12.6%",
      "Full human panel. Slow progress 40.6%, Moderate progress 42.2%, Rapid progress 17.2%",
    ]);
    expect(texts(".scenario-bar button", progress).slice(0, 3)).toEqual(["21.65%", "57.6%", "20.75%"]);
    fireEvent.click(within(progress).getByText("Table"));
    expect(texts("thead th", progress)).toEqual([
      "Probability",
      "Model forecastslast updated 11 Nov 2026",
      "Human forecastsOct 2025–Feb 2026",
      "Ensemble forecast",
      "Model A",
      "Model B",
      "Superforecasters",
      "Full human panel",
    ]);
    expect(texts("tbody tr", progress)[0]).toBe("Slow progress" + "21.65%" + "23.1%" + "20.2%" + "45.0%n=38" + "40.6%n=555");
  });
});

describe("the question dialog", () => {
  it("opens the question its address names, with its forecasts by target year", () => {
    show("EEAI.synthetic", "/forecasts?question=gdp");
    expect(dialog().open).toBe(true);
    expect(texts("#question-id, #question-title, #question-dialog .value, #question-dialog .meta")).toEqual([
      "Economic Activity",
      "Real GDP growth 2045 to 2050",
      "2.6%",
      "Ensemble forecast · moderate progress · last updated 11 Nov 2026",
    ]);
    expect(texts("#question-views button")).toEqual(["Forecasts", "Definition", "Rationales", "Scenarios"]);
    expect(texts("thead th:first-child", content())).toEqual(["2027", "2028", "2029", "2030", "2050"]);
    expect(texts(".source-group", content().querySelectorAll("table")[3]!)).toEqual(["Model forecastslast updated 11 Nov 2026", "Human forecastsOct 2025–Feb 2026"]);
    expect(texts("tr:not(.source-group) > :first-child", content().querySelectorAll("table")[3]!)).toEqual([
      "2030",
      "Ensemble forecast",
      "Model A",
      "Model B",
      "Superforecasters",
      "Full human panel",
    ]);
    // Every human figure names its number of respondents.
    const human = texts("tbody:last-child td", content().querySelectorAll("table")[3]!);
    expect(human).toHaveLength(8);
    for (const cell of human) expect(cell).toMatch(/n=\d+$/);

    fireEvent.click(document.getElementById("question-close")!);
    expect(dialog().open).toBe(false);
    expect(address()).toBe("/forecasts");
  });

  it("steps through the 15 questions on one tab without adding Back steps, and Back closes it", async () => {
    show("EEAI.synthetic");
    const steps = history.length;
    fireEvent.click(card("gdp").querySelector(".details")!);
    expect(history.length).toBe(steps + 1);
    expect(texts(".question-steps")).toEqual(["1 of 15NextLabor force participation"]);
    fireEvent.click(within(dialog()).getByText("Rationales"));
    expect(texts(".model-choices button, .rationale-columns h3", content())).toEqual(["Model A", "Model B", "Rationale"]);
    fireEvent.click(within(dialog()).getByText("Labor force participation"));
    expect(address()).toBe("/forecasts?question=lfpr");
    expect(document.getElementById("question-title")!.textContent).toBe("Labor force participation Beginning of 2050");
    expect(pressed(dialog())).toEqual(["Rationales", "Model A"]);
    expect(history.length).toBe(steps + 1);
    history.back();
    await waitFor(() => expect(dialog().open).toBe(false));
    expect(address()).toBe("/forecasts");
  });
});

describe("the Data and About pages", () => {
  it("list the files of the download and how they join", () => {
    show("EEAI.synthetic", "/data");
    expect(texts(".files code")).toEqual([
      "README.md",
      "forecasts.csv",
      "rationales.csv",
      "ai_progress.csv",
      "human_forecasts.csv",
      "questions.json",
      "history.csv",
      "baseline.json",
      "runs/",
    ]);
    expect(texts(".files li")[1]).toContain("the ensemble forecast is not stored");
    expect(texts(".files li")[6]).toBe("history.csv" + "has the series each chart starts from (baseline from the original survey)");
    expect(texts(".files ~ .definition, .files ~ * .definition").join()).toContain("question (with horizon) in human_forecasts.csv");
    expect(screen.getByRole("link", { name: "Download eeai-data.zip" }).getAttribute("href")).toBe("/eeai-data.zip");
    expect(texts(".page h2")).toEqual(["Download", "Prompt", "Files", "llms.txt"]);
  });

  it("say what EEAI is, how it forecasts and which models ran", () => {
    show("EEAI.synthetic", "/about");
    expect(texts(".page h2")).toEqual(["What EEAI is", "Models", "Method"]);
    // The example runs combine the models by the median.
    expect(texts(".page li").slice(0, 2)).toEqual([
      "Each run asks up to four models, one per model family, chosen by the Epoch Capabilities Index.",
      "The ensemble forecast is the median of the models' forecasts.",
    ]);
    expect(document.querySelectorAll(".page li")).toHaveLength(6);
    expect(texts(".page td")).toEqual(["Model A", "Model B"]);
  });

  it("date the weighted mean from its first run, on About and in a History view", () => {
    const blob = weightedFrom(fixture("EEAI.synthetic"), 1);
    navigate("/about", { replace: true });
    const { unmount } = render(<App blob={blob} />);
    expect(texts(".page li")[1]).toMatch(/^From 11 Nov 2026 the ensemble forecast is a weighted mean of the models' forecasts\./);
    expect(texts(".page li")[2]).toBe("Before 11 Nov 2026 the ensemble forecast is the median of the models' forecasts.");
    unmount();
    navigate("/forecasts?history=headline", { replace: true });
    render(<App blob={blob} />);
    expect(texts(".section-head .sub")).toEqual(["Ensemble forecast by run · Methodology update: 11 Nov 2026"]);
  });
});

describe("before the first run", () => {
  it("says so and offers nothing to download", () => {
    show("EEAI.empty");
    expect(document.querySelector(".fresh b")!.textContent).toBe("No run yet");
    expect(document.querySelector("h1 .flag")).toBeNull();
    expect(texts(".page .empty")).toEqual(["No forecasts yet" + "The first run will fill this page."]);
    expect(document.querySelector(".eeai-chart")).toBeNull();
    expect(screen.getByRole("button", { name: "Download" })).toHaveProperty("disabled", true);
  });

  it("lists only the files a download would hold", () => {
    show("EEAI.empty", "/data");
    expect(texts(".files code")).toEqual(["README.md", "forecasts.csv", "rationales.csv", "ai_progress.csv", "questions.json", "history.csv"]);
  });

  it("still draws the human panel's forecasts", () => {
    const { human, human_extracted_on } = fixture("EEAI.synthetic");
    navigate("/forecasts", { replace: true });
    render(<App blob={{ ...fixture("EEAI.empty"), human, human_extracted_on }} />);
    expect(texts(".page .empty")).toEqual(["No forecasts yet" + "The first run will fill this page."]);
    expect(texts(".row-value", card("gdp"))).toEqual(["–", "–", "–"]);
    expect(texts("figcaption", card("ai-progress"))).toEqual(["SuperforecastersOct 2025–Feb 2026 · n=38", "Full human panelOct 2025–Feb 2026 · n=555"]);
  });
});
