// The shell: page addresses, the frame's facts, the Data page's texts, and the parts a view is built from.
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  changeSince,
  ChartCard,
  closeQuestion,
  DataPage,
  Figure,
  ForecastCard,
  llmsText,
  navigate,
  openQuestion,
  param,
  parseRoute,
  pathOf,
  promptText,
  QuestionList,
  QuestionMenu,
  Segmented,
  Shell,
  SidePanel,
  type Site,
} from "../src/shell/index.ts";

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

  it("reads a view setting, or its fallback when the address has none or one that is not allowed", () => {
    const params = new URLSearchParams("horizon=2050&scale=cubic");
    expect([param(params, "horizon", ["2030", "2050"], "2030"), param(params, "scale", ["linear", "log"], "linear"), param(params, "q", ["a", "b"], "a")]).toEqual(["2050", "linear", "a"]);
  });

  it("closes a dialog that opened with the address in one step, after a step inside it", () => {
    navigate("/forecasts?question=a", { replace: true });
    const entries = history.length;
    openQuestion("b");
    expect([location.search, history.length]).toEqual(["?question=b", entries]);
    closeQuestion();
    expect([location.pathname + location.search, history.length]).toEqual(["/forecasts", entries]);
  });
});

describe("the change line", () => {
  it("names each method change after the first date and up to the last", () => {
    const changes = ["2026-10-21", "2026-12-04"];
    expect(changeSince("2026-09-02", "2026-11-24", changes)).toBe("Change since 2 Sep 2026 · Methodology update: 21 Oct 2026");
    expect(changeSince("2026-09-02", "2026-12-04", changes)).toBe("Change since 2 Sep 2026 · Methodology updates: 21 Oct 2026, 4 Dec 2026");
    // A change on the first date is not a change since it. A change after the last date is not in the figure.
    expect(changeSince("2026-10-21", "2026-12-03", changes)).toBe("Change since 21 Oct 2026");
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

  it("saves a published file under the name the Download button shows", () => {
    const facts = { lastRun: "2026-11-20", models: [], example: false };
    const show = (name?: string) => {
      const download = { name, href: "/redlines-data.zip" };
      render(
        <Shell site={SITE} facts={facts} route={parseRoute("/data", VIEWS)} download={download}>
          <DataPage site={SITE} facts={facts} download={download} />
        </Shell>,
      );
      return [...document.querySelectorAll("a.download")].map((link) => link.getAttribute("download"));
    };
    expect(show()).toEqual(["airo-data.zip", "airo-data.zip"]);
    cleanup();
    expect(show("example.zip")).toEqual(["example.zip", "example.zip"]);
  });

  it("scrolls to a valid hash target and ignores a malformed percent-encoded hash", () => {
    const scrollIntoView = vi.fn();
    history.replaceState(null, "", "/#card%201");
    try {
      const { container } = render(
        <Shell site={SITE} facts={{ lastRun: "2026-11-20", models: [], example: false }} route={parseRoute("/forecasts", VIEWS)} download={{ href: "data/airo-data.zip" }}>
          <div
            id="card 1"
            ref={(node) => {
              if (node) node.scrollIntoView = scrollIntoView;
            }}
          />
        </Shell>,
      );
      expect(location.hash).toBe("#card%201");
      expect(container.querySelector("[id='card 1']")).toBeTruthy();
      expect(scrollIntoView).toHaveBeenCalledOnce();
    } finally {
      history.replaceState(null, "", "/");
    }
    cleanup();
    history.replaceState(null, "", "/#%E0%A4%A");
    try {
      expect(location.hash).toBe("#%E0%A4%A");
      expect(() => show("2026-11-20", Date.parse("2026-11-21"))).not.toThrow();
      expect(screen.getByText("page")).toBeTruthy();
    } finally {
      history.replaceState(null, "", "/");
    }
  });
});

describe("Segmented", () => {
  const OPTIONS = [
    { id: "2030", label: "by 2030" },
    { id: "2050", label: "by 2050" },
  ];

  it("names its group, marks the chosen option and reports a new choice", () => {
    const onChange = vi.fn();
    const { container } = render(<Segmented label="Horizon" small options={OPTIONS} value="2030" onChange={onChange} />);
    expect(container.innerHTML).toBe(
      '<div class="segmented small" role="group" aria-label="Horizon"><span class="lab">Horizon</span>' +
        '<button type="button" aria-pressed="true">by 2030</button><button type="button" aria-pressed="false">by 2050</button></div>',
    );
    fireEvent.click(screen.getByText("by 2050"));
    expect(onChange).toHaveBeenCalledWith("2050");
  });

  it("is a chart card's Chart or Table switch, with no label text", () => {
    render(
      <ChartCard id="c" title="History" table={<table />}>
        <svg />
      </ChartCard>,
    );
    expect(screen.getByRole("group", { name: "Show as" }).outerHTML).toBe(
      '<div class="segmented joined" role="group" aria-label="Show as"><button type="button" aria-pressed="true">Chart</button><button type="button" aria-pressed="false">Table</button></div>',
    );
    fireEvent.click(screen.getByText("Table"));
    expect([document.querySelector(".plot"), document.querySelector(".table-wrap table")].map(Boolean)).toEqual([false, true]);
  });
});

describe("ForecastCard", () => {
  it("gives each row of a card with several rows its own button, which opens that row", () => {
    const onOpen = vi.fn();
    render(<ForecastCard id="q" title="Question" onOpen={onOpen} rows={[{ label: "2027", value: 1, text: "1%" }, { label: "2030", value: 2, text: "2%" }]} />);
    const first = screen.getByRole("button", { name: "2027: 1%" });
    fireEvent.click(first);
    expect(onOpen).toHaveBeenLastCalledWith(first, 0);
    fireEvent.click(screen.getByText("Details"));
    expect(onOpen).toHaveBeenLastCalledWith(screen.getByText("Details"), undefined);
  });
  it("draws its chart after the rows and before the foot", () => {
    const { container } = render(<ForecastCard id="q" title="Question" rows={[{ label: "2030", value: 1, text: "1%" }]} chart={<svg />} foot="Run of 20 Nov 2026" />);
    expect([...container.querySelector("article")!.children].map((node) => node.className)).toEqual(["card-head", "rows bare", "plot", "meta"]);
  });

  it("omits bars without rendering a stray zero when max is 0", () => {
    const { container } = render(<ForecastCard id="q" title="Question" max={0} rows={[{ label: "2030", value: 1, text: "1%" }]} />);
    expect(container.querySelector(".rows")!.className).toBe("rows bare");
    expect(container.querySelector(".bar")).toBeNull();
    expect(container.querySelector(".row")!.textContent).toBe("20301%");
    cleanup();
    const positive = render(<ForecastCard id="q" title="Question" max={100} rows={[{ label: "2030", value: 25, text: "25%" }]} />);
    expect(positive.container.querySelector(".rows")!.className).toBe("rows");
    expect(positive.container.querySelector(".bar i")!.getAttribute("style")).toContain("width: 25%");
  });
});

describe("QuestionList and QuestionMenu", () => {
  const ITEMS = [
    { id: "a", label: "AI catastrophe", group: "Cross-cutting" },
    { id: "b", label: "Human extinction", group: "Cross-cutting" },
    { id: "c", label: "Cyber", group: "Domain-specific", color: "rgb(9, 105, 218)" },
  ];
  const pressed = (root: Element) => [...root.children].map((node) => (node.tagName === "BUTTON" ? `${node.textContent}:${node.getAttribute("aria-pressed")}` : node.textContent));

  it("lists the questions under their groups, marks the one shown and reports a choice", () => {
    const onChange = vi.fn();
    render(<QuestionList items={ITEMS} value="b" onChange={onChange} />);
    const list = screen.getByRole("navigation", { name: "Questions" });
    expect(pressed(list)).toEqual(["Cross-cutting", "AI catastrophe:false", "Human extinction:true", "Domain-specific", "Cyber:false"]);
    expect([...list.querySelectorAll<HTMLElement>(".swatch")].map((swatch) => swatch.style.background)).toEqual(["", "", "rgb(9, 105, 218)"]);
    fireEvent.click(screen.getByText("Cyber"));
    expect(onChange).toHaveBeenCalledWith("c");
  });

  it("brings the top of the content back into view after a choice made far down it", () => {
    render(
      <div className="with-list">
        <QuestionList items={ITEMS} value="a" onChange={() => {}} />
      </div>,
    );
    const layout = document.querySelector<HTMLElement>(".with-list")!;
    layout.scrollIntoView = vi.fn();
    const box = vi.spyOn(layout, "getBoundingClientRect").mockReturnValue({ top: 120 } as DOMRect);
    fireEvent.click(screen.getByText("Cyber"));
    expect(layout.scrollIntoView).not.toHaveBeenCalled();
    box.mockReturnValue({ top: -300 } as DOMRect);
    fireEvent.click(screen.getByText("Cyber"));
    expect(layout.scrollIntoView).toHaveBeenCalledWith({ block: "start" });
  });

  it("offers the same choice as a menu named for the question shown", () => {
    const onChange = vi.fn();
    render(<QuestionMenu items={ITEMS} value="b" onChange={onChange} />);
    fireEvent.click(screen.getByRole("button", { name: "Question: Human extinction" }));
    const menu = screen.getByRole("menu", { name: "Questions" });
    expect(pressed(menu)).toEqual(["AI catastrophe:false", "Human extinction:true", "Cyber:false"]);
    fireEvent.click(within(menu).getByText("Cyber"));
    expect(onChange).toHaveBeenCalledWith("c");
    expect(screen.queryByRole("menu")).toBeNull();
  });
});

describe("SidePanel", () => {
  it("gives Close the focus, closes on Escape only from inside, and returns focus to what opened it", () => {
    const onClose = vi.fn();
    function Page() {
      const [open, setOpen] = useState(false);
      const close = () => (setOpen(false), onClose());
      return (
        <>
          <button onClick={() => setOpen(true)}>row</button>
          {open && (
            <SidePanel label="Policy text" eyebrow="What the models were told" title="A policy" figure={<Figure small value="1.20×" label="Ensemble forecast" />} onClose={close}>
              <details>
                <summary>Condition</summary>
              </details>
            </SidePanel>
          )}
        </>
      );
    }
    render(<Page />);
    const row = screen.getByText("row");
    row.focus();
    fireEvent.click(row);
    const panel = screen.getByRole("complementary", { name: "Policy text" });
    expect([...panel.firstElementChild!.children].map((node) => node.className || node.tagName)).toEqual(["side-head", "figures", "DETAILS"]);
    expect(document.activeElement).toBe(screen.getByText("Close"));
    // Escape outside the panel belongs to the dialog or the menu that has focus.
    fireEvent.keyDown(row, { key: "Escape" });
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.keyDown(screen.getByText("Condition"), { key: "Escape" });
    expect(onClose).toHaveBeenCalledOnce();
    expect(document.querySelector(".side")).toBeNull();
    expect(document.activeElement).toBe(row);
    fireEvent.click(row);
    fireEvent.click(screen.getByText("Close"));
    expect(onClose).toHaveBeenCalledTimes(2);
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
    // EEAI's site needs a login, so the reader attaches the file.
    const closed = promptText({ ...SITE, id: "eeai" });
    expect(closed.split("\n")[0]).toBe("I attached airo-data.zip, downloaded from https://eeai.forecastingresearch.org/data.");
    expect(closed).not.toContain("More context");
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
