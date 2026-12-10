// The Capability view: the frontier ECI and the forecast conditional on it.
// Two cards (2026-08-28): the ECI history plus the models' own forecast of
// it (p25 / p50 / p75), and the questions conditional on progress, drawn by
// the SAME component as the Policy-levers chart with the model's percentile
// worlds as the rows. The blob is redlines/views/capability.py; each variant
// (six months out; the end-of-2030 set is off the page for now) carries the
// same fields the policy blob does, so CondDeltaChart, CondDeltaTable and
// CondLegend (Conditional.tsx) render it unchanged through their `ctx`.
import { Legend, PointTooltip, safeUrl, useContainerWidth } from "@fri/dashboard-ui";
import type { airo } from "@fri/dashboard-ui/schemas";
import { ChartCard, formatDate, Note, param, QuestionList, Segmented, setParam } from "@fri/dashboard-ui/shell";
import { type ReactNode, useRef, useState } from "react";
import { CountingWindow, Waiting } from "./atoms.tsx";
import { CondDeltaChart, CondDeltaTable, CondLegend, condAxisValues } from "./Conditional.tsx";
import { useData } from "./data.ts";
import { horizonLabel, thinTicks } from "./format.ts";
import { DEFAULT_HORIZON } from "./site.ts";

type Variant = airo.Capability["variants"][number];
type Eci = airo.Capability["eci"];
type Percentile = 10 | 25 | 50 | 75 | 90;
type PercentileKey = `p${Percentile}`;
type ForecastRow = { label: string } & { [K in PercentileKey]?: number | null };

const capDate = (s: string) => new Date(s + (s.length === 10 ? "T00:00:00Z" : ""));

/** A link when the blob's address is one the page will follow, else its text alone. */
function DataLink({ href, children }: { href: unknown; children: ReactNode }) {
  const url = safeUrl(href);
  return url ? <a href={url}>{children}</a> : <>{children}</>;
}

/** What the chart's tooltip shows: a history point's lines, or a forecast's table. */
interface Tip {
  x: number;
  y: number;
  title: string;
  /** A history point: the model whose dot grows while hovered. */
  model?: string;
  lines?: string[];
  made?: string;
  target?: string;
  rows?: ForecastRow[];
  n?: number | null;
}
type ForecastTip = Tip & { rows: ForecastRow[] };

/** The ensemble's row in a forecast table; it is drawn bold. */
const ENSEMBLE = "Ensemble forecast";

/** ECI forecasts as a table: a row per forecaster, a column per percentile asked. */
function EciForecastTable({ rows, label }: { rows: ForecastRow[]; label: string }) {
  const columns = ([10, 25, 50, 75, 90] as const).filter((p) => rows.some((r) => r[`p${p}`] != null));
  return (
    <table className="table" aria-label={label}>
      <thead>
        <tr>
          <th scope="col">Forecaster</th>
          {columns.map((p) => (
            <th key={p} scope="col" className="n">
              P{p}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.map((row) => (
          <tr key={row.label} style={{ fontWeight: row.label === ENSEMBLE ? 600 : 400 }}>
            <td>{row.label}</td>
            {columns.map((p) => {
              const v = row[`p${p}`];
              return (
                <td key={p} className="n">
                  {v == null ? "—" : Number(v).toFixed(1)}
                </td>
              );
            })}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function EciForecastTooltip({ forecast }: { forecast: ForecastTip }) {
  return (
    <>
      <div style={{ marginTop: 5 }}>
        <strong>Forecast made:</strong> {forecast.made}
      </div>
      <div style={{ color: "var(--ink-soft)" }}>Forecast for: {forecast.target}</div>
      <div className="eci-tip" style={{ maxWidth: "calc(100vw - 48px)", overflowX: "auto", marginTop: 9 }}>
        <EciForecastTable rows={forecast.rows} label={forecast.title + " ECI forecasts"} />
      </div>
      {forecast.n != null && <div style={{ marginTop: 5, color: "var(--ink-soft)" }}>{forecast.n} forecasters</div>}
    </>
  );
}

/* ============================ the ECI chart ============================ */
// x is time (2023 -> just past the far target); y is the ECI score. The
// history is a step: the frontier stays where it is until a release beats
// it. The trend is metr_graph's p25-p75 band and p50 line, faint, from the
// anchor on -- the last frontier point, where the projection starts (its
// fitted value there sits on the point), so the cone grows out of the
// history. A forecast is one box plot at its target date -- the ENSEMBLE's
// (the median across models of each percentile): box from p25 to p75, a
// line at the median. One mark, not a whisker per model side by side
// (2026-08-28: stacked whiskers "make it look like they're about different
// times"). The active variant is drawn solid, the other faint, and clicking
// one switches the variant below. Forecast tables and their elicitation
// dates appear in tooltips, keeping numeric labels off the plot.
function EciTrendChart({ eci, variants, active, onPick }: { eci: Eci; variants: Variant[]; active: string; onPick?: (key: string) => void }) {
  const { CAP } = useData();
  const box = useRef<HTMLDivElement>(null);
  const cw = useContainerWidth(box, 900);
  const narrow = cw < 640;
  const W = Math.max(320, cw),
    H = narrow ? 300 : 360;
  const pad = { l: 60, r: narrow ? 14 : 24, t: 18, b: 32 };
  const hist = eci.history || [];
  // A forecast is drawn once it has models, a target date and their ensemble.
  const fc = variants.flatMap((v) =>
    v.forecast && v.forecast.models.length && v.forecast.ensemble && v.targetDate ? [{ v, e: v.forecast.ensemble, targetDate: v.targetDate }] : [],
  );
  const t0 = capDate("2023-01-01").getTime();
  const lastTarget = fc.reduce((m, f) => Math.max(m, capDate(f.targetDate).getTime()), 0);
  // The window ends eight months past the farthest target; the trend is clipped to it.
  const t1 = Math.max(capDate("2027-06-30").getTime(), lastTarget + 240 * 86400e3);
  const curve = ((eci.trend && eci.trend.curve) || []).filter((c) => capDate(c.date).getTime() <= t1);
  // The LEAP superforecasters' forecast of the same quantity (Wave 5: the top
  // US system's ECI at end-2026/2030/2040, p25/p50/p75), at the dates inside
  // the window -- end-2026, two months before the models' date (2026-09-03).
  const lp = CAP && CAP.leap;
  type LeapPanel = { n?: number; p25?: number; p50?: number; p75?: number };
  const lpPts = lp
    ? Object.keys(lp.dates)
        .filter((d) => capDate(d).getTime() <= t1)
        .sort()
        .map((d) => ({ date: d, ...(((lp.dates[d] || {}) as Record<string, LeapPanel | undefined>)[lp.shown || "superforecaster"] || {}) }))
        .flatMap((p) => (p.p50 != null && p.p25 != null && p.p75 != null ? [{ ...p, p25: p.p25, p50: p.p50, p75: p.p75 }] : []))
    : [];
  const ys = [
    ...hist.map((h) => h.score),
    ...curve.flatMap((c) => [c.p25, c.p75]),
    ...fc.flatMap(({ e }) => [e.p25, e.p75, e.p10, e.p90]),
    ...lpPts.flatMap((p) => [p.p25, p.p75]),
  ].filter((v) => v != null);
  const yLo = Math.floor((Math.min(...ys) - 4) / 10) * 10,
    yHi = Math.ceil((Math.max(...ys) + 4) / 10) * 10;
  const x = (t: number | string) => pad.l + (((typeof t === "number" ? t : capDate(t).getTime()) - t0) / (t1 - t0)) * (W - pad.l - pad.r);
  const y = (v: number) => pad.t + (1 - (v - yLo) / (yHi - yLo)) * (H - pad.t - pad.b);
  const years: number[] = [];
  for (let yr = 2023; capDate(yr + "-01-01").getTime() <= t1; yr++) years.push(yr);
  const yTicks: number[] = [];
  for (let v = yLo; v <= yHi; v += yHi - yLo > 120 ? 20 : 10) yTicks.push(v);
  const [hv, setHv] = useState<Tip | null>(null);
  // The step path: hold each score until the next new high.
  const step = hist
    .map((h, i) => {
      const xa = x(h.date),
        ya = y(h.score);
      const next = hist[i + 1];
      const xb = next ? x(next.date) : x(Math.max(capDate(h.date).getTime(), capDate(eci.csvDate || h.date).getTime()));
      return (i === 0 ? `M${xa},${ya}` : `L${xa},${ya}`) + `L${xb},${ya}`;
    })
    .join("");
  const band = curve.length
    ? "M" +
      curve.map((c) => `${x(c.date)},${y(c.p75)}`).join("L") +
      "L" +
      [...curve]
        .reverse()
        .map((c) => `${x(c.date)},${y(c.p25)}`)
        .join("L") +
      "Z"
    : "";
  const p50 = curve.length ? "M" + curve.map((c) => `${x(c.date)},${y(c.p50)}`).join("L") : "";
  const runDay = CAP && CAP.generatedAt ? CAP.generatedAt.slice(0, 10) : null;
  const last = curve[curve.length - 1];
  return (
    <div ref={box} style={{ position: "relative", minWidth: 0 }}>
      <svg viewBox={`0 0 ${W} ${H}`} style={{ width: "100%", height: "auto", display: "block" }} onMouseLeave={() => setHv(null)}>
        {yTicks.map((v) => (
          <g key={v}>
            <line x1={pad.l} x2={W - pad.r} y1={y(v)} y2={y(v)} stroke="var(--line-soft)" />
            <text x={pad.l - 8} y={y(v) + 4} textAnchor="end" fontSize="11" fill="var(--ink-faint)" className="mono">
              {v}
            </text>
          </g>
        ))}
        {/* y-axis label (2026-09-02) */}
        <text transform={`translate(12, ${(pad.t + H - pad.b) / 2}) rotate(-90)`} textAnchor="middle" fontSize="11" fill="var(--ink-soft)">
          Epoch Capabilities Index
        </text>
        {thinTicks(years, (yr) => x(yr + "-01-01"), narrow ? 40 : 0).map((yr) => (
          <text key={yr} x={x(yr + "-01-01")} y={H - pad.b + 16} textAnchor="middle" fontSize="11" fill="var(--ink-faint)" className="mono">
            {yr}
          </text>
        ))}
        {runDay && (
          <g>
            <line x1={x(runDay)} x2={x(runDay)} y1={pad.t} y2={H - pad.b} stroke="var(--ink-faint)" strokeDasharray="2 3" opacity="0.6" />
            <text x={x(runDay) + 4} y={pad.t + 10} fontSize="10.5" fill="var(--ink-faint)">
              forecast date
            </text>
          </g>
        )}
        {band && <path d={band} fill="var(--ink-faint)" opacity="0.12" />}
        {p50 && <path d={p50} fill="none" stroke="var(--ink-faint)" strokeWidth="1.5" strokeDasharray="5 4" opacity="0.8" />}
        {last && !narrow && (
          <text x={x(last.date) - 4} y={y(last.p50) - 6} textAnchor="end" fontSize="10.5" fill="var(--ink-faint)">
            ECI trend, median
          </text>
        )}
        <path d={step} fill="none" stroke="var(--ink)" strokeWidth="2" strokeLinejoin="round" />
        {hist.map((h) => (
          <circle
            key={h.date + h.model}
            cx={x(h.date)}
            cy={y(h.score)}
            r={hv && hv.model === h.model ? 5 : 3.5}
            fill="var(--ink)"
            stroke="var(--panel)"
            strokeWidth="1.5"
            onMouseEnter={() => setHv({ x: x(h.date), y: y(h.score), model: h.model, title: h.model, lines: ["ECI " + h.score.toFixed(1) + " · " + formatDate(h.date)] })}
            style={{ cursor: "default" }}
          />
        ))}
        {fc.map(({ v, e, targetDate }) => {
          const on = v.key === active;
          const xc = x(targetDate);
          // The ensemble: with one model, that model's own numbers.
          const bw = narrow ? 12 : 16,
            half = bw / 2;
          const forecastDay = v.instrumentInfo && v.instrumentInfo.runDate;
          const tip: Tip = {
            x: xc,
            y: y(e.p75),
            title: "AIRO ensemble forecast" + (fc.length > 1 ? " · " + v.label : ""),
            made: forecastDay ? formatDate(forecastDay) : "Date unavailable",
            target: formatDate(targetDate),
            rows: [{ label: ENSEMBLE, ...e }, ...v.forecast.models],
          };
          return (
            <g
              key={v.key}
              data-eci-forecast="airo"
              opacity={on ? 1 : 0.4}
              tabIndex={0}
              role="button"
              aria-label={tip.title + ", forecast made " + tip.made}
              onClick={() => {
                setHv(tip);
                onPick && onPick(v.key);
              }}
              onMouseEnter={() => setHv(tip)}
              onFocus={() => setHv(tip)}
              onBlur={() => setHv(null)}
              onKeyDown={(event) => {
                if (event.key === "Enter" || event.key === " ") {
                  event.preventDefault();
                  setHv(tip);
                  onPick && onPick(v.key);
                }
              }}
              style={{ cursor: "pointer" }}
            >
              <rect x={xc - half - 5} y={y(e.p90 ?? e.p75) - 5} width={bw + 10} height={Math.max(12, y(e.p10 ?? e.p25) - y(e.p90 ?? e.p75) + 10)} fill="transparent" />
              {/* Whiskers to the 10th and 90th percentiles (asked since
                  2026-09-02); a day whose rows carry only the quartiles draws
                  the box alone. */}
              {e.p10 != null && e.p90 != null && (
                <g stroke="var(--ink)" strokeOpacity="0.75" strokeWidth="1.5">
                  <line x1={xc} x2={xc} y1={y(e.p90)} y2={y(e.p75)} />
                  <line x1={xc} x2={xc} y1={y(e.p25)} y2={y(e.p10)} />
                  <line x1={xc - half * 0.6} x2={xc + half * 0.6} y1={y(e.p90)} y2={y(e.p90)} />
                  <line x1={xc - half * 0.6} x2={xc + half * 0.6} y1={y(e.p10)} y2={y(e.p10)} />
                </g>
              )}
              <rect x={xc - half} y={y(e.p75)} width={bw} height={Math.max(2, y(e.p25) - y(e.p75))} rx="2" fill="var(--ink)" fillOpacity="0.14" stroke="var(--ink)" strokeOpacity="0.75" strokeWidth="1.5" />
              <line x1={xc - half} x2={xc + half} y1={y(e.p50)} y2={y(e.p50)} stroke="var(--ink)" strokeWidth="2.5" />
            </g>
          );
        })}
        {lpPts.map((p) => {
          const xc = x(p.date);
          const bw = narrow ? 12 : 16,
            half = bw / 2;
          const fielded = (lp?.fielded || []).map(formatDate);
          const tip: Tip = {
            x: xc,
            y: y(p.p75),
            title: "LEAP superforecasters",
            made: fielded.length ? fielded.join(" – ") : "Date unavailable",
            target: formatDate(p.date),
            rows: [{ label: "Superforecasters", ...p }],
            n: p.n,
          };
          return (
            <g
              key={"leap" + p.date}
              data-eci-forecast="leap"
              tabIndex={0}
              role="img"
              aria-label={tip.title + ", forecasts made " + tip.made}
              onMouseEnter={() => setHv(tip)}
              onClick={() => setHv(tip)}
              onFocus={() => setHv(tip)}
              onBlur={() => setHv(null)}
            >
              <rect x={xc - half - 5} y={y(p.p75) - 5} width={bw + 10} height={Math.max(12, y(p.p25) - y(p.p75) + 10)} fill="transparent" />
              <rect x={xc - half} y={y(p.p75)} width={bw} height={Math.max(2, y(p.p25) - y(p.p75))} rx="2" fill="var(--panel)" stroke="var(--ink)" strokeOpacity="0.75" strokeWidth="1.5" strokeDasharray="3 2" />
              <path d={`M${xc},${y(p.p50) - 6}L${xc + 6},${y(p.p50)}L${xc},${y(p.p50) + 6}L${xc - 6},${y(p.p50)}Z`} fill="var(--ink)" />
            </g>
          );
        })}
      </svg>
      {hv && (
        <PointTooltip box={box} x={hv.x} y={hv.y} maxWidth={520}>
          <div style={{ fontWeight: 600 }}>{hv.title}</div>
          {hv.rows ? (
            <EciForecastTooltip forecast={{ ...hv, rows: hv.rows }} />
          ) : (
            (hv.lines || []).map((t) => (
              <div key={t} className="mono" style={{ color: "var(--ink-soft)" }}>
                {t}
              </div>
            ))
          )}
        </PointTooltip>
      )}
    </div>
  );
}

/* ============================ the view ============================ */
// A legend entry's own mark: a box as the chart draws it.
const glyph = { verticalAlign: "-4px", marginRight: "0.4rem" } as const;

// The index and the models' forecast of it, then one question conditional on
// that forecast, beside the question list.
export function CapabilityView({ params }: { params: URLSearchParams }) {
  const { CAP } = useData();
  const variants = ((CAP && CAP.variants) || []).filter((v) => v.questions && v.questions.length);
  const V = variants.find((v) => v.key === CAP?.defaultVariant) || variants[0];
  if (!CAP || !V) {
    return (
      <ChartCard id="eci" title="Frontier capability index" empty={<Waiting />}>
        {null}
      </ChartCard>
    );
  }
  const Q = V.questions;
  const q = Q.find((x) => x.id === params.get("q")) || Q[0]!;
  const hz = param(params, "horizon", q.horizons, q.horizons.includes(V.defaultHorizon) ? V.defaultHorizon : q.horizons[0]!);
  const cell = q.byHorizon[hz]!;
  const loss = q.valueKind === "loss";
  const eci = CAP.eci;
  const run = V.instrumentInfo?.runDate;
  const ensemble = V.forecast?.ensemble;
  const trendStatus: Partial<Eci["trend"]["freshness"]> = eci.trend.freshness || {};
  const trendAge = (Date.now() - Date.parse((trendStatus.snapshotDate || eci.trend.dataDate) + "T00:00:00Z")) / 86400000;
  const trendStale = !Number.isFinite(trendAge) || trendAge > (trendStatus.maxAgeDays || 7) || (trendStatus.problems || []).length > 0;

  return (
    <div className="with-list">
      <QuestionList
        items={Q.map((x) => ({ id: x.id, label: x.railLabel || x.short, group: x.group, color: x.color }))}
        value={q.id}
        onChange={(id) => setParam("q", id === Q[0]!.id ? null : id)}
      />
      <div className="stack">
        <ChartCard
          id="eci"
          title="Frontier capability index"
          when={V.targetDate ? formatDate(V.targetDate) : undefined}
          definition={
            <>
              Highest{" "}
              <a href="https://epoch.ai/benchmarks/eci" target="_blank" rel="noopener">
                Epoch Capabilities Index
              </a>{" "}
              score of any released model from a US developer{run ? ` · ensemble forecast last updated ${formatDate(run)}` : ""}
            </>
          }
          legend={
            <Legend
              items={[
                { marker: "line", color: "var(--ink)", label: `Frontier index to date (Epoch${eci.csvDate ? ", " + formatDate(eci.csvDate) : ""})` },
                ...(ensemble
                  ? [
                      {
                        marker: "none" as const,
                        label: (
                          <>
                            <svg width="14" height="18" viewBox="0 0 14 18" style={glyph}>
                              <rect x="1.5" y="2" width="11" height="14" rx="2" fill="var(--ink)" fillOpacity="0.14" stroke="var(--ink)" strokeOpacity="0.75" strokeWidth="1.5" />
                              <line x1="1.5" x2="12.5" y1="9" y2="9" stroke="var(--ink)" strokeWidth="2.5" />
                            </svg>
                            Ensemble forecast · P25 to P75{ensemble.p10 != null && ensemble.p90 != null ? " · whiskers P10 to P90" : ""}
                          </>
                        ),
                      },
                    ]
                  : []),
                ...(CAP.leap
                  ? [
                      {
                        marker: "none" as const,
                        label: (
                          <>
                            <svg width="14" height="18" viewBox="0 0 14 18" style={glyph}>
                              <rect x="1.5" y="2" width="11" height="14" rx="2" fill="var(--panel)" stroke="var(--ink)" strokeOpacity="0.75" strokeWidth="1.5" strokeDasharray="3 2" />
                              <path d="M7,5L11,9L7,13L3,9Z" fill="var(--ink)" />
                            </svg>
                            LEAP superforecasters (<DataLink href={CAP.leap.url}>Wave 5</DataLink>)
                          </>
                        ),
                      },
                    ]
                  : []),
                {
                  marker: "band",
                  color: "color-mix(in srgb, var(--ink-faint) 25%, transparent)",
                  label: (
                    <>
                      ECI trend (<DataLink href={eci.trend.url}>Peter Wildeford</DataLink>, {formatDate(eci.trend.dataDate)})
                      {trendStale && <strong title={(trendStatus.problems || []).join("; ") || "Projection data is more than seven days old"}> · stale, awaiting refresh</strong>}
                    </>
                  ),
                },
              ]}
            />
          }
          table={ensemble && <EciForecastTable rows={[{ label: ENSEMBLE, ...ensemble }, ...V.forecast.models]} label="ECI forecasts" />}
        >
          <EciTrendChart eci={eci} variants={variants} active={V.key} />
        </ChartCard>

        <ChartCard
          id="capability-question"
          title={q.railLabel || q.short}
          when={horizonLabel(hz)}
          definition={
            (loss ? "Expected deaths, a lower bound, at" : "Risk at") +
            " each model's own index percentiles · multiple of its unconditional forecast" +
            (run ? ` · last updated ${formatDate(run)}` : "")
          }
          legend={<CondLegend models={V.models} cell={cell} method={V.method?.ensemble} />}
          controls={
            <Segmented label="Horizon" small options={q.horizons.map((h) => ({ id: h, label: horizonLabel(h) }))} value={hz} onChange={(h) => setParam("horizon", h === DEFAULT_HORIZON ? null : h)} />
          }
          table={<CondDeltaTable cell={cell} ctx={V} />}
          after={
            <>
              {cell.note && <Note>{cell.note}.</Note>}
              {loss && <CountingWindow info={V.instrumentInfo} horizon={hz} />}
            </>
          }
        >
          <CondDeltaChart
            cell={cell}
            ctx={V}
            axisValues={
              loss ? Q.filter((x) => x.valueKind === "loss").flatMap((x) => x.horizons.flatMap((h) => condAxisValues(x.byHorizon[h]!))) : q.horizons.flatMap((h) => condAxisValues(q.byHorizon[h]!))
            }
          />
        </ChartCard>
      </div>
    </div>
  );
}
