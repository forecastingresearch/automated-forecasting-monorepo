/* ============================ Graph 1 · the per-horizon chart (GRAPH1) ============================ */
// Not mounted since 2026-09-08: with every horizon a line on the Timeline, it
// duplicated that panel. The blob is still built and injected, so restoring
// the panel is one line in App.tsx.
import { PointTooltip, useContainerWidth } from "@fri/dashboard-ui";
import type { airo } from "@fri/dashboard-ui/schemas";
import { useRef, useState } from "react";
import { type AxisScale, ExpectedLossNote, ForecastUnavailable, LegendDot, Panel, QuestionBox, ScaleToggle, Stat } from "./atoms.tsx";
import { useData } from "./data.ts";
import { cFmtBig, cFmtLoss, diamondPath, fmtTick, horizonLabel, linearTicks, linearTop, shortHorizon } from "./format.ts";
import { QuestionRail } from "./QuestionRail.tsx";

type Question = airo.Graph1["questions"][number];

// Display-only shortening. A lookup with a fallback to the raw value — it never
// decides whether a group is drawn, so an unfamiliar group still renders.
const GROUP_SHORT: Record<string, string> = { superforecaster: "supers", expert: "experts", public: "public", ai_researcher: "AI researchers" };
export const groupShort = (g: string): string => GROUP_SHORT[g] || g;

interface EndLabel {
  label: string;
  color: string;
  ye: number;
  v: number;
  bold?: boolean;
  human?: boolean;
}

interface TooltipRow {
  label: string;
  color: string;
  v?: number;
  text?: string;
  bold?: boolean;
  ci?: boolean;
  human?: boolean;
  censored?: "upper" | "lower";
}

// Log-scale "risk term structure": cumulative P(outcome) vs horizon year. Each
// model is a DOT per horizon (no connecting line, since 2026-08-27: a model's
// forecasts at two horizons are two answers, not a trajectory), the ensemble
// median is the ink line, and behind each horizon a grey bar is the median's
// 95% CI — the same interval the Conditional-on tab draws as its band, so a
// reader can tell a dot's move between runs from re-asking noise. On the
// questions a prior panel answered, superforecaster medians are hollow
// diamonds (one per panel per horizon), coloured and labelled from the data
// (graph1.py::_human_series).
//
// Two kinds of row. A probability row plots percent on a 0.01–100% log axis
// (or linear, by the toggle). An expected-deaths row — one per incident cause,
// the deaths ladder's eight rungs folded to a floor on E[deaths] — plots
// deaths on graph 2's deaths axis (SEVERITY_AXIS: rung ticks, Extinction
// marked), log only, so a loss reads at its rung.
function HorizonChart({ g1, q, scale }: { g1: airo.Graph1; q: Question; scale: AxisScale }) {
  const { HIST, SEVERITY_AXIS } = useData();
  const loss = q.valueKind === "loss";
  // Laid out in the width the column gives it (useContainerWidth in
  // @fri/dashboard-ui); under 620px the right-margin labels go (the legend and
  // tooltip carry them) and the horizon labels shorten.
  const box = useRef<HTMLDivElement>(null);
  const cw = useContainerWidth(box, 880);
  const narrow = cw < 620;
  const W = Math.max(320, cw),
    H = narrow ? 330 : 380;
  const pad = { l: loss ? 74 : 56, r: narrow ? 16 : 142, t: 18, b: 40 };
  const hs = q.horizons;
  // Horizons sit at log(time to resolution) from the run date, so "within 6
  // months" and "by end of 2100" share one axis without the near ones piling up at
  // the left edge (linear time would put four of six in the first 6% of the
  // width). Falls back to one slot per horizon if a date is missing.
  const inner = W - pad.l - pad.r,
    mid = (pad.l + W - pad.r) / 2;
  const asOf = Date.parse(g1.latest || "") || Date.now();
  const lg = (h: string) => Math.log10(Math.max(0.05, (Date.parse((q.resolvesOn || {})[h] || "") - asOf) / (365.25 * 864e5)));
  const lgs = hs.map(lg),
    lgMin = Math.min(...lgs),
    lgMax = Math.max(...lgs);
  const uniform = hs.length === 1 || lgs.some((v) => !isFinite(v)) || lgMax === lgMin;
  const x = (h: string) => (hs.length === 1 ? mid : uniform ? pad.l + (hs.indexOf(h) / (hs.length - 1)) * inner : pad.l + ((lg(h) - lgMin) / (lgMax - lgMin)) * inner);
  const xs = hs.map(x);
  const minGap = hs.length > 1 ? Math.min(...xs.slice(1).map((v, i) => v - xs[i]!)) : Infinity;
  const hitL = (i: number) => (i === 0 ? pad.l : (xs[i - 1]! + xs[i]!) / 2);
  const hitR = (i: number) => (i === hs.length - 1 ? W - pad.r : (xs[i]! + xs[i + 1]!) / 2);
  const LO = loss ? SEVERITY_AXIS.lo : 0.01,
    HIY = loss ? SEVERITY_AXIS.hi : 100;
  const linear = !loss && scale === "linear";
  // The linear axis tops out just above the largest value drawn (models,
  // median, intervals, human panels), not at 100%: a 1-18% question would
  // otherwise sit in the bottom fifth.
  const linTop = linear
    ? linearTop([
        ...q.series.flatMap((s) => hs.map((h) => s.ps[h])),
        ...hs.map((h) => q.median[h]),
        ...hs.flatMap((h) => (q.ci || {})[h] || []),
        ...(q.human || []).flatMap((hm) => hs.map((h) => hm.ps[h])),
      ])
    : HIY;
  const y = (v: number) => {
    const t = linear ? v / linTop : (Math.log10(Math.max(v, LO)) - Math.log10(LO)) / (Math.log10(HIY) - Math.log10(LO));
    return pad.t + (1 - Math.min(1, Math.max(0, t))) * (H - pad.t - pad.b);
  };
  const [hv, setHv] = useState<string | null>(null);
  const fmtP = (v: number) => (v >= 10 ? v.toFixed(0) : v >= 1 ? v.toFixed(1) : v.toFixed(2)) + "%";
  const fmtV = (v: number | undefined) => (loss ? cFmtBig(v) : fmtP(v!));
  const path = (ps: Record<string, number>) =>
    hs
      .filter((h) => ps[h] != null)
      .map((h, i) => (i === 0 ? "M" : "L") + x(h).toFixed(1) + " " + y(ps[h]!).toFixed(1))
      .join(" ");
  // Loss rows tick at the ladder's rungs (from the blob, never typed here);
  // the Extinction reference comes from graph 2's marker data.
  const rungTicks = loss ? (g1.rungs || []).filter((r) => r.deaths >= LO && r.deaths <= HIY) : [];
  const ticks = loss ? rungTicks.map((r) => r.deaths) : linear ? linearTicks(linTop) : [0.01, 0.1, 1, 10, 100];
  const tickText = (t: number) => (loss ? rungTicks.find((r) => r.deaths === t)?.short : fmtTick(t) + "%");
  const marks: { v: number; label: string }[] =
    loss && HIST
      ? HIST.events.flatMap((e) => (e.kind === "reference" && /extinction/i.test(e.label) && e.deaths ? [{ v: e.deaths.central, label: e.short || e.label }] : []))
      : loss
        ? [{ v: 8.2e9, label: "Extinction" }]
        : [];
  // right-margin direct labels (models + median + any human panel), staggered apart when they collide
  const ends: EndLabel[] = q.series.flatMap((s) => {
    const last = hs.filter((h) => s.ps[h] != null).slice(-1)[0];
    return last ? [{ label: s.label, color: s.color, ye: y(s.ps[last]!), v: s.ps[last]! }] : [];
  });
  const medLast = hs.filter((h) => q.median[h] != null).slice(-1)[0];
  if (medLast) ends.push({ label: "Median", color: "var(--ink)", ye: y(q.median[medLast]!), v: q.median[medLast]!, bold: true });
  // Human reference layer, drawn from the data-supplied panel/group names —
  // never a literal "Supers"/"Experts" typed here. Empty on every question but
  // the two catastrophe ones.
  (q.human || []).forEach((hm) => {
    const last = hs.filter((h) => hm.ps[h] != null).slice(-1)[0];
    if (last != null) ends.push({ label: hm.panel + " " + groupShort(hm.group), color: hm.color, ye: y(hm.ps[last]!), v: hm.ps[last]!, human: true });
  });
  ends.sort((a, b) => a.ye - b.ye);
  for (let i = 1; i < ends.length; i++) if (ends[i]!.ye - ends[i - 1]!.ye < 13) ends[i]!.ye = ends[i - 1]!.ye + 13;

  const tooltipRows = (h: string): TooltipRow[] => {
    const rows: TooltipRow[] = q.series.filter((s) => s.ps[h] != null).map((s) => ({ label: s.label, color: s.color, v: s.ps[h] }));
    if (q.median[h] != null) rows.push({ label: "Ensemble forecast", color: "var(--ink)", v: q.median[h], bold: true });
    const ci = (q.ci || {})[h];
    if (ci) rows.push({ label: "95% CI", color: "var(--ink-faint)", text: fmtV(ci[0]) + "–" + fmtV(ci[1]), ci: true });
    (q.human || []).forEach((hm) => {
      if (hm.ps[h] != null) rows.push({ label: hm.panel + " " + groupShort(hm.group), color: hm.color, v: hm.ps[h], human: true });
    });
    return rows;
  };
  const rows = hv != null ? tooltipRows(hv) : [];

  return (
    <div ref={box} style={{ position: "relative", minWidth: 0 }}>
      <svg viewBox={`0 0 ${W} ${H}`} style={{ width: "100%", height: "auto", display: "block" }} onMouseLeave={() => setHv(null)}>
        {ticks.map((t, i) => (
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
        {hs.map((h) => (
          <g key={h}>
            <line x1={x(h)} x2={x(h)} y1={pad.t} y2={H - pad.b} stroke="var(--line-soft)" />
            {/* "within 6 months (by 2027-02-27)" splits at the parenthesis:
                the horizon on one line, its resolution date beneath, so six
                horizons fit without the labels running into each other. */}
            {(() => {
              const full = (q.horizonLabels || {})[h] || horizonLabel(h);
              const m = full.match(/^(.*?)\s*\((.*)\)\s*$/);
              const head = m ? m[1]! : full;
              // Stack calendar years on phones so the end-of-year wording
              // fits the same tick width as the old four-digit year.
              if (narrow && /^\d{4}$/.test(h))
                return (
                  <text x={x(h)} textAnchor="middle" fontSize="10.5" fill="var(--ink-soft)" fontWeight="600">
                    <tspan x={x(h)} y={H - 22}>
                      end of
                    </tspan>
                    <tspan x={x(h)} y={H - 9}>
                      {h}
                    </tspan>
                  </text>
                );
              if (narrow)
                return (
                  <text x={x(h)} y={H - 14} textAnchor="middle" fontSize="10.5" fill="var(--ink-soft)" fontWeight="600">
                    {shortHorizon(head)}
                  </text>
                );
              // Six horizons in a column that also carries the right-margin
              // labels: under ~118px a slot, "within 6 months" and "within
              // 12 months" ran into each other (2026-08-31), so the top
              // line takes the short form and the date line stays.
              const top = minGap < 118 ? shortHorizon(head) : head;
              return m ? (
                <>
                  <text x={x(h)} y={H - 22} textAnchor="middle" fontSize="11.5" fill="var(--ink-soft)" fontWeight="600">
                    {top}
                  </text>
                  <text x={x(h)} y={H - 9} textAnchor="middle" fontSize="10" fill="var(--ink-faint)" className="mono">
                    {m[2]}
                  </text>
                </>
              ) : (
                <text x={x(h)} y={H - 14} textAnchor="middle" fontSize="11.5" fill="var(--ink-soft)" fontWeight="600">
                  {top}
                </text>
              );
            })()}
          </g>
        ))}
        {/* 95% CI of the median, one grey bar per horizon, drawn first so
            every mark sits on top of it. Absent (no bar) on a day with a
            single draw per model — the blob carries no interval then. */}
        {hs
          .filter((h) => (q.ci || {})[h])
          .map((h) => {
            const ci = q.ci[h]!;
            return <rect key={"ci" + h} x={x(h) - 9} width={18} y={y(ci[1]!)} height={Math.max(1.5, y(ci[0]!) - y(ci[1]!))} rx="2" fill="var(--ink-faint)" opacity="0.22" />;
          })}
        {q.series.map((s) => (
          <g key={s.label}>
            {hs
              .filter((h) => s.ps[h] != null)
              .map((h) => (
                <circle key={h} cx={x(h)} cy={y(s.ps[h]!)} r="4.5" fill={s.color} stroke="var(--panel)" strokeWidth="1.5" />
              ))}
          </g>
        ))}
        {Object.keys(q.median).length > 0 && (
          <g>
            <path d={path(q.median)} fill="none" stroke="var(--ink)" strokeWidth="3" strokeLinejoin="round" strokeLinecap="round" />
            {hs
              .filter((h) => q.median[h] != null)
              .map((h) => (
                <circle key={h} cx={x(h)} cy={y(q.median[h]!)} r="4.5" fill="var(--ink)" stroke="var(--panel)" strokeWidth="1.5" />
              ))}
          </g>
        )}
        {(q.human || []).map((hm) => (
          <g key={hm.panel + hm.group}>
            {hs
              .filter((h) => hm.ps[h] != null)
              .map((h) => (
                <path key={h} d={diamondPath(x(h), y(hm.ps[h]!), 4.5)} fill="var(--panel)" stroke={hm.color} strokeWidth="1.8" />
              ))}
          </g>
        ))}
        {!narrow &&
          ends.map((e) => (
            <text key={e.label} x={W - pad.r + 10} y={e.ye + 4} fontSize="10.5" fill={e.color} className="mono" fontWeight={e.bold ? 700 : 400} fontStyle={e.human ? "italic" : "normal"}>
              {e.human ? "◇ " : ""}
              {e.label} {fmtV(e.v)}
            </text>
          ))}
        {hv != null && <line x1={x(hv)} x2={x(hv)} y1={pad.t} y2={H - pad.b} stroke="var(--ink-faint)" strokeDasharray="3 3" opacity="0.6" />}
        {!narrow && !uniform && (
          <text x={W - 6} y={H - 9} textAnchor="end" fontSize="9.5" fill="var(--ink-faint)" className="mono">
            <title>Horizons are spaced by the log of the time to resolution from the run date</title>log time →
          </text>
        )}
        {hs.map((h, i) => (
          <rect key={"hit" + h} x={hitL(i)} y={pad.t} width={Math.max(1, hitR(i) - hitL(i))} height={H - pad.t - pad.b} fill="transparent" onMouseEnter={() => setHv(h)} />
        ))}
      </svg>
      {hv != null && (
        <PointTooltip box={box} x={x(hv)} y={y(q.median[hv] != null ? q.median[hv] : (rows[0]?.v ?? NaN))}>
          <div style={{ fontSize: 11, color: "var(--ink-faint)", marginBottom: 5 }}>
            by end of {hv}
            {loss ? " · deaths" : ""}
          </div>
          {rows.map((r) => (
            <div key={r.label} style={{ display: "flex", justifyContent: "space-between", gap: 14, fontSize: 12, fontWeight: r.bold ? 600 : 400 }}>
              <span style={{ display: "flex", alignItems: "center", gap: 6 }}>
                <span
                  style={{
                    width: 9,
                    height: 9,
                    borderRadius: 2,
                    transform: r.human ? "rotate(45deg)" : "none",
                    background: r.human ? "var(--panel)" : r.color,
                    border: r.human ? "1.5px solid " + r.color : "none",
                    opacity: r.ci ? 0.35 : 1,
                  }}
                ></span>
                {r.label}
              </span>
              <span className="mono" style={{ fontWeight: 500 }}>
                {r.text != null ? r.text : (r.censored === "upper" ? "<" : r.censored === "lower" ? ">" : "") + fmtV(r.v)}
              </span>
            </div>
          ))}
        </PointTooltip>
      )}
    </div>
  );
}

export function LiveGraph1() {
  const { G1 } = useData();
  if (!G1 || !G1.latest) return <ForecastUnavailable title="Forecasts by horizon" />;
  return <LiveGraph1Current g1={G1} />;
}

type Category = { key: string; label: string; color: string; group?: string };

function LiveGraph1Current({ g1 }: { g1: airo.Graph1 }) {
  const G1 = g1;
  // ?g1=<question id> opens the rail on that row (a shareable view; the
  // Conditional-on tab's ?q= does the same).
  const [qi, setQi] = useState(() => {
    const want = new URLSearchParams(window.location.search).get("g1");
    return Math.max(
      0,
      G1.questions.findIndex((x) => x.id === want),
    );
  });
  const [scale, setScale] = useState<AxisScale>("linear");
  const q = G1.questions[qi]!;
  // Rail groups come from the blob; fall back to deriving them so a stale
  // GRAPH1 (injected before categories existed) still renders.
  const cats: Category[] = G1.categories || [
    { key: "broad", label: "Total catastrophic risk", color: "#24292f" },
    { key: "AI", label: "AI-enabled risk", color: "#8250df" },
    { key: "Biorisk", label: "Biorisk", color: "#1b7c83" },
    { key: "Nuclear", label: "Nuclear", color: "#1a7f37" },
  ];
  const byCat = cats.map((c) => ({ ...c, qs: G1.questions.filter((x) => x.category === c.key) })).filter((c) => c.qs.length);
  // `latest` is null when nothing has been forecast yet — a fresh checkout, or
  // the window between retiring one question set and running the next. The
  // panel must say so rather than throw: an unguarded .slice() here blanked the
  // ENTIRE page, because one component throwing during render unmounts the
  // whole React tree and the rail, both graphs and every panel below go with it.
  const latest = (G1.latest || "").slice(0, 10);
  const hasRuns = G1.runs.length > 0;
  const first = G1.questions[0];
  return (
    <Panel style={{ padding: 24, marginBottom: 24 }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-end", flexWrap: "wrap", gap: 12 }}>
        <div>
          {/* The catastrophe definition rides IN the title (2026-08-19)
              so every screenshot carries it. It is the general catastrophe
              question's own severity string — the threshold comes from the
              QUESTION, never typed here; a hand-typed copy of it was off by
              80x for months. */}
          <h2 style={{ fontSize: 22, marginTop: 0 }}>
            Catastrophic outcome forecasts
            {first && first.severity && <span style={{ fontWeight: 400, color: "var(--ink-soft)" }}> ({first.severity})</span>}
          </h2>
        </div>
        <div style={{ fontSize: 12, color: "var(--ink-faint)", textAlign: "right" }}>
          {hasRuns ? (
            <>
              {G1.runs.length} run{G1.runs.length > 1 ? "s" : ""} · latest {latest} · search and news enabled
            </>
          ) : (
            <>no forecasts yet · questions loaded, awaiting the first run</>
          )}
        </div>
      </div>

      <div className="rail-grid" style={{ marginTop: 16 }}>
        {/* The rail is the shared QuestionRail: one row per question,
            sectioned by the rail module's groups, the category's colour dot
            on each. A multi-question category (none today; the rungs were
            folded into one loss row per cause) would list its rows under the
            category name. */}
        <QuestionRail
          title="Risk category"
          value={q.id}
          onChange={(id) =>
            setQi(
              Math.max(
                0,
                G1.questions.findIndex((x) => x.id === id),
              ),
            )
          }
          items={byCat.flatMap((c) => c.qs.map((sq) => ({ key: sq.id, color: c.color, group: c.group, label: c.qs.length === 1 ? c.label : c.label + " · " + (sq.railLabel || sq.short) })))}
        />

        <div style={{ minWidth: 0 }}>
          <div style={{ display: "flex", gap: 16, flexWrap: "wrap", marginBottom: 4, alignItems: "center" }}>
            {G1.models.map((m) => (
              <LegendDot key={m.label} color={m.color} label={m.label} />
            ))}
            <LegendDot color="var(--ink)" label="Ensemble forecast" />
            {Object.keys(q.ci || {}).length > 0 && (
              <span style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12.5, color: "var(--ink-soft)" }}>
                <span style={{ width: 10, height: 14, borderRadius: 2, background: "var(--ink-faint)", opacity: 0.35, display: "inline-block" }}></span>
                95% CI
              </span>
            )}
            {/* Human panels, only for the selected question, from its own data.
                Hollow diamond marks them as a dated reference layer. */}
            {(q.human || []).map((hm) => (
              <span key={hm.panel + hm.group} style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 12.5, color: "var(--ink-soft)" }}>
                <svg width="12" height="12" style={{ display: "block", overflow: "visible" }}>
                  <path d={diamondPath(6, 6, 4)} fill="var(--panel)" stroke={hm.color} strokeWidth="1.5" />
                </svg>
                {hm.panel} {groupShort(hm.group)}
              </span>
            ))}
            {q.valueKind !== "loss" && <ScaleToggle value={scale} onChange={setScale} style={{ marginLeft: "auto" }} />}
          </div>
          <HorizonChart g1={G1} q={q} scale={scale} />
          {q.valueKind === "loss" && <ExpectedLossNote />}
          {/* The question, in full, BELOW the chart. It sat above until
              2026-08-18; question text runs one to six lines depending on the
              rung, so every rail click shifted the chart down the page and the
              eye lost the curve it was comparing. Anchoring the chart to a
              fixed top edge and letting the prose reflow underneath keeps the
              plot area still. A probability is not interpretable without the
              wording it answers — nor without the rules it resolves under:
              the measurement window, the but-for standard, what counts as
              excess mortality. The block itself is QuestionBox (atoms.tsx),
              shared with the Timeline. */}
          <QuestionBox q={q} />
          {q.declined.length > 0 && (
            <div
              style={{ marginTop: 10, fontSize: 12.5, color: "var(--warn-ink)", background: "var(--warn-bg)", border: "1px solid var(--warn-line)", borderRadius: 8, padding: "7px 11px", display: "inline-block" }}
            >
              ⚠ {q.declined.join(", ")} declined this question (returned no forecast) — excluded from the median.
            </div>
          )}
          <div style={{ display: "flex", gap: 22, marginTop: 12, paddingTop: 14, borderTop: "1px solid var(--line-soft)", flexWrap: "wrap" }}>
            {q.horizons.map((h) => {
              const median = q.median[h];
              return median != null && <Stat key={h} label={"Ensemble forecast · " + horizonLabel(h)} value={q.valueKind === "loss" ? cFmtLoss(median) : (median >= 1 ? median.toFixed(1) : median.toFixed(2)) + "%"} color="var(--ink)" />;
            })}
          </div>
        </div>
      </div>
    </Panel>
  );
}
