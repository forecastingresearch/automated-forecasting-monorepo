import { type MouseEvent, type ReactNode, useLayoutEffect, useRef, useState } from "react";
import { Left, Right } from "../shell/icons.tsx";

export interface DialogView {
  name: string;
  render: () => ReactNode;
}

/** A neighbouring question, named on the Previous or Next button. */
export interface DialogStep {
  label: ReactNode;
  go: () => void;
}

export interface DialogContent {
  /** The small line above the title, e.g. "Q3.2 · Fast years". */
  label: ReactNode;
  title: ReactNode;
  /** The date the forecast is about, as a chip after the title. */
  when?: ReactNode;
  /** The headline figure and what it is. */
  value?: ReactNode;
  meta?: ReactNode;
  /** A chart above the tabs. */
  chart?: ReactNode;
  /** Tabs; the first is shown when the dialog opens. */
  views: DialogView[];
  /** Previous and Next through the question's set, e.g. all of RSI's questions. */
  steps?: { previous?: DialogStep; next?: DialogStep; position: string };
  /** What opened the dialog; focus returns to it on close. */
  opener?: HTMLElement | null;
}

/**
 * The question dialog every dashboard opens from a card, a row or a chart.
 * Pass `content` to open it and null to close it. Previous and Next keep the
 * tab that is open, by its name; a question without that tab shows its first.
 */
export function Dialog({ content, onClose, closeLabel = "Close" }: { content: DialogContent | null; onClose: () => void; closeLabel?: string }) {
  const ref = useRef<HTMLDialogElement>(null);
  const body = useRef<HTMLDivElement>(null);
  const opener = useRef<HTMLElement | null>(null);
  // The open tab, by name: a neighbouring question may have other tabs.
  const [tab, setTab] = useState<string | null>(null);

  useLayoutEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (content) {
      if (!dialog.open) {
        opener.current = content.opener ?? null;
        setTab(null);
        dialog.showModal();
      }
      if (body.current) body.current.scrollTop = 0;
      // The pressed Previous or Next is gone at an end of the set: keep the focus in the dialog.
      if (!dialog.contains(document.activeElement)) dialog.querySelector<HTMLElement>(".question-steps button")?.focus();
    } else if (dialog.open) {
      dialog.close();
    }
  }, [content]);

  function onBackdrop(event: MouseEvent<HTMLDialogElement>) {
    if (event.target === event.currentTarget) event.currentTarget.close();
  }

  const views = content?.views ?? [];
  const shown = views.find((view) => view.name === tab) ?? views[0];
  const steps = content?.steps;

  return (
    <dialog
      ref={ref}
      id="question-dialog"
      aria-labelledby="question-title"
      onClick={onBackdrop}
      onClose={() => {
        opener.current?.focus({ preventScroll: true });
        onClose();
      }}
    >
      <div className="question-head">
        <div>
          <span id="question-id" className="eyebrow">
            {content?.label}
          </span>
          <h2 id="question-title">
            {content?.title}
            {content?.when && <> <span className="when">{content.when}</span></>}
          </h2>
          {content?.value != null && (
            <div className="figures">
              <div>
                <div className="value small">{content.value}</div>
                <div className="meta">{content.meta}</div>
              </div>
            </div>
          )}
        </div>
        {/* The attribute, not React's autoFocus: showModal() looks for it. */}
        <button id="question-close" type="button" ref={(node) => node?.setAttribute("autofocus", "")} onClick={() => ref.current?.close()}>
          {closeLabel}
        </button>
      </div>
      <div className="question-body" ref={body}>
        {content?.chart && <div className="plot">{content.chart}</div>}
        <div id="question-views" aria-label="Question details" role="group">
          {views.map((view) => (
            <button key={view.name} type="button" aria-pressed={view === shown} onClick={() => setTab(view.name)}>
              {view.name}
            </button>
          ))}
        </div>
        <div id="question-content">{shown?.render()}</div>
      </div>
      {steps && (
        <div className="question-steps">
          {steps.previous ? (
            <button type="button" className="step" onClick={steps.previous.go}>
              <Left />
              <span>
                <small>Previous</small>
                <b>{steps.previous.label}</b>
              </span>
            </button>
          ) : (
            <span />
          )}
          <span className="position">{steps.position}</span>
          {steps.next ? (
            <button type="button" className="step next" onClick={steps.next.go}>
              <span>
                <small>Next</small>
                <b>{steps.next.label}</b>
              </span>
              <Right />
            </button>
          ) : (
            <span />
          )}
        </div>
      )}
    </dialog>
  );
}

/**
 * True when a click inside a card or row should open its dialog: anywhere
 * except on another control (a link, a details summary) inside it.
 */
export function opensDialog(event: { target: EventTarget | null }, trigger: Element | null): boolean {
  const control = event.target instanceof Element ? event.target.closest("button,a,input,select,summary") : null;
  return !control || control === trigger;
}
