import { useState } from "react";
import type { Model, WeeklySummary as SummaryData } from "./model.ts";
import type { OpenQuestion } from "./questions.ts";

function periodLabel(summary: SummaryData): string {
  if (summary.prior_date && summary.date) return `${summary.prior_date} → ${summary.date}`;
  if (summary.date) return summary.date;
  return "Example";
}

/** Expanding dropdown summarizing the week's key developments across panel rationales. */
export function WeeklySummary({ model, open }: { model: Model; open: OpenQuestion }) {
  const [expanded, setExpanded] = useState(false);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);

  if (!model.summaries.length) return null;

  const active =
    (selectedRunId ? model.summaries.find((entry) => entry.runId === selectedRunId) : undefined) ?? model.summaries[0]!;
  const { summary } = active;

  return (
    <section id="weekly-summary" className="weekly-summary" aria-label="Weekly summary of key developments">
      <button
        type="button"
        className="weekly-summary-toggle"
        aria-expanded={expanded}
        aria-controls="weekly-summary-body"
        onClick={() => setExpanded((current) => !current)}
      >
        <span className="weekly-summary-lead">
          <span className="label">{"Weekly summary · " + periodLabel(summary)}</span>
          <span className="weekly-summary-headline">{summary.headline}</span>
        </span>
        <span className="weekly-summary-action">
          <span>{expanded ? "Hide developments" : "Key developments"}</span>
          <svg
            aria-hidden="true"
            className="weekly-summary-chevron"
            width="16"
            height="16"
            viewBox="0 0 16 16"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.75"
          >
            <path d="M4 6l4 4 4-4" />
          </svg>
        </span>
      </button>

      {expanded && (
        <div id="weekly-summary-body" className="weekly-summary-body">
          {model.summaries.length > 1 && (
            <div className="weekly-summary-picker">
              <label htmlFor="weekly-summary-select" className="label">
                Week
              </label>
              <select
                id="weekly-summary-select"
                value={active.runId}
                onChange={(event) => setSelectedRunId(event.target.value)}
              >
                {model.summaries.map((entry) => (
                  <option key={entry.runId} value={entry.runId}>
                    {periodLabel(entry.summary)}
                  </option>
                ))}
              </select>
            </div>
          )}

          <p className="weekly-summary-overview">{summary.overview}</p>

          <ul className="weekly-summary-list">
            {summary.developments.map((item, index) => {
              const validQuestions = (item.questions ?? []).filter((qid) => model.questions.has(qid));
              return (
                <li key={`${index}-${item.title}`} className="weekly-summary-item">
                  <div className="weekly-summary-item-head">
                    <strong>{item.title}</strong>
                    {validQuestions.length > 0 && (
                      <span className="weekly-summary-qids">
                        {validQuestions.map((qid) => (
                          <button
                            key={qid}
                            type="button"
                            className="summary-qid"
                            aria-haspopup="dialog"
                            aria-label={`Open ${qid} · ${model.questions.get(qid)?.label}`}
                            onClick={(event) => open(qid, event.currentTarget)}
                          >
                            {qid}
                          </button>
                        ))}
                      </span>
                    )}
                  </div>
                  <p>{item.summary}</p>
                </li>
              );
            })}
          </ul>

          <div className="weekly-summary-meta">
            <small>{`Synthesized from panel rationales by ${summary.model_label}.`}</small>
          </div>
        </div>
      )}
    </section>
  );
}
