// The shell: page addresses, the frame's facts, and the Data page's texts.
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { llmsText, navigate, parseRoute, pathOf, promptText, Shell, type Site } from "../src/shell/index.ts";

const SITE: Site = {
  id: "airo",
  description: "A test dashboard.",
  cadence: "Runs Tuesday and Friday",
  cadenceDays: 4,
  views: [
    { id: "overview", label: "Overview" },
    { id: "capability", label: "Capability" },
  ],
  reports: [],
  download: { name: "airo-data.zip", href: "data/airo-data.zip" },
  files: [
    { name: "README.md", has: "what each file is." },
    { name: "forecasts.csv", has: "one row per forecast." },
  ],
  join: "On run and question.",
  about: ["About text."],
  method: ["Method text."],
  repository: "https://example.org/code",
};
const VIEWS = SITE.views.map((view) => view.id);
const DAY = 86_400_000;

afterEach(() => {
  cleanup();
  navigate("/", { replace: true });
});

describe("page addresses", () => {
  it("reads the page, the view and the settings", () => {
    const at = (href: string) => {
      const route = parseRoute(href, VIEWS);
      return [route.page, route.view, route.params.toString()];
    };
    expect(at("/")).toEqual(["forecasts", "overview", ""]);
    expect(at("/forecasts")).toEqual(["forecasts", "overview", ""]);
    expect(at("/forecasts/capability?horizon=2050")).toEqual(["forecasts", "capability", "horizon=2050"]);
    expect(at("/forecasts/unknown")).toEqual(["forecasts", "overview", ""]);
    expect(at("/data/")).toEqual(["data", "overview", ""]);
    expect(at("/about?question=Q1")).toEqual(["about", "overview", "question=Q1"]);
    // A saved copy opened from disk shows the Forecasts page.
    expect(at("file:///Users/x/index.html")).toEqual(["forecasts", "overview", ""]);
  });

  it("writes the default view without a path of its own", () => {
    expect([pathOf("forecasts", "overview", VIEWS), pathOf("forecasts", "capability", VIEWS), pathOf("data"), pathOf("about")]).toEqual([
      "/forecasts",
      "/forecasts/capability",
      "/data",
      "/about",
    ]);
  });
});

describe("the frame", () => {
  const show = (lastRun: string | null, now: number, example = false) =>
    render(
      <Shell site={SITE} facts={{ lastRun, models: [{ label: "Model A", detail: "150" }], example }} route={parseRoute("/forecasts/capability", VIEWS)} download={{ href: "data/airo-data.zip" }} now={now}>
        <p>page</p>
      </Shell>,
    );

  it("says when the last run is later than the schedule allows", () => {
    show("2026-11-20", Date.parse("2026-11-24") + DAY / 2);
    expect(document.querySelector(".fresh")!.textContent).toBe("Last run 20 Nov 2026·Runs Tuesday and Friday·1 model");
    cleanup();
    show("2026-11-20", Date.parse("2026-11-26"));
    expect(document.querySelector(".fresh")!.textContent).toBe("Last run 20 Nov 2026·6 days agoUpdate is late·Runs Tuesday and Friday·1 model");
    cleanup();
    show("2026-11-20", Date.parse("2026-11-26"), true);
    expect(document.querySelector(".fresh .flag")).toBeNull();
    expect(document.querySelector("h1 .flag")!.textContent).toBe("Example data");
    cleanup();
    show(null, Date.parse("2026-11-26"));
    expect(document.querySelector(".fresh b")!.textContent).toBe("No run yet");
  });

  it("lists the public dashboards, marks this one, and draws tabs for several views", () => {
    show("2026-11-20", Date.parse("2026-11-21"));
    expect([...document.querySelectorAll(".foot a[href$='.org/']")].map((a) => a.textContent)).toEqual(["AIRO", "RSI"]);
    expect(document.querySelector(".foot [aria-current='page']")!.textContent).toBe("AIRO");
    expect([...document.querySelectorAll(".views a")].map((a) => [a.textContent, a.getAttribute("href"), a.getAttribute("aria-current")])).toEqual([
      ["Overview", "/forecasts", null],
      ["Capability", "/forecasts/capability", "page"],
    ]);
    fireEvent.click(screen.getByText("1 model", { exact: false }));
    expect(document.querySelector(".menu")!.textContent).toContain("Model A150");
  });
});

describe("the Data page's texts", () => {
  it("tells an assistant where the files are and what to report", () => {
    const prompt = promptText(SITE);
    expect(prompt.split("\n").slice(0, 4)).toEqual([
      "Download https://airo.forecastingresearch.org/data/airo-data.zip and unzip it.",
      "Read README.md first. Then read these files:",
      "- forecasts.csv: one row per forecast.",
      "",
    ]);
    expect(prompt).toContain("More context: https://airo.forecastingresearch.org/about");
  });

  it("summarizes the dashboard for language models", () => {
    const text = llmsText(SITE, { lastRun: "2026-11-20", models: [{ label: "Model A" }], example: false });
    expect(text.split("\n").slice(0, 4)).toEqual([
      "# AIRO: Automated AI Risk Outlook",
      "",
      "> A test dashboard.",
      "> Runs Tuesday and Friday. Last run: 20 Nov 2026. Models in the latest run: Model A.",
    ]);
    expect(text).toContain("- [airo-data.zip](https://airo.forecastingresearch.org/data/airo-data.zip)");
  });
});
