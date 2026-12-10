// The shell's Dialog, Download and Legend. tests/components.test.tsx tests the
// versions in "@fri/dashboard-ui" that the pages not on the shell use.
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Dialog, type DialogContent, Download, Legend } from "../src/shell/index.ts";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("Legend", () => {
  it("lists entries, with a colour or a ring where one is given", () => {
    const { container } = render(<Legend items={[{ label: "Median" }, { label: "Experts", color: "#0969da", hollow: true }]} />);
    const [first, second] = container.querySelectorAll<HTMLElement>(".chart-legend span");
    expect([first!.textContent, first!.getAttribute("style"), first!.className]).toEqual(["Median", null, ""]);
    expect([second!.textContent, second!.style.getPropertyValue("--legend-color"), second!.className]).toEqual(["Experts", "#0969da", "hollow"]);
  });

  it("names a marker's shape only where one is given", () => {
    const { container } = render(<Legend items={[{ label: "Median" }, { label: "Trend", marker: "dash" }]} />);
    expect(container.innerHTML).toBe('<div class="chart-legend"><span>Median</span><span data-marker="dash">Trend</span></div>');
  });
});

describe("Download", () => {
  it("links to a file published beside the page", () => {
    render(<Download href="eeai-data.zip">Download data</Download>);
    const link = screen.getByText("Download data") as HTMLAnchorElement;
    expect([link.tagName, link.getAttribute("href"), link.getAttribute("download"), link.className]).toEqual(["A", "eeai-data.zip", "", "download"]);
    cleanup();
    render(<Download href="redlines-data.zip" saveAs="airo-data.zip">Download data</Download>);
    expect(screen.getByText("Download data").getAttribute("download")).toBe("airo-data.zip");
  });

  it("makes the file in the browser only when asked", () => {
    URL.createObjectURL = vi.fn(() => "blob:made");
    URL.revokeObjectURL = vi.fn();
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    const file = vi.fn(() => ({ name: "rsi-forecasts.csv", text: '"run"' }));
    render(<Download id="download" file={file}>All runs (CSV)</Download>);
    expect(file).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("All runs (CSV)"));
    expect(file).toHaveBeenCalledOnce();
    expect(click).toHaveBeenCalledOnce();
    expect(screen.getByText("All runs (CSV)").id).toBe("download");
  });

  it("can be disabled while there is nothing to download", () => {
    const file = vi.fn(() => ({ name: "x.csv", text: "" }));
    render(<Download disabled file={file}>All runs (CSV)</Download>);
    const button = screen.getByText("All runs (CSV)") as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    fireEvent.click(button);
    expect(file).not.toHaveBeenCalled();
    cleanup();
    render(<Download disabled href="data.zip">Download data</Download>);
    expect(screen.getByText("Download data").tagName).toBe("BUTTON");
  });
});

function Page({ onClose }: { onClose?: () => void }) {
  const [content, setContent] = useState<DialogContent | null>(null);
  const show = (label: string, opener?: HTMLElement): void =>
    setContent({
      label,
      title: <em>{label} title</em>,
      opener,
      views: [
        { name: "Forecasts", render: () => <p>{label} forecasts</p> },
        { name: "Definition", render: () => <p>{label} definition</p> },
      ],
      steps: {
        previous: label === "Q1.2" ? { label: "Q1.1 title", go: () => show("Q1.1") } : undefined,
        next: label === "Q1.1" ? { label: "Q1.2 title", go: () => show("Q1.2") } : undefined,
        position: label === "Q1.1" ? "1 of 2" : "2 of 2",
      },
    });
  const open = (label: string) => (event: { currentTarget: HTMLElement }) => show(label, event.currentTarget);
  return (
    <>
      <button onClick={open("Q1.1")}>open one</button>
      <button onClick={open("Q1.2")}>open two</button>
      <Dialog
        content={content}
        onClose={() => {
          setContent(null);
          onClose?.();
        }}
      />
    </>
  );
}

describe("Dialog", () => {
  const texts = (selector: string) => [...document.querySelectorAll(selector)].map((node) => node.textContent);
  const dialog = () => document.querySelector<HTMLDialogElement>("#question-dialog")!;
  const pressed = () => [...document.querySelectorAll("#question-views button")].map((button) => `${button.textContent}:${button.getAttribute("aria-pressed")}`);

  it("is closed and empty until given content", () => {
    render(<Page />);
    expect(dialog().open).toBe(false);
    expect(dialog().getAttribute("aria-labelledby")).toBe("question-title");
    expect(document.querySelector("#question-content")!.textContent).toBe("");
  });

  it("opens as a modal on its first view and switches views", () => {
    render(<Page />);
    fireEvent.click(screen.getByText("open one"));
    expect(dialog().open).toBe(true);
    expect(document.querySelector("#question-id")!.textContent).toBe("Q1.1");
    expect(document.querySelector("#question-title")!.innerHTML).toBe("<em>Q1.1 title</em>");
    expect(pressed()).toEqual(["Forecasts:true", "Definition:false"]);
    expect(document.querySelector("#question-content")!.textContent).toBe("Q1.1 forecasts");
    fireEvent.click(screen.getByText("Definition"));
    expect(pressed()).toEqual(["Forecasts:false", "Definition:true"]);
    expect(document.querySelector("#question-content")!.textContent).toBe("Q1.1 definition");
    // showModal() focuses the control carrying the autofocus attribute.
    expect(document.activeElement).toBe(document.querySelector("#question-close"));
  });

  it("closes from its button, tells the page, and returns focus to what opened it", () => {
    const onClose = vi.fn();
    render(<Page onClose={onClose} />);
    fireEvent.click(screen.getByText("open two"));
    fireEvent.click(screen.getByText("Close"));
    expect(dialog().open).toBe(false);
    expect(onClose).toHaveBeenCalledOnce();
    expect(document.activeElement).toBe(screen.getByText("open two"));
  });

  it("closes on a click on the backdrop, not on a click inside", () => {
    render(<Page />);
    fireEvent.click(screen.getByText("open one"));
    fireEvent.click(document.querySelector(".question-body")!);
    expect(dialog().open).toBe(true);
    fireEvent.click(dialog());
    expect(dialog().open).toBe(false);
  });

  it("steps to the next and previous question and keeps the view that is open", () => {
    render(<Page />);
    fireEvent.click(screen.getByText("open one"));
    expect(texts(".question-steps")).toEqual(["1 of 2NextQ1.2 title"]);
    fireEvent.click(screen.getByText("Definition"));
    fireEvent.click(screen.getByText("Q1.2 title"));
    expect(document.querySelector("#question-id")!.textContent).toBe("Q1.2");
    expect(pressed()).toEqual(["Forecasts:false", "Definition:true"]);
    expect(document.querySelector("#question-content")!.textContent).toBe("Q1.2 definition");
    expect(texts(".question-steps")).toEqual(["PreviousQ1.1 title2 of 2"]);
    fireEvent.click(screen.getByText("Q1.1 title"));
    expect(document.querySelector("#question-id")!.textContent).toBe("Q1.1");
  });

  it("keeps the open view by its name, and shows the first view where a question has no such view", () => {
    const view = (name: string) => ({ name, render: () => <p>{name} text</p> });
    const sets = [[view("Forecasts"), view("Definition")], [view("Forecasts"), view("Outcomes"), view("Definition")], [view("Forecasts")]];
    function Steps() {
      const [at, setAt] = useState<number | null>(null);
      const content = at == null ? null : { label: "Q", title: "Title", views: sets[at]!, steps: { next: { label: "next question", go: () => setAt(at + 1) }, position: "" } };
      return (
        <>
          <button onClick={() => setAt(0)}>open</button>
          <Dialog content={content} onClose={() => setAt(null)} />
        </>
      );
    }
    render(<Steps />);
    fireEvent.click(screen.getByText("open"));
    fireEvent.click(screen.getByText("Definition"));
    fireEvent.click(screen.getByText("next question"));
    expect(pressed()).toEqual(["Forecasts:false", "Outcomes:false", "Definition:true"]);
    expect(document.querySelector("#question-content")!.textContent).toBe("Definition text");
    fireEvent.click(screen.getByText("next question"));
    expect(pressed()).toEqual(["Forecasts:true"]);
  });

  it("starts every opening on the first view, whatever was showing before", () => {
    render(<Page />);
    fireEvent.click(screen.getByText("open one"));
    fireEvent.click(screen.getByText("Definition"));
    fireEvent.click(screen.getByText("Close"));
    fireEvent.click(screen.getByText("open one"));
    expect(pressed()).toEqual(["Forecasts:true", "Definition:false"]);
    expect(document.querySelector("#question-content")!.textContent).toBe("Q1.1 forecasts");
  });
});
