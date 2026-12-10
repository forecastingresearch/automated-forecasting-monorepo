import { type ReactNode, useEffect, useRef } from "react";

/**
 * A panel beside a chart, with the text behind the row that was picked. Draw
 * it as the second child of `.with-list.open`, after the chart. Close takes
 * focus when the panel opens. Escape closes the panel only while focus is
 * inside it, so the dialog and a menu keep their own Escape.
 */
export function SidePanel({
  label,
  eyebrow,
  title,
  figure,
  onClose,
  children,
}: {
  /** Names the panel for assistive technology. */
  label: string;
  /** The small line above the title. */
  eyebrow: ReactNode;
  title: ReactNode;
  /** A <Figure>, under the title. */
  figure?: ReactNode;
  onClose: () => void;
  children: ReactNode;
}) {
  const close = useRef<HTMLButtonElement>(null);
  // What had focus before it moved into the panel; focus returns there on close.
  const from = useRef<HTMLElement | null>(null);
  useEffect(() => {
    close.current?.focus({ preventScroll: true });
    // The reader may be far down the chart: bring the panel's top under the top bar.
    const panel = close.current?.closest<HTMLElement>(".side");
    if (!panel) return;
    const top = panel.getBoundingClientRect().top;
    const margin = parseFloat(getComputedStyle(panel).scrollMarginTop) || 0;
    if (top < margin || top > window.innerHeight - 120) panel.scrollIntoView?.({ block: "start" });
  }, []);
  function shut() {
    onClose();
    from.current?.focus?.({ preventScroll: true });
  }
  return (
    <aside
      className="side"
      aria-label={label}
      onFocus={(event) => {
        const before = event.relatedTarget as HTMLElement | null;
        if (before && !event.currentTarget.contains(before)) from.current = before;
      }}
      onKeyDown={(event) => event.key === "Escape" && shut()}
    >
      <div className="side-scroll">
        <div className="side-head">
          <div>
            <p className="meta">{eyebrow}</p>
            <h3>{title}</h3>
          </div>
          <button ref={close} type="button" className="tool" onClick={shut}>
            Close
          </button>
        </div>
        {figure && <div className="figures">{figure}</div>}
        {children}
      </div>
    </aside>
  );
}
