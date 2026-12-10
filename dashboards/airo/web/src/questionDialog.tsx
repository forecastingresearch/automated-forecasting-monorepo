// What the question dialog shows. A timeline question (a TIMELINE id): each
// model's forecast under each prompt, the question's definition and the
// models' rationales. A severity ladder ("ladder-deaths", "ladder-damages"):
// each model's forecast at every rung, the ladder's definitions and rationales.
import type { DialogContent, DialogView } from "@fri/dashboard-ui";
import type { airo } from "@fri/dashboard-ui/schemas";
import { formatDate } from "@fri/dashboard-ui/shell";
import { CountingWindow, ExpectedLossNote } from "./atoms.tsx";
import type { AiroData } from "./data.ts";
import { Criteria } from "./Faq.tsx";
import { horizonLabel } from "./format.ts";
import { DEFAULT_HORIZON } from "./site.ts";
import { g2Pct, ladderId, ladderWhen } from "./Graph2.tsx";
import { ForecastRationales, LadderRationales } from "./Rationales.tsx";
import { TimelineSpark, tlTitle } from "./Timeline.tsx";
import { tlFmtFor, tlForecastMatrix, tlPublicQuestion } from "./timeline.ts";

type Question = airo.Timeline["questions"][number];

/** The horizon the dialog shows: the page's, else the one a view opens on, else the longest. The Overview falls back the same way. */
const horizonOf = (wanted: string, horizons: readonly string[]) => (horizons.includes(wanted) ? wanted : horizons.includes(DEFAULT_HORIZON) ? DEFAULT_HORIZON : horizons.at(-1));
type Snapshot = airo.Timeline["snapshots"][number];

/** One run of one question: a row for the ensemble and for each model, a column for each prompt. */
function RunTable({ q, horizon, index, snapshots }: { q: Question; horizon: string; index: number; snapshots: Snapshot[] }) {
  const fmtV = tlFmtFor(q);
  const prompts = tlForecastMatrix(q, horizon, index, snapshots).rows;
  // A run with one prompt has one column: that prompt's.
  const pooled = prompts.length !== 1;
  const models = q.series.filter((s) => s.ps[horizon]?.[index] != null);
  return (
    <div className="table-wrap">
      <table className="table">
        <thead>
          <tr>
            <th>Forecaster</th>
            {pooled && <th className="n">{prompts.length ? "All prompts" : "Forecast"}</th>}
            {prompts.map((p) => (
              <th key={p.id} className="n">
                {p.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          <tr style={{ fontWeight: 600 }}>
            <td>Ensemble forecast</td>
            {pooled && <td className="n">{fmtV(q.median[horizon]?.[index])}</td>}
            {prompts.map((p) => (
              <td key={p.id} className="n">
                {fmtV(p.median)}
              </td>
            ))}
          </tr>
          {models.map((s) => (
            <tr key={s.label}>
              <td>{s.label}</td>
              {pooled && <td className="n">{fmtV(s.ps[horizon]?.[index])}</td>}
              {prompts.map((p) => (
                <td key={p.id} className="n">
                  {fmtV(p.answers[s.label])}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function timelineDialog(data: AiroData, TL: airo.Timeline, stored: Question, wanted: string): DialogContent | null {
  const q = tlPublicQuestion(stored);
  const horizon = horizonOf(wanted, q.horizons);
  if (!horizon) return null;
  const snapshots = TL.snapshots;
  const loss = q.value_kind === "loss";
  const fmtV = tlFmtFor(q);
  const median = q.median[horizon] || [];
  // The runs that asked this question, newest first.
  const runs = snapshots.flatMap((_, i) => (median[i] != null ? [i] : [])).reverse();
  const latest = runs[0];
  const title = tlTitle(TL, q);

  const views: DialogView[] = [
    {
      name: "Forecasts",
      render() {
        if (latest == null) return <p>Awaiting the first forecast for this question.</p>;
        return (
          <>
            <RunTable q={q} horizon={horizon} index={latest} snapshots={snapshots} />
            <p className="meta">Last updated {formatDate(snapshots[latest]!.date)}</p>
            {runs.slice(1).map((i) => (
              <details key={i}>
                <summary>{formatDate(snapshots[i]!.date)}</summary>
                <RunTable q={q} horizon={horizon} index={i} snapshots={snapshots} />
              </details>
            ))}
          </>
        );
      },
    },
    {
      name: "Definition",
      render: () => (
        <>
          <h3>Question</h3>
          {/* The text names a chart by the number it had on an earlier page. */}
          <p>{q.text.replace(" (Graph 2)", "")}</p>
          {(q.criteria || Object.values(q.details || {}).some(Boolean)) && (
            <>
              <h3>Resolution criteria</h3>
              <p style={{ whiteSpace: "pre-wrap" }}>{[q.criteria, ...Object.values(q.details || {})].filter(Boolean).join("\n")}</p>
            </>
          )}
          {loss && (
            <>
              <ExpectedLossNote />
              <CountingWindow info={TL.instrumentInfo} horizon={horizon} />
              <p className="meta" style={{ marginTop: 8 }}>
                Each run starts its incident window on its own date. A fixed-year forecast therefore covers a changing interval. A change between runs is not only a change of belief about the same
                event.
              </p>
            </>
          )}
        </>
      ),
    },
  ];
  if (!loss && latest != null && Object.keys(data.RATIONALES.questions[q.id] || {}).length) {
    views.push({
      name: "Rationales",
      render: () => (
        <ForecastRationales
          bare
          qid={q.id}
          context={q.short || title}
          date={snapshots[latest]!.date}
          forecasts={q.horizons.map((h) => ({ key: h, values: Object.fromEntries(q.series.map((s) => [s.label, (s.ps[h] || [])[latest]])) }))}
        />
      ),
    });
  }
  return {
    label: TL.categories.find((c) => c.key === q.category)?.group ?? "Question",
    title,
    when: horizonLabel(horizon),
    value: latest == null ? undefined : fmtV(median[latest]),
    meta: latest == null ? undefined : `Ensemble forecast · ${loss ? "expected deaths, a lower bound · " : ""}last updated ${formatDate(snapshots[latest]!.date)}`,
    chart: latest == null ? undefined : <TimelineSpark q={q} title={title} horizon={horizon} snapshots={snapshots} width={760} height={150} />,
    views,
  };
}

/** The ladder's definitions, read from the question set in the blobs. */
function LadderDefinition({ data, horizon, deaths }: { data: AiroData; horizon: string; deaths: boolean }) {
  const G2 = data.G2_RAW;
  const container = (G2?.causeDefs || []).find((c) => c.container);
  const windows = G2?.instrumentInfo?.countingWindows?.[horizon] || [];
  return (
    <>
      <h3>Question</h3>
      <p>
        What is the probability that one or more [incident: AI-related incident / AI-related human-caused epidemic / AI-related cyber incident / misaligned AI incident] cumulatively causes
        [severity: the death of more than X million people (or equivalent morbidity) — or, as a separate question, $Y in economic damages] by [date: each of the following resolution years]?
      </p>
      <p style={{ marginTop: 8 }}>
        Severity is asked on two separate ladders, each rung its own question: deaths (or equivalent morbidity), and economic damages. Event types are not exclusive, so an event could fit
        multiple categories. That is why the sub-event types do not necessarily sum to the overall forecast.
      </p>
      <h3>The severity ladder</h3>
      <p>
        Every incident category is asked at each rung, as two questions: one resolving on the deaths (or equivalent morbidity), one on the economic damages. The extinction rung has no dollar
        leg.
      </p>
      <ul style={{ margin: "6px 0 4px", paddingLeft: 20 }}>
        {(G2?.rungs || []).map((r) => (
          <li key={r.rung}>{r.label}</li>
        ))}
      </ul>
      {G2?.ladder && <Criteria title="Resolution criteria for the ladder" criteria={G2.ladder.criteria} details={G2.ladder.details} />}
      {deaths && <ExpectedLossNote />}
      <h3>Time windows and reference markers</h3>
      <p>
        The selected horizon is an incident-onset deadline. Harm is counted over the three years after onset, so it can extend beyond that deadline. Dollar thresholds use 2026 USD. Historical
        and reference markers appear on the ladder they have a figure for — tolls on the deaths ladder, NotPetya and COVID-19’s output loss on the damages ladder; they are context for the
        thresholds, not forecasts.
      </p>
      {windows.map((w, i) => (
        <p key={i} style={{ marginTop: 8 }}>
          Eligible incident onset: {formatDate(w.start)} through {formatDate(w.end)}, inclusive ({w.timezone}). The start advances with each run, including for fixed-year deadlines.
        </p>
      ))}
      <h3>Risk categories</h3>
      {/* The incident types and the question set's own definition of each. */}
      <ul style={{ margin: 0, paddingLeft: 20 }}>
        {(G2?.causeDefs || []).map((c) => (
          <li key={c.key}>
            <strong style={{ color: c.color }}>{c.label}</strong>
            {c.container && <span style={{ color: "var(--ink-soft)" }}> (contains the other three)</span>}
            {c.definition ? " — " + c.definition : ""}
          </li>
        ))}
      </ul>
      {container && <p style={{ marginTop: 8 }}>The categories overlap, and “{container.label}” contains the rest, so their probabilities cannot be added.</p>}
    </>
  );
}

function ladderDialog(data: AiroData, G2: airo.Graph2, legKey: string, wanted: string, go: (id: string) => void): DialogContent | null {
  const legs = G2.legs;
  const index = legs.findIndex((leg) => leg.key === legKey);
  const leg = legs[index];
  const horizon = horizonOf(
    wanted,
    G2.horizons.filter((h) => G2.byHorizon[h]),
  );
  if (!leg || !horizon) return null;
  const side = (G2.byHorizon[horizon]!.legs as Record<string, airo.Graph2["byHorizon"][string]["legs"]["deaths"] | undefined>)[leg.key];
  const causes = side?.causes || [];
  const name = (other: (typeof legs)[number]) => (other.unit === "usd" ? "Risk by severity: economic damages" : "Risk by severity: deaths");
  const step = (other: (typeof legs)[number] | undefined) => other && { label: name(other), go: () => go(ladderId(other.key)) };
  const run = G2.instrumentInfo.runDate;

  const views: DialogView[] = [
    {
      name: "Forecasts",
      render: () => (
        <>
          {causes.map((c) => (
            <div key={c.key}>
              <h3>{c.label}</h3>
              <div className="table-wrap">
                <table className="table">
                  <thead>
                    <tr>
                      <th>Threshold</th>
                      <th className="n">Ensemble forecast</th>
                      {G2.models.map((m) => (
                        <th key={m.label} className="n">
                          {m.label}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {c.rungs.map((r) => (
                      <tr key={r.rung}>
                        <td>{r.label}</td>
                        <td className="n" style={{ fontWeight: 600 }}>
                          {g2Pct(r.median)}
                        </td>
                        {G2.models.map((m) => (
                          <td key={m.label} className="n">
                            {r.per_model[m.label] == null ? "—" : g2Pct(r.per_model[m.label]!)}
                          </td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          ))}
          {run && <p className="meta">Last updated {formatDate(run)}</p>}
        </>
      ),
    },
    { name: "Definition", render: () => <LadderDefinition data={data} horizon={horizon} deaths={leg.unit !== "usd"} /> },
  ];
  if (causes.some((c) => c.rungs.some((r) => Object.keys(data.RATIONALES.questions[r.qid] || {}).length))) {
    views.push({ name: "Rationales", render: () => <LadderRationales bare causes={causes} date={run} /> });
  }
  return {
    label: "Severity ladder",
    title: name(leg),
    when: ladderWhen(G2, horizon),
    views,
    steps: { previous: step(legs[index - 1]) || undefined, next: step(legs[index + 1]) || undefined, position: `${index + 1} of ${legs.length}` },
  };
}

/** The dialog for one question id at the page's horizon, or null for an id the data does not hold. */
export function questionDialog(data: AiroData, id: string, horizon: string, go: (id: string) => void): DialogContent | null {
  const stored = data.TL?.questions.find((q) => q.id === id);
  if (data.TL && stored) return timelineDialog(data, data.TL, stored, horizon);
  const leg = data.G2?.legs.find((x) => ladderId(x.key) === id);
  return data.G2 && leg ? ladderDialog(data, data.G2, leg.key, horizon, go) : null;
}
