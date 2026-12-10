/* ============================ Graph 2 · the severity ladders (GRAPH2) ============================ */
// TWO LADDERS (since 2026-10-19: separate deaths and damages). Every rung is
// asked as two questions, one resolving on deaths (or equivalent morbidity)
// and one on economic damages, so there are two cards, one per leg (G2.legs):
// each with its own axis, rung ticks and historical marks, all from the blob.
// Every curve spans its whole axis, so causes are comparable at equal severity
// and the two ladders at equal rung.
//
// Coherence violations (P rising with severity — logically impossible) are
// ringed. They are REPORTED, never corrected: the models are told nothing about
// how these questions relate. See G2.coherence.
//
// The deaths axis (SEVERITY_AXIS in data.ts), in deaths: a hair under the 1k
// rung to a hair past Extinction (8.2B). One definition, three charts -- the
// deaths ladder here, Graph 1's and the Conditional-on tab's expected-deaths
// rows, which must line up with this axis so a loss reads at its rung.
import { Legend, PointTooltip, useContainerWidth } from "@fri/dashboard-ui";
import type { airo } from "@fri/dashboard-ui/schemas";
import { ChartCard, Figure, formatDate, Note } from "@fri/dashboard-ui/shell";
import { Fragment, useRef, useState } from "react";
import { type OpenQuestion, Waiting } from "./atoms.tsx";
import { useData } from "./data.ts";
import { cFmtBig, horizonLabel } from "./format.ts";
import { baselineOnly } from "./Rationales.tsx";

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

export const g2Pct = (v: number) => (v >= 10 ? v.toFixed(0) : v >= 1 ? v.toFixed(1) : v >= 0.1 ? v.toFixed(2) : v.toFixed(3)) + "%";

export function SeverityChart({ g2, leg, d, h }: { g2: airo.Graph2; leg: Leg; d: Side; h: string }) {
  const { HIST } = useData();
  // Width is measured (useContainerWidth in @fri/dashboard-ui); under 620px
  // the curve-end labels go (the legend names the causes) and the rung labels
  // shrink.
  const box = useRef<HTMLDivElement>(null);
  const cw = useContainerWidth(box, 880);
  const narrow = cw < 620;
  const W = Math.max(320, cw),
    H = narrow ? 340 : 400;
  // The right margin holds the curve-end labels; the longest is "Any AI-related incident".
  const pad = { l: 58, r: narrow ? 16 : 160, t: 18, b: 58 };
  const XLO = Math.min(leg.axis.lo, ...leg.rungs.map((r) => r.value * 0.8));
  const XHI = leg.axis.hi;
  const x = (v: number) => pad.l + ((Math.log10(v) - Math.log10(XLO)) / (Math.log10(XHI) - Math.log10(XLO))) * (W - pad.l - pad.r);
  const y = (v: number) => pad.t + (1 - v / 100) * (H - pad.t - pad.b);
  const [hov, setHov] = useState<Hovered | null>(null);
  const [hist, setHist] = useState<HistEvent | null>(null);
  const yticks = [0, 20, 40, 60, 80, 100];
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
              {t}%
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
              return (
                <g key={r.rung}>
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
            {hov.label} · <strong>{ladderWhen(g2, h)}</strong>
          </div>
          {g2.models.map(
            (m) =>
              hov.per_model[m.label] != null && (
                <div key={m.label} style={{ display: "flex", justifyContent: "space-between", gap: 14, fontSize: 12 }}>
                  <span style={{ display: "flex", alignItems: "center", gap: 6 }}>
                    <span style={{ width: 9, height: 9, borderRadius: 2, background: m.color }}></span>
                    {m.label}
                  </span>
                  <span className="mono">{g2Pct(hov.per_model[m.label]!)}</span>
                </div>
              ),
          )}
          <div style={{ display: "flex", justifyContent: "space-between", gap: 14, fontSize: 12, fontWeight: 600, marginTop: 4, paddingTop: 4, borderTop: "1px solid var(--line-soft)" }}>
            <span>Ensemble forecast</span>
            <span className="mono">{g2Pct(hov.median)}</span>
          </div>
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
              <strong>Declined to forecast</strong> (excluded from those ensemble forecasts): {decl.map(([m, c]) => `${m} — ${c} question${c > 1 ? "s" : ""}`).join("; ")}.
            </div>
          )}
        </div>
      )}
    </div>
  );
}

const NO_SIDE: Side = { causes: [], violations: [], pairsChecked: 0 };

/** A severity card's id, which is also the id of its question dialog. */
export const ladderId = (leg: string): string => "ladder-" + leg;

/** A horizon as the ladder names it, its date written as the page writes dates: "within 6 months (by 8 Jun 2027)". */
export function ladderWhen(G2: airo.Graph2, h: string): string {
  return ((G2.horizonLabels || {})[h] || horizonLabel(h)).replace(/\d{4}-\d{2}-\d{2}/, (date) => formatDate(date));
}

/** The ladder's forecasts at one horizon as a table: a row per cause, a column per rung. */
function LadderTable({ leg, d }: { leg: Leg; d: Side }) {
  return (
    <table className="table">
      <thead>
        <tr>
          <th>Type of incident</th>
          {leg.rungs.map((r) => (
            <th key={r.rung} className="n" title={r.label}>
              {r.rung === "extinction" ? "Extinction" : r.short}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {d.causes.map((c) => (
          <tr key={c.key}>
            <td>{c.label}</td>
            {leg.rungs.map((r) => {
              const rung = c.rungs.find((x) => x.rung === r.rung);
              return (
                <td key={r.rung} className="n">
                  {rung ? g2Pct(rung.median) : "—"}
                </td>
              );
            })}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

// The two severity cards, at the horizon the page selects: the probability
// that incidents of each type reach each threshold. Details opens the ladder's
// dialog (questionDialog.tsx), which holds the models' forecasts, the
// definitions and the rationales.
export function SeverityCards({ horizon, open }: { horizon: string; open: OpenQuestion }) {
  const { G2, G2_RAW, RATIONALES } = useData();
  const all = G2?.byHorizon[horizon];
  if (!G2 || !all || !Object.values(all.legs).some((side) => side.causes.length)) {
    return (
      <ChartCard id={ladderId("deaths")} title="Risk by severity" when={horizonLabel(horizon)} empty={<Waiting />}>
        {null}
      </ChartCard>
    );
  }
  const legsOf = all.legs as Record<string, Side | undefined>;
  const run = G2.instrumentInfo.runDate;
  // The date of the figures and, when the run asked the ladders under one prompt of several, that prompt.
  const tail = run ? ` · last updated ${formatDate(run)}${baselineOnly(RATIONALES, legsOf.deaths?.causes[0]?.rungs[0]?.qid, run) ? " · Baseline prompt" : ""}` : "";
  const audit = G2_RAW?.audit?.n ? G2_RAW.audit : null;
  const viol = G2.legs.flatMap((leg) => legsOf[leg.key]?.violations || []);
  return (
    <>
      {G2.legs.map((leg, i) => {
        const d = legsOf[leg.key] || NO_SIDE;
        if (!d.causes.length) return null;
        const usd = leg.unit === "usd";
        return (
          <ChartCard
            key={leg.key}
            id={ladderId(leg.key)}
            title={usd ? "Risk by severity: economic damages" : "Risk by severity: deaths"}
            when={ladderWhen(G2, horizon)}
            // The harm window and what counts toward a threshold are in the dialog's Definition tab.
            definition={(usd ? "Probability of this much economic damage or more, by incident type · 2026 US dollars" : "Probability of this many deaths or more, by incident type") + tail}
            legend={<Legend items={d.causes.map((c) => ({ label: c.label, color: c.color }))} />}
            table={<LadderTable leg={leg} d={d} />}
            onDetails={(opener) => open(ladderId(leg.key), opener)}
            after={
              i === 0 && (
                <>
                  {audit && run && (
                    <Note>
                      Coherence: {audit.bad.toLocaleString("en-US")} of {audit.n.toLocaleString("en-US")} orderings violated · <a href="/about#coherence">Coherence check</a>
                    </Note>
                  )}
                  <IssuesPanel viol={viol} declines={all.declines || {}} />
                </>
              )
            }
          >
            <SeverityChart g2={G2} leg={leg} d={d} h={horizon} />
          </ChartCard>
        );
      })}
    </>
  );
}

// ── Coherence, as its own card on the About page ───────────────────────────
//
// It reads the published blob's audit, which spans every constraint, model and
// horizon — not the horizon a chart happens to show.
export function CoherenceCard() {
  const { G2_RAW, RATIONALES } = useData();
  const A = G2_RAW && G2_RAW.audit && G2_RAW.audit.n ? G2_RAW.audit : null;
  if (!A) return null;
  // Three rows, from the blob (audit.rows). CROSS and BRACKET are pooled
  // into SUBSET there — they are special-case orderings too — so the rows
  // still sum to the headline. Copy: project decision, 2026-08-27.
  const rows = A.rows || [];
  const bad = rows.filter((r) => r.bad);
  const run = G2_RAW!.instrumentInfo.runDate;
  const ladderQid = Object.values(G2_RAW!.byHorizon || {})[0]?.legs?.deaths?.causes?.[0]?.rungs[0]?.qid;
  // The examples that set a five-prompt forecast against a Baseline-only one.
  const mixed = baselineOnly(RATIONALES, ladderQid, run) && bad.some((r) => r.examples.some((e) => e.includes("catastrophe:ai")));
  return (
    <section className="chart-card" id="coherence">
      <div className="card-head">
        <div>
          <h2>Coherence check</h2>
          <p className="definition">
            We check whether the models' forecasts are logically coherent. Less coherent forecasts imply lower forecast quality.{run ? ` Last updated ${formatDate(run)}.` : ""}
          </p>
        </div>
      </div>
      <div className="figures">
        <Figure small value={A.n.toLocaleString("en-US")} label="Orderings checked" />
        <Figure small value={String(A.bad)} label="Violations" />
        <Figure small value={A.rate === null ? "—" : A.rate.toFixed(2) + "%"} label="Coherence rate" />
      </div>
      <div className="table-wrap">
        <table className="table">
          <tbody>
            {rows.map((r) => (
              <tr key={r.key}>
                <td style={{ fontWeight: 600, color: r.bad ? "var(--warn-ink)" : "var(--ink-soft)", verticalAlign: "top" }}>{r.key}</td>
                <td style={{ whiteSpace: "normal" }}>{r.title}</td>
                <td className="n">
                  {r.bad}/{r.n}
                </td>
                <td className="n" style={{ color: r.bad ? "var(--warn-ink)" : undefined }}>
                  {r.rate === null ? "—" : r.rate.toFixed(1) + "%"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {mixed && (
        <Note>
          In this run a model's AI catastrophe forecast is the mean of its answers under five prompts. The severity ladders were asked under the Baseline prompt alone. The examples below compare the
          two.
        </Note>
      )}
      {bad.length > 0 && (
        <div style={{ fontSize: 12.5, lineHeight: 1.6, color: "var(--warn-ink)", background: "var(--warn-bg)", border: "1px solid var(--warn-line)", borderRadius: 8, padding: "9px 12px", marginTop: 10 }}>
          {bad.map((r) => (
            <Fragment key={r.key}>
              <strong>{r.key}</strong>
              {r.examples.map((e, i) => (
                <div key={i} style={{ paddingLeft: 12, overflowWrap: "anywhere" }}>
                  {e}
                </div>
              ))}
            </Fragment>
          ))}
        </div>
      )}
    </section>
  );
}
