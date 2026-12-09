import { csvText, Dialog, Legend } from "@fri/dashboard-ui";
import type { survey } from "@fri/dashboard-ui/schemas";
import {
  AboutPage,
  ChartCard,
  closeQuestion,
  DataPage,
  type DownloadAction,
  Featured,
  formatDate,
  openQuestion,
  type RunFacts,
  Shell,
  Spark,
  useRoute,
} from "@fri/dashboard-ui/shell";
import { useCallback, useMemo, useRef } from "react";
import { Derived, Headlines } from "./Cards.tsx";
import { History, historyLegend, runsWith } from "./History.tsx";
import { accessLabel, buildModel, csvRows, format, implied, METHODOLOGY_CHANGE_DATE, methodologyChangeTime, type Model, modelsOf, point } from "./model.ts";
import { questionDialog } from "./questionDialog.tsx";
import type { OpenQuestion } from "./questions.ts";
import { Questions } from "./Questions.tsx";
import { SITE } from "./site.ts";
import { WeeklySummary } from "./WeeklySummary.tsx";

const VIEWS = SITE.views.map((view) => view.id);
/** The featured question and the history chart's: a public fast year by the end of 2030. */
const FAST_YEAR = "Q3.2";

export function App({ survey: blob, now }: { survey: survey.Survey; now?: number }) {
  const model = useMemo(() => buildModel(blob), [blob]);
  const route = useRoute(VIEWS);
  const opener = useRef<HTMLElement | null>(null);
  const open: OpenQuestion = useCallback((id, element) => {
    opener.current = element;
    openQuestion(id);
  }, []);
  const question = route.params.get("question");
  const dialog = useMemo(() => {
    const content = question ? questionDialog(model, question, openQuestion) : null;
    return content && { ...content, opener: opener.current };
  }, [model, question]);

  const facts: RunFacts = {
    lastRun: model.latest?.date ?? null,
    models: model.latest ? modelsOf(model.latest).map((m) => ({ label: m.label })) : [],
    example: model.synthetic,
  };
  const name = model.synthetic ? "rsi-example.csv" : SITE.download.name;
  const download: DownloadAction = { name, disabled: !model.arms.length, file: () => ({ name, text: csvText(csvRows(model)) }) };

  return (
    <>
      <Shell site={SITE} facts={facts} route={route} download={download} now={now}>
        {route.page === "data" ? (
          <DataPage site={SITE} facts={facts} download={download} />
        ) : route.page === "about" ? (
          <AboutPage site={SITE} facts={facts} />
        ) : (
          <Forecasts model={model} open={open} />
        )}
      </Shell>
      <Dialog
        content={dialog}
        onClose={() => {
          opener.current = null;
          closeQuestion();
        }}
      />
    </>
  );
}

/** "run of 27 Nov 2026", or "example run". */
const runOf = (model: Model) => (model.latest?.date ? "run of " + formatDate(model.latest.date) : "example run");

function Forecasts({ model, open }: { model: Model; open: OpenQuestion }) {
  const derived = implied(model);
  return (
    <>
      <FeaturedFastYear model={model} open={open} />
      <section>
        <div className="section-head">
          <h2>Headline forecasts</h2>
          {model.latest && <span className="sub">Ensemble forecast · {runOf(model)}</span>}
        </div>
        <Headlines model={model} open={open} />
      </section>
      <WeeklySummary model={model} open={open} />
      <ChartCard
        id="history"
        title="Public fast year"
        when="by end of 2030"
        definition="Each run's ensemble forecast. The grey dots are the two condition ensembles of each paired run before 8 Dec 2026."
        legend={runsWith(model, FAST_YEAR).length > 0 && <Legend items={historyLegend(model, FAST_YEAR)} />}
        table={<HistoryTable model={model} />}
        onDetails={(element) => open(FAST_YEAR, element)}
      >
        <History model={model} id={FAST_YEAR} />
      </ChartCard>
      <Questions model={model} open={open} />
      {derived.length > 0 && (
        <section>
          <div className="section-head">
            <h2>Derived forecasts</h2>
            <span className="sub">Computed from the answers above, not asked</span>
          </div>
          <Derived model={model} />
        </section>
      )}
    </>
  );
}

/** Q3.2 at the latest run, its change over a week, and its history. */
function FeaturedFastYear({ model, open }: { model: Model; open: OpenQuestion }) {
  const latest = model.latest;
  const now = point(latest?.answers[FAST_YEAR]);
  if (!latest || now == null) return null;
  const before = model.weekAgo && point(model.weekAgo.answers[FAST_YEAR]);
  const runs = runsWith(model, FAST_YEAR).filter((run) => run.date);
  const changeTime = model.synthetic ? null : methodologyChangeTime(runs);
  const delta = before == null ? null : Number((now - before).toFixed(2));
  const crossesChange = model.weekAgo?.date != null && latest.date != null && model.weekAgo.date < METHODOLOGY_CHANGE_DATE && latest.date >= METHODOLOGY_CHANGE_DATE;
  const say =
    delta == null || !model.weekAgo?.date
      ? undefined
      : (delta === 0 ? "Unchanged" : `${delta > 0 ? "Up" : "Down"} ${Math.abs(delta)} points`) +
        ` since the run of ${formatDate(model.weekAgo.date)}.` +
        (crossesChange ? ` The method changed on ${formatDate(METHODOLOGY_CHANGE_DATE)}.` : "");
  return (
    <Featured
      id="featured"
      title="Public fast year"
      when="by end of 2030"
      value={format(model, now, FAST_YEAR)}
      meta={"Ensemble forecast · " + runOf(model)}
      say={say}
      chart={
        runs.length > 0 && (
          <Spark
            points={runs.map((run) => ({ t: Date.parse(run.date!), v: point(run.answers[FAST_YEAR])!, date: formatDate(run.date!) }))}
            domain={[0, 100]}
            format={(v) => format(model, v, FAST_YEAR)}
            label="Probability of a public fast year by the end of 2030, by run"
            change={changeTime == null ? undefined : { t: changeTime, label: "Method change" }}
          />
        )
      }
      onOpen={(element) => open(FAST_YEAR, element)}
    />
  );
}

/** The history chart as a table: one row per run. */
function HistoryTable({ model }: { model: Model }) {
  return (
    <table className="table">
      <thead>
        <tr>
          <th>Run</th>
          <th className="n">Ensemble forecast</th>
          <th>Conditions</th>
        </tr>
      </thead>
      <tbody>
        {runsWith(model, FAST_YEAR).map((run) => (
          <tr key={run.id}>
            <td>{run.date ? formatDate(run.date) : "Example"}</td>
            <td className="n">{format(model, point(run.answers[FAST_YEAR]), FAST_YEAR)}</td>
            <td>{run.method ?? run.arms.map((arm) => accessLabel(model, arm)).join(" and ")}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}
