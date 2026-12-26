import { type MouseEvent, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { RefusalWarning } from "../schemas/refusal.ts";

export type { RefusalWarning };

const FALLBACK_REASON = "No specific safety filter or refusal reason was recorded by the provider for this run.";

function cleanReasons(reasons: readonly string[] | undefined): string[] {
  if (!reasons?.length) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of reasons) {
    if (typeof raw !== "string") continue;
    const text = raw.replace(/[\x00-\x1f\x7f]+/g, " ").trim();
    if (!text || text.toLowerCase() === "unknown" || seen.has(text)) continue;
    seen.add(text);
    out.push(text);
  }
  return out;
}

/** Combine warnings from distinct runs/arms/instruments into at most one per refusing model. */
export function mergeRefusalWarnings(groups: readonly (readonly RefusalWarning[] | null | undefined)[] | null | undefined): RefusalWarning[] {
  if (!groups?.length) return [];
  const byModel = new Map<string, RefusalWarning>();
  for (const group of groups) {
    if (!group?.length) continue;
    for (const raw of group) {
      if (!raw || typeof raw.model !== "string") continue;
      const model = raw.model.trim();
      if (!model || !Number.isFinite(raw.refused_prompts) || !Number.isFinite(raw.total_prompts)) continue;
      if (raw.refused_prompts <= 0 || raw.total_prompts <= 0) continue;
      const reasons = cleanReasons(raw.reasons);
      const calls = raw.refused_calls?.filter((c): c is string => typeof c === "string" && c.trim().length > 0) ?? [];
      const existing = byModel.get(model);
      if (!existing) {
        const entry: RefusalWarning = {
          model,
          refused_prompts: raw.refused_prompts,
          total_prompts: raw.total_prompts,
          reasons,
        };
        if (raw.provider) entry.provider = raw.provider;
        if (calls.length) entry.refused_calls = [...new Set(calls)];
        if (typeof raw.refusal_count === "number" && raw.refusal_count > 0) entry.refusal_count = raw.refusal_count;
        byModel.set(model, entry);
      } else {
        existing.refused_prompts += raw.refused_prompts;
        existing.total_prompts += raw.total_prompts;
        existing.reasons = [...new Set([...existing.reasons, ...reasons])];
        if (!existing.provider && raw.provider) existing.provider = raw.provider;
        if (calls.length) existing.refused_calls = [...new Set([...(existing.refused_calls ?? []), ...calls])];
        if (typeof raw.refusal_count === "number" && raw.refusal_count > 0) {
          existing.refusal_count = (existing.refusal_count ?? 0) + raw.refusal_count;
        }
      }
    }
  }
  return [...byModel.values()];
}

/** Deduplicate a single view's warnings so each model produces at most one toast. */
function dedupeWarnings(warnings: readonly RefusalWarning[] | null | undefined): RefusalWarning[] {
  if (!warnings?.length) return [];
  const byModel = new Map<string, RefusalWarning>();
  for (const raw of warnings) {
    if (!raw || typeof raw.model !== "string") continue;
    const model = raw.model.trim();
    if (!model || !Number.isFinite(raw.refused_prompts) || !Number.isFinite(raw.total_prompts)) continue;
    if (raw.refused_prompts <= 0 || raw.total_prompts <= 0) continue;
    const reasons = cleanReasons(raw.reasons);
    const calls = raw.refused_calls?.filter((c): c is string => typeof c === "string" && c.trim().length > 0) ?? [];
    const existing = byModel.get(model);
    if (!existing) {
      const entry: RefusalWarning = {
        model,
        refused_prompts: raw.refused_prompts,
        total_prompts: raw.total_prompts,
        reasons,
      };
      if (raw.provider) entry.provider = raw.provider;
      if (calls.length) entry.refused_calls = [...new Set(calls)];
      if (typeof raw.refusal_count === "number" && raw.refusal_count > 0) entry.refusal_count = raw.refusal_count;
      byModel.set(model, entry);
    } else {
      existing.reasons = [...new Set([...existing.reasons, ...reasons])];
      if (!existing.provider && raw.provider) existing.provider = raw.provider;
      if (calls.length) existing.refused_calls = [...new Set([...(existing.refused_calls ?? []), ...calls])];
    }
  }
  return [...byModel.values()];
}

export function formatRefusalSentence(warning: Pick<RefusalWarning, "model" | "refused_prompts" | "total_prompts">): string {
  return `One model (${warning.model}) refused ${warning.refused_prompts} of its ${warning.total_prompts} prompts in the most recent run.`;
}

/**
 * Standardized automatic refusal warning toasts (one per refusing model in the
 * latest relevant run) with an accessible Learn more modal listing recorded
 * filters and refusal reasons. Renders nothing when there are no warnings.
 */
export function RefusalWarnings({ warnings }: { warnings?: readonly RefusalWarning[] | null }) {
  const items = useMemo(() => dedupeWarnings(warnings), [warnings]);
  const [activeModel, setActiveModel] = useState<string | null>(null);
  const dialogRef = useRef<HTMLDialogElement>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const titleId = useId();
  const summaryId = useId();

  const active = activeModel ? (items.find((item) => item.model === activeModel) ?? null) : null;

  useEffect(() => {
    if (activeModel && !active) {
      setActiveModel(null);
    }
  }, [active, activeModel]);

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (active) {
      if (!dialog.open) dialog.showModal();
      dialog.scrollTop = 0;
    } else if (dialog.open) {
      dialog.close();
    }
  }, [active]);

  if (!items.length) return null;

  function openModal(item: RefusalWarning, opener: HTMLElement) {
    openerRef.current = opener;
    setActiveModel(item.model);
  }

  function onBackdrop(event: MouseEvent<HTMLDialogElement>) {
    if (event.target === event.currentTarget) event.currentTarget.close();
  }

  return (
    <>
      <div className="ui-refusal-toasts">
        {items.map((item) => (
          <div key={item.model} className="ui-refusal-toast" role="status">
            <span>
              {formatRefusalSentence(item)}{" "}
              <button
                type="button"
                className="ui-refusal-learn-more"
                aria-haspopup="dialog"
                onClick={(event) => openModal(item, event.currentTarget)}
              >
                Learn more
              </button>
            </span>
          </div>
        ))}
      </div>
      <dialog
        ref={dialogRef}
        className="ui-refusal-dialog"
        aria-labelledby={titleId}
        aria-describedby={summaryId}
        onClick={onBackdrop}
        onClose={() => {
          const opener = openerRef.current;
          openerRef.current = null;
          setActiveModel(null);
          opener?.focus({ preventScroll: true });
        }}
      >
        {active && (
          <div className="ui-refusal-dialog-shell">
            <div className="ui-refusal-dialog-top">
              <span className="ui-refusal-dialog-eyebrow">
                {active.provider ? `Provider refusal · ${active.provider}` : "Provider refusal"}
              </span>
              <button
                type="button"
                className="ui-refusal-close"
                ref={(node) => node?.setAttribute("autofocus", "")}
                onClick={() => dialogRef.current?.close()}
              >
                Close
              </button>
            </div>
            <h2 id={titleId} className="ui-refusal-dialog-title">
              {active.model}
            </h2>
            <p id={summaryId} className="ui-refusal-dialog-summary">
              {formatRefusalSentence(active)}
            </p>
            <h3 className="ui-refusal-dialog-heading">Recorded filters / refusal reasons</h3>
            {active.reasons.length ? (
              <ul className="ui-refusal-reasons">
                {active.reasons.map((reason) => (
                  <li key={reason}>{reason}</li>
                ))}
              </ul>
            ) : (
              <p className="ui-refusal-fallback">{FALLBACK_REASON}</p>
            )}
            {(active.provider || active.refused_calls?.length || active.refusal_count) && (
              <dl className="ui-refusal-meta">
                {active.provider && (
                  <>
                    <dt>Provider</dt>
                    <dd>{active.provider}</dd>
                  </>
                )}
                {active.refused_calls?.length ? (
                  <>
                    <dt>Refused prompts</dt>
                    <dd>{active.refused_calls.join(", ")}</dd>
                  </>
                ) : null}
                {active.refusal_count ? (
                  <>
                    <dt>Refused provider replies</dt>
                    <dd>{active.refusal_count}</dd>
                  </>
                ) : null}
              </dl>
            )}
          </div>
        )}
      </dialog>
    </>
  );
}
