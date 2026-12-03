import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { useRef } from "react";
import { afterEach, describe, expect, it } from "vitest";
import { PointTooltip, safeUrl, thinTicks, useContainerWidth, useHoverTooltip, useNarrow } from "../src/index.ts";

afterEach(cleanup);
const tips = () => [...document.querySelectorAll<HTMLElement>(".ui-tip")];

function Legend({ help }: { help: string }) {
  const tip = useHoverTooltip<string>();
  return (
    <>
      {["a", "b"].map((key) => (
        <button key={key} data-key={key} {...tip.target(key)}>
          {key}
        </button>
      ))}
      {tip.active && (
        <PointTooltip anchor={tip.active.anchor} id={tip.id}>
          {help} {tip.active.key}
        </PointTooltip>
      )}
    </>
  );
}

describe("useHoverTooltip + PointTooltip", () => {
  const button = (key: string) => document.querySelector<HTMLElement>(`[data-key=${key}]`)!;

  it("shows on hover and focus, names itself to the mark, and goes on leave, blur and Escape", () => {
    render(<Legend help="About" />);
    expect(tips()).toHaveLength(0);
    fireEvent.mouseEnter(button("a"));
    expect(tips()).toHaveLength(1);
    const box = tips()[0]!.querySelector("[role=tooltip]")!;
    expect(box.textContent).toBe("About a");
    expect(button("a").getAttribute("aria-describedby")).toBe(box.id);
    expect(button("b").hasAttribute("aria-describedby")).toBe(false);
    fireEvent.mouseLeave(button("a"));
    expect(tips()).toHaveLength(0);
    fireEvent.focus(button("b"));
    expect(tips()[0]!.textContent).toBe("About b");
    fireEvent.keyDown(button("b"), { key: "Escape" });
    expect(tips()).toHaveLength(0);
    fireEvent.focus(button("b"));
    fireEvent.blur(button("b"));
    expect(tips()).toHaveLength(0);
  });

  it("goes on a press anywhere else, and stays on a press on its own mark", () => {
    render(<Legend help="About" />);
    fireEvent.mouseEnter(button("a"));
    fireEvent.pointerDown(button("a"));
    expect(tips()).toHaveLength(1);
    fireEvent.pointerDown(document.body);
    expect(tips()).toHaveLength(0);
  });

  it("is rendered in the body, outside whatever clips the chart, and renders its content as text", () => {
    const { container } = render(<Legend help={'<img src=x onerror="1">'} />);
    fireEvent.mouseEnter(button("a"));
    expect(container.querySelector(".ui-tip")).toBeNull();
    expect(tips()[0]!.parentElement).toBe(document.body);
    expect(tips()[0]!.querySelector("img")).toBeNull();
    expect(tips()[0]!.textContent).toBe('<img src=x onerror="1"> a');
  });
});

function Chart({ x, interactive, motion }: { x: number; interactive?: boolean; motion?: boolean }) {
  const box = useRef<HTMLDivElement>(null);
  return (
    <div ref={box}>
      <svg viewBox="0 0 100 100" />
      <PointTooltip box={box} x={x} y={10} maxWidth={500} interactive={interactive} motion={motion}>
        point {x}
      </PointTooltip>
    </div>
  );
}

describe("PointTooltip at a chart point", () => {
  it("is open while mounted, passes the pointer through unless interactive, and follows its props", () => {
    const { rerender, unmount } = render(<Chart x={10} />);
    const tip = tips()[0]!;
    expect(tip.textContent).toBe("point 10");
    expect(tip.style.pointerEvents).toBe("none");
    expect(tip.hasAttribute("data-motion")).toBe(false);
    expect(tip.querySelector<HTMLElement>(".ui-tip-box")!.style.maxWidth).toBe("500px");
    // Popper has taken over its position.
    expect(tip.style.position).toBe("absolute");
    rerender(<Chart x={40} interactive motion />);
    expect(tips()).toHaveLength(1);
    expect(tips()[0]!.textContent).toBe("point 40");
    expect(tips()[0]!.style.pointerEvents).toBe("");
    expect(tips()[0]!.hasAttribute("data-motion")).toBe(true);
    unmount();
    expect(tips()).toHaveLength(0);
  });
});

describe("safeUrl", () => {
  it("passes absolute http(s) addresses unchanged", () => {
    for (const url of ["https://example.org/a?b=1#c", "http://example.org", "HTTPS://EXAMPLE.ORG/x"]) expect(safeUrl(url)).toBe(url);
  });

  it("refuses everything else a blob might carry", () => {
    for (const value of ["javascript:alert(1)", "JaVaScRiPt:alert(1)", "data:text/html,x", "vbscript:x", "//example.org", "/path", "example.org", " https://example.org", "https://", "http://[bad", "", null, undefined, 3, {}, ["https://example.org"]]) {
      expect(safeUrl(value)).toBeUndefined();
    }
  });
});

describe("thinTicks", () => {
  it("keeps the ticks that have room after the one before", () => {
    const x = (v: number) => v * 10;
    expect(thinTicks([0, 1, 2, 3, 4, 5], x, 20)).toEqual([0, 2, 4]);
    expect(thinTicks([0, 1, 5, 6], x, 15)).toEqual([0, 5]);
    expect(thinTicks([0, 1, 2], x, 0)).toEqual([0, 1, 2]);
    expect(thinTicks([], x, 20)).toEqual([]);
  });
});

function Measured() {
  const ref = useRef<HTMLDivElement>(null);
  const width = useContainerWidth(ref, 880);
  const narrow = useNarrow(760);
  return (
    <div ref={ref} data-width={width} data-narrow={String(narrow)}>
      x
    </div>
  );
}

describe("responsive hooks", () => {
  it("uses the fallback until the element has a width, then the measured width", () => {
    const original = Element.prototype.getBoundingClientRect;
    try {
      render(<Measured />);
      expect(document.querySelector("[data-width]")!.getAttribute("data-width")).toBe("880");
      cleanup();
      Element.prototype.getBoundingClientRect = () => new DOMRect(0, 0, 412.4, 10);
      render(<Measured />);
      expect(document.querySelector("[data-width]")!.getAttribute("data-width")).toBe("412");
    } finally {
      Element.prototype.getBoundingClientRect = original;
    }
  });

  it("follows the viewport's media query", () => {
    const original = window.matchMedia;
    const listeners = new Set<(event: MediaQueryListEvent) => void>();
    let matches = true;
    window.matchMedia = ((query: string) =>
      ({
        get matches() {
          return matches;
        },
        media: query,
        addEventListener: (_: string, listener: (event: MediaQueryListEvent) => void) => listeners.add(listener),
        removeEventListener: (_: string, listener: (event: MediaQueryListEvent) => void) => listeners.delete(listener),
      }) as unknown as MediaQueryList) as typeof window.matchMedia;
    try {
      const { unmount } = render(<Measured />);
      const narrow = () => document.querySelector("[data-narrow]")!.getAttribute("data-narrow");
      expect(narrow()).toBe("true");
      matches = false;
      act(() => listeners.forEach((listener) => listener({ matches: false } as MediaQueryListEvent)));
      expect(narrow()).toBe("false");
      unmount();
      expect(listeners.size).toBe(0);
    } finally {
      window.matchMedia = original;
    }
  });
});
