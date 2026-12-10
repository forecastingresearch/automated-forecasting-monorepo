// The page, rendered from the data the Python builders make. The snapshots are
// the markup a visitor gets; a change to them is a change a visitor sees.
import { navigate } from "@fri/dashboard-ui/shell";
import { cleanup, fireEvent, render, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App, oldLink } from "../src/App.tsx";
import { AxesPanel } from "../src/Axes.tsx";
import { type AiroData, airoData, type Blobs, DataProvider, NO_BLOBS } from "../src/data.ts";
import { LiveGraph1 } from "../src/Graph1.tsx";
import { CalibrationChart, g3Series } from "../src/Graph4.tsx";
import { RationaleSources } from "../src/Rationales.tsx";
import { FEATURED } from "../src/site.ts";
import { blobs, data, type State } from "./fixtures.ts";

/** The day after each fixture's last run, so no update is late. */
const NOW = { tracked: Date.parse("2026-09-19T12:00:00Z"), current: Date.parse("2026-09-11T12:00:00Z") };
const PATHS = { forecasts: "/forecasts", capability: "/forecasts/capability", policy: "/forecasts/policy", data: "/data", about: "/about" };

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  navigate("/", { replace: true });
});

const show = (state: State, path = "/forecasts") => {
  navigate(path, { replace: true });
  return render(<App data={data(state)} now={NOW[state]} />);
};
const showData = (value: AiroData, path = "/forecasts") => {
  navigate(path, { replace: true });
  return render(<App data={value} now={NOW.current} />);
};
const texts = (selector: string, root: ParentNode = document) => [...root.querySelectorAll(selector)].map((node) => node.textContent);
const card = (id: string) => document.getElementById(id) as HTMLElement;
const group = (label: string, root: ParentNode = document) => within(root.querySelector<HTMLElement>(`[role=group][aria-label="${label}"]`)!);
const dialog = () => document.querySelector<HTMLDialogElement>("#question-dialog")!;
const views = () => texts("#question-views button");
const tips = () => [...document.querySelectorAll<HTMLElement>(".ui-tip")];
const strips = () => [...document.querySelectorAll<SVGRectElement>("rect[data-forecast-date]")];

type Timeline = NonNullable<Blobs["TIMELINE"]>;
/** Add a run that repeats each question's first values; a question in `skip` was not asked. */
function addRun(tl: Timeline, snapshot: { date: string; label: string; panel: string[] }, skip: string[] = []) {
  tl.snapshots.push({ ...tl.snapshots[0]!, ...snapshot });
  for (const q of tl.questions) {
    const asked = !skip.includes(q.id);
    for (const h of q.horizons) {
      const at = q.median[h]!.findIndex((v) => v != null);
      q.median[h]!.push(asked ? q.median[h]![at]! : null);
      q.rerun[h]!.push(null);
      for (const s of q.series) {
        s.ps[h]!.push(asked ? s.ps[h]![at]! : null);
        s.lo[h]!.push(asked ? s.lo[h]![at]! : null);
        s.hi[h]!.push(asked ? s.hi[h]![at]! : null);
        s.draws[h]!.push(asked ? s.draws[h]![at]! : null);
      }
    }
  }
}

describe.each(["tracked", "current"] as const)("the page for the %s data", (state) => {
  it.each(Object.entries(PATHS))("renders the %s page as visitors get it", async (name, path) => {
    const { container } = show(state, path);
    await expect(container.innerHTML.replaceAll("><", ">\n<")).toMatchFileSnapshot(`snapshots/${state}.${name}.html`);
  });
});

describe("the shell", () => {
  it("has the title, the pages, the three views, the download and the footer", () => {
    show("current");
    expect(document.querySelector("h1")!.textContent).toBe("Automated AI Risk Outlook");
    expect(document.body.textContent).not.toMatch(/\bbeta\b/i);
    expect(texts(".topbar .nav a")).toEqual(["Forecasts", "Data", "Whitepaper ↗", "About"]);
    expect(texts(".views a")).toEqual(["Overview", "Capability", "Policy levers"]);
    expect(texts(".fresh > b, .fresh > span:not(.dot)")).toEqual(["Last run 10 Sep 2026", "Runs Tuesdays and Fridays", "4 models"]);
    const download = document.querySelector(".topbar a.download")!;
    expect(download.getAttribute("href")).toBe("/redlines-data.zip");
    expect(download.getAttribute("download")).toBe("airo-data.zip");
    expect(document.querySelector("footer")!.textContent).toContain("airo@forecastingresearch.org");
  });

  it("moves between the views and the pages by address", () => {
    show("current");
    expect(card("timeline")).not.toBeNull();
    fireEvent.click(within(document.querySelector<HTMLElement>(".views")!).getByText("Capability"));
    expect(location.pathname).toBe("/forecasts/capability");
    expect(card("eci")).not.toBeNull();
    expect(card("timeline")).toBeNull();
    fireEvent.click(within(document.querySelector<HTMLElement>(".views")!).getByText("Policy levers"));
    expect(location.pathname).toBe("/forecasts/policy");
    expect(card("policy")).not.toBeNull();
    fireEvent.click(within(document.querySelector<HTMLElement>(".topbar .nav")!).getByText("About"));
    expect(location.pathname).toBe("/about");
    expect(texts("main h2")).toEqual(["What AIRO is", "Models", "Method", "Questions and answers", "Coherence check", "Full prompt"]);
  });

  it("sends a link from before the page addresses to the same place", () => {
    expect(oldLink("/")).toBeNull();
    expect(oldLink("/forecasts?horizon=2050")).toBeNull();
    expect(oldLink("/?tab=forecasts")).toBe("/forecasts");
    expect(oldLink("/?tab=nonsense")).toBe("/forecasts");
    expect(oldLink("/?tab=capability")).toBe("/forecasts/capability");
    expect(oldLink("/?tab=capability&cap=fwd6mo&q=loss:bio&h=2050")).toBe("/forecasts/capability?q=loss%3Abio&horizon=2050");
    expect(oldLink("/?tab=conditional")).toBe("/forecasts/policy");
    expect(oldLink("/?tab=conditional&q=disempowerment&h=2050")).toBe("/forecasts/policy?q=disempowerment&horizon=2050");
    expect(oldLink("/?tab=faq")).toBe("/about");
    expect(oldLink("/?tab=faq&faq=elicit,prompt")).toBe("/about#faq-elicit");
    // The FAQ tab's name until 2026-09-08.
    expect(oldLink("/?tab=trust")).toBe("/about");
  });

  it("draws the shell alone when the page carries no data", () => {
    for (const path of Object.values(PATHS)) {
      showData(airoData(NO_BLOBS), path);
      expect(document.querySelector("h1")).not.toBeNull();
      expect(document.querySelector(".fresh b")!.textContent).toBe("No run yet");
      expect(document.querySelector("footer")).not.toBeNull();
      cleanup();
    }
  });

  it("says a card is waiting when its blob has no complete run", () => {
    show("tracked");
    expect(card("ladder-deaths").textContent).toContain("Awaiting a complete four-model run under the revised counting rules.");
  });
});

describe("the overview", () => {
  it("opens on 2030 and keeps the horizon in the address", () => {
    show("current");
    const horizon = group("Horizon", document.querySelector(".page-controls")!);
    expect(horizon.getByText("by end of 2030").getAttribute("aria-pressed")).toBe("true");
    expect(texts("#timeline h3")).toEqual(["AI catastrophe by end of 2030"]);
    expect(texts("#timeline .figures .value, #timeline .figures .meta")).toEqual(["0.53%", "Ensemble forecast · last updated 10 Sep 2026"]);
    fireEvent.click(horizon.getByText("by end of 2050"));
    expect(location.search).toBe("?horizon=2050");
    // The horizon is in the title alone; the figure's label does not repeat it.
    expect(texts("#timeline .when")).toEqual(["by end of 2050"]);
    expect(texts("#timeline .figures .meta")).toEqual(["Ensemble forecast · last updated 10 Sep 2026"]);
    expect(texts("#ladder-deaths .when")).toEqual(["by end of 2050"]);
    fireEvent.click(horizon.getByText("within 6 months"));
    expect(location.search).toBe("?horizon=6mo");
    fireEvent.click(horizon.getByText("by end of 2030"));
    expect(location.search).toBe("");
  });

  it("shows the same series as a table", () => {
    show("current");
    fireEvent.click(within(card("timeline")).getByText("Table"));
    expect(texts("#timeline thead")).toEqual(["RunEnsemble forecast"]);
    expect(texts("#timeline tbody tr")).toEqual(["10 Sep 20260.53%"]);
  });

  it("draws the question the list names: expected deaths on the severity axis", () => {
    show("current");
    fireEvent.click(within(document.querySelector<HTMLElement>(".question-list")!).getByText("Biorisk"));
    expect(location.search).toBe("?q=loss%3Abio");
    expect(texts("#timeline h3")).toEqual(["Biorisk by end of 2030"]);
    expect(texts("#timeline .figures .meta")).toEqual(["Ensemble forecast · expected deaths, a lower bound · last updated 10 Sep 2026"]);
    expect(card("timeline").querySelector('[aria-label="Scale"]')).toBeNull();
    expect(strips()).toHaveLength(1);
    expect(texts("#timeline svg text")).toContain("Extinction");
  });

  it("keeps the scale in the address", () => {
    show("current");
    fireEvent.click(group("Scale", card("timeline")).getByText("Log"));
    expect(location.search).toBe("?scale=log");
    expect(texts("#timeline svg text")).toContain("0.01%");
    fireEvent.click(group("Scale", card("timeline")).getByText("Linear"));
    expect(location.search).toBe("");
  });

  it("shows a date's prompts and models on hover, pins on click, and closes on Escape", () => {
    show("current");
    const strip = strips()[0]!;
    expect(strip.getAttribute("aria-label")).toBe("10 Sep 2026; show condition and model forecasts");
    expect(tips()).toHaveLength(0);
    fireEvent.mouseEnter(strip);
    expect(tips()).toHaveLength(1);
    const tip = tips()[0]!;
    expect(texts("table.forecast-matrix tbody th", tip)).toEqual(["Baseline"]);
    expect(tip.querySelector("tfoot th")!.textContent).toBe("Median across prompts");
    // Not interactive until pinned: the pointer passes through it.
    expect(tip.style.pointerEvents).toBe("none");
    fireEvent.click(strip);
    expect(strip.getAttribute("aria-pressed")).toBe("true");
    expect(tips()[0]!.style.pointerEvents).toBe("");
    fireEvent.keyDown(strip, { key: "Escape" });
    expect(tips()).toHaveLength(0);
  });

  it("hides a prompt's dots from the legend", () => {
    const b = blobs("current");
    const tl = structuredClone(b.TIMELINE!);
    tl.snapshots[0]!.date = "2026-10-23";
    const q = tl.questions.find((x) => x.id === "catastrophe:ai")!;
    const each = (value: number) => Object.fromEntries(q.horizons.map((h) => [h, [value]]));
    const models = (value: number) => Object.fromEntries(q.horizons.map((h) => [h, [Object.fromEntries(q.series.map((s) => [s.label, value]))]]));
    q.variants = { none: each(0.4), independent: each(0.7) };
    q.variantModels = { none: models(0.4), independent: models(0.7) };
    showData(airoData({ ...b, TIMELINE: tl }));
    const dots = () => card("timeline").querySelectorAll('svg circle[r="4.5"]').length;
    expect(dots()).toBe(2);
    fireEvent.click(within(card("timeline")).getByText("Independent"));
    expect(dots()).toBe(1);
    fireEvent.click(within(card("timeline")).getByText("Independent"));
    expect(dots()).toBe(2);
  });

  it("hides the Rule B line until a run is under Rule B, then draws it midway between that run and the one before", () => {
    // The fixture's one run is Sep 10: no Rule B line.
    show("current");
    expect(document.querySelector('g[data-methodology-change="rule-b"]')).toBeNull();

    // A later run under the earlier rule: still no line.
    cleanup();
    const b = blobs("current");
    const tlDec8 = structuredClone(b.TIMELINE!);
    addRun(tlDec8, { date: "2026-12-08", label: "Dec 8", panel: ["eci_topk"] });
    showData(airoData({ ...b, TIMELINE: tlDec8 }));
    expect(document.querySelector('g[data-methodology-change="rule-b"]')).toBeNull();
    expect(texts("#timeline .figures .meta")[1]).toBe("Change since 10 Sep 2026 · Methodology update: 21 Oct 2026");
    const prompts = document.querySelector('g[data-methodology-change="prompts"]')!;
    expect(texts("text", prompts)).toEqual(["Methodology update: 21 Oct 2026"]);

    // The first run under Rule B: the line sits midway between it and the run before.
    cleanup();
    const tlDec11 = structuredClone(tlDec8);
    addRun(tlDec11, { date: "2026-12-11", label: "Dec 11", panel: ["eci_top4_1perlab"] });
    showData(airoData({ ...b, TIMELINE: tlDec11 }));
    const ruleB = document.querySelector<SVGGElement>('g[data-methodology-change="rule-b"]')!;
    const line = ruleB.querySelector("line")!;
    expect(texts("text", ruleB)).toEqual(["Methodology update: 11 Dec 2026"]);
    expect(ruleB.querySelector("title")!.textContent).toContain("half-life 5");
    const circles = [...ruleB.closest("svg")!.querySelectorAll<SVGCircleElement>("circle")];
    const dec8 = Number(circles[1]!.getAttribute("cx"));
    const dec11 = Number(circles[2]!.getAttribute("cx"));
    expect(Number(line.getAttribute("x1"))).toBeCloseTo((dec8 + dec11) / 2, 6);

    expect(texts("#timeline .figures .meta")).toEqual([
      "Ensemble forecast · last updated 11 Dec 2026",
      "Change since 10 Sep 2026 · Methodology updates: 21 Oct 2026, 11 Dec 2026",
    ]);
    fireEvent.mouseEnter(strips().at(-1)!);
    expect(tips()[0]!.textContent).toContain("weighted");
  });

  it("lists the probability questions at their longest horizon", () => {
    show("current");
    expect(texts("#all-forecasts .definition")).toEqual(["3 of 67 questions · all 67 in the download"]);
    expect(texts("#all-forecasts thead")).toEqual(["QuestionTarget dateEnsemble forecastLast updatedStatus"]);
    expect(texts("#all-forecasts tbody tr")).toEqual([
      "AI catastropheby end of 21007.75%10 Sep 2026Open",
      "General catastropheby end of 210014.0%10 Sep 2026Open",
      "Human disempowermentby end of 210022.0%10 Sep 2026Open",
    ]);
  });
});

describe("the featured forecast", () => {
  it("is the AI extinction question at the page's horizon, with its own run dates", () => {
    expect(FEATURED).toBe("extinction:ai");
    show("tracked");
    const featured = card("featured");
    expect(texts("h2", featured)).toEqual(["AI extinction by end of 2030"]);
    expect(texts(".value, .meta, .say", featured)).toEqual(["0.15%", "Ensemble forecast · last updated 18 Sep 2026", "Up 0.088 points since 16 Sep 2026"]);
    // The question was first asked on 16 Sep: two runs, each with its value and date,
    // on an axis from zero to a round figure above them.
    expect(texts(".spark text", featured)).toEqual(["0.00%", "0.10%", "0.20%", "0.062%", "16 Sep 2026", "0.15%", "18 Sep"]);
    // It comes after the Horizon control and before the question list.
    expect(featured.previousElementSibling!.className).toBe("page-controls");
    expect(featured.nextElementSibling!.className).toBe("with-list");

    fireEvent.click(group("Horizon", document.querySelector(".page-controls")!).getByText("by end of 2100"));
    expect(texts(".when, .value, .say", card("featured"))).toEqual(["by end of 2100", "3.15%", "Down 0.050 points since 16 Sep 2026"]);

    fireEvent.click(within(card("featured")).getByText("Details"));
    expect(location.search).toBe("?horizon=2100&question=extinction%3Aai");
    expect(texts("#question-title")).toEqual(["AI extinction by end of 2100"]);
  });

  it("keeps the date of the question's own latest run", () => {
    const b = blobs("tracked");
    const tl = structuredClone(b.TIMELINE!);
    addRun(tl, { date: "2026-09-22", label: "Sep 22", panel: ["eci_topk"] }, [FEATURED]);
    showData(airoData({ ...b, TIMELINE: tl }));
    expect(document.querySelector(".fresh b")!.textContent).toBe("Last run 22 Sep 2026");
    expect(texts(".value, .meta", card("featured"))).toEqual(["0.15%", "Ensemble forecast · last updated 18 Sep 2026"]);
  });

  it("gives the change across the runs its chart shows", () => {
    const b = blobs("tracked");
    const tl = structuredClone(b.TIMELINE!);
    for (const day of [20, 21, 22, 23, 24]) addRun(tl, { date: `2026-09-${day}`, label: `Sep ${day}`, panel: ["eci_topk"] });
    showData(airoData({ ...b, TIMELINE: tl }));
    // Seven runs: the chart shows the last six, from 18 Sep (0.15%) to 24 Sep (0.062%), and the line reads the same span.
    expect(texts(".spark text", card("featured")).filter((t) => t.endsWith("2026"))).toEqual(["18 Sep 2026"]);
    expect(texts(".say", card("featured"))).toEqual(["Down 0.088 points since 18 Sep 2026"]);
  });

  it("is absent when the data has no such question", () => {
    show("current");
    expect(card("featured")).toBeNull();
  });
});

describe("the question dialog", () => {
  it("opens from a card with the forecasts, the definition and the rationales, and Back closes it", async () => {
    show("current");
    fireEvent.click(within(card("timeline")).getByText("Details"));
    expect(dialog().open).toBe(true);
    expect(location.search).toBe("?question=catastrophe%3Aai");
    expect(texts("#question-id, #question-title")).toEqual(["Cross-cutting", "AI catastrophe by end of 2030"]);
    expect(texts("#question-dialog .question-head .value, #question-dialog .question-head .meta")).toEqual(["0.53%", "Ensemble forecast · last updated 10 Sep 2026"]);
    expect(views()).toEqual(["Forecasts", "Definition", "Rationales"]);
    expect(texts("#question-content thead")).toEqual(["ForecasterBaseline"]);
    expect(texts("#question-content tbody tr td:first-child")).toEqual(["Ensemble forecast", ...blobs("current").TIMELINE!.models.map((m) => m.label)]);
    fireEvent.click(within(dialog()).getByText("Definition"));
    expect(texts("#question-content h3")).toEqual(["Question", "Resolution criteria"]);
    history.back();
    await waitFor(() => expect(dialog().open).toBe(false));
    expect(location.search).toBe("");
  });

  it("shows the horizon the page shows when the address names none it has", () => {
    show("current", "/forecasts?horizon=2040&question=catastrophe:ai");
    expect(texts("#timeline h3, #question-title")).toEqual(["AI catastrophe by end of 2030", "AI catastrophe by end of 2030"]);
    cleanup();
    show("current", "/forecasts?horizon=2040&question=ladder-deaths");
    expect(texts("#question-title")).toEqual(["Risk by severity: deaths by end of 2030"]);
  });

  it("steps between the two severity ladders without adding a Back step", () => {
    show("current");
    fireEvent.click(within(card("ladder-deaths")).getByText("Details"));
    const steps = history.length;
    expect(texts("#question-id, #question-title")).toEqual(["Severity ladder", "Risk by severity: deaths by end of 2030"]);
    expect(texts(".question-steps")).toEqual(["1 of 2NextRisk by severity: economic damages"]);
    fireEvent.click(within(dialog()).getByText("Risk by severity: economic damages"));
    expect(location.search).toBe("?question=ladder-damages");
    expect(history.length).toBe(steps);
    expect(texts(".question-steps .position")).toEqual(["2 of 2"]);
    fireEvent.click(document.getElementById("question-close")!);
    expect(dialog().open).toBe(false);
  });
});

describe("the capability and policy views", () => {
  it("fills the forecast date into what the models were told", () => {
    show("current", "/forecasts/capability");
    expect(texts("main h3")).toHaveLength(2);
    // A capability row's tooltip holds its condition, with the variant's date.
    fireEvent.mouseEnter(within(card("capability-question")).getByText("Own 10th percentile").closest("g")!);
    expect(tips()[0]!.textContent).toContain("Assume that on 10 Mar 2027 the frontier ECI");
    expect(document.body.textContent).not.toContain("{target_date}");
    cleanup();
    show("current", "/forecasts/policy?policy=p2b");
    for (const text of document.querySelectorAll(".side details")) text.setAttribute("open", "");
    expect(document.querySelector(".side")!.textContent!.length).toBeGreaterThan(200);
    expect(document.body.textContent).not.toContain("{target_date}");
  });

  it("opens a policy's text from its row, by pointer or keyboard, and closes it", () => {
    show("current", "/forecasts/policy");
    expect(document.querySelector(".question-list")).not.toBeNull();
    expect(document.querySelector(".side")).toBeNull();
    const rows = () => [...card("policy").querySelectorAll<SVGGElement>("svg [role=button]")];
    expect(rows()).toHaveLength(blobs("current").CONDITIONAL!.conditions.length);
    fireEvent.click(rows()[3]!);
    expect(location.search).toBe("?policy=p2b");
    expect(rows()[3]!.getAttribute("aria-pressed")).toBe("true");
    const side = document.querySelector<HTMLElement>(".side")!;
    expect(texts(".side-head .meta, .side-head h3", side)).toEqual(["What the models were told · P2 (b)", "Compute cap on frontier R&D: US + China"]);
    expect(texts("summary", side)).toEqual(["Condition", "Conditioning instruction", "Also assumed", "Policy, as shown to the models"]);
    // The question list makes room for the text and becomes a menu.
    expect(document.querySelector(".question-list")).toBeNull();
    fireEvent.click(within(side).getByText("Close"));
    expect(location.search).toBe("");
    expect(document.querySelector(".side")).toBeNull();
    fireEvent.keyDown(rows()[1]!, { key: "Enter" });
    expect(location.search).toBe("?policy=p1");
  });

  it("says the policy view is waiting when no run has asked it", () => {
    show("tracked", "/forecasts/policy");
    expect(card("policy").textContent).toContain("Awaiting a complete four-model run");
  });
});

describe("the About page", () => {
  it("keeps every answer collapsed until asked", () => {
    show("current", "/about");
    const questions = [...document.querySelectorAll<HTMLButtonElement>(".faq-q")];
    expect(questions).toHaveLength(10);
    expect(questions.every((q) => q.getAttribute("aria-expanded") === "false")).toBe(true);
    expect(document.querySelector(".faq-a")).toBeNull();
    fireEvent.click(questions[0]!);
    expect(questions[0]!.getAttribute("aria-expanded")).toBe("true");
    expect(document.querySelectorAll(".faq-a")).toHaveLength(1);
    fireEvent.click(questions[0]!);
    expect(document.querySelector(".faq-a")).toBeNull();
  });

  it("opens the answer the address names", () => {
    show("current", "/about#faq-elicit");
    expect(document.querySelector("#faq-elicit")!.classList.contains("open")).toBe(true);
    expect(document.querySelectorAll(".faq-a")).toHaveLength(1);
  });

  it("shows the prompt as text", () => {
    show("current", "/about#faq-prompt");
    const prompt = [...document.querySelectorAll("#faq-prompt pre.faq-pre")].at(-1)!;
    expect(prompt.textContent).toBe(blobs("current").METHOD!.prompt);
    expect(prompt.children).toHaveLength(0);
  });

  it("draws the rare-events scatter with a tooltip per model", () => {
    show("current", "/about#faq-can-ai");
    const figure = document.querySelector("#faq-can-ai .faq-fig")!;
    const marks = [...figure.querySelectorAll<SVGCircleElement>("svg circle")];
    const scatter = blobs("current").GRAPH4!.scatter.filter((p) => !("excluded" in p && p.excluded));
    expect(marks).toHaveLength(scatter.length);
    fireEvent.mouseEnter(marks[0]!);
    expect(tips()).toHaveLength(1);
    expect(marks[0]!.getAttribute("aria-describedby")).toBe(tips()[0]!.querySelector("[role=tooltip]")!.id);
    expect(tips()[0]!.textContent).toContain("Tail skill (2-sim avg): ");
    fireEvent.mouseLeave(marks[0]!);
    expect(tips()).toHaveLength(0);
  });

  it("describes Rule B, in the models answer and the method list, only once a run is under it", () => {
    show("current", "/about#faq-models");
    const item = () => document.querySelector("#faq-models")!.textContent!;
    expect(item()).toContain("at most one model per model family");
    expect(item()).not.toContain("Rule B");
    expect(document.querySelector("main")!.textContent).not.toContain("developer lab");
    expect(item()).toMatch(/ECI \d+, \d+%/);

    cleanup();
    const b = blobs("current");
    const tl = structuredClone(b.TIMELINE!);
    addRun(tl, { date: "2026-12-11", label: "Dec 11", panel: ["eci_top4_1perlab"] });
    showData(airoData({ ...b, TIMELINE: tl }), "/about#faq-models");
    expect(item()).toContain("Since 11 Dec 2026, AIRO uses Rule B");
    expect(item()).toContain("at most one model per developer lab");
    expect(item()).toContain("half-life 5 ECI points");
    expect(item()).toContain("Runs before 11 Dec 2026");
    expect(document.querySelector("main")!.textContent).toContain("From 11 Dec 2026 it is at most one per developer lab.");
  });

  it("lists the latest run's models and the coherence check", () => {
    show("current", "/about");
    expect(texts("main .two .chart-card:nth-child(2) td:first-child")).toEqual(blobs("current").TIMELINE!.models.map((m) => m.label));
    expect(card("coherence").textContent).toContain("Orderings checked");
  });
});

describe("text from data", () => {
  const hostile = '<img src=x onerror="window.__pwned = 1"><script>window.__pwned = 1</script>';

  it("is never read as markup, in a card, a tooltip or the dialog", () => {
    const b = blobs("current");
    const poisoned: AiroData = airoData({
      ...b,
      GRAPH4: { ...b.GRAPH4!, scatter: b.GRAPH4!.scatter.map((p) => ({ ...p, label: hostile, architecture: hostile })) },
      TIMELINE: { ...b.TIMELINE!, questions: b.TIMELINE!.questions.map((q) => ({ ...q, text: hostile, severity: hostile, criteria: hostile, series: q.series.map((s) => ({ ...s, label: s.label + hostile })) })) },
    });
    showData(poisoned, "/about#faq-can-ai");
    fireEvent.mouseEnter(document.querySelector("#faq-can-ai .faq-fig svg circle")!);
    expect(tips()[0]!.textContent).toContain(hostile);
    cleanup();
    showData(poisoned, "/forecasts?question=catastrophe:ai");
    expect(card("timeline").querySelector(".definition")!.textContent).toBe(hostile);
    fireEvent.mouseEnter(strips()[0]!);
    expect(tips()[0]!.textContent).toContain(hostile);
    expect(document.getElementById("question-content")!.textContent).toContain(hostile);
    fireEvent.click(within(dialog()).getByText("Definition"));
    expect(document.getElementById("question-content")!.textContent).toContain(hostile);
    expect(document.querySelector("img[src=x]")).toBeNull();
    expect(document.querySelectorAll("script")).toHaveLength(0);
    expect((globalThis as Record<string, unknown>).__pwned).toBeUndefined();
  });

  it("links a cited source only when it is an http(s) address", () => {
    render(
      <RationaleSources
        sources={[
          "https://example.org/report",
          { url: "http://example.org/a?b=1", contribution: "base rate" },
          "javascript:alert(1)",
          { url: "data:text/html,<script>alert(1)</script>" },
          { url: "//example.org/protocol-relative" },
          { url: " https://example.org/leading-space" },
          {},
        ]}
      />,
    );
    const items = [...document.querySelectorAll("li")];
    expect(items.map((li) => li.querySelector("a")?.getAttribute("href") ?? null)).toEqual(["https://example.org/report", "http://example.org/a?b=1", null, null, null, null, null]);
    for (const a of document.querySelectorAll("a")) {
      expect(a.getAttribute("rel")).toBe("noopener noreferrer");
      expect(a.getAttribute("target")).toBe("_blank");
    }
    expect(items[2]!.textContent).toBe("javascript:alert(1)");
    expect(items[1]!.textContent).toBe("http://example.org/a?b=1 — base rate");
    expect(items[6]!.textContent).toBe("Source not recorded");
  });
});

// Built and typed with the rest, mounted nowhere: each was taken off the page
// for launch with its blob still published, and comes back as one line in App.tsx.
describe("the panels kept off the page", () => {
  const within_ = (state: State, node: React.ReactNode) => render(<DataProvider value={data(state)}>{node}</DataProvider>);

  it("Graph 1 draws the latest reading per question", () => {
    within_("current", <LiveGraph1 />);
    expect(document.querySelectorAll("svg circle").length).toBeGreaterThan(4);
    cleanup();
    within_("tracked", <LiveGraph1 />);
    expect(document.body.textContent).toContain("Awaiting a complete four-model run");
  });

  it("the axes panel waits for a run", () => {
    within_("current", <AxesPanel />);
    expect(document.body.textContent).toContain("Awaiting a complete four-model run");
  });

  it("the calibration chart draws Graph 3's three series", () => {
    const series = g3Series(data("tracked").G3)!;
    expect(series.map((s) => s.key)).toEqual(["panel", "super", "tools"]);
    within_("tracked", <CalibrationChart series={series} domainMax={1} fmt={(v) => Math.round(v * 100) + "%"} />);
    expect(document.querySelectorAll("svg path")).toHaveLength(3);
  });
});
