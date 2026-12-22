// The Timeline panel (the TIMELINE blob): how the AI-catastrophe forecast
// MOVES between elicitation dates. One dot per prompt condition since Oct 21,
// the ensemble median as an ink mark, at the horizon the picker selects (2030
// to open). The lead panel of the Forecasts tab since 2026-09-08 (the series
// is the first thing a visitor sees, not a link to it). One question since
// 2026-09-09: the risk-category rail went, so the chart takes the panel's full
// width, as Graph 2's does; the blob (redlines/views/timeline.py, which reads
// the run log from redlines.runlog.SERIES_START on: one call per model per
// run, no re-run bands) still carries every bottom-line question, and this
// file reads the one row, catastrophe:ai.
import { PointTooltip, useContainerWidth } from "@fri/dashboard-ui";
import type { airo } from "@fri/dashboard-ui/schemas";
import { type KeyboardEvent, useMemo, useRef, useState } from "react";
import { type AxisScale, CountingWindow, ForecastUnavailable, LegendDot, Panel, QuestionBox, ScaleToggle, Stat, Toggle } from "./atoms.tsx";
import { useData } from "./data.ts";
import { fmtTick, horizonLabel, linearTicks, linearTop } from "./format.ts";
import { ForecastRationales } from "./Rationales.tsx";
import {
  TL_CONDITION_START,
  TL_CONDITIONS,
  TL_RULE_B_START,
  tlFmt,
  tlFmtD,
  tlFmtFor,
  tlFmtLoss,
  tlFmtRatio,
  tlForecastMatrix,
  tlIsRuleB,
  tlPublicQuestion,
  tlRuleBLineDay,
  tlVariants,
} from "./timeline.ts";

type Question = airo.Timeline["questions"][number];
type Snapshot = airo.Timeline["snapshots"][number];

/* ---------------- time-series chart ---------------- */
// Before Oct 21 the Baseline median is blue. Since Oct 21 each prompt condition
// has a colored dot. Both show model answers only in their tooltip, with no
// extra model marks or connecting lines.
// The ensemble median remains an ink mark, for the ONE horizon the panel's
// picker selects (2026-09-09: a horizon picker, Graph 2's, in place of the six
// shaded lines of the day before). No line joins the medians since 2026-10-21:
// the series spans a protocol change.
// Expected-deaths rows plot deaths on the shared severity axis (rung ticks,
// Extinction marked), log only. No intervals since 2026-10-21: a date's draws
// are its prompt variants, not re-asks.
function TimelineChart({ q, snapshots, horizon, scale }: { q: Question; snapshots: Snapshot[]; horizon: string; scale: AxisScale }) {
  const { TL } = useData();
  const loss = q.value_kind === "loss";
  // Laid out in the width the panel gives it (useContainerWidth); under 620px
  // the right-margin label goes — the tooltip carries it.
  const box = useRef<HTMLDivElement>(null);
  const cw = useContainerWidth(box, 880);
  const narrow = cw < 620;
  const W = Math.max(320, cw),
    H = narrow ? 340 : 400;
  const pad = { l: loss ? 74 : 54, r: narrow ? 16 : 190, t: 18, b: 44 };
  const n = snapshots.length;
  // Runs sit where they fall in calendar time -- a two-day gap is a third of
  // a six-day span -- never one slot per run. Labels that would collide give
  // way (the first and the latest always show); the hover reaches every run.
  const days = snapshots.map((s) => Date.UTC(+s.date.slice(0, 4), +s.date.slice(5, 7) - 1, +s.date.slice(8, 10)) / 864e5);
  const day0 = days[0] ?? 0;
  const dayN = days[n - 1] ?? 0;
  // Give the first chart a fixed year-to-date frame: the recent readings sit
  // in the left portion of the axis, making their small movement legible while
  // leaving room for subsequent assessments through December 31.
  const yearEnd = days.length ? Date.UTC(+snapshots[0]!.date.slice(0, 4), 11, 31) / 864e5 : 0;
  const axisEnd = n > 1 ? Math.max(dayN, yearEnd) : yearEnd;
  const span = axisEnd > day0 ? axisEnd - day0 : 0;
  const xDay = (day: number) => (span === 0 ? (pad.l + W - pad.r) / 2 : pad.l + ((day - day0) / span) * (W - pad.l - pad.r));
  const changeDay = Date.parse(TL_CONDITION_START + "T00:00:00Z") / 864e5;
  const showChange = n > 0 && changeDay >= day0 && changeDay <= axisEnd;
  const isBaseline = (i: number) => snapshots[i]!.date < TL_CONDITION_START;
  const x = (i: number) => xDay(days[i]!);
  const xs = snapshots.map((_, i) => x(i));
  const xN = xs[n - 1] ?? 0;
  const futureTicks: { day: number; label: string }[] = [];
  if (n > 0 && axisEnd > dayN) {
    const last = new Date(dayN * 864e5);
    const year = last.getUTCFullYear();
    for (let month = last.getUTCMonth() + 1; month < 12; month++) {
      const day = Date.UTC(year, month, 1) / 864e5;
      if (day <= axisEnd) futureTicks.push({ day, label: new Date(day * 864e5).toLocaleString("en-US", { month: "short", timeZone: "UTC" }) + " 1" });
    }
  }
  const labelGap = 46;
  const labelled = new Set(n ? [n - 1] : []);
  for (let i = 0, lastX = -Infinity; i < n - 1; i++) {
    if (xs[i]! - lastX >= labelGap && xN - xs[i]! >= labelGap) {
      labelled.add(i);
      lastX = xs[i]!;
    }
  }

  const h = horizon;
  const med = q.median[h] || [];
  const fmtV = tlFmtFor(q);
  const [active, setActive] = useState<number | null>(null); // one selected elicitation, never a dot
  const [pinned, setPinned] = useState(false);
  const hv = active;
  const clear = () => {
    setActive(null);
    setPinned(false);
  };
  const hover = (i: number) => {
    if (!pinned) setActive(i);
  };
  const leave = () => {
    if (!pinned) setActive(null);
  };
  const select = (e: { stopPropagation: () => void }, i: number) => {
    e.stopPropagation();
    if (pinned && hv === i) clear();
    else {
      setActive(i);
      setPinned(true);
    }
  };
  const keySelect = (e: KeyboardEvent, i: number) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      select(e, i);
    }
  };
  const series = q.series.map((s) => ({ ...s, vals: s.ps[h] || [] }));
  const variants = tlVariants(q, h, snapshots, TL?.variants);
  const matrix = hv != null ? tlForecastMatrix(q, h, hv, snapshots) : null;

  let y: (v: number) => number, yticks: number[], tickText: (t: number) => string | undefined;
  if (loss) {
    const LO = TL?.severityAxis?.lo || 800,
      HI = TL?.severityAxis?.hi || 1.4e10;
    y = (v) => pad.t + (1 - Math.min(1, Math.max(0, (Math.log10(Math.max(v, LO)) - Math.log10(LO)) / (Math.log10(HI) - Math.log10(LO))))) * (H - pad.t - pad.b);
    const rungs = (TL?.rungs || []).filter((r) => r.deaths >= LO && r.deaths <= HI);
    yticks = rungs.map((r) => r.deaths);
    tickText = (t) => rungs.find((r) => r.deaths === t)?.short;
  } else if (scale === "linear") {
    // Linear (the default since 2026-09-08), topped just above the largest
    // value on the line or any model dot at this horizon, as Graph 1's
    // linear axis is.
    const top = linearTop([...med, ...variants.flatMap((v) => v.vals), ...series.flatMap((s) => s.vals)]);
    y = (v) => pad.t + (1 - Math.min(1, Math.max(0, v / top))) * (H - pad.t - pad.b);
    yticks = linearTicks(top);
    tickText = (t) => fmtTick(t) + "%";
  } else {
    // Log axis, 0.01-100%, the same as Graph 1's: the view for the tails.
    const LO = 0.01,
      HI = 100;
    y = (v) => pad.t + (1 - Math.min(1, Math.max(0, (Math.log10(Math.max(v, LO)) - Math.log10(LO)) / (Math.log10(HI) - Math.log10(LO))))) * (H - pad.t - pad.b);
    yticks = [0.01, 0.1, 1, 10, 100];
    tickText = (t) => fmtTick(t) + "%";
  }
  const marks = loss ? TL?.marks || [] : [];

  // Condition dots always remain on their date's vertical line. Their vertical
  // position alone encodes the forecast, even when nearby readings overlap.
  const variantDots = snapshots.flatMap((_, i) =>
    variants.flatMap((v) => {
      const val = v.vals[i];
      return val != null ? [{ v, i, cx: x(i), cy: y(val) }] : [];
    }),
  );

  const li = med.map((v, i) => (v != null ? i : -1)).reduce((a, b) => Math.max(a, b), -1);
  // Right-margin label: the latest ensemble aggregate, kept above the date labels.
  const endLabel = li >= 0 ? { v: med[li]!, y: Math.min(y(med[li]!), H - pad.b - 2), xi: li } : null;
  const endLabelX = endLabel ? Math.max(x(endLabel.xi), ...variantDots.filter((d) => d.i === endLabel.xi).map((d) => d.cx)) + 10 : 0;
  const plottedSnapshots = snapshots.filter((_, i) => med[i] != null || variants.some((v) => v.vals[i] != null));
  const hasPostRuleB = plottedSnapshots.some((s) => s.date >= TL_RULE_B_START);
  const ruleBSource = hasPostRuleB && plottedSnapshots.some((s) => s.date < TL_RULE_B_START) ? plottedSnapshots : snapshots;
  const ruleBDay = hasPostRuleB ? tlRuleBLineDay(ruleBSource) : null;
  const showRuleB = ruleBDay != null && ruleBDay >= day0 && ruleBDay <= axisEnd;
  const ruleBX = ruleBDay != null ? xDay(ruleBDay) : 0;
  const ruleBFlip = ruleBX + 175 > W - 8;
  const ruleBTextX = ruleBFlip ? ruleBX - 8 : ruleBX + 8;
  const ruleBAnchor = ruleBFlip ? "end" : "start";
  const ruleBTopCollides = !narrow && endLabel != null && endLabel.y < pad.t + 64 && Math.abs(endLabelX - ruleBTextX) < 180;
  const ruleBTextY = ruleBTopCollides ? H - pad.b - 38 : pad.t + 14;
  const hvMed = hv != null ? med[hv] : null;
  const hvRuleB = hv != null && tlIsRuleB(snapshots[hv]);

  return (
    <div
      ref={box}
      style={{ position: "relative", minWidth: 0 }}
      onKeyDown={(e) => {
        if (e.key === "Escape") clear();
      }}
    >
      <svg viewBox={`0 0 ${W} ${H}`} style={{ width: "100%", height: "auto", display: "block" }} onMouseLeave={leave} onClick={clear}>
        {yticks.map((t, i) => (
          <g key={i}>
            <line x1={pad.l} x2={W - pad.r} y1={y(t)} y2={y(t)} stroke="var(--line-soft)" />
            <text x={pad.l - 9} y={y(t) + (loss ? 0 : 4)} textAnchor="end" fontSize="11" fill="var(--ink-faint)" className="mono">
              {tickText(t)}
            </text>
          </g>
        ))}
        {marks.map((m) => (
          <g key={m.label}>
            <line x1={pad.l} x2={W - pad.r} y1={y(m.v)} y2={y(m.v)} stroke="var(--ink-faint)" strokeWidth="1" strokeDasharray="4 3" opacity="0.7" />
            <text x={pad.l - 9} y={y(m.v) + 4} textAnchor="end" fontSize="10" fill="var(--ink-soft)">
              {m.label}
            </text>
          </g>
        ))}

        {snapshots.map((s, i) => (
          <g key={s.date}>
            <line x1={x(i)} x2={x(i)} y1={pad.t} y2={H - pad.b} stroke="var(--line)" strokeWidth="1" opacity={labelled.has(i) ? 0.55 : 0.3} />
            {labelled.has(i) && (
              <text x={x(i)} y={H - 18} textAnchor="middle" fontSize="12" fill="var(--ink-soft)" fontWeight="600">
                {s.label}
              </text>
            )}
          </g>
        ))}
        {futureTicks.map((t) => (
          <g key={t.day}>
            <line x1={xDay(t.day)} x2={xDay(t.day)} y1={pad.t} y2={H - pad.b} stroke="var(--line)" strokeWidth="1" strokeDasharray="3 4" opacity="0.55" />
            {xDay(t.day) - xN >= labelGap && W - pad.r - xDay(t.day) >= labelGap && (
              <text x={xDay(t.day)} y={H - 18} textAnchor="middle" fontSize="12" fill="var(--ink-faint)" fontWeight="600">
                {t.label}
              </text>
            )}
          </g>
        ))}
        {n > 0 && axisEnd > dayN && W - pad.r - xN >= labelGap && (
          <text x={W - pad.r} y={H - 18} textAnchor="end" fontSize="12" fill="var(--ink-faint)" fontWeight="600">
            Dec 31
          </text>
        )}
        {showChange && (
          <g data-methodology-change="prompts">
            <line x1={xDay(changeDay)} x2={xDay(changeDay)} y1={pad.t} y2={H - pad.b} stroke="#cf222e" strokeWidth="1.5" strokeDasharray="1 4" strokeLinecap="round" />
            <text x={xDay(changeDay) + 8} y={H - pad.b - 38} fill="#cf222e" fontSize="11" pointerEvents="none">
              <tspan x={xDay(changeDay) + 8}>Oct 21, 2026</tspan>
              <tspan x={xDay(changeDay) + 8} dy="14">
                Methodology change to add
              </tspan>
              <tspan x={xDay(changeDay) + 8} dy="14">
                more prompting strategies
              </tspan>
            </text>
          </g>
        )}
        {showRuleB && (
          <g data-methodology-change="rule-b">
            <title>
              From Dec 11, 2026: Switched ensemble to top 4 models by Epoch ECI (at most 1 per lab), weighted by ECI gap (half-life 5 points). Runs through Dec 8, 2026 use the prior unweighted median.
            </title>
            <line x1={ruleBX} x2={ruleBX} y1={pad.t} y2={H - pad.b} stroke="#cf222e" strokeWidth="1.75" strokeDasharray="4 3" strokeLinecap="round" />
            <text x={ruleBTextX} y={ruleBTextY} textAnchor={ruleBAnchor} fill="#cf222e" fontSize="11" pointerEvents="none">
              <tspan x={ruleBTextX} fontWeight="600">
                From Dec 11, 2026
              </tspan>
              <tspan x={ruleBTextX} dy="14">
                Methodology change:
              </tspan>
              <tspan x={ruleBTextX} dy="14">
                1 model/lab, ECI-weighted
              </tspan>
            </text>
          </g>
        )}
        {!narrow && endLabel && (
          <text x={endLabelX} y={endLabel.y + 4} fontSize="11.5" fill="var(--ink)" className="mono" fontWeight="700">
            {horizonLabel(h)} {fmtV(endLabel.v)}
          </text>
        )}

        {hv != null && <line x1={x(hv)} x2={x(hv)} y1={pad.t} y2={H - pad.b} stroke="var(--ink-faint)" strokeDasharray="3 3" opacity="0.6" />}
        {hv != null && hvMed != null && <circle cx={x(hv)} cy={y(hvMed)} r="8" fill="none" stroke="var(--ink)" strokeOpacity="0.35" strokeWidth="2" />}
        <rect x={pad.l} y={pad.t} width={Math.max(1, W - pad.l - pad.r)} height={H - pad.t - pad.b} fill="transparent" onMouseMove={leave} />

        {/* Marks are visual only; the date's single hover strip owns interaction. */}
        {med.map((v, i) =>
          v == null ? null : (
            <circle
              key={"m" + i}
              cx={x(i)}
              cy={y(v)}
              r={isBaseline(i) ? "4.5" : "5"}
              fill={isBaseline(i) ? TL_CONDITIONS.none!.color : "var(--panel)"}
              stroke={isBaseline(i) ? "var(--panel)" : "var(--ink)"}
              strokeWidth={isBaseline(i) ? "1.5" : "2.6"}
              pointerEvents="none"
            />
          ),
        )}
        {variantDots.map(({ v, i, cx, cy }) => (
          <circle key={`${v.id}:${i}`} cx={cx} cy={cy} r="4.5" fill={v.color} stroke="var(--panel)" strokeWidth="1.5" pointerEvents="none" />
        ))}
        {snapshots.map((s, i) => {
          if (med[i] == null && !variants.some((v) => v.vals[i] != null)) return null;
          const left = i ? (xs[i - 1]! + xs[i]!) / 2 : Math.max(0, xs[i]! - 12);
          const right = i < n - 1 ? (xs[i]! + xs[i + 1]!) / 2 : Math.min(W, xs[i]! + 12);
          return (
            <rect
              key={"date" + i}
              data-forecast-date={s.date}
              x={left}
              y={pad.t}
              width={right - left}
              height={H - pad.t - pad.b}
              fill="transparent"
              role="button"
              tabIndex={0}
              style={{ cursor: "pointer" }}
              aria-label={`${s.date}; show condition and model forecasts`}
              aria-pressed={pinned && hv === i}
              onMouseEnter={() => hover(i)}
              onFocus={() => hover(i)}
              onBlur={leave}
              onClick={(e) => select(e, i)}
              onKeyDown={(e) => keySelect(e, i)}
            />
          );
        })}
      </svg>

      {hv != null && matrix && (
        <PointTooltip box={box} x={x(hv)} y={hvMed != null ? y(hvMed) : H / 2} maxWidth={760} interactive={pinned} motion>
          <div style={{ fontSize: 11, color: "var(--ink-faint)", marginBottom: 8 }}>{snapshots[hv]!.date}</div>
          <div style={{ maxWidth: "calc(100vw - 48px)", overflowX: "auto" }}>
            <table className="forecast-matrix" style={{ borderCollapse: "collapse", fontSize: 12, fontVariantNumeric: "tabular-nums" }}>
              <thead>
                <tr>
                  <th scope="col">Condition</th>
                  <th scope="col">
                    Condition
                    <br />
                    {hvRuleB ? "weighted" : "median"}
                  </th>
                  {matrix.models.map((m) => (
                    <th scope="col" key={m.label}>
                      {m.label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {matrix.rows.map((row) => (
                  <tr key={row.id}>
                    <th scope="row" style={{ color: row.color, textAlign: "left", whiteSpace: "nowrap" }}>
                      {row.label}
                    </th>
                    <td className="mono" style={{ fontWeight: 700 }}>
                      {fmtV(row.median)}
                    </td>
                    {matrix.models.map((m) => (
                      <td className="mono" key={m.label}>
                        {fmtV(row.answers[m.label])}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
              <tfoot>
                <tr>
                  <th scope="row" colSpan={2} style={{ textAlign: "left", whiteSpace: "nowrap" }}>
                    Model median
                  </th>
                  {matrix.models.map((m) => (
                    <td className="mono" key={m.label}>
                      {fmtV(m.median)}
                    </td>
                  ))}
                </tr>
              </tfoot>
            </table>
          </div>
        </PointTooltip>
      )}
    </div>
  );
}

/* ---------------- table view ---------------- */
function TimelineTable({ q, horizon, snapshots }: { q: Question; horizon: string; snapshots: Snapshot[] }) {
  const loss = q.value_kind === "loss";
  const fmtV = tlFmtFor(q);
  const hasRuleB = snapshots.some(tlIsRuleB);
  const rows = [
    { label: hasRuleB ? "Ensemble" : "Ensemble median", color: "var(--ink)", vals: q.median[horizon] || [], bold: true },
    ...q.series.map((s) => ({ label: s.label, color: "var(--ink-soft)", vals: s.ps[horizon] || [], bold: false })),
  ];
  // Change first -> last non-null: percentage points for a probability, a ratio for a loss.
  const change = (v: (number | null)[]) => {
    const fi = v.findIndex((x) => x != null);
    let li = -1;
    for (let i = v.length - 1; i >= 0; i--) {
      if (v[i] != null) {
        li = i;
        break;
      }
    }
    if (fi < 0 || li <= fi) return "—";
    const a = v[fi]!,
      b = v[li]!;
    return loss ? tlFmtRatio(b / a) : tlFmtD(b - a);
  };
  return (
    <div style={{ overflowX: "auto" }}>
      <table className="tv">
        <thead>
          <tr>
            <th>Forecaster</th>
            {snapshots.map((s) => (
              <th key={s.date}>{s.label}</th>
            ))}
            <th>Change</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.label}>
              <td style={{ fontWeight: r.bold ? 600 : 400 }}>
                <span style={{ display: "inline-block", width: 9, height: 9, borderRadius: "50%", background: r.color, marginRight: 7 }}></span>
                {r.label}
              </td>
              {r.vals.map((v, i) => (
                <td key={i} className="mono">
                  {fmtV(v)}
                </td>
              ))}
              <td className="mono" style={{ color: "var(--ink-soft)" }}>
                {change(r.vals)}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/* ---------------- the panel ---------------- */
// The AI-catastrophe row alone (2026-09-09): the headline is one number
// moving, not a rail of seven. The other bottom-line questions stay in the
// blob and in the data bank.
const TL_HEADLINE = "catastrophe:ai";

export interface TimelinePanelProps {
  qid?: string;
  title?: string;
  sub?: string;
}

// The same panel, one row each: the headline (catastrophe:ai) and, since
// 2026-09-10, the expected-deaths row loss:ai as "Statistical lives lost" --
// the deaths ladder's eight rungs folded to a floor on E[deaths], on the
// shared severity axis (see the LossPanel below and
// redlines/views/timeline.py::_loss_row).
export function TimelinePanel(props: TimelinePanelProps) {
  const { TL } = useData();
  const q = TL && TL.questions.find((q) => q.id === (props.qid || TL_HEADLINE));
  if (!TL || !q || !q.horizons.length || !TL.snapshots.length) return <ForecastUnavailable title={props.title || "Probability of an AI catastrophe"} />;
  return <TimelinePanelCurrent {...props} TL={TL} />;
}

function TimelinePanelCurrent({
  TL,
  qid = TL_HEADLINE,
  title = "Probability of an AI catastrophe",
  sub = "Forecasts over time",
}: TimelinePanelProps & { TL: airo.Timeline }) {
  const snapshots = TL.snapshots;
  const q = useMemo(() => tlPublicQuestion(TL.questions.find((x) => x.id === qid) || TL.questions[0]!), [TL, qid]);
  // The horizon picker, Graph 2's toggle: opens on 2030 like every other
  // horizon toggle (2026-08-27), and is what the line, the dots, the numbers
  // below and the table all read.
  const [hz, setHz] = useState(q.horizons.includes("2030") ? "2030" : q.horizons[q.horizons.length - 1]!);
  const [showTable, setShowTable] = useState(false);
  const [scale, setScale] = useState<AxisScale>("linear"); // Graph 1's switch, the same default

  const med = q.median[hz] || [];
  const fi = med.findIndex((v) => v != null);
  const first = fi >= 0 ? med[fi]! : null;
  // Series can be ragged (a question not re-asked in the newest run, or a
  // horizon added later with no earlier points), so "first" and "latest" key
  // off the earliest and most recent snapshots with data at this horizon.
  const li = med.map((v, i) => (v != null ? i : -1)).reduce((a, b) => Math.max(a, b), -1);
  const latest = li >= 0 ? med[li]! : null;
  const loss = q.value_kind === "loss";
  const fmtV = loss ? tlFmtLoss : tlFmt;
  // Change since the first snapshot with data at this horizon: pp for a
  // probability, a ratio for a loss. Requires at least two points (li > fi).
  const delta = first != null && latest != null && li > fi ? (loss ? latest / first : latest - first) : null;
  const up = delta != null && (loss ? delta > 1 : delta > 0),
    flat = delta == null || (loss ? delta === 1 : delta === 0);
  // Flagged when this question was not re-asked in the newest run.
  const staleAt = li >= 0 && li < snapshots.length - 1 ? snapshots[li]!.label : null;

  const variants = tlVariants(q, hz, snapshots, TL.variants);
  const hasRuleB = snapshots.some(tlIsRuleB);
  const latestIsRuleB = li >= 0 && tlIsRuleB(snapshots[li]);

  // Who declined, per date, for the chip under the question -- Graph 1's
  // chip is per model; here a model can decline on one date and not another.
  const declined = Object.entries(q.declined).filter(([, ls]) => ls.length);

  return (
    <Panel style={{ padding: 24, marginBottom: 24 }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-end", flexWrap: "wrap", gap: 12 }}>
        <div>
          {/* Headline and subhead (2026-09-09), no eyebrow: the number first,
              the series second. */}
          <h2 style={{ fontSize: 22, marginTop: 0, marginBottom: 4 }}>{title}</h2>
          <p style={{ color: "var(--ink-soft)", fontSize: 13.5, margin: 0 }}>{sub}</p>
        </div>
        <Toggle options={q.horizons.map((h) => ({ key: h, label: horizonLabel(h) }))} value={hz} onChange={setHz} />
      </div>

      {/* No rail: the chart takes the panel's full width, as Graph 2's does. */}
      <div style={{ marginTop: 16, minWidth: 0 }}>
        <div style={{ display: "flex", gap: 16, flexWrap: "wrap", marginBottom: 6, alignItems: "center" }}>
          <LegendDot
            color="var(--ink)"
            label={hasRuleB ? "Ensemble" : "Ensemble median"}
            title={hasRuleB ? "ECI-weighted mean (1 model per lab) from Dec 11, 2026; unweighted median through Dec 8, 2026." : undefined}
            hollow
          />
          {!variants.some((v) => v.id === "none") && snapshots.some((s, i) => s.date < TL_CONDITION_START && med[i] != null) && (
            <LegendDot color={TL_CONDITIONS.none!.color} label="Baseline" />
          )}
          {variants.map((v) => (
            <LegendDot key={v.id} color={v.color} label={v.label} title={v.text || "No added instruction."} />
          ))}
          {/* The scale switch at the legend row's right end, where Graph 2 keeps its own. */}
          {!loss && <ScaleToggle value={scale} onChange={setScale} style={{ marginLeft: "auto" }} />}
        </div>

        <TimelineChart key={hz} q={q} snapshots={snapshots} horizon={hz} scale={scale} />
        {loss && (
          <>
            <CountingWindow info={TL.instrumentInfo} horizon={hz} />
            <p style={{ fontSize: 12, color: "var(--ink-soft)" }}>
              Each run starts its incident window on its own elicitation date. A fixed-year forecast therefore covers a changing interval; movement is not solely a change of
              belief about the same event.
            </p>
          </>
        )}

        {/* The question, in full, below the chart -- Graph 1's block, shared. */}
        <QuestionBox q={q} />
        {declined.length > 0 && (
          <div
            style={{
              marginTop: 10,
              fontSize: 12.5,
              color: "var(--warn-ink)",
              background: "var(--warn-bg)",
              border: "1px solid var(--warn-line)",
              borderRadius: 8,
              padding: "7px 11px",
              display: "inline-block",
            }}
          >
            ⚠ Declined this question (returned no forecast), excluded from that date's median: {declined.map(([d, ls]) => `${d} — ${ls.join(", ")}`).join(" · ")}
          </div>
        )}

        <div style={{ display: "flex", gap: 22, marginTop: 12, paddingTop: 14, borderTop: "1px solid var(--line-soft)", flexWrap: "wrap", alignItems: "flex-start" }}>
          <Stat
            label={(staleAt ? "As of " + staleAt : "Latest") + (latestIsRuleB ? " — ensemble (1 model/lab, ECI-weighted), " : " — ensemble median, ") + horizonLabel(hz)}
            value={fmtV(latest)}
            color="var(--ink)"
          />
          <Stat
            label={"Change since " + snapshots[fi >= 0 ? fi : 0]!.label}
            value={loss ? tlFmtRatio(delta) : tlFmtD(delta)}
            color={flat ? "var(--ink-soft)" : up ? "var(--model)" : "var(--super)"}
          />
          <div style={{ marginLeft: "auto" }}>
            <button className="linkbtn" onClick={() => setShowTable((v) => !v)}>
              {showTable ? "Hide table" : "Show as table"}
            </button>
          </div>
        </div>

        {!loss && (
          <ForecastRationales
            qid={q.id}
            context={q.short || title}
            date={li >= 0 ? snapshots[li]!.date : null}
            forecasts={q.horizons.map((h) => ({ key: h, values: Object.fromEntries(q.series.map((s) => [s.label, (s.ps[h] || [])[li]])) }))}
          />
        )}
        {showTable && (
          <div style={{ marginTop: 14, paddingTop: 14, borderTop: "1px solid var(--line-soft)" }}>
            <TimelineTable q={q} horizon={hz} snapshots={snapshots} />
          </div>
        )}
      </div>
    </Panel>
  );
}

// "Statistical lives lost": the loss:ai row, between the headline and the
// severity ladders (2026-09-10; the shared "AI risk dashboard" mockup's panel
// 2, which was computed from this row). Nothing new is elicited: the deaths
// ladder's eight rungs are P(cumulative deaths >= x) at eight points, and the
// row is that survival function integrated with every band valued at its
// lower rung -- a floor on expected deaths.
export function LossPanel() {
  // No explainer box under the chart (2026-09-10): the question text the blob
  // carries already says what the fold is, and ExpectedLossNote rides the
  // Definitions modal and Graph 1's loss rows.
  return <TimelinePanel qid="loss:ai" title="Statistical lives lost" sub="Expected deaths from AI-related incidents · a lower bound" />;
}
