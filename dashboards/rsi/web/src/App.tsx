import { csvText, Dialog, type DialogContent, Download, mergeRefusalWarnings, RefusalWarnings, useHoverHint } from "@fri/dashboard-ui";
import type { survey } from "@fri/dashboard-ui/schemas";
import { useCallback, useMemo, useState } from "react";
import { Cards } from "./Cards.tsx";
import { Header, REPORT } from "./Header.tsx";
import { History } from "./History.tsx";
import { buildModel, csvRows, format, implied } from "./model.ts";
import { questionDialog } from "./questionDialog.tsx";
import { Questions } from "./Questions.tsx";
import { WeeklySummary } from "./WeeklySummary.tsx";

const REPOSITORY = "https://github.com/forecastingresearch/automated-forecasting-monorepo";

export function App({ survey: blob }: { survey: survey.Survey }) {
  const model = useMemo(() => buildModel(blob), [blob]);
  const hint = useHoverHint("Click to see forecasts, definitions, and rationales");
  const [dialog, setDialog] = useState<DialogContent | null>(null);
  const { hide } = hint;
  const open = useCallback(
    (id: string, opener: HTMLElement) => {
      hide();
      setDialog(questionDialog(model, id, opener));
    },
    [hide, model],
  );
  const impliedRows = implied(model);
  const refusalWarnings = useMemo(
    () => mergeRefusalWarnings(model.latest?.arms.map((arm) => arm.refusal_warnings)),
    [model.latest],
  );

  return (
    <>
      <Header model={model} />
      <main>
        <RefusalWarnings warnings={refusalWarnings} />
        <Cards model={model} hint={hint} open={open} />
        <WeeklySummary model={model} open={open} />
        <section id="history">
          <h2>Public fast year by end of 2030</h2>
          <History model={model} />
        </section>
        <section>
          <h2>All questions</h2>
          <p>
            See the <a href={REPORT}>full report</a> for question context and definitions.
          </p>
          <Questions model={model} hint={hint} open={open} />
        </section>
        <section id="implied" hidden={model.latest?.answers["Q3.2"] == null}>
          <h3>Implied, unconditional</h3>
          {impliedRows.map((row) => (
            <div key={row.label}>
              <strong>{row.label + " · " + format(model, row.probability, row.yes)}</strong>
              <small>{`Q3.2 × ${row.yes} + (1 − Q3.2) × ${row.no}`}</small>
            </div>
          ))}
        </section>
        <section>
          <h2>Download the data</h2>
          <p>
            <Download
              id="download"
              disabled={!model.arms.length}
              file={() => ({ name: model.synthetic ? "rsi-example.csv" : "rsi-forecasts.csv", text: csvText(csvRows(model)) })}
            >
              All runs: forecasts + rationales (CSV)
            </Download>
          </p>
        </section>
        <section className="method">
          <div className="label">Method</div>
          <p>
            Starting December 8, 2026, each weekly run asks up to four frontier LLMs (at most one per lab, selected using the Epoch Capability Index and
            aggregated by ECI-weighted mean) to research and update each question given the previous week’s ensemble forecast, explaining which evidence
            moved or confirmed their judgments. An LLM synthesizes the panel’s weekly rationales into the summary above. Runs prior to December 8, 2026
            (to the left of the red methodology-change line on the chart) used paired arms—answering under both full web access and with
            forecastingresearch.org excluded, combined by taking the median across condition ensembles—and those historical forecasts remain unchanged.
            Code and data: <a href={REPOSITORY + "/tree/main/dashboards/rsi"}>GitHub</a>.
          </p>
        </section>
        <footer>
          <a href="https://forecastingresearch.org/">FRI</a>
          <a href="https://leap.forecastingresearch.org/">LEAP</a>
          <a href="https://airo.forecastingresearch.org/">AIRO</a>
          <a href={REPOSITORY}>GitHub</a>
          <a href={REPORT}>Report</a>
        </footer>
      </main>
      <Dialog content={dialog} onClose={() => setDialog(null)} />
      {hint.element}
    </>
  );
}
