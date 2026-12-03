/* ============================ Graph 2 · the severity ladders (GRAPH2) ============================ */
// TWO LADDERS (since 2026-10-19: separate deaths and damages). Every rung is
// asked as two questions, one resolving on deaths (or equivalent morbidity)
// and one on economic damages, so this panel is two charts, one per leg
// (G2.legs): each with its own axis, rung ticks and historical marks, all from
// the blob. Every curve spans its whole axis, so causes are comparable at
// equal severity and the two ladders at equal rung.
//
// Coherence violations (P rising with severity — logically impossible) are
// ringed. They are REPORTED, never corrected: the models are told nothing about
// how these questions relate. See G2.coherence.
//
// The deaths axis (SEVERITY_AXIS in data.ts), in deaths: a hair under the 1k
// rung to a hair past Extinction (8.2B). One definition, three charts -- the
// deaths ladder here, Graph 1's and the Conditional-on tab's expected-deaths
// rows, which must line up with this axis so a loss reads at its rung.
import { PointTooltip, useContainerWidth } from "@fri/dashboard-ui";
import type { airo } from "@fri/dashboard-ui/schemas";
import { type ReactNode, useMemo, useRef, useState } from "react";
import { type AxisScale, Eyebrow, ForecastUnavailable, LegendDot, Panel, QuestionBox, ScaleToggle, Stat, Toggle } from "./atoms.tsx";
import { FigFrame } from "./Benches.tsx";
import { useData } from "./data.ts";
import { cFmtBig, horizonLabel } from "./format.ts";
import { LadderRationales } from "./Rationales.tsx";

type Leg = airo.Graph2["legs"][number];
type Horizon = airo.Graph2["byHorizon"][string];
type Side = Horizon["legs"]["deaths"];
type Cause = Side["causes"][number];
type Rung = Cause["rungs"][number];
type Violation = Side["violations"][number];
type HistEvent = NonNullable<airo.Graph2["historical"]>["events"][number];
type HistBand = NonNullable<HistEvent["deaths"]>;

// The reference marks' axis captions. The Black Death share mark is drawn at
// 25% of TODAY'S population, not a toll (2026-08-31: "Black Death 25% needs
// clarity"), so its caption says so; every other mark keeps its short name.
export const histShort = (e: HistEvent): string => (e.id === "black-death-share" ? "Black Death (pop. weighted)" : e.short || e.label);
// A leg's unit: counts on the deaths ladder, dollars on the damages ladder.
export const g2Fmt = (leg: Leg, v: number | null | undefined): string => (leg.unit === "usd" ? cFmtBig(v, "$") : cFmtBig(v));
// A historical mark's band on one ladder, or null where it has no figure there.
export const histBand = (leg: Leg, e: HistEvent): HistBand | null => (leg.unit === "usd" ? e.damagesUsd : e.deaths);

type Hovered = Rung & { cause: string; color: string; bad: Violation[] };

function SeverityChart({ g2, leg, d, h, showModels, scale }: { g2: airo.Graph2; leg: Leg; d: Side; h: string; showModels: boolean; scale: AxisScale }) {
  const { HIST } = useData();
  // Width is measured (useContainerWidth in @fri/dashboard-ui); under 620px
  // the curve-end labels go (the legend names the causes) and the rung labels
  // shrink.
  const box = useRef<HTMLDivElement>(null);
  const cw = useContainerWidth(box, 880);
  const narrow = cw < 620;
  const W = Math.max(320, cw),
    H = narrow ? 340 : 400;
  const pad = { l: 58, r: narrow ? 16 : 132, t: 18, b: 58 };
  const XLO = Math.min(leg.axis.lo, ...leg.rungs.map((r) => r.value * 0.8));
  const XHI = leg.axis.hi,
    YLO = 0.003,
    YHI = 100;
  const linear = scale === "linear";
  const x = (v: number) => pad.l + ((Math.log10(v) - Math.log10(XLO)) / (Math.log10(XHI) - Math.log10(XLO))) * (W - pad.l - pad.r);
  const y = (v: number) =>
    pad.t + (1 - (linear ? v / YHI : (Math.log10(Math.max(v, YLO)) - Math.log10(YLO)) / (Math.log10(YHI) - Math.log10(YLO)))) * (H - pad.t - pad.b);
  const [hov, setHov] = useState<Hovered | null>(null);
  const [hist, setHist] = useState<HistEvent | null>(null);
  const fmtP = (v: number) => (v >= 10 ? v.toFixed(0) : v >= 1 ? v.toFixed(1) : v >= 0.1 ? v.toFixed(2) : v.toFixed(3)) + "%";
  const yticks = linear ? [0, 20, 40, 60, 80, 100] : [0.01, 0.1, 1, 10, 100];
  // Rung ticks come from the blob (leg.rungs), so a question-set change
  // relabels the axis without touching this file.
  const tick = (r: Leg["rungs"][number]) => (r.rung === "extinction" ? "Extinction" : r.short);
  const marks = HIST ? HIST.events.flatMap((e) => {
        const b = histBand(leg, e);
        return b ? [{ e, b }] : [];
      })
    : [];

  const ends = d.causes
    .map((c) => {
      const last = c.rungs[c.rungs.length - 1]!;
      return { label: c.label, color: c.color, xe: x(last.value), ye: y(last.median), actualY: y(last.median) };
    })
    .sort((a, b) => a.ye - b.ye);
  for (let i = 1; i < ends.length; i++) if (ends[i]!.ye - ends[i - 1]!.ye < 13) ends[i]!.ye = ends[i - 1]!.ye + 13;
  // Keep crowded endpoint labels above the rung tick labels.
  const labelOverflow = ends.length ? Math.max(0, ends[ends.length - 1]!.ye - (H - pad.b - 6)) : 0;
  ends.forEach((e) => {
    e.ye -= labelOverflow;
  });
  const histB = hist ? histBand(leg, hist) : null;

  return (
    <div ref={box} style={{ position: "relative", minWidth: 0 }}>
      <svg viewBox={`0 0 ${W} ${H}`} style={{ width: "100%", height: "auto", display: "block" }}>
        {yticks.map((t) => (
          <g key={t}>
            <line x1={pad.l} x2={W - pad.r} y1={y(t)} y2={y(t)} stroke="var(--line-soft)" />
            <text x={pad.l - 9} y={y(t) + 4} textAnchor="end" fontSize="10.5" fill="var(--ink-faint)" className="mono">
              {t >= 1 || t === 0 ? t : t.toFixed(t >= 0.1 ? 1 : 2)}%
            </text>
          </g>
        ))}
        {leg.rungs.map((r, i) => (
          <g key={r.rung}>
            <title>{r.label}</title>
            <line x1={x(r.value)} x2={x(r.value)} y1={pad.t} y2={H - pad.b} stroke="var(--line-soft)" />
            {(!narrow || i % 2 === 0 || i === leg.rungs.length - 1) && (
              <text x={x(r.value)} y={H - pad.b + 16} textAnchor="middle" fontSize={narrow ? 9 : 10} fill="var(--ink-soft)">
                {tick(r)}
              </text>
            )}
          </g>
        ))}
        <text x={(pad.l + W - pad.r) / 2} y={H - 18} textAnchor="middle" fontSize={narrow ? 9 : 10.5} fill="var(--ink-soft)">
          {leg.label}
          {leg.unit === "usd" ? " (2026 USD)" : ""}
        </text>
        <text x={(pad.l + W - pad.r) / 2} y={H - 4} textAnchor="middle" fontSize="9.5" fill="var(--ink-faint)">
          Cumulative severity · log scale →
        </text>

        {/* Historical events, as SHADED BANDS not dashed lines. Requested on
            2026-08-17 so a reader can tell whether a threshold is
            frightening. The band is the range across published estimates —
            the Black Death spans 25-50M depending on the assumed mortality
            rate — and drawing a single line would assert a precision the
            historiography does not have.

            Each mark appears on the ladder(s) it has a figure for: the tolls
            on the deaths ladder; NotPetya (2026-09-10) and COVID-19's
            output loss on the damages ladder. A point (NotPetya's one
            official estimate) draws as a line.

            Two kind="reference" marks (2026-08-19 notes) share this
            layer on the deaths ladder: Black Death as a share of today's
            population, and Extinction. They are definitions, not tolls, so
            they are points — the band rect degenerates to a sliver and only
            the dashed line and label read. They anchor the top decade of the
            axis, which no historical toll reaches.

            Drawn BEFORE the curves so the curves sit on top: these are
            context for the axis, not data competing with the forecasts. They
            are also not comparable to the curves at all (non-AI, accumulated
            over years) — see the caveat rendered under the chart, which comes
            from the data, not from prose typed here. */}
        {marks.map(({ e, b }) => {
          const xl = x(b.low),
            xh = x(b.high),
            xc = x(b.central);
          const on = hist && hist.id === e.id;
          return (
            <g key={e.id} style={{ cursor: "pointer" }} onMouseEnter={() => setHist(e)} onMouseLeave={() => setHist(null)}>
              <rect x={xl} y={pad.t} width={Math.max(xh - xl, 2)} height={H - pad.t - pad.b} fill="var(--ink-faint)" opacity={on ? 0.17 : 0.09} />
              <line x1={xc} x2={xc} y1={pad.t} y2={H - pad.b} stroke="var(--ink-faint)" strokeWidth="1" strokeDasharray="4 3" opacity={on ? 1 : 0.7} />
              {/* Label rides a panel-coloured chip. Without it the text is
                  illegible wherever a curve crosses it, and at long horizons
                  every curve crosses this band. Chip width is estimated from
                  the string — exact enough at 10px, and it avoids a
                  measure-then-render pass. */}
              <g transform={`translate(${xc - 4}, ${pad.t + 5}) rotate(-90)`} style={{ pointerEvents: "none" }}>
                <rect x={-(histShort(e).length * 5.5) - 4} y={-8.5} width={histShort(e).length * 5.5 + 7} height={11.5} rx="2" fill="var(--panel)" opacity="0.86" />
                <text textAnchor="end" fontSize="10" fill="var(--ink-soft)" fontWeight={on ? 700 : 500}>
                  {histShort(e)}
                </text>
              </g>
            </g>
          );
        })}

        {/* Individual models: one small dot per model per rung, in the
            MODEL's signature colour — not a line (2026-08-27: same rule as
            Graph 1; a model's rungs are separate answers, not a curve). The
            model legend appears with them. */}
        {showModels &&
          d.causes.map((c) =>
            g2.models.map((m) =>
              c.rungs
                .filter((r) => r.per_model[m.label] != null)
                .map((r) => (
                  <circle key={c.key + m.label + r.rung} cx={x(r.value)} cy={y(r.per_model[m.label]!)} r="3.2" fill={m.color} opacity="0.7" stroke="var(--panel)" strokeWidth="0.8">
                    <title>
                      {m.label} · {c.label} · {r.label}: {fmtP(r.per_model[m.label]!)}
                    </title>
                  </circle>
                )),
            ),
          )}

        {d.causes.map((c) => (
          <g key={c.key}>
            <path
              d={c.rungs.map((r, i) => (i ? "L" : "M") + x(r.value).toFixed(1) + " " + y(r.median).toFixed(1)).join(" ")}
              fill="none"
              stroke={c.color}
              strokeWidth="2.4"
              strokeLinejoin="round"
              strokeLinecap="round"
            />
            {c.rungs.map((r) => {
              const nbad = (d.violations || []).filter((v) => v.cause === c.label && v.narrower === r.rung);
              const ci = r.ci && r.ci.length >= 2 ? ([r.ci[0]!, r.ci[1]!] as const) : null;
              return (
                <g key={r.rung}>
                  {/* 95% CI of the median at this point (r.ci; graph2.py::point_ci),
                      a whisker in the cause's colour, drawn under the dot. */}
                  {ci && ci[1] > ci[0] && (
                    <g stroke={c.color} strokeWidth="1.5" opacity="0.6">
                      <line x1={x(r.value)} x2={x(r.value)} y1={y(ci[1])} y2={y(ci[0])} />
                      <line x1={x(r.value) - 3.5} x2={x(r.value) + 3.5} y1={y(ci[1])} y2={y(ci[1])} />
                      <line x1={x(r.value) - 3.5} x2={x(r.value) + 3.5} y1={y(ci[0])} y2={y(ci[0])} />
                    </g>
                  )}
                  {nbad.length > 0 && <circle cx={x(r.value)} cy={y(r.median)} r="9" fill="none" stroke="var(--warn-ink)" strokeWidth="1.6" strokeDasharray="2 2" />}
                  <circle
                    cx={x(r.value)}
                    cy={y(r.median)}
                    r="4.6"
                    fill={c.color}
                    stroke="var(--panel)"
                    strokeWidth="1.5"
                    style={{ cursor: "pointer" }}
                    onMouseEnter={() => setHov({ ...r, cause: c.label, color: c.color, bad: nbad })}
                    onMouseLeave={() => setHov(null)}
                  />
                </g>
              );
            })}
          </g>
        ))}

        {/* End labels ride the same estimated-width chip as the rotated
            marker labels: the reference marks' dashed lines run through this
            zone, and bare text over a dashed line is illegible. */}
        {!narrow &&
          ends.map((e) => (
            <g key={e.label}>
              {Math.abs(e.ye - e.actualY) > 2 && <line x1={e.xe + 4} y1={e.actualY} x2={e.xe + 9} y2={e.ye} stroke={e.color} strokeWidth="0.8" opacity="0.65" />}
              <rect x={e.xe + 7} y={e.ye - 5.5} width={e.label.length * 6.4 + 6} height={12.5} rx="2" fill="var(--panel)" opacity="0.86" />
              <text x={e.xe + 10} y={e.ye + 4} fontSize="10.5" fill={e.color} className="mono">
                {e.label}
              </text>
            </g>
          ))}
      </svg>
      {hist && histB && (
        <PointTooltip box={box} x={x(histB.central)} y={pad.t}>
          <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 1 }}>{hist.label}</div>
          <div style={{ fontSize: 11, color: "var(--ink-faint)", marginBottom: 6 }}>
            {hist.span} · {hist.basis}
          </div>
          <div style={{ fontSize: 12, marginBottom: 6 }}>
            {hist.kind === "reference" ? (
              <>
                <span className="mono">{g2Fmt(leg, histB.central)}</span>
                <span style={{ color: "var(--ink-faint)" }}> — definitional, at today’s population</span>
              </>
            ) : histB.low === histB.high ? (
              <>
                <span className="mono">{g2Fmt(leg, histB.central)}</span>
                <span style={{ color: "var(--ink-faint)" }}> — one published estimate</span>
              </>
            ) : (
              <>
                <span className="mono">
                  {g2Fmt(leg, histB.low)}–{g2Fmt(leg, histB.high)}
                </span>
                <span style={{ color: "var(--ink-faint)" }}> across published estimates</span>
              </>
            )}
          </div>
          <div style={{ fontSize: 11, color: "var(--ink-soft)", lineHeight: 1.5 }}>{hist.note}</div>
          <div style={{ fontSize: 11, color: "var(--ink-faint)", marginTop: 6, paddingTop: 5, borderTop: "1px solid var(--line-soft)" }}>{hist.source}</div>
        </PointTooltip>
      )}
      {hov && (
        <PointTooltip box={box} x={x(hov.value)} y={y(hov.median)}>
          <div style={{ fontSize: 12, fontWeight: 600, marginBottom: 1 }}>{hov.cause}</div>
          <div style={{ fontSize: 11, color: "var(--ink-faint)", marginBottom: 6 }}>
            {hov.label} · <strong>{(g2.horizonLabels || {})[h] || horizonLabel(h)}</strong>
          </div>
          {g2.models.map(
            (m) =>
              hov.per_model[m.label] != null && (
                <div key={m.label} style={{ display: "flex", justifyContent: "space-between", gap: 14, fontSize: 12 }}>
                  <span style={{ display: "flex", alignItems: "center", gap: 6 }}>
                    <span style={{ width: 9, height: 9, borderRadius: 2, background: m.color }}></span>
                    {m.label}
                  </span>
                  <span className="mono">{fmtP(hov.per_model[m.label]!)}</span>
                </div>
              ),
          )}
          <div style={{ display: "flex", justifyContent: "space-between", gap: 14, fontSize: 12, fontWeight: 600, marginTop: 4, paddingTop: 4, borderTop: "1px solid var(--line-soft)" }}>
            <span>Median</span>
            <span className="mono">{fmtP(hov.median)}</span>
          </div>
          {hov.ci && (
            <div style={{ display: "flex", justifyContent: "space-between", gap: 14, fontSize: 12, color: "var(--ink-soft)" }}>
              <span>95% CI</span>
              <span className="mono">
                {fmtP(hov.ci[0]!)}–{fmtP(hov.ci[1]!)}
              </span>
            </div>
          )}
          {hov.bad && hov.bad.length > 0 && (
            <div style={{ fontSize: 11, color: "var(--warn-ink)", marginTop: 6, paddingTop: 5, borderTop: "1px solid var(--line-soft)" }}>
              ⚠ incoherent: {hov.bad.map((v) => v.model).join(", ")} rate this above the weaker “{hov.bad[0]!.broaderLabel}” event.
            </div>
          )}
        </PointTooltip>
      )}
    </div>
  );
}

// One collapsed warning summarising every data-quality issue for the current
// horizon, across both ladders; expands to the itemised list.
function IssuesPanel({ viol, declines }: { viol: Violation[]; declines: Record<string, number> }) {
  const [open, setOpen] = useState(false);
  const decl = Object.entries(declines);
  const n = viol.length + decl.length;
  if (!n) return null;
  const bits = [];
  if (viol.length) bits.push(`${viol.length} coherence violation${viol.length > 1 ? "s" : ""}`);
  if (decl.length) bits.push(`${decl.length} model${decl.length > 1 ? "s" : ""} declined some questions`);
  return (
    <div style={{ background: "var(--warn-bg)", border: "1px solid var(--warn-line)", borderRadius: 10, marginTop: 4 }}>
      <button
        onClick={() => setOpen((o) => !o)}
        style={{ width: "100%", textAlign: "left", background: "transparent", border: "none", cursor: "pointer", padding: "9px 12px", fontSize: 13, color: "var(--warn-ink)", display: "flex", alignItems: "center", gap: 9 }}
      >
        <span style={{ transform: open ? "rotate(90deg)" : "none", transition: "transform .12s", fontSize: 11 }}>▶</span>
        <span>
          ⚠ <strong>{bits.join(" · ")}</strong>
        </span>
        <span style={{ marginLeft: "auto", fontSize: 11.5, opacity: 0.75 }}>{open ? "hide" : "show details"}</span>
      </button>
      {open && (
        <div style={{ padding: "0 12px 11px 32px" }}>
          {viol.map((v, i) => (
            <div key={i} style={{ fontSize: 12.5, color: "var(--warn-ink)", paddingTop: 5, borderTop: i ? "1px solid var(--warn-line)" : "none", marginTop: i ? 5 : 0 }}>
              <strong>{v.model}</strong> · {v.cause}: “{v.narrowerLabel}” at <span className="mono">{v.p_narrower}%</span> exceeds the weaker “{v.broaderLabel}” at <span className="mono">{v.p_broader}%</span>.
            </div>
          ))}
          {decl.length > 0 && (
            <div
              style={{ fontSize: 12.5, color: "var(--warn-ink)", marginTop: viol.length ? 9 : 0, paddingTop: viol.length ? 8 : 0, borderTop: viol.length ? "1px solid var(--warn-line)" : "none" }}
            >
              <strong>Declined to forecast</strong> (excluded from those medians): {decl.map(([m, c]) => `${m} — ${c} question${c > 1 ? "s" : ""}`).join("; ")}.
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export function LiveGraph2({ onDefinitions }: { onDefinitions?: () => void }) {
  const { G2 } = useData();
  if (!G2 || !Object.values(G2.byHorizon).some((v) => Object.values(v.legs).some((s) => s.causes.length)))
    return <ForecastUnavailable title="How risk scales with severity" onDefinitions={onDefinitions} />;
  return <LiveGraph2Current g2={G2} onDefinitions={onDefinitions} />;
}

const NO_SIDE: Side = { causes: [], violations: [], pairsChecked: 0 };

function LiveGraph2Current({ g2, onDefinitions }: { g2: airo.Graph2; onDefinitions?: () => void }) {
  const G2 = g2;
  // Opens on 2030 like every other horizon toggle (2026-08-27).
  const [h, setH] = useState(G2.horizons.includes("2030") ? "2030" : G2.horizons[G2.horizons.length - 1]!);
  const [scale, setScale] = useState<AxisScale>("linear");
  // ?models=1 opens the per-model dots (deep link, same family as ?g1= and ?q=).
  const [showModels, setShowModels] = useState(() => new URLSearchParams(location.search).get("models") === "1");
  // Isolate one cause. Null = show all; clicking the selected cause clears it.
  const [only, setOnly] = useState<string | null>(null);
  const all = G2.byHorizon[h]!;
  const legsOf = all.legs as Record<string, Side | undefined>;
  const windows = ((G2.instrumentInfo || {}).countingWindows || {})[h] || [];
  // Everything downstream reads `sides`, one per ladder, so filtering here
  // filters the curves, the per-model dots, the ringed violations AND the
  // coherence stats together, on both ladders. Leaving the stats global while
  // the chart showed one cause would put a number next to a picture it does
  // not describe.
  const sides = useMemo(
    () =>
      G2.legs.map((leg) => {
        const side = legsOf[leg.key] || NO_SIDE;
        const c = only && side.causes.find((x) => x.key === only);
        if (!c) return { leg, d: side };
        return {
          leg,
          d: {
            ...side,
            causes: [c],
            violations: (side.violations || []).filter((v) => v.cause === c.label),
            // Same arithmetic as redlines/views/graph2.py: adjacent pairs per cause,
            // times the models. One cause here, so no sum.
            pairsChecked: (c.rungs.length - 1) * G2.models.length,
          },
        };
      }),
    [G2, legsOf, only],
  );
  // The legend's causes: the same four on both ladders, so the first ladder's.
  const causes = legsOf[G2.legs[0]!.key]?.causes || [];
  const viol = sides.flatMap((s) => s.d.violations || []);
  const anyCi = sides.some((s) => s.d.causes.some((c) => c.rungs.some((r) => r.ci)));
  const btn = (on: boolean, fn: () => void, label: ReactNode) => (
    <button
      onClick={fn}
      style={{ border: "1px solid var(--line)", background: on ? "var(--bg)" : "transparent", borderRadius: 7, cursor: "pointer", padding: "3px 9px", fontSize: 11.5, color: "var(--ink-soft)" }}
    >
      {label}
    </button>
  );
  return (
    <Panel style={{ padding: 24, marginBottom: 24 }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-end", flexWrap: "wrap", gap: 12 }}>
        <div>
          <h2 style={{ fontSize: 22, marginTop: 0 }}>How risk scales with severity</h2>
        </div>
        <Toggle options={G2.horizons.map((hh) => ({ key: hh, label: ((G2.horizonLabels || {})[hh] || horizonLabel(hh)).replace(/ \(by .*\)$/, "") }))} value={h} onChange={setH} />
      </div>

      <div style={{ marginTop: 14 }}>
        <div style={{ display: "flex", gap: 16, flexWrap: "wrap", marginBottom: 6, alignItems: "center" }}>
          {causes.map((c) => (
            <LegendDot
              key={c.key}
              color={c.color}
              label={c.label}
              onClick={() => setOnly((o) => (o === c.key ? null : c.key))}
              dim={only != null && only !== c.key}
              title={only === c.key ? "Show all causes" : "Show only " + c.label}
            />
          ))}
          {anyCi && (
            <span style={{ display: "inline-flex", alignItems: "center", gap: 7, fontSize: 12.5, color: "var(--ink-soft)" }}>
              <svg width="15" height="15" style={{ display: "block" }} stroke="var(--ink-soft)" strokeWidth="1.5">
                <line x1="7.5" x2="7.5" y1="2" y2="13" />
                <line x1="4" x2="11" y1="2" y2="2" />
                <line x1="4" x2="11" y1="13" y2="13" />
              </svg>
              95% CI
            </span>
          )}
          {viol.length > 0 && (
            <span style={{ display: "inline-flex", alignItems: "center", gap: 7, fontSize: 12.5, color: "var(--ink-soft)" }}>
              <svg width="15" height="15" style={{ display: "block" }}>
                <circle cx="7.5" cy="7.5" r="6" fill="none" stroke="var(--warn-ink)" strokeWidth="1.6" strokeDasharray="2 2" />
                <circle cx="7.5" cy="7.5" r="2.6" fill="var(--ink-faint)" />
              </svg>
              coherence violation
            </span>
          )}
          {only && btn(true, () => setOnly(null), "show all causes")}
          {btn(showModels, () => setShowModels((s) => !s), (showModels ? "hide" : "show") + " individual models")}
          <ScaleToggle value={scale} onChange={setScale} style={{ marginLeft: "auto" }} />
        </div>
        {showModels && (
          <div style={{ display: "flex", gap: 16, flexWrap: "wrap", marginBottom: 6, alignItems: "center" }}>
            {G2.models.map((m) => (
              <LegendDot key={m.label} color={m.color} label={m.label} />
            ))}
          </div>
        )}
        {/* One chart per ladder, the leg's own name from the blob above it. */}
        {sides.map(
          ({ leg, d }) =>
            d.causes.length > 0 && (
              <div key={leg.key} style={{ marginTop: 10 }}>
                <div style={{ fontSize: 12.5, fontWeight: 600, color: "var(--ink-soft)", marginBottom: 2 }}>{leg.label}</div>
                <SeverityChart g2={G2} leg={leg} d={d} h={h} showModels={showModels} scale={scale} />
              </div>
            ),
        )}
        <QuestionBox
          q={{
            text: "What is the probability that one or more [incident: AI-related incident / AI-related human-caused epidemic / AI-related cyber incident / misaligned AI incident] cumulatively causes [severity: the death of more than X million people (or equivalent morbidity) — or, as a separate question, $Y in economic damages] by [date: each of the following resolution years]?",
          }}
        />
        <p style={{ fontSize: 12, lineHeight: 1.5, color: "var(--ink-soft)", margin: "8px 0 0" }}>
          Each curve shows forecasts from asking the ensemble model to predict the likelihood of one or more qualifying incidents of the given severity level and time horizon. Severity is asked on two
          separate ladders, each rung its own question: deaths (or equivalent morbidity), and economic damages. Event types are not exclusive, so an event could fit multiple categories. That is why the
          sub-event types do not necessarily sum to the overall forecast.
        </p>
        <details style={{ fontSize: 12, lineHeight: 1.5, color: "var(--ink-soft)", marginTop: 6 }}>
          <summary style={{ cursor: "pointer" }}>Time windows and reference markers</summary>
          <p style={{ margin: "6px 0" }}>
            The selected horizon is an incident-onset deadline. Harm is counted over the three years after onset, so it can extend beyond that deadline. Dollar thresholds use 2026 USD. Historical and
            reference markers appear on the ladder they have a figure for — tolls on the deaths ladder, NotPetya and COVID-19’s output loss on the damages ladder; they are context for the thresholds,
            not forecasts.
          </p>
          {windows.map((w, i) => (
            <p key={i} style={{ margin: "6px 0" }}>
              Eligible incident onset: {w.start} through {w.end}, inclusive ({w.timezone}). The start advances with each run, including for fixed-year deadlines.
            </p>
          ))}
        </details>
        {onDefinitions && (
          <button className="linkbtn" onClick={onDefinitions} style={{ fontSize: 12, marginTop: 6 }}>
            Definitions and full severity ladder →
          </button>
        )}
        <IssuesPanel viol={viol} declines={all.declines || {}} />
        <LadderRationales
          causes={causes.map((c) => ({
            key: c.key,
            label: c.label,
            rungs: sides.flatMap((s) => legsOf[s.leg.key]?.causes.find((x) => x.key === c.key)?.rungs || []),
          }))}
          date={G2.instrumentInfo.runDate}
        />
      </div>
    </Panel>
  );
}

// ── Coherence, as its own panel ─────────────────────────────────────────────
//
// This sat under the severity chart, which put the project's headline
// methodological claim inside a chart panel about something else. It belongs
// with the other "why should you believe this" evidence, so it renders in the
// FAQ (2026-08-18).
//
// It reads the published blob's audit, which spans every constraint, model and
// horizon — not the selected horizon the chart happens to show — so it does
// not depend on which tab or horizon a reader is looking at.
export function LiveCoherence({ embedded }: { embedded?: boolean }) {
  const { G2_RAW } = useData();
  const A = G2_RAW && G2_RAW.audit && G2_RAW.audit.n ? G2_RAW.audit : null;
  if (!A) return null;
  // Three rows, from the blob (audit.rows). CROSS and BRACKET are pooled
  // into SUBSET there — they are special-case orderings too — so the rows
  // still sum to the headline. Copy: project decision, 2026-08-27.
  const rows = A.rows || [];
  const bad = rows.filter((r) => r.bad);
  return (
    <FigFrame embedded={embedded}>
      <Eyebrow>Coherence</Eyebrow>
      <h2 style={{ fontSize: 20, marginTop: 6, marginBottom: 4 }}>Coherence check</h2>
      <p style={{ fontSize: 13, color: "var(--ink-soft)", margin: "0 0 12px", maxWidth: 780 }}>
        We measure models' forecasts to see if they are logically coherent. This serves as a measure of overall forecast quality (less internally coherent forecasts imply lower quality forecasts).
      </p>
      <div style={{ display: "flex", gap: 22, flexWrap: "wrap", marginBottom: 12 }}>
        <Stat label="Orderings checked" value={A.n.toLocaleString()} color="var(--ink)" />
        <Stat label="Violations" value={String(A.bad)} color={A.bad ? "var(--warn-ink)" : "var(--ink)"} />
        <Stat label="Coherence rate" value={A.rate === null ? "—" : A.rate.toFixed(2) + "%"} color={A.bad ? "var(--warn-ink)" : "var(--ink)"} />
      </div>
      <div style={{ overflowX: "auto", marginBottom: bad.length ? 12 : 0 }}>
        <table style={{ borderCollapse: "collapse", fontSize: 12.5, fontVariantNumeric: "tabular-nums" }}>
          <tbody>
            {rows.map((r) => (
              <tr key={r.key} style={{ borderTop: "1px solid var(--line-soft)" }}>
                <td style={{ padding: "4px 14px 4px 0", fontWeight: 600, color: r.bad ? "var(--warn-ink)" : "var(--ink-soft)", verticalAlign: "top" }}>{r.key}</td>
                <td style={{ padding: "4px 14px 4px 0", color: "var(--ink-faint)", maxWidth: 480, whiteSpace: "normal", lineHeight: 1.45 }}>{r.title}</td>
                <td style={{ padding: "4px 14px 4px 0", color: "var(--ink-soft)", textAlign: "right" }}>
                  {r.bad}/{r.n}
                </td>
                <td style={{ padding: "4px 0", color: r.bad ? "var(--warn-ink)" : "var(--ink-faint)", textAlign: "right" }}>{r.rate === null ? "—" : r.rate.toFixed(1) + "%"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {bad.length > 0 && (
        <div style={{ fontSize: 12.5, lineHeight: 1.6, color: "var(--warn-ink)", background: "var(--warn-bg)", border: "1px solid var(--warn-line)", borderRadius: 8, padding: "9px 12px" }}>
          {bad.map((r) => (
            <div key={r.key} style={{ marginBottom: 4 }}>
              <strong>{r.key}</strong>
              {r.examples.map((e, i) => (
                <div key={i} style={{ paddingLeft: 12 }}>
                  {e}
                </div>
              ))}
            </div>
          ))}
        </div>
      )}
    </FigFrame>
  );
}
