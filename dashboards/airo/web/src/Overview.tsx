// The Overview view: the horizon, the featured forecast, then one question's
// timeline beside the question list, the severity ladders and the table of
// the longest-horizon forecasts.
import type { airo } from "@fri/dashboard-ui/schemas";
import { changeSince, Featured, formatDate, PageLink, param, type QuestionItem, QuestionList, Segmented, setParam } from "@fri/dashboard-ui/shell";
import { useMemo } from "react";
import type { OpenQuestion } from "./atoms.tsx";
import { useData } from "./data.ts";
import { horizonLabel } from "./format.ts";
import { SeverityCards } from "./Graph2.tsx";
import { DEFAULT_HORIZON, DEFAULT_QUESTION, FEATURED } from "./site.ts";
import { TimelineCard, TimelineSpark, tlTitle } from "./Timeline.tsx";
import { tlFmt, tlPoints, tlPublicQuestion, tlReading } from "./timeline.ts";

/** The question list: the data's questions under their category's label, colour and group, the default question first. */
export function questionItems(TL: airo.Timeline): QuestionItem[] {
  const items = TL.questions.map((q) => {
    const category = TL.categories.find((c) => c.key === q.category);
    return { id: q.id, label: category?.label ?? q.short, group: category?.group, color: category?.color };
  });
  return [...items.filter((item) => item.id === DEFAULT_QUESTION), ...items.filter((item) => item.id !== DEFAULT_QUESTION)];
}

export function Overview({ params, open }: { params: URLSearchParams; open: OpenQuestion }) {
  const { TL, G2 } = useData();
  const items = TL ? questionItems(TL) : [];
  const qid = param(
    params,
    "q",
    items.map((item) => item.id),
    items[0]?.id ?? DEFAULT_QUESTION,
  );
  const horizons = TL?.questions.find((q) => q.horizons.length)?.horizons ?? G2?.horizons ?? [];
  const horizon = param(params, "horizon", horizons, horizons.includes(DEFAULT_HORIZON) ? DEFAULT_HORIZON : (horizons.at(-1) ?? DEFAULT_HORIZON));
  const scale = param(params, "scale", ["linear", "log"] as const, "linear");
  return (
    <>
      {horizons.length > 0 && (
        <div className="page-controls">
          <Segmented
            label="Horizon"
            options={horizons.map((h) => ({ id: h, label: horizonLabel(h) }))}
            value={horizon}
            onChange={(h) => setParam("horizon", h === DEFAULT_HORIZON ? null : h)}
          />
        </div>
      )}
      <FeaturedForecast horizon={horizon} open={open} />
      <div className="with-list">
        <QuestionList items={items} value={qid} onChange={(id) => setParam("q", id === items[0]?.id ? null : id)} />
        <div className="stack">
          <TimelineCard key={qid} qid={qid} horizon={horizon} scale={scale} open={open} />
          <SeverityCards horizon={horizon} open={open} />
          <AllForecasts />
        </div>
      </div>
    </>
  );
}

/** The featured question (site.ts) at the selected horizon: its latest run and its last six runs, with the change across them. */
function FeaturedForecast({ horizon, open }: { horizon: string; open: OpenQuestion }) {
  const { TL } = useData();
  const stored = TL?.questions.find((x) => x.id === FEATURED);
  const q = useMemo(() => stored && tlPublicQuestion(stored), [stored]);
  const reading = TL && q && tlReading(q, horizon, TL.snapshots);
  if (!TL || !q || !reading) return null;
  const latest = reading.latest;
  // The change the chart shows: from the first of its six runs to the latest.
  const first = reading.runs.slice(-6)[0]!;
  const delta = latest.value - first.value;
  const moved = Number(tlPoints(delta)) === 0 ? "Unchanged" : `${delta > 0 ? "Up" : "Down"} ${tlPoints(delta)} points`;
  const title = tlTitle(TL, q);
  return (
    <Featured
      id="featured"
      title={title}
      when={horizonLabel(horizon)}
      value={tlFmt(latest.value)}
      meta={`Ensemble forecast · last updated ${formatDate(latest.date)}`}
      say={reading.runs.length > 1 ? changeSince(first.date, latest.date, reading.changes).replace(/^Change/, moved) : undefined}
      chart={<TimelineSpark q={q} title={title} horizon={horizon} snapshots={TL.snapshots} />}
      onOpen={(opener) => open(q.id, opener)}
    />
  );
}

// The probability questions at their longest horizon, from the same series as
// the timeline card. DATABANK counts the questions the download holds and says
// whether a question is open.
function AllForecasts() {
  const { TL, DB_RAW } = useData();
  if (!TL) return null;
  const rows = questionItems(TL).flatMap((item) => {
    const q = TL.questions.find((x) => x.id === item.id)!;
    const horizon = q.horizons.at(-1);
    const reading = q.value_kind === "probability" && horizon ? tlReading(q, horizon, TL.snapshots) : null;
    return reading ? [{ q, horizon: horizon!, latest: reading.latest }] : [];
  });
  if (!rows.length) return null;
  const total = DB_RAW?.counts?.bottomLine;
  const status = (q: airo.Timeline["questions"][number]) => DB_RAW?.rows?.find((row) => row.question === q.short)?.status;
  // The Status column is drawn only when the data says a status.
  const hasStatus = rows.some(({ q }) => status(q));
  return (
    <section className="chart-card" id="all-forecasts">
      <div className="card-head">
        <div>
          <h3>All forecasts</h3>
          {total ? (
            <p className="definition">
              {rows.length} of {total} questions · all {total} in the download
            </p>
          ) : null}
        </div>
        <div className="actions">
          <PageLink href="/data" className="tool">
            Data page
          </PageLink>
        </div>
      </div>
      <div className="table-wrap">
        <table className="table">
          <thead>
            <tr>
              <th>Question</th>
              <th>Target date</th>
              <th className="n">Ensemble forecast</th>
              <th>Last updated</th>
              {hasStatus && <th>Status</th>}
            </tr>
          </thead>
          <tbody>
            {rows.map(({ q, horizon, latest }) => (
              <tr key={q.id}>
                <td>{tlTitle(TL, q)}</td>
                <td style={{ whiteSpace: "nowrap" }}>{horizonLabel(horizon)}</td>
                <td className="n">{tlFmt(latest.value)}</td>
                <td style={{ whiteSpace: "nowrap" }}>{formatDate(latest.date)}</td>
                {hasStatus && <td>{status(q) === "open" ? "Open" : (status(q) ?? "—")}</td>}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
