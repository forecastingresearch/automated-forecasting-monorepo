import { useLayoutEffect, useRef } from "react";
import { type ChartBox, type ChartOptions, drawChart } from "./charts.ts";
import { horizonOf, type Model, type Question, sectionOf, type Settings } from "./model.ts";

/**
 * One question's chart: the timeline, or the forecast history when its
 * section shows History. charts.ts draws it; this redraws it when a setting
 * or the box's width changes.
 */
export function Chart({ model, q, settings, size }: { model: Model; q: Question; settings: Settings; size: ChartOptions["size"] }) {
  const ref = useRef<ChartBox>(null);
  const drawnTerm = useRef(settings.term);
  const section = sectionOf(q);
  const view = settings.history.has(section) ? "history" : "now";
  const target = horizonOf(model, q, settings);
  const { split, term } = settings;

  useLayoutEffect(() => {
    const box = ref.current!;
    const draw = (previousScale?: ChartOptions["previousScale"]) => drawChart(box, q, { model, size, split, term, headline: section === "headline", target, view, previousScale });
    // A change of term eases the timeline from its old time scale to the new one.
    const zoom = drawnTerm.current !== term && !window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    drawnTerm.current = term;
    box.classList.remove("still");
    draw(zoom ? box.readTimeScale?.() : undefined);
    if (typeof ResizeObserver === "undefined") return;
    // A new width redraws the chart where it stands: "still", so the forecasts do not fade in again.
    let width = box.clientWidth;
    const observer = new ResizeObserver(() => {
      if (box.clientWidth === width) return;
      width = box.clientWidth;
      box.classList.add("still");
      draw();
    });
    observer.observe(box);
    return () => observer.disconnect();
  }, [model, q, size, split, term, section, target, view]);

  return <div className="eeai-chart" ref={ref} />;
}
