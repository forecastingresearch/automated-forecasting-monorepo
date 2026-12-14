import { useAnchoredTooltip } from "@fri/dashboard-ui";
import { useState } from "react";
import { createPortal } from "react-dom";
import { DeltaBadge, ShiftTrack } from "./Delta.tsx";
import { format, type Model, point, priorRunFor, type WeeklySummary as SummaryData, weekMovement } from "./model.ts";
import type { OpenQuestion } from "./questions.ts";

function focusVisible(node: Element): boolean {
  try {
    return node.matches(":focus-visible");
  } catch {
    return true;
  }
}

function periodLabel(summary: SummaryData): string {
  if (summary.prior_date && summary.date) return `${summary.prior_date} → ${summary.date}`;
  if (summary.date) return summary.date;
  return "Example";
}

function movementTally(up: number, down: number, flat: number): string {
  const total = up + down + flat;
  if (!total) return "";
  if (up === 0 && down === 0) return `Unchanged (${total})`;
  const parts: string[] = [];
  if (up > 0) parts.push(`${up} up`);
  if (down > 0) parts.push(`${down} down`);
  if (flat > 0) parts.push(`${flat} flat`);
  return parts.join(" · ");
}

/** Expanding dropdown summarizing the week's key developments across panel rationales. */
export function WeeklySummary({ model, open }: { model: Model; open: OpenQuestion }) {
  const [expanded, setExpanded] = useState(false);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const tooltip = useAnchoredTooltip<string>("weekly-summary-tooltip");

  if (!model.summaries.length) return null;

  const active =
    (selectedRunId ? model.summaries.find((entry) => entry.runId === selectedRunId) : undefined) ?? model.summaries[0]!;
  const { summary } = active;
  const activeRun = model.runs.find((run) => run.id === active.runId);
  const priorRun = priorRunFor(model, activeRun, summary.prior_date);
  const mentionedIds = summary.developments.flatMap((item) => item.questions ?? []);
  const movement = weekMovement(model, activeRun, priorRun, mentionedIds);
  const tally = movement ? movementTally(movement.up, movement.down, movement.flat) : "";
  const activeQid = tooltip.active ? tooltip.active.slice(tooltip.active.indexOf(":") + 1) : null;
  const activeLabel = expanded && activeQid ? model.questions.get(activeQid)?.label : undefined;

  return (
    <section id="weekly-summary" className="weekly-summary" aria-label="Weekly summary of key developments">
      <button
        type="button"
        className="weekly-summary-toggle"
        aria-expanded={expanded}
        aria-controls="weekly-summary-body"
        onClick={() => {
          tooltip.close();
          setExpanded((current) => !current);
        }}
      >
        <span className="weekly-summary-lead">
          <span className="weekly-summary-eyebrow">
            <span className="label">{"Weekly summary · " + periodLabel(summary)}</span>
            {tally && (
              <span className="weekly-summary-tally" aria-label={`Forecast movement: ${tally}`}>
                {movement && movement.up > 0 && <span className="tally-item tally-up">{`${movement.up} up`}</span>}
                {movement && movement.down > 0 && <span className="tally-item tally-down">{`${movement.down} down`}</span>}
                {movement && movement.flat > 0 && (
                  <span className="tally-item tally-flat">
                    {movement.up === 0 && movement.down === 0 ? `Unchanged (${movement.flat})` : `${movement.flat} flat`}
                  </span>
                )}
              </span>
            )}
          </span>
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

      {movement && movement.movers.length > 0 && (
        <div className="weekly-summary-movers" aria-label="Largest week-on-week forecast updates">
          <div className="weekly-summary-movers-head">
            <span className="label">Largest week-on-week moves</span>
          </div>
          <div className="weekly-summary-movers-grid">
            {movement.movers.map((item) => (
              <button
                key={item.id}
                type="button"
                className="mover-card"
                aria-haspopup="dialog"
                aria-label={`Open ${item.id} · ${item.label} · ${item.currentText} (${item.deltaText}, from ${item.priorText})`}
                onClick={(event) => open(item.id, event.currentTarget)}
              >
                <span className="mover-top">
                  <span className="mover-id">{item.id}</span>
                  <DeltaBadge direction={item.direction} text={item.deltaText} compact />
                </span>
                <span className="mover-label">{item.label}</span>
                <span className="mover-values">
                  <span className="mover-current">{item.currentText}</span>
                  <span className="mover-prior">{`from ${item.priorText}`}</span>
                </span>
                <ShiftTrack item={item} />
              </button>
            ))}
          </div>
        </div>
      )}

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
                onChange={(event) => {
                  tooltip.close();
                  setSelectedRunId(event.target.value);
                }}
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
                        {validQuestions.map((qid) => {
                          const change = movement?.byId.get(qid);
                          const currentVal = change?.currentText ?? (activeRun ? format(model, point(activeRun.answers[qid]), qid) : null);
                          const label = model.questions.get(qid)?.label;
                          const tipTarget = label ? tooltip.target(`${index}:${qid}`) : undefined;
                          return (
                            <button
                              key={qid}
                              type="button"
                              className={`summary-qid${change ? ` summary-qid-${change.direction}` : ""}`}
                              aria-haspopup="dialog"
                              aria-label={`Open ${qid} · ${label}${change ? ` · ${change.currentText} (${change.deltaText})` : ""}`}
                              aria-describedby={tipTarget?.["aria-describedby"]}
                              onPointerEnter={
                                tipTarget
                                  ? (event) => {
                                      if (event.pointerType !== "touch") tipTarget.onPointerEnter(event);
                                    }
                                  : undefined
                              }
                              onPointerLeave={
                                tipTarget
                                  ? (event) => {
                                      if (document.activeElement !== event.currentTarget) tooltip.close();
                                    }
                                  : undefined
                              }
                              onFocus={
                                tipTarget
                                  ? (event) => {
                                      if (focusVisible(event.currentTarget)) tipTarget.onFocus(event);
                                    }
                                  : undefined
                              }
                              onBlur={tipTarget?.onBlur}
                              onClick={(event) => {
                                tooltip.close();
                                open(qid, event.currentTarget);
                              }}
                            >
                              <span className="summary-qid-code">{qid}</span>
                              {currentVal && currentVal !== "—" && <span className="summary-qid-val">{currentVal}</span>}
                              {change && <span className={`summary-qid-delta delta-${change.direction}`}>{change.deltaText}</span>}
                            </button>
                          );
                        })}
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
      {createPortal(
        <div className="forecast-tooltip summary-qid-tooltip" data-note="" {...tooltip.tooltip} hidden={!activeLabel}>
          {activeLabel}
        </div>,
        document.body,
      )}
    </section>
  );
}
