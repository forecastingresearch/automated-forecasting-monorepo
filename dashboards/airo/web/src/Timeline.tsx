// The timeline card (the TIMELINE blob): how one question's forecast MOVES
// between elicitation dates, at the horizon the page's Horizon control selects.
// One dot per prompt condition since Oct 21, the ensemble forecast as an ink
// mark. The blob (redlines/views/timeline.py, which reads the run log from
// redlines.runlog.SERIES_START on: one call per model per run, no re-run
// bands) carries every bottom-line question; the question list picks the row.
import { PointTooltip, useContainerWidth } from "@fri/dashboard-ui";
import type { airo } from "@fri/dashboard-ui/schemas";
import { ChartCard, changeSince, Figure, formatDate, Note, Segmented, Spark, setParam } from "@fri/dashboard-ui/shell";
import { type KeyboardEvent, useMemo, useRef, useState } from "react";
import { type AxisScale, LegendDot, type OpenQuestion, Waiting } from "./atoms.tsx";
import { useData } from "./data.ts";
import { cFmtRatio, fmtTick, horizonLabel, linearTicks, linearTop } from "./format.ts";
import { TL_CONDITION_START, TL_CONDITIONS, tlFmtD, tlFmtFor, tlForecastMatrix, tlIsRuleB, tlPublicQuestion, tlReading, tlRuleBLineDay, tlRuleBStart, tlVariants, tlZero } from "./timeline.ts";

type Question = airo.Timeline["questions"][number];
type Snapshot = airo.Timeline["snapshots"][number];

/* ---------------- time-series chart ---------------- */
// Before Oct 21 the Baseline median is blue. Since Oct 21 each prompt condition
// has a colored dot. Both show model answers only in their tooltip, with no
// extra model marks or connecting lines.
// The ensemble forecast remains an ink mark, for the ONE horizon the page
// selects. No line joins the marks since 2026-10-21: the series spans a
// protocol change. `hidden` names the prompt conditions whose dots are off.
// Expected-deaths rows plot deaths on the shared severity axis (rung ticks,
// Extinction marked), log only. No intervals since 2026-10-21: a date's draws
// are its prompt variants, not re-asks.
export function TimelineChart({ q, snapshots, horizon, scale, hidden = [] }: { q: Question; snapshots: Snapshot[]; horizon: string; scale: AxisScale; hidden?: string[] }) {
  const { TL } = useData();
  const loss = q.value_kind === "loss";
  // Laid out in the width the panel gives it (useContainerWidth); under 620px
  // the right-margin label goes — the tooltip carries it.
  const box = useRef<HTMLDivElement>(null);
  const cw = useContainerWidth(box, 880);
  const narrow = cw < 620;
  const W = Math.max(320, cw),
    H = narrow ? 340 : 400;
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
  const h = horizon;
  const med = q.median[h] || [];
  const variants = tlVariants(q, h, snapshots, TL?.variants);
  // The two methodology lines: the five prompts, and the first of this question's runs under Rule B.
  const changeDay = Date.parse(TL_CONDITION_START + "T00:00:00Z") / 864e5;
  const showChange = n > 0 && changeDay >= day0 && changeDay <= axisEnd;
  const ruleBDay = tlRuleBLineDay(snapshots.filter((_, i) => med[i] != null || variants.some((v) => v.vals[i] != null)));
  const ruleBStart = tlRuleBStart(snapshots);
  const showRuleB = ruleBDay != null && ruleBStart != null && ruleBDay >= day0 && ruleBDay <= axisEnd;
  // Each line's label has a row of its own above the plot, where no mark can cover it.
  const pad = { l: loss ? 74 : 54, r: narrow ? 16 : 190, t: showChange && showRuleB ? 34 : 20, b: 44 };
  const xDay = (day: number) => (span === 0 ? (pad.l + W - pad.r) / 2 : pad.l + ((day - day0) / span) * (W - pad.l - pad.r));
  // A label sits right of its line. It sits left of it near the right edge, or where the upper label's line (`other`) would cross it.
  const methodLabel = (day: number, row: number, other?: number) => {
    const at = xDay(day);
    const crossed = other != null && xDay(other) > at && xDay(other) < at + 190 && at > 190;
    const flip = at + 190 > W || crossed;
    return { x: at + (flip ? -6 : 6), y: 12 + 14 * row, anchor: flip ? "end" : "start" } as const;
  };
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
  const matrix = hv != null ? tlForecastMatrix(q, h, hv, snapshots) : null;

  const marks = loss ? TL?.marks || [] : [];
  let y: (v: number) => number, yticks: number[], tickText: (t: number) => string | undefined;
  if (loss) {
    const LO = TL?.severityAxis?.lo || 800,
      HI = TL?.severityAxis?.hi || 1.4e10;
    y = (v) => pad.t + (1 - Math.min(1, Math.max(0, (Math.log10(Math.max(v, LO)) - Math.log10(LO)) / (Math.log10(HI) - Math.log10(LO))))) * (H - pad.t - pad.b);
    // A rung that a mark names (Extinction) is labelled by the mark alone.
    const rungs = (TL?.rungs || []).filter((r) => r.deaths >= LO && r.deaths <= HI && !marks.some((m) => m.v === r.deaths));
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

  // Condition dots always remain on their date's vertical line. Their vertical
  // position alone encodes the forecast, even when nearby readings overlap.
  const variantDots = snapshots.flatMap((_, i) =>
    variants.filter((v) => !hidden.includes(v.id)).flatMap((v) => {
      const val = v.vals[i];
      return val != null ? [{ v, i, cx: x(i), cy: y(val) }] : [];
    }),
  );

  const li = med.map((v, i) => (v != null ? i : -1)).reduce((a, b) => Math.max(a, b), -1);
  // Right-margin label: the latest ensemble aggregate, kept above the date labels.
  const endLabel = li >= 0 ? { v: med[li]!, y: Math.min(y(med[li]!), H - pad.b - 2), xi: li } : null;
  const endLabelX = endLabel ? Math.max(x(endLabel.xi), ...variantDots.filter((d) => d.i === endLabel.xi).map((d) => d.cx)) + 10 : 0;
  const hvMed = hv != null ? med[hv] : null;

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
        {showChange &&
          (() => {
            const label = showRuleB ? methodLabel(changeDay, 1, ruleBDay) : methodLabel(changeDay, 0);
            return (
              <g data-methodology-change="prompts">
                <title>{`Methodology update, ${formatDate(TL_CONDITION_START)}: more prompting strategies added.`}</title>
                <line x1={xDay(changeDay)} x2={xDay(changeDay)} y1={label.y - 9} y2={H - pad.b} stroke="#cf222e" strokeWidth="1.5" strokeDasharray="1 4" strokeLinecap="round" />
                <text x={label.x} y={label.y} textAnchor={label.anchor} fill="#cf222e" fontSize="11" pointerEvents="none">
                  Methodology update: {formatDate(TL_CONDITION_START)}
                </text>
              </g>
            );
          })()}
        {showRuleB &&
          (() => {
            const label = methodLabel(ruleBDay, 0);
            return (
              <g data-methodology-change="rule-b">
                <title>
                  {`Methodology update, ${formatDate(ruleBStart)}: the ensemble switched to Rule B. It takes the top 4 models by Epoch ECI (at most 1 per lab), weighted by ECI gap (half-life 5 points). Earlier runs use the unweighted median.`}
                </title>
                <line x1={xDay(ruleBDay)} x2={xDay(ruleBDay)} y1={label.y - 9} y2={H - pad.b} stroke="#cf222e" strokeWidth="1.75" strokeDasharray="4 3" strokeLinecap="round" />
                <text x={label.x} y={label.y} textAnchor={label.anchor} fill="#cf222e" fontSize="11" pointerEvents="none">
                  Methodology update: {formatDate(ruleBStart)}
                </text>
              </g>
            );
          })()}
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
              aria-label={`${formatDate(s.date)}; show condition and model forecasts`}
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
          <div style={{ fontSize: 11, color: "var(--ink-faint)", marginBottom: 8 }}>{formatDate(snapshots[hv]!.date)}</div>
          <div style={{ maxWidth: "calc(100vw - 48px)", overflowX: "auto" }}>
            <table className="forecast-matrix" style={{ borderCollapse: "collapse", fontSize: 12, fontVariantNumeric: "tabular-nums" }}>
              <thead>
                <tr>
                  <th scope="col">Condition</th>
                  <th scope="col">
                    Ensemble
                    <br />
                    {/* A Rule B run's ensemble is a weighted mean. */}
                    {tlIsRuleB(snapshots[hv]) ? "forecast, weighted" : "forecast"}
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
                    Median across prompts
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
  const fmtV = tlFmtFor(q);
  const med = q.median[horizon] || [];
  return (
    <table className="table">
      <thead>
        <tr>
          <th>Run</th>
          <th className="n">Ensemble forecast{q.value_kind === "loss" ? ", expected deaths" : ""}</th>
        </tr>
      </thead>
      <tbody>
        {snapshots.map(
          (s, i) =>
            med[i] != null && (
              <tr key={s.date}>
                <td>{formatDate(s.date)}</td>
                <td className="n">{fmtV(med[i])}</td>
              </tr>
            ),
        )}
      </tbody>
    </table>
  );
}

/* ---------------- the last six runs ---------------- */
// A round top above `max` whose half is as round: 2, 4, 6, 8 or 10 times a power of ten.
function roundTop(max: number): number {
  if (!(max > 0)) return 0.002;
  const unit = 10 ** Math.floor(Math.log10(max));
  return Number((([2, 4, 6, 8].find((step) => step * unit > max) ?? 10) * unit).toPrecision(1));
}

/** The question's last six runs at one horizon, each with its value and date: the featured card's chart and the dialog's. */
export function TimelineSpark({ q, title, horizon, snapshots, width, height }: { q: Question; title: string; horizon: string; snapshots: Snapshot[]; width?: number; height?: number }) {
  const reading = tlReading(q, horizon, snapshots);
  if (!reading) return null;
  const shown = reading.runs.slice(-6);
  const loss = q.value_kind === "loss";
  const fmtV = tlFmtFor(q);
  const top = roundTop(Math.max(...shown.map((run) => run.value)));
  // The latest methodology update between the runs shown. Its date is the first run after it.
  const change = reading.changes.filter((date) => shown[0]!.date < date && date <= shown.at(-1)!.date).at(-1);
  return (
    <Spark
      points={shown.map((run) => ({ t: Date.parse(run.date), v: run.value, date: run.date }))}
      domain={[0, top]}
      // A forecast of zero reads as the axis's zero does.
      format={(v) => (v === 0 && !loss ? tlZero(top) : fmtV(v))}
      label={`${title}, ${horizonLabel(horizon)}: ${loss ? "expected deaths" : "ensemble forecast"}, last ${shown.length === 1 ? "run" : shown.length + " runs"}`}
      change={change ? { t: Date.parse(change) - 1, label: "Methodology update" } : undefined}
      width={width}
      height={height}
    />
  );
}

/* ---------------- the card ---------------- */
/** A question's name in the question list: its category's label. */
export function tlTitle(TL: airo.Timeline, q: Question): string {
  return TL.categories.find((c) => c.key === q.category)?.label ?? q.short;
}

// One question at one horizon: the figure of its latest run, the change since
// its first, the chart and the same series as a table. An expected-deaths row
// (loss:*) plots deaths on the severity axis and has no scale switch.
export function TimelineCard({ qid, horizon, scale, open }: { qid: string; horizon: string; scale: AxisScale; open: OpenQuestion }) {
  const { TL } = useData();
  const stored = TL?.questions.find((x) => x.id === qid);
  const q = useMemo(() => stored && tlPublicQuestion(stored), [stored]);
  // The prompt conditions switched off in the legend.
  const [hidden, setHidden] = useState<string[]>([]);
  if (!TL || !q || !q.horizons.includes(horizon) || !TL.snapshots.length) {
    return (
      <ChartCard id="timeline" title={TL && q ? tlTitle(TL, q) : "Forecast"} when={horizonLabel(horizon)} empty={<Waiting />}>
        {null}
      </ChartCard>
    );
  }
  const snapshots = TL.snapshots;
  const loss = q.value_kind === "loss";
  const fmtV = tlFmtFor(q);
  const med = q.median[horizon] || [];
  const reading = tlReading(q, horizon, snapshots);
  const variants = tlVariants(q, horizon, snapshots, TL.variants);
  const ruleBStart = tlRuleBStart(snapshots);
  const declined = Object.entries(q.declined).filter(([, labels]) => labels.length);

  return (
    <ChartCard
      id="timeline"
      title={tlTitle(TL, q)}
      when={horizonLabel(horizon)}
      // The data's short definition, where it has one. The question as the models read it is in the dialog.
      definition={q.severity ? q.severity[0]!.toUpperCase() + q.severity.slice(1) : undefined}
      figures={
        reading && (
          <div className="figures">
            <Figure
              value={fmtV(reading.latest.value)}
              label={`Ensemble forecast · ${loss ? "expected deaths, a lower bound · " : ""}last updated ${formatDate(reading.latest.date)}`}
            />
            {reading.runs.length > 1 && (
              <Figure
                small
                // Points for a probability, a multiple for expected deaths.
                value={loss ? cFmtRatio(reading.latest.value / reading.first.value) : tlFmtD(reading.latest.value - reading.first.value)}
                label={changeSince(reading.first.date, reading.latest.date, reading.changes)}
              />
            )}
          </div>
        )
      }
      legend={
        <div className="chart-legend">
          <LegendDot
            color="var(--ink)"
            label="Ensemble forecast"
            title={ruleBStart ? `A mean weighted by ECI (Rule B) from ${formatDate(ruleBStart)}; the unweighted median before.` : undefined}
            hollow
          />
          {!variants.some((v) => v.id === "none") && snapshots.some((s, i) => s.date < TL_CONDITION_START && med[i] != null) && (
            <LegendDot color={TL_CONDITIONS.none!.color} label="Baseline" />
          )}
          {/* A prompt's chip switches its dots off and on. */}
          {variants.map((v) => (
            <LegendDot
              key={v.id}
              color={v.color}
              label={v.label}
              title={v.text || "No added instruction."}
              dim={hidden.includes(v.id)}
              onClick={() => setHidden((ids) => (ids.includes(v.id) ? ids.filter((id) => id !== v.id) : [...ids, v.id]))}
            />
          ))}
        </div>
      }
      controls={
        !loss && (
          <Segmented
            label="Scale"
            small
            options={[
              { id: "linear", label: "Linear" },
              { id: "log", label: "Log" },
            ]}
            value={scale}
            onChange={(id) => setParam("scale", id === "log" ? id : null)}
          />
        )
      }
      table={<TimelineTable q={q} horizon={horizon} snapshots={snapshots} />}
      onDetails={(opener) => open(q.id, opener)}
      after={
        declined.length > 0 && (
          <Note>Declined, excluded from the ensemble forecast: {declined.map(([date, labels]) => `${labels.join(", ")} on ${formatDate(date)}`).join("; ")}</Note>
        )
      }
    >
      <TimelineChart key={q.id + horizon} q={q} snapshots={snapshots} horizon={horizon} scale={scale} hidden={hidden} />
    </ChartCard>
  );
}
