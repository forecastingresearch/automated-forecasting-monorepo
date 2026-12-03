import { type MouseEvent, type ReactNode, useLayoutEffect, useRef, useState } from "react";

export interface DialogView {
  name: string;
  render: () => ReactNode;
}

export interface DialogContent {
  /** The small line above the title, e.g. "Q3.2 · Public fast year". */
  label: ReactNode;
  title: ReactNode;
  /** Tabs; the first is shown when the dialog opens. */
  views: DialogView[];
  /** What opened the dialog; focus returns to it on close. */
  opener?: HTMLElement | null;
}

/**
 * The full-width detail dialog every dashboard opens from a card or a table
 * row (the kit's forecast-dialog.html, as a component). Pass `content` to
 * open it and null to close it.
 */
export function Dialog({ content, onClose, closeLabel = "Close" }: { content: DialogContent | null; onClose: () => void; closeLabel?: string }) {
  const ref = useRef<HTMLDialogElement>(null);
  const opener = useRef<HTMLElement | null>(null);

  useLayoutEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (content) {
      opener.current = content.opener ?? null;
      if (!dialog.open) dialog.showModal();
      dialog.scrollTop = 0;
    } else if (dialog.open) {
      dialog.close();
    }
  }, [content]);

  function onBackdrop(event: MouseEvent<HTMLDialogElement>) {
    if (event.target === event.currentTarget) event.currentTarget.close();
  }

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
      <div className="question-shell">
        <div className="question-top">
          <span id="question-id" className="label">
            {content?.label}
          </span>
          {/* The attribute, not React's autoFocus: showModal() looks for it. */}
          <button id="question-close" type="button" ref={(node) => node?.setAttribute("autofocus", "")} onClick={() => ref.current?.close()}>
            {closeLabel}
          </button>
        </div>
        <h2 id="question-title">{content?.title}</h2>
        {/* Remounted per content, so every opening starts on the first view. */}
        <Views key={content ? viewsKey(content) : "closed"} views={content?.views ?? []} />
      </div>
    </dialog>
  );
}

const keys = new WeakMap<DialogContent, number>();
let nextKey = 0;
function viewsKey(content: DialogContent): number {
  if (!keys.has(content)) keys.set(content, nextKey++);
  return keys.get(content)!;
}

function Views({ views }: { views: DialogView[] }) {
  const [shown, setShown] = useState(0);
  return (
    <>
      <div id="question-views" aria-label="Question details" role="group">
        {views.map((view, index) => (
          <button key={view.name} type="button" aria-pressed={index === shown} onClick={() => setShown(index)}>
            {view.name}
          </button>
        ))}
      </div>
      <div id="question-content">{views[shown]?.render()}</div>
    </>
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
