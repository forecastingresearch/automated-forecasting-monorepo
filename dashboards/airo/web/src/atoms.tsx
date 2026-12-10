// The small pieces every panel is built from. Panel, Eyebrow, Stat and Toggle
// are the shared package's; the rest are AIRO's own.
import { Panel, PointTooltip, useHoverTooltip } from "@fri/dashboard-ui";
import { Empty, formatDate } from "@fri/dashboard-ui/shell";
import { type CSSProperties, type ReactNode, useState } from "react";
import { useData } from "./data.ts";

export { Eyebrow, Panel, Stat, Toggle } from "@fri/dashboard-ui";

/** Opens the question dialog; focus returns to `opener` when it closes. */
export type OpenQuestion = (id: string, opener: HTMLElement) => void;

/** A card's body while its data has no complete run. */
export const Waiting = () => <Empty>Awaiting a complete four-model run under the revised counting rules.</Empty>;

export function ForecastUnavailable({ title, onDefinitions }: { title: ReactNode; onDefinitions?: () => void }) {
  return (
    <Panel style={{ padding: 24, marginBottom: 24 }}>
      <h2 style={{ fontSize: 22, margin: "0 0 8px" }}>{title}</h2>
      <p style={{ fontSize: 13.5, color: "var(--ink-soft)", margin: 0 }}>Awaiting a complete four-model run under the revised counting rules.</p>
      {onDefinitions && (
        <button className="linkbtn" onClick={onDefinitions}>
          Definitions →
        </button>
      )}
    </Panel>
  );
}

export interface CountingWindowInfo {
  countingWindows?: Record<string, { start: string; end: string; timezone: string; harm_years: number }[] | undefined>;
}

/** The incident window an expected-deaths figure counts, as one line. */
export function CountingWindow({ info, horizon }: { info?: CountingWindowInfo | null; horizon: string }) {
  const windows = info?.countingWindows?.[horizon] ?? [];
  if (!windows.length) return null;
  return (
    <p className="meta" style={{ marginTop: 8 }}>
      {windows.map((w) => `Incident onset ${formatDate(w.start)} to ${formatDate(w.end)} (${w.timezone}) · harm counted for ${w.harm_years} years after onset`).join(" · ")}
    </p>
  );
}

// A legend entry with help or a switch, for a `.chart-legend` row (it draws
// its own dot). `onClick` makes it a chip that turns a series on and off
// (`dim`: off). `title` is help shown beside the entry on hover or focus.
export function LegendDot({ color, label, hollow, onClick, dim, title }: { color?: string; label: ReactNode; hollow?: boolean; onClick?: () => void; dim?: boolean; title?: string }) {
  const act = typeof onClick === "function";
  const tip = useHoverTooltip();
  const target = title ? tip.target(true) : undefined;
  return (
    <span
      data-marker="none"
      className={act ? "chip" : undefined}
      role={act ? "button" : undefined}
      aria-pressed={act ? !dim : undefined}
      tabIndex={act || title ? 0 : undefined}
      {...target}
      onClick={onClick}
      onKeyDown={(e) => {
        target?.onKeyDown(e);
        if (act && (e.key === "Enter" || e.key === " ")) {
          e.preventDefault();
          onClick();
        }
      }}
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: "0.4rem",
        opacity: dim ? 0.45 : 1,
        cursor: act ? "pointer" : title ? "help" : undefined,
        userSelect: act ? "none" : undefined,
        transition: "opacity .12s",
      }}
    >
      <span style={{ width: "0.6rem", height: "0.6rem", borderRadius: "50%", background: hollow ? "transparent" : color, boxShadow: hollow ? `inset 0 0 0 2px ${color}` : undefined }}></span>
      {label}
      {title && tip.active && (
        <PointTooltip anchor={tip.active.anchor} id={tip.id}>
          {title}
        </PointTooltip>
      )}
    </span>
  );
}

// One sentence about the expected-deaths fold, written by the pipeline that
// does it (redlines/views/conditional.py::build, method.loss; the Capability
// blob carries the same string), so the page cannot describe a calculation
// the code does not do. Graph 1's loss rows carry the per-cause wording as
// the fallback when the Conditional blob is not on the page.
export function ExpectedLossNote() {
  const { COND, G1 } = useData();
  const method = COND?.method?.loss || G1?.questions?.find((q) => q.valueKind === "loss")?.text;
  if (!method) return null;
  return (
    <div style={{ fontSize: 12, lineHeight: 1.5, color: "var(--ink-soft)", marginTop: 10 }}>
      <strong>Expected deaths.</strong> {method}
    </div>
  );
}

export interface QuestionText {
  text: string;
  criteria?: string | null;
  details?: Record<string, string | null | undefined> | null;
}

// The question, in full, under a chart: its text, and the resolution criteria
// behind a toggle. Graph 1's block since 2026-08-18, shared with the Timeline
// since 2026-09-08 (the two panels' question UI must be identical). `q.text`,
// `q.criteria`, `q.details` as the view blobs carry them.
export function QuestionBox({ q }: { q: QuestionText }) {
  const [showCriteria, setShowCriteria] = useState(false);
  return (
    <div style={{ border: "1px solid var(--line)", borderRadius: 10, padding: "12px 14px", marginTop: 14, background: "var(--bg)" }}>
      <div style={{ fontSize: 10.5, letterSpacing: "0.08em", textTransform: "uppercase", color: "var(--ink-faint)", fontWeight: 600, marginBottom: 5 }}>The question</div>
      <div style={{ fontSize: 13.5, lineHeight: 1.5, color: "var(--ink)" }}>{q.text}</div>
      {(q.criteria || q.details) && (
        <button className="linkbtn" onClick={() => setShowCriteria((v) => !v)} style={{ marginTop: 8, fontSize: 12.5 }}>
          {showCriteria ? "Hide resolution criteria" : "Resolution criteria →"}
        </button>
      )}
      {showCriteria && (
        <div
          style={{ marginTop: 9, paddingTop: 9, borderTop: "1px solid var(--line-soft)", fontSize: 12.5, lineHeight: 1.55, color: "var(--ink-soft)", whiteSpace: "pre-wrap", maxHeight: 320, overflowY: "auto" }}
        >
          {q.criteria}
          {q.details &&
            Object.entries(q.details).map(
              ([k, v]) =>
                v && (
                  <div key={k} style={{ marginTop: 10 }}>
                    <div style={{ fontWeight: 600, color: "var(--ink)", textTransform: "capitalize" }}>{k.replace(/_/g, " ")}</div>
                    {v}
                  </div>
                ),
            )}
        </div>
      )}
    </div>
  );
}

export type AxisScale = "log" | "linear";

// Log/linear switch for a chart's probability axis (2026-08-19).
export function ScaleToggle({ value, onChange, style }: { value: AxisScale; onChange: (scale: AxisScale) => void; style?: CSSProperties }) {
  return (
    <span style={{ display: "inline-flex", gap: 4, ...style }}>
      {(["log", "linear"] as const).map((k) => (
        <button
          key={k}
          onClick={() => onChange(k)}
          style={{
            border: "1px solid var(--line)",
            background: value === k ? "var(--bg)" : "transparent",
            borderRadius: 7,
            cursor: "pointer",
            padding: "3px 9px",
            fontSize: 11.5,
            fontWeight: value === k ? 600 : 400,
            color: value === k ? "var(--ink)" : "var(--ink-soft)",
          }}
        >
          {k} scale
        </button>
      ))}
    </span>
  );
}
