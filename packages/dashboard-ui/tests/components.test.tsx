import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Card, Dialog, type DialogContent, Download, Eyebrow, Legend, mergeRefusalWarnings, ModelTable, opensDialog, Panel, Rationales, type RefusalWarning, RefusalWarnings, Stat, Toggle, useHoverHint } from "../src/index.ts";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("Card, Panel, Eyebrow, Stat", () => {
  it("render their label and content", () => {
    const { container } = render(
      <Panel className="wide" style={{ padding: 24 }}>
        <Eyebrow>Headline</Eyebrow>
        <Card label="Public fast year" className="first">
          <span>12%</span>
        </Card>
        <Stat label="Brier" value="0.12" color="red" />
      </Panel>,
    );
    expect(container.innerHTML).toBe(
      '<div class="ui-panel wide" style="padding: 24px;"><div class="ui-eyebrow">Headline</div>' +
        '<article class="card first"><div class="label">Public fast year</div><span>12%</span></article>' +
        '<div class="ui-stat"><div class="ui-stat-label">Brier</div><div class="ui-stat-value" style="color: red;">0.12</div></div></div>',
    );
  });
});

describe("RefusalWarnings", () => {
  const opus: RefusalWarning = {
    model: "Claude Opus 5.6",
    refused_prompts: 1,
    total_prompts: 5,
    reasons: ["bio", "<script>alert(1)</script>"],
    provider: "Anthropic",
    refused_calls: ["independent"],
    refusal_count: 3,
  };
  const gpt: RefusalWarning = {
    model: "GPT-6 Astra",
    refused_prompts: 1,
    total_prompts: 1,
    reasons: [],
    provider: "OpenAI",
  };

  it("renders nothing when there are no warnings", () => {
    const { container, rerender } = render(<RefusalWarnings warnings={undefined} />);
    expect(container.innerHTML).toBe("");
    rerender(<RefusalWarnings warnings={[]} />);
    expect(container.innerHTML).toBe("");
  });

  it("renders one standardized toast per refusing model, deduplicated, with an accessible Learn more modal", () => {
    const { rerender } = render(<RefusalWarnings warnings={[opus, opus, gpt]} />);
    const toasts = screen.getAllByRole("status");
    expect(toasts.map((node) => node.textContent)).toEqual([
      "One model (Claude Opus 5.6) refused 1 of its 5 prompts in the most recent run. Learn more",
      "One model (GPT-6 Astra) refused 1 of its 1 prompts in the most recent run. Learn more",
    ]);

    const buttons = screen.getAllByRole("button", { name: "Learn more" });
    expect(buttons).toHaveLength(2);
    expect(buttons[0]!.getAttribute("aria-haspopup")).toBe("dialog");

    // Open Opus modal: lists recorded reasons as safe plain text (no script injection).
    fireEvent.click(buttons[0]!);
    const dialog = document.querySelector<HTMLDialogElement>(".ui-refusal-dialog")!;
    expect(dialog.open).toBe(true);
    expect(dialog.querySelector(".ui-refusal-dialog-title")!.textContent).toBe("Claude Opus 5.6");
    expect([...dialog.querySelectorAll(".ui-refusal-reasons li")].map((li) => li.textContent)).toEqual(["bio", "<script>alert(1)</script>"]);
    expect(dialog.querySelector("script")).toBeNull();
    expect(document.activeElement).toBe(dialog.querySelector(".ui-refusal-close"));

    // Close returns focus to the Learn more button that opened it.
    fireEvent.click(dialog.querySelector(".ui-refusal-close")!);
    expect(dialog.open).toBe(false);
    expect(document.activeElement).toBe(buttons[0]);

    // Open GPT modal: honest fallback when no specific filter/reason was recorded.
    fireEvent.click(buttons[1]!);
    expect(dialog.open).toBe(true);
    expect(dialog.querySelector(".ui-refusal-dialog-title")!.textContent).toBe("GPT-6 Astra");
    expect(dialog.querySelector(".ui-refusal-reasons")).toBeNull();
    expect(dialog.querySelector(".ui-refusal-fallback")!.textContent).toContain("No specific safety filter or refusal reason was recorded");

    // Backdrop click closes modal and restores focus.
    fireEvent.click(dialog);
    expect(dialog.open).toBe(false);
    expect(document.activeElement).toBe(buttons[1]);

    // Clearing warnings removes all toasts and dialog.
    rerender(<RefusalWarnings warnings={undefined} />);
    expect(screen.queryAllByRole("status")).toEqual([]);
    expect(document.querySelector(".ui-refusal-dialog")).toBeNull();
  });

  it("merges warnings across arms/instruments without duplicating a model", () => {
    expect(
      mergeRefusalWarnings([
        [{ model: "Claude Opus 5.6", refused_prompts: 1, total_prompts: 1, reasons: ["bio"], refusal_count: 3 }],
        [{ model: "Claude Opus 5.6", refused_prompts: 1, total_prompts: 1, reasons: ["cyber", "unknown"], refusal_count: 2 }],
        [{ model: "GPT-6 Astra", refused_prompts: 1, total_prompts: 1, reasons: ["content_filter"] }],
      ]),
    ).toEqual([
      { model: "Claude Opus 5.6", refused_prompts: 2, total_prompts: 2, reasons: ["bio", "cyber"], refusal_count: 5 },
      { model: "GPT-6 Astra", refused_prompts: 1, total_prompts: 1, reasons: ["content_filter"] },
    ]);
  });
});

describe("Toggle", () => {
  it("marks the chosen option and reports a new choice", () => {
    const onChange = vi.fn();
    render(<Toggle label="Scale" value="log" onChange={onChange} options={[{ key: "log", label: "Log" }, { key: "linear", label: "Linear" }]} />);
    expect(screen.getByRole("group", { name: "Scale" })).toBeTruthy();
    expect(screen.getByText("Log").getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByText("Linear").getAttribute("aria-pressed")).toBe("false");
    fireEvent.click(screen.getByText("Linear"));
    expect(onChange).toHaveBeenCalledWith("linear");
  });
});

describe("Legend", () => {
  it("lists entries, with a colour or a ring where one is given", () => {
    const { container } = render(<Legend items={[{ label: "Median" }, { label: "Experts", color: "#0969da", hollow: true }]} />);
    const [first, second] = container.querySelectorAll<HTMLElement>(".chart-legend span");
    expect([first!.textContent, first!.getAttribute("style"), first!.className]).toEqual(["Median", null, ""]);
    expect([second!.textContent, second!.style.getPropertyValue("--legend-color"), second!.className]).toEqual(["Experts", "#0969da", "hollow"]);
  });
});

describe("ModelTable", () => {
  it("gives each model a row and each condition a column", () => {
    const { container } = render(
      <ModelTable
        columns={["Full web access", "FRI domain excluded"]}
        rows={[
          { label: "Model A", cells: ["40%", "20%"] },
          { label: "Ensemble", cells: ["40%", "20%"] },
        ]}
      />,
    );
    expect(container.innerHTML).toBe(
      '<table class="comparison"><thead><tr><th>Model</th><th>Full web access</th><th>FRI domain excluded</th></tr></thead>' +
        '<tbody><tr><th scope="row">Model A</th><td>40%</td><td>20%</td></tr><tr><th scope="row">Ensemble</th><td>40%</td><td>20%</td></tr></tbody></table>',
    );
  });
});

describe("Rationales", () => {
  const columns = (id: string) => [
    { heading: "Full web access", text: `${id} with the web` },
    { heading: "FRI domain excluded", text: `${id} without FRI` },
  ];
  const models = [{ id: "a", label: "Model A" }, { id: "b", label: "Model B" }];

  it("shows the first model's rationales, then the one chosen", () => {
    const { container } = render(<Rationales intro="Model rationales for this section." models={models} columns={columns} />);
    expect(container.querySelector(".rationale-intro")!.textContent).toBe("Model rationales for this section.");
    const text = () => [...container.querySelectorAll(".rationale-columns section")].map((section) => section.textContent);
    expect(text()).toEqual(["Full web accessa with the web", "FRI domain excludeda without FRI"]);
    expect(screen.getByText("Model A").getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(screen.getByText("Model B"));
    expect(text()).toEqual(["Full web accessb with the web", "FRI domain excludedb without FRI"]);
    expect([screen.getByText("Model A").getAttribute("aria-pressed"), screen.getByText("Model B").getAttribute("aria-pressed")]).toEqual(["false", "true"]);
  });

  it("renders nothing to choose when there are no models", () => {
    const { container } = render(<Rationales models={[]} columns={columns} />);
    expect(container.querySelector(".rationale-intro")).toBeNull();
    expect(container.querySelectorAll("button, section")).toHaveLength(0);
  });
});

describe("Download", () => {
  it("links to a file published beside the page", () => {
    render(<Download href="eeai-data.zip">Download data</Download>);
    const link = screen.getByText("Download data") as HTMLAnchorElement;
    expect([link.tagName, link.getAttribute("href"), link.hasAttribute("download"), link.className]).toEqual(["A", "eeai-data.zip", true, "download"]);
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
  const open = (label: string) => (event: { currentTarget: HTMLElement }) =>
    setContent({
      label,
      title: <em>{label} title</em>,
      opener: event.currentTarget,
      views: [
        { name: "Forecasts", render: () => <p>{label} forecasts</p> },
        { name: "Definition", render: () => <p>{label} definition</p> },
      ],
    });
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
    fireEvent.click(document.querySelector(".question-shell")!);
    expect(dialog().open).toBe(true);
    fireEvent.click(dialog());
    expect(dialog().open).toBe(false);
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

describe("opensDialog", () => {
  it("is true anywhere in the row except on another control", () => {
    document.body.innerHTML = '<table><tr id="row"><td id="cell">x</td><td><button id="trigger"><b id="inside">q</b></button></td><td><a id="link" href="#">report</a></td></tr></table>';
    const trigger = document.getElementById("trigger");
    const at = (id: string) => opensDialog({ target: document.getElementById(id) }, trigger);
    expect([at("cell"), at("trigger"), at("inside"), at("link")]).toEqual([true, true, true, false]);
    expect(opensDialog({ target: null }, trigger)).toBe(true);
  });
});

function Hinted() {
  const hint = useHoverHint("Click for details");
  return (
    <>
      <div data-testid="row" {...hint.row}>
        <button data-testid="trigger" {...hint.trigger}>
          open
        </button>
      </div>
      {hint.element}
    </>
  );
}

describe("useHoverHint", () => {
  const hint = () => document.getElementById("forecast-detail-hint")!;

  it("follows a mouse, ignores touch, and hides when the pointer leaves", () => {
    render(<Hinted />);
    expect([hint().hidden, hint().textContent, hint().getAttribute("role")]).toEqual([true, "Click for details", "tooltip"]);
    expect(screen.getByTestId("trigger").getAttribute("aria-describedby")).toBe("forecast-detail-hint");
    fireEvent.pointerMove(screen.getByTestId("row"), { pointerType: "touch", clientX: 100, clientY: 100 });
    expect(hint().hidden).toBe(true);
    fireEvent.pointerMove(screen.getByTestId("row"), { pointerType: "mouse", clientX: 100, clientY: 200 });
    expect([hint().hidden, hint().style.left, hint().style.top]).toEqual([false, "112px", "218px"]);
    fireEvent.pointerLeave(screen.getByTestId("row"));
    expect(hint().hidden).toBe(true);
  });

  it("sits under the control on keyboard focus and hides on blur, Escape and resize", () => {
    render(<Hinted />);
    const trigger = screen.getByTestId("trigger");
    trigger.getBoundingClientRect = () => ({ left: 40, top: 100, right: 140, bottom: 130, width: 100, height: 30, x: 40, y: 100, toJSON: () => ({}) });
    // Only for focus the browser would draw a ring for: a mouse click does not summon the hint.
    const matches = vi.spyOn(trigger, "matches").mockReturnValue(false);
    fireEvent.focus(trigger);
    expect(hint().hidden).toBe(true);
    matches.mockReturnValue(true);
    fireEvent.focus(trigger);
    expect(matches).toHaveBeenCalledWith(":focus-visible");
    expect([hint().hidden, hint().style.left, hint().style.top]).toEqual([false, "40px", "136px"]);
    fireEvent.blur(trigger);
    expect(hint().hidden).toBe(true);
    fireEvent.focus(trigger);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(hint().hidden).toBe(true);
    fireEvent.focus(trigger);
    fireEvent(window, new Event("resize"));
    expect(hint().hidden).toBe(true);
  });
});
