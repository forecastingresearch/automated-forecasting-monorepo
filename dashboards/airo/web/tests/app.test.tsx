// The page, rendered from the data the Python builders make. The snapshots
// are the markup that was compared in a browser, state by state, against the
// Babel-compiled page this replaced (same text nodes, same elements, same
// pixels); a change to them is a change a visitor sees.
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { App } from "../src/App.tsx";
import { AxesPanel } from "../src/Axes.tsx";
import { type AiroData, airoData, DataProvider, NO_BLOBS } from "../src/data.ts";
import { LiveGraph1 } from "../src/Graph1.tsx";
import { CalibrationChart, g3Series } from "../src/Graph4.tsx";
import { RationaleSources } from "../src/Rationales.tsx";
import { LossPanel } from "../src/Timeline.tsx";
import { blobs, data } from "./fixtures.ts";

afterEach(() => {
  cleanup();
  history.replaceState(null, "", "/");
});

const show = (state: "tracked" | "current", query = "") => {
  history.replaceState(null, "", "/" + query);
  return render(<App data={data(state)} />);
};
const tabs = () => within(document.querySelector(".ui-toggle")!);
const headings = () => [...document.querySelectorAll("h2")].map((h) => h.textContent);
const tips = () => [...document.querySelectorAll<HTMLElement>(".ui-tip")];

describe.each(["tracked", "current"] as const)("the page for the %s data", (state) => {
  it.each(["forecasts", "capability", "conditional", "faq"])("renders the %s tab as verified against the page it replaced", async (tab) => {
    const { container } = show(state, `?tab=${tab}`);
    await expect(container.innerHTML.replaceAll("><", ">\n<")).toMatchFileSnapshot(`snapshots/${state}.${tab}.html`);
  });
});

describe("the shell", () => {
  it("has the header, the four tabs, the download and the footer", () => {
    show("current");
    expect(document.querySelector("h1")!.textContent).toBe("AIRO (Automated AI Risk Outlook)");
    expect([...document.querySelectorAll(".ui-toggle")[0]!.querySelectorAll("button")].map((b) => b.textContent)).toEqual(["Forecasts", "Capability", "Policy levers", "FAQ"]);
    const download = document.querySelector("header a[download]")!;
    expect(download.textContent!.trim()).toBe("⤓ Download forecasts");
    expect(download.getAttribute("href")).toBe("redlines-data.zip");
    expect(download.getAttribute("download")).toBe("airo-data.zip");
    expect(document.querySelector<HTMLImageElement>("img.brand-logo")!.getAttribute("src")).toBe("web/img/fri-logo.svg");
    expect(document.querySelector("footer")!.textContent).toContain("airo@forecastingresearch.org");
  });

  it("switches tabs, and opens the one the address names", () => {
    show("current");
    expect(tabs().getByText("Forecasts").getAttribute("aria-pressed")).toBe("true");
    expect(headings()).toContain("Probability of an AI catastrophe");
    fireEvent.click(tabs().getByText("Capability"));
    expect(headings()).toContain("How does the forecast depend on the pace of AI progress?");
    expect(headings()).not.toContain("Probability of an AI catastrophe");
    fireEvent.click(tabs().getByText("FAQ"));
    expect(headings()).toEqual(["About AIRO"]);
    cleanup();
    show("current", "?tab=conditional");
    expect(tabs().getByText("Policy levers").getAttribute("aria-pressed")).toBe("true");
    cleanup();
    // The FAQ tab's name until 2026-09-08.
    show("current", "?tab=trust");
    expect(tabs().getByText("FAQ").getAttribute("aria-pressed")).toBe("true");
    cleanup();
    show("current", "?tab=nonsense");
    expect(tabs().getByText("Forecasts").getAttribute("aria-pressed")).toBe("true");
  });

  it("draws the shell alone when the page carries no data", () => {
    render(<App data={airoData(NO_BLOBS)} />);
    expect(document.querySelector("h1")).not.toBeNull();
    expect(document.querySelectorAll("svg[viewBox^='0 0']").length).toBeLessThanOrEqual(1);
    for (const tab of ["Capability", "Policy levers", "FAQ", "Forecasts"]) fireEvent.click(tabs().getByText(tab));
    expect(document.querySelector("footer")).not.toBeNull();
  });

  it("says a panel is waiting when its blob has no complete run", () => {
    show("tracked");
    expect(document.body.textContent).toContain("Awaiting a complete four-model run under the revised counting rules.");
  });
});

describe("the timeline", () => {
  const strips = () => [...document.querySelectorAll<SVGRectElement>("rect[data-forecast-date]")];

  it("opens on 2030 and follows the horizon picker", () => {
    show("current");
    const panel = screen.getByText("Probability of an AI catastrophe").closest(".ui-panel") as HTMLElement;
    const picker = within(panel.querySelector(".ui-toggle") as HTMLElement);
    expect(picker.getByText("by end of 2030").getAttribute("aria-pressed")).toBe("true");
    expect(panel.textContent).toContain("Latest — ensemble median, by end of 2030");
    fireEvent.click(picker.getByText("by end of 2050"));
    expect(panel.textContent).toContain("Latest — ensemble median, by end of 2050");
    const tables = panel.querySelectorAll("table").length;
    fireEvent.click(within(panel).getByText("Show as table"));
    expect(panel.querySelectorAll("table")).toHaveLength(tables + 1);
    const table = [...panel.querySelectorAll("table.tv")].at(-1)!;
    expect(table.querySelector("thead")!.textContent).toBe("ForecasterSep 10Change");
    expect(table.querySelectorAll("tbody tr")).toHaveLength(5);
    fireEvent.click(within(panel).getByText("Hide table"));
    expect(panel.querySelectorAll("table")).toHaveLength(tables);
  });

  it("shows a date's conditions and models on hover, pins on click, and closes on Escape", () => {
    show("current");
    const strip = strips()[0]!;
    expect(strip.getAttribute("role")).toBe("button");
    expect(strip.getAttribute("aria-label")).toBe("2026-09-10; show condition and model forecasts");
    expect(tips()).toHaveLength(0);
    fireEvent.mouseEnter(strip);
    expect(tips()).toHaveLength(1);
    const tip = tips()[0]!;
    expect(tip.querySelector("[role=tooltip]")).not.toBeNull();
    expect([...tip.querySelectorAll("table.forecast-matrix tbody th")].map((th) => th.textContent)).toEqual(["Baseline"]);
    expect(tip.querySelector("tfoot th")!.textContent).toBe("Model median");
    // Not interactive until pinned: the pointer passes through it.
    expect(tip.style.pointerEvents).toBe("none");
    fireEvent.click(strip);
    expect(strip.getAttribute("aria-pressed")).toBe("true");
    expect(tips()[0]!.style.pointerEvents).toBe("");
    fireEvent.keyDown(strip, { key: "Escape" });
    expect(tips()).toHaveLength(0);
    expect(strip.getAttribute("aria-pressed")).toBe("false");
    fireEvent.keyDown(strip, { key: "Enter" });
    expect(tips()).toHaveLength(1);
    fireEvent.click(strip);
    expect(tips()).toHaveLength(0);
  });

  it("hides the Rule B line while all runs precede Dec 11, then draws it at the midpoint between Dec 8 and Dec 11", () => {
    const appendSnapshot = (
      tl: NonNullable<ReturnType<typeof blobs>["TIMELINE"]>,
      snapshot: { date: string; label: string; panel: string[] },
    ) => {
      const prev = tl.snapshots[0]!;
      tl.snapshots.push({ ...prev, ...snapshot });
      for (const q of tl.questions) {
        for (const h of q.horizons) {
          q.median[h]!.push(q.median[h]![0]!);
          q.rerun[h]!.push(null);
          for (const s of q.series) {
            s.ps[h]!.push(s.ps[h]![0]!);
            s.lo[h]!.push(s.lo[h]![0]!);
            s.hi[h]!.push(s.hi[h]![0]!);
            s.draws[h]!.push(s.draws[h]![0]!);
          }
        }
      }
    };

    // Baseline fixture (latest run Sep 10): Rule B line is hidden.
    show("current");
    expect(document.querySelector('g[data-methodology-change="rule-b"]')).toBeNull();

    // Latest run on Tue Dec 8 (last Rule A run): Rule B line stays hidden.
    cleanup();
    const b = blobs("current");
    const tlDec8 = structuredClone(b.TIMELINE!);
    appendSnapshot(tlDec8, { date: "2026-12-08", label: "Dec 8", panel: ["eci_topk"] });
    render(<App data={airoData({ ...b, TIMELINE: tlDec8 })} />);
    expect(document.querySelector('g[data-methodology-change="rule-b"]')).toBeNull();

    // Once Fri Dec 11 (first Rule B run) lands, render the line at the exact midpoint between Dec 8 and Dec 11.
    cleanup();
    const tlDec11 = structuredClone(tlDec8);
    appendSnapshot(tlDec11, { date: "2026-12-11", label: "Dec 11", panel: ["eci_top4_1perlab"] });
    render(<App data={airoData({ ...b, TIMELINE: tlDec11 })} />);
    const ruleB = document.querySelector<SVGGElement>('g[data-methodology-change="rule-b"]');
    expect(ruleB).not.toBeNull();
    const line = ruleB!.querySelector("line")!;
    expect(line.getAttribute("stroke")).toBe("#cf222e");
    expect(ruleB!.textContent).toContain("From Dec 11, 2026");
    expect(ruleB!.textContent).toContain("Methodology change:");
    expect(ruleB!.textContent).toContain("1 model/lab, ECI-weighted");
    expect(ruleB!.textContent).not.toContain("Rule B");
    expect(ruleB!.querySelector("text")!.textContent).not.toContain("Dec 8, 2026");
    expect(ruleB!.querySelector("title")!.textContent).toContain("half-life 5");
    expect(ruleB!.querySelector("title")!.textContent).toContain("through Dec 8, 2026");
    expect(ruleB!.querySelector("title")!.textContent).not.toContain("Rule B");

    // Verify the red line's SVG x-coordinate is the exact midpoint between the Dec 8 and Dec 11 median circles.
    const svg = ruleB!.closest("svg")!;
    const medianCircles = [...svg.querySelectorAll<SVGCircleElement>("circle")];
    const dec8X = Number(medianCircles[1]!.getAttribute("cx"));
    const dec11X = Number(medianCircles[2]!.getAttribute("cx"));
    const lineX = Number(line.getAttribute("x1"));
    expect(lineX).toBeCloseTo((dec8X + dec11X) / 2, 6);
    expect(lineX).toBeGreaterThan(dec8X);
    expect(lineX).toBeLessThan(dec11X);

    expect(document.body.textContent).toContain("Latest — ensemble (1 model/lab, ECI-weighted), by end of 2030");
    expect(document.body.textContent).not.toContain("Rule B");
    const allStrips = strips();
    fireEvent.mouseEnter(allStrips[allStrips.length - 1]!);
    expect(tips()[0]!.textContent).toContain("weighted");
  });

  it("handles 2035 with missing historical points cleanly", () => {
    const b = blobs("current");
    const tl = structuredClone(b.TIMELINE!);
    const prev = tl.snapshots[0]!;
    const addSnap = (date: string, label: string, panel: string[], p2035: number | null) => {
      tl.snapshots.push({ ...prev, date, label, panel });
      for (const q of tl.questions) {
        for (const h of q.horizons) {
          if (h === "2035") continue;
          q.median[h]!.push(q.median[h]![0]!);
          q.rerun[h]!.push(null);
          for (const s of q.series) {
            s.ps[h]!.push(s.ps[h]![0]!);
            s.lo[h]!.push(s.lo[h]![0]!);
            s.hi[h]!.push(s.hi[h]![0]!);
            s.draws[h]!.push(s.draws[h]![0]!);
          }
        }
        if (q.median["2035"]) {
          q.median["2035"]!.push(p2035);
          q.rerun["2035"]!.push(null);
          for (const s of q.series) {
            s.ps["2035"]!.push(p2035);
            s.lo["2035"]!.push(p2035);
            s.hi["2035"]!.push(p2035);
            s.draws["2035"]!.push(p2035 == null ? null : [p2035]);
          }
        }
      }
    };
    for (const q of tl.questions) {
      q.horizons = [...q.horizons.slice(0, 4), "2035", ...q.horizons.slice(4)];
      q.median["2035"] = [null];
      q.rerun["2035"] = [null];
      for (const s of q.series) {
        s.ps["2035"] = [null];
        s.lo["2035"] = [null];
        s.hi["2035"] = [null];
        s.draws["2035"] = [null];
      }
    }
    addSnap("2026-12-08", "Dec 8", ["eci_topk"], null);
    addSnap("2026-12-11", "Dec 11", ["eci_top4_1perlab"], null);
    addSnap("2026-12-25", "Dec 25", ["eci_top4_1perlab"], 12.0);

    // One 2035 point after pre-2035 history: Stat labels first 2035 date and shows "—" (not ±0.00 pp or Sep 10).
    render(<App data={airoData({ ...b, TIMELINE: tl })} />);
    const panel = screen.getByText("Probability of an AI catastrophe").closest(".ui-panel") as HTMLElement;
    const picker = within(panel.querySelector(".ui-toggle") as HTMLElement);
    expect(picker.getByText("by end of 2035")).toBeTruthy();
    expect(picker.getByText("by end of 2100")).toBeTruthy();
    fireEvent.click(picker.getByText("by end of 2035"));
    expect(panel.textContent).toContain("Change since Dec 25");
    expect(panel.textContent).not.toContain("Change since Sep 10");
    expect(panel.textContent).not.toContain("0.00 pp");
    // Rule B methodology line must not falsely anchor onto Dec 25.
    const ruleB = panel.querySelector('g[data-methodology-change="rule-b"]');
    if (ruleB) {
      expect(ruleB.textContent).not.toContain("Dec 25");
    }

    // Add a second 2035 snapshot: Change now shows the real delta since Dec 25.
    cleanup();
    const tl2 = structuredClone(tl);
    tl2.snapshots.push({ ...prev, date: "2026-12-29", label: "Dec 29", panel: ["eci_top4_1perlab"] });
    for (const q of tl2.questions) {
      for (const h of q.horizons) {
        const val = h === "2035" ? 15.5 : q.median[h]![0]!;
        q.median[h]!.push(val);
        q.rerun[h]!.push(null);
        for (const s of q.series) {
          s.ps[h]!.push(val);
          s.lo[h]!.push(val);
          s.hi[h]!.push(val);
          s.draws[h]!.push([val]);
        }
      }
    }
    render(<App data={airoData({ ...b, TIMELINE: tl2 })} />);
    const panel2 = screen.getByText("Probability of an AI catastrophe").closest(".ui-panel") as HTMLElement;
    fireEvent.click(within(panel2.querySelector(".ui-toggle") as HTMLElement).getByText("by end of 2035"));
    expect(panel2.textContent).toContain("Change since Dec 25");
    expect(panel2.textContent).toContain("+3.50 pp");
  });
});

describe("the definitions dialog", () => {
  it("opens from the header and closes on the backdrop", () => {
    show("current");
    expect(screen.queryByText("Definitions & methodology")).toBeNull();
    fireEvent.click(screen.getByText("Definitions & methodology →"));
    const title = screen.getByText("Definitions & methodology");
    expect(title.tagName).toBe("H2");
    const sheet = title.parentElement!.parentElement!;
    expect(sheet.textContent).toContain("What counts as “catastrophic”");
    fireEvent.click(sheet);
    expect(screen.queryByText("Definitions & methodology")).not.toBeNull();
    fireEvent.click(sheet.parentElement!);
    expect(screen.queryByText("Definitions & methodology")).toBeNull();
  });
});

describe("the FAQ", () => {
  it("keeps every answer collapsed until asked", () => {
    show("current", "?tab=faq");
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

  it("opens the items and disclosures the address names, and shows the prompt as text", () => {
    show("current", "?tab=faq&faq=elicit,prompt");
    expect(document.querySelector("#faq-elicit")!.classList.contains("open")).toBe(true);
    const prompt = [...document.querySelectorAll("pre.faq-pre")];
    expect(prompt).toHaveLength(2);
    expect(prompt[1]!.textContent).toBe(blobs("current").METHOD!.prompt);
    expect(prompt[1]!.children).toHaveLength(0);
  });

  it("draws the rare-events scatter with a tooltip per model", () => {
    show("current", "?tab=faq&faq=can-ai");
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

  it("describes Rule B and shows member weights in the models FAQ item", () => {
    show("current", "?tab=faq&faq=models");
    const item = document.querySelector("#faq-models")!;
    expect(item.textContent).toContain("Starting December 8, 2026, AIRO selects the top four scored models");
    expect(item.textContent).not.toContain("Rule B");
    expect(item.textContent).toContain("at most one model per developer lab");
    expect(item.textContent).toContain("half-life 5 ECI points");
    expect(item.textContent).toContain("prior to December 8, 2026");
    expect(item.textContent).toMatch(/ECI \d+, \d+%/);
  });
});

describe("text from data", () => {
  const hostile = '<img src=x onerror="window.__pwned = 1"><script>window.__pwned = 1</script>';

  it("is never read as markup, in a panel or in a tooltip", () => {
    const b = blobs("current");
    const poisoned: AiroData = airoData({
      ...b,
      GRAPH4: { ...b.GRAPH4!, scatter: b.GRAPH4!.scatter.map((p) => ({ ...p, label: hostile, architecture: hostile })) },
      TIMELINE: { ...b.TIMELINE!, questions: b.TIMELINE!.questions.map((q) => ({ ...q, text: hostile, criteria: hostile, series: q.series.map((s) => ({ ...s, label: s.label + hostile })) })) },
    });
    history.replaceState(null, "", "/?tab=faq&faq=can-ai");
    render(<App data={poisoned} />);
    fireEvent.mouseEnter(document.querySelector("#faq-can-ai .faq-fig svg circle")!);
    expect(tips()[0]!.textContent).toContain(hostile);
    fireEvent.click(tabs().getByText("Forecasts"));
    fireEvent.mouseEnter(document.querySelector("rect[data-forecast-date]")!);
    expect(tips()[0]!.textContent).toContain(hostile);
    expect(document.body.textContent).toContain(hostile);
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
  const within_ = (state: "tracked" | "current", node: React.ReactNode) => render(<DataProvider value={data(state)}>{node}</DataProvider>);

  it("Graph 1 draws the latest reading per question", () => {
    within_("current", <LiveGraph1 />);
    expect(document.querySelectorAll("svg circle").length).toBeGreaterThan(4);
    cleanup();
    within_("tracked", <LiveGraph1 />);
    expect(document.body.textContent).toContain("Awaiting a complete four-model run");
  });

  it("the expected-deaths timeline row draws on the severity axis", () => {
    within_("current", <LossPanel />);
    expect(headings()).toEqual(["Statistical lives lost"]);
    expect(document.querySelectorAll("rect[data-forecast-date]")).toHaveLength(1);
  });

  it("the axes panel waits for a run", () => {
    within_("current", <AxesPanel />);
    expect(document.body.textContent).toContain("Awaiting a complete four-model run");
  });

  it("a refused model is shown as a standardized toast with Learn more modal only on tabs whose run refused", () => {
    const b = blobs("current");
    const said = (tab: string) => {
      fireEvent.click(screen.getByRole("button", { name: tab }));
      return screen.queryAllByRole("status").map((node) => node.textContent);
    };
    const frontWarnings = [
      { model: "Claude Opus 5.6", refused_prompts: 1, total_prompts: 5, reasons: ["bio"], provider: "Anthropic", refused_calls: ["independent"], refusal_count: 3 },
      { model: "GPT-6 Astra", refused_prompts: 2, total_prompts: 5, reasons: [], provider: "OpenAI" },
    ];
    // The newest run had refusals; the policy and capability runs are older and did not.
    const TIMELINE = { ...b.TIMELINE!, refusal_warnings: frontWarnings };
    const { unmount } = render(<App data={airoData({ ...b, TIMELINE })} />);
    expect(said("Capability")).toEqual([]);
    expect(said("Policy levers")).toEqual([]);
    expect(said("FAQ")).toEqual([]);
    expect(said("Forecasts")).toEqual([
      "One model (Claude Opus 5.6) refused 1 of its 5 prompts in the most recent run. Learn more",
      "One model (GPT-6 Astra) refused 2 of its 5 prompts in the most recent run. Learn more",
    ]);
    // Open Learn more modal for Opus, verify reasons, then switch tabs and verify it clears.
    const buttons = screen.getAllByRole("button", { name: "Learn more" });
    fireEvent.click(buttons[0]!);
    const dialog = document.querySelector<HTMLDialogElement>(".ui-refusal-dialog")!;
    expect(dialog.open).toBe(true);
    expect(dialog.textContent).toContain("Claude Opus 5.6");
    expect(dialog.textContent).toContain("bio");
    fireEvent.click(dialog.querySelector(".ui-refusal-close")!);
    expect(dialog.open).toBe(false);
    // Open Learn more modal for GPT (no recorded reasons -> honest fallback).
    fireEvent.click(buttons[1]!);
    expect(dialog.open).toBe(true);
    expect(dialog.textContent).toContain("No specific safety filter or refusal reason was recorded");
    fireEvent.click(dialog.querySelector(".ui-refusal-close")!);
    unmount();
    // The policy and capability run was refused; the newest run was not.
    const policyWarnings = [{ model: "Claude Opus 5.6", refused_prompts: 1, total_prompts: 1, reasons: ["bio"] }];
    render(
      <App
        data={airoData({
          ...b,
          CONDITIONAL: { ...b.CONDITIONAL!, refusal_warnings: policyWarnings },
          CAPABILITY: { ...b.CAPABILITY!, refusal_warnings: policyWarnings },
        })}
      />,
    );
    const expected = ["One model (Claude Opus 5.6) refused 1 of its 1 prompts in the most recent run. Learn more"];
    expect(said("Capability")).toEqual(expected);
    expect(said("Policy levers")).toEqual(expected);
    expect(said("FAQ")).toEqual([]);
    expect(said("Forecasts")).toEqual([]);
  });

  it("the calibration chart draws Graph 3's three series", () => {
    const series = g3Series(data("tracked").G3)!;
    expect(series.map((s) => s.key)).toEqual(["panel", "super", "tools"]);
    within_("tracked", <CalibrationChart series={series} domainMax={1} fmt={(v) => Math.round(v * 100) + "%"} />);
    expect(document.querySelectorAll("svg path")).toHaveLength(3);
  });
});
