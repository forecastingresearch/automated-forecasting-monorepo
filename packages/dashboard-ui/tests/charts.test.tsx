import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AxisX, Band, ChartFrame, Dot, EndLabels, GridY, HitTarget, Line } from "../src/charts/Chart.tsx";
import { extent, linear, log, spread, ticks, time } from "../src/charts/scale.ts";
import { useAnchoredTooltip } from "../src/charts/useAnchoredTooltip.ts";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("scales", () => {
  it("maps a domain onto pixels, either way up", () => {
    const y = linear([0, 100], [194, 18]);
    expect([y(0), y(50), y(100)]).toEqual([194, 106, 18]);
    expect(linear([10, 20], [0, 100])(12.5)).toBe(25);
  });

  it("puts a one-point domain in the middle, or where it is told", () => {
    expect(linear([5, 5], [56, 710])(5)).toBe(383);
    expect(linear([5, 5], [56, 710], 380)(5)).toBe(380);
  });

  it("spaces orders of magnitude evenly on a log scale", () => {
    const y = log([0.001, 1], [300, 0]);
    expect([y(0.001), y(0.01), y(0.1), y(1)].map(Math.round)).toEqual([300, 200, 100, 0]);
  });

  it("reads dates, finds extents, and picks round ticks", () => {
    expect(time("2026-11-20") - time("2026-11-13")).toBe(7 * 86_400_000);
    expect(extent([3, null, -1, undefined, NaN, 8])).toEqual([-1, 8]);
    expect(extent([null])).toBeNull();
    expect(ticks(100)).toEqual([0, 20, 40, 60, 80, 100]);
    expect(ticks(0.83)).toEqual([0, 0.2, 0.4, 0.6, 0.8, 1]);
    expect(ticks(7, 4)).toEqual([0, 2, 4, 6, 8]);
  });

  it("nudges crowded labels apart without reordering them", () => {
    expect(spread([10, 12, 40, 11], 14)).toEqual([10, 38, 52, 24]);
    expect(spread([50, 10], 14)).toEqual([50, 10]);
  });
});

describe("chart marks", () => {
  it("draws a frame with gridlines, axis labels, a line, a band, dots, end labels and a hit target", () => {
    const y = linear([0, 100], [194, 18]);
    const { container } = render(
      <ChartFrame width={760} height={230} label="Probability by run date" className="history">
        <GridY values={[0, 50, 100]} y={y} x1={48} x2={724} format={(p) => p + "%"} />
        <AxisX y={222} labels={[{ x: 56, text: "2026-11-13" }, { x: 710, text: "2026-11-20" }]} />
        <Band upper={[[56, 100], [710, 80]]} lower={[[56, 150], [710, 120]]} fill="blue" />
        <Line points={[[56, 124], [710, 106]]} stroke="#102b23" />
        <Line points={[[56, 124], [710, 90]]} dashed />
        <Dot x={710} y={106} fill="#102b23" />
        <Dot x={56} y={124} hollow fill="red" />
        <EndLabels x={716} labels={[{ y: 106, text: "Rapid", color: "purple" }, { y: 110, text: "Slow" }]} />
        <HitTarget label="2026-11-20 · Compare forecasts" x={695} y={90} width={30} height={40} rx={8} />
      </ChartFrame>,
    );
    const svg = container.querySelector("svg")!;
    expect(svg.getAttribute("viewBox")).toBe("0 0 760 230");
    expect(svg.getAttribute("class")).toBe("chart history");
    expect(svg.getAttribute("aria-label")).toBe("Probability by run date");
    expect([...svg.querySelectorAll("line")].map((line) => line.getAttribute("y1"))).toEqual(["194", "106", "18"]);
    expect([...svg.querySelectorAll(".chart-tick")].map((text) => [text.textContent, text.getAttribute("y")])).toEqual([["0%", "198"], ["50%", "110"], ["100%", "22"]]);
    expect([...svg.querySelectorAll(".chart-axis")].map((text) => text.textContent)).toEqual(["2026-11-13", "2026-11-20"]);
    expect(svg.querySelector("polygon")!.getAttribute("points")).toBe("56,100 710,80 710,120 56,150");
    const [solid, dashed] = svg.querySelectorAll("polyline");
    expect(solid!.getAttribute("points")).toBe("56,124 710,106");
    expect(solid!.getAttribute("stroke-dasharray")).toBeNull();
    expect(dashed!.getAttribute("stroke-dasharray")).toBe("5 4");
    const [filled, ring] = svg.querySelectorAll("circle");
    expect([filled!.getAttribute("fill"), ring!.getAttribute("fill"), ring!.getAttribute("stroke")]).toEqual(["#102b23", "none", "red"]);
    // Two labels four pixels apart are moved fourteen apart.
    expect([...svg.querySelectorAll(".chart-end-label")].map((text) => [text.textContent, text.getAttribute("y"), text.getAttribute("fill")])).toEqual([
      ["Rapid", "110", "purple"],
      ["Slow", "124", null],
    ]);
    const target = svg.querySelector("rect")!;
    expect([target.getAttribute("role"), target.getAttribute("tabindex"), target.getAttribute("aria-label")]).toEqual(["button", "0", "2026-11-20 · Compare forecasts"]);
  });
});

function Hoverable() {
  const tip = useAnchoredTooltip<string>("tip");
  return (
    <>
      <svg>
        <HitTarget label="first" data-testid="a" {...tip.target("a")} />
        <HitTarget label="second" data-testid="b" {...tip.target("b")} />
      </svg>
      <div data-testid="tip" {...tip.tooltip}>
        {tip.active}
      </div>
      <button data-testid="elsewhere">elsewhere</button>
    </>
  );
}

describe("useAnchoredTooltip", () => {
  it("opens on hover, describes its mark, and closes shortly after the pointer leaves", () => {
    vi.useFakeTimers();
    const { getByTestId } = render(<Hoverable />);
    const [a, tip] = [getByTestId("a"), getByTestId("tip")];
    expect(tip.hidden).toBe(true);
    fireEvent.pointerEnter(a);
    expect([tip.hidden, tip.textContent, tip.id, tip.getAttribute("role")]).toEqual([false, "a", "tip", "tooltip"]);
    expect(a.getAttribute("aria-describedby")).toBe("tip");
    expect(getByTestId("b").getAttribute("aria-describedby")).toBeNull();
    fireEvent.pointerLeave(a);
    act(() => void vi.advanceTimersByTime(100));
    expect(tip.hidden).toBe(false);
    act(() => void vi.advanceTimersByTime(100));
    expect(tip.hidden).toBe(true);
  });

  it("stays open while the pointer is in the tooltip, so its content can be read", () => {
    vi.useFakeTimers();
    const { getByTestId } = render(<Hoverable />);
    const [a, tip] = [getByTestId("a"), getByTestId("tip")];
    fireEvent.pointerEnter(a);
    fireEvent.pointerLeave(a);
    fireEvent.pointerEnter(tip);
    act(() => void vi.advanceTimersByTime(1000));
    expect(tip.hidden).toBe(false);
    fireEvent.pointerLeave(tip);
    act(() => void vi.advanceTimersByTime(200));
    expect(tip.hidden).toBe(true);
  });

  it("opens from the keyboard and moves between marks", () => {
    const { getByTestId } = render(<Hoverable />);
    const [a, b, tip] = [getByTestId("a"), getByTestId("b"), getByTestId("tip")];
    fireEvent.keyDown(a, { key: "Enter" });
    expect(tip.textContent).toBe("a");
    fireEvent.blur(a);
    expect(tip.hidden).toBe(true);
    fireEvent.focus(b);
    expect(tip.textContent).toBe("b");
    fireEvent.keyDown(b, { key: " " });
    expect(tip.textContent).toBe("b");
    fireEvent.click(a);
    expect(tip.textContent).toBe("a");
  });

  it("closes on Escape, on a press elsewhere, and on scroll unless its mark has focus", () => {
    const { getByTestId } = render(<Hoverable />);
    const [a, tip] = [getByTestId("a"), getByTestId("tip")];
    fireEvent.click(a);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(tip.hidden).toBe(true);

    fireEvent.click(a);
    fireEvent.pointerDown(tip);
    expect(tip.hidden).toBe(false);
    fireEvent.pointerDown(getByTestId("elsewhere"));
    expect(tip.hidden).toBe(true);

    fireEvent.click(a);
    fireEvent.scroll(window);
    expect(tip.hidden).toBe(true);
    // With keyboard focus on the mark, scrolling moves the tooltip with it instead.
    fireEvent.focus(a);
    vi.spyOn(document, "activeElement", "get").mockReturnValue(a);
    expect(tip.hidden).toBe(false);
    fireEvent.scroll(window);
    expect(tip.hidden).toBe(false);
  });

  it("is placed above its mark when there is room, below when there is not, inside the viewport", () => {
    const { getByTestId } = render(<Hoverable />);
    const [a, tip] = [getByTestId("a"), getByTestId("tip")];
    Object.defineProperties(tip, { offsetWidth: { value: 200 }, offsetHeight: { value: 100 } });
    const at = (rect: Partial<DOMRect>) => (a.getBoundingClientRect = () => ({ left: 0, top: 0, right: 0, bottom: 0, width: 30, height: 40, x: 0, y: 0, toJSON: () => ({}), ...rect }));
    at({ left: 400, top: 300, bottom: 340 });
    fireEvent.click(a);
    expect([tip.style.left, tip.style.top]).toEqual(["315px", "192px"]);
    at({ left: 2, top: 50, bottom: 90 });
    fireEvent(window, new Event("resize"));
    expect([tip.style.left, tip.style.top]).toEqual(["8px", "98px"]);
  });
});
