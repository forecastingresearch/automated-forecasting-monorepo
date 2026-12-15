// The two containers forecasts sit in. A chart card holds a chart and its
// table; a forecast card holds one question's value at one or more dates.
import { type MouseEvent, type ReactNode, useRef, useState } from "react";
import { opensDialog } from "../components/Dialog.tsx";
import { linkTo, useCopy } from "./copy.ts";
import { LinkIcon, Share } from "./icons.tsx";
import { Segmented } from "./Segmented.tsx";

/** The date a forecast is about, as a chip after its title. */
export const When = ({ children }: { children: ReactNode }) => <span className="when">{children}</span>;

/** Opens the details. `row` is the forecast card row that was clicked, if any. */
export type Opener = (opener: HTMLElement, row?: number) => void;

const SHOW_AS = [
  { id: "chart", label: "Chart" },
  { id: "table", label: "Table" },
];

/** Title and date left; Chart or Table, Share, Details right; legend and controls above the plot. */
export function ChartCard({
  id,
  title,
  when,
  definition,
  big,
  figures,
  legend,
  controls,
  table,
  onDetails,
  after,
  empty,
  children,
}: {
  id: string;
  title: ReactNode;
  when?: ReactNode;
  definition?: ReactNode;
  /** A page-level card: an h2 title. */
  big?: boolean;
  figures?: ReactNode;
  /** A <Legend>, drawn above the plot. */
  legend?: ReactNode;
  controls?: ReactNode;
  /** The same data as a table. Without one, no Chart or Table switch. */
  table?: ReactNode;
  onDetails?: Opener;
  /** Notes under the plot. */
  after?: ReactNode;
  /** Shown in place of the body when there is nothing to draw. */
  empty?: ReactNode;
  children: ReactNode;
}) {
  const [asTable, setAsTable] = useState(false);
  const [copied, copy] = useCopy();
  const Heading = big ? "h2" : "h3";
  return (
    <section className="chart-card" id={id}>
      <div className="card-head">
        <div>
          <Heading>
            {title}
            {when && <> <When>{when}</When></>}
          </Heading>
          {definition && <p className="definition">{definition}</p>}
        </div>
        <div className="actions">
          {table && (
            <Segmented label="Show as" showLabel={false} joined options={SHOW_AS} value={asTable ? "table" : "chart"} onChange={(id) => setAsTable(id === "table")} />
          )}
          <button type="button" className="tool" onClick={() => copy(linkTo(id))}>
            <Share />
            {copied ? "Link copied" : "Share"}
          </button>
          {onDetails && (
            <button type="button" className="tool primary" aria-haspopup="dialog" onClick={(event) => onDetails(event.currentTarget)}>
              Details
            </button>
          )}
        </div>
      </div>
      {empty ?? (
        <>
          {figures}
          {(legend || controls) && (
            <div className="chart-controls">
              {legend ?? <span />}
              {controls}
            </div>
          )}
          {asTable && table ? <div className="table-wrap">{table}</div> : <div className="plot">{children}</div>}
          {after}
        </>
      )}
    </section>
  );
}

/** One row of a forecast card: a date or condition, its value, and its range. */
export interface ForecastRow {
  label: ReactNode;
  value: number | null | undefined;
  text: string;
  /** Low and high ends of the interval, on the value's scale. */
  range?: [number, number] | null;
  /** The line under the row, e.g. "P10 to P90: 5% to 30%". */
  note?: ReactNode;
}

/**
 * A card that opens the question dialog wherever it is clicked. A row's own
 * button (see ForecastCard) opens that row, and focus goes back to it.
 */
function useCardOpen(onOpen?: Opener) {
  const details = useRef<HTMLButtonElement>(null);
  const onClick = (event: MouseEvent<HTMLElement>) => {
    const target = event.target as Element;
    const opener = target.closest?.<HTMLElement>(".row-open") ?? details.current;
    if (!onOpen || !opener || !opensDialog(event, opener)) return;
    const row = target.closest?.("[data-row]")?.getAttribute("data-row");
    onOpen(opener, row == null ? undefined : Number(row));
  };
  return { details, onClick };
}

/**
 * Question, then the date it is about, then the value with its range. A copy
 * link sits top right; the whole card opens the details.
 */
export function ForecastCard({
  id,
  title,
  when,
  meta,
  rows,
  max,
  chart,
  foot,
  onOpen,
  empty,
}: {
  id: string;
  title: ReactNode;
  when?: ReactNode;
  meta?: ReactNode;
  rows: ForecastRow[];
  /** The top of the bar scale. Give it only for a bounded unit (a probability, a share); without it no bars. */
  max?: number;
  /** A small chart under the rows. */
  chart?: ReactNode;
  foot?: ReactNode;
  onOpen?: Opener;
  empty?: ReactNode;
}) {
  const [copied, copy] = useCopy();
  const { details, onClick } = useCardOpen(onOpen);
  const showBars = max != null && max > 0;
  // A card with several rows gives each row's label a button, so a keyboard opens each row.
  const rowButtons = onOpen && rows.length > 1;
  const pc = (v: number) => Math.max(0, Math.min(100, (v / max!) * 100)) + "%";
  return (
    <article className={onOpen ? "forecast-card opens" : "forecast-card"} id={id} onClick={onClick}>
      <div className="card-head">
        <h3>
          {title}
            {when && <> <When>{when}</When></>}
        </h3>
        <button type="button" className={copied ? "icon copied" : "icon"} aria-label="Copy a link to this forecast" onClick={() => copy(linkTo(id))}>
          <LinkIcon />
        </button>
      </div>
      {meta && <p className="meta">{meta}</p>}
      {empty ?? (
        <>
          <div className={showBars ? "rows" : "rows bare"}>
            {rows.map((row, index) => (
              <div className="row" key={index} data-row={index}>
                {rowButtons ? (
                  <button
                    type="button"
                    className="row-label row-open"
                    aria-haspopup="dialog"
                    aria-label={typeof row.label === "string" ? `${row.label}: ${row.text}` : undefined}
                  >
                    {row.label}
                  </button>
                ) : (
                  <span className="row-label">{row.label}</span>
                )}
                {showBars && (
                  <span className="bar" aria-hidden="true">
                    {row.value != null &&
                      (row.range ? (
                        <>
                          <i style={{ left: pc(row.range[0]), width: `calc(${pc(row.range[1])} - ${pc(row.range[0])})` }} />
                          <u style={{ left: pc(row.value) }} />
                        </>
                      ) : (
                        <i style={{ left: 0, width: pc(row.value) }} />
                      ))}
                  </span>
                )}
                <span className="row-value">{row.text}</span>
                {row.note && <span className="row-note">{row.note}</span>}
              </div>
            ))}
          </div>
          {chart && <div className="plot">{chart}</div>}
          {foot && <p className="meta">{foot}</p>}
        </>
      )}
      {onOpen && (
        <button ref={details} type="button" className="details" aria-haspopup="dialog">
          Details
        </button>
      )}
    </article>
  );
}

/** One forecast picked out above the rest, with its chart. */
export function Featured({
  id,
  title,
  when,
  value,
  meta,
  say,
  chart,
  onOpen,
}: {
  id: string;
  title: ReactNode;
  when: ReactNode;
  value: string;
  meta: ReactNode;
  say?: ReactNode;
  chart: ReactNode;
  onOpen?: Opener;
}) {
  const { details, onClick } = useCardOpen(onOpen);
  return (
    <article className={onOpen ? "forecast-card featured opens" : "forecast-card featured"} id={id} onClick={onClick}>
      <div className="featured-grid">
        <div>
          <p className="eyebrow">Featured forecast</p>
          <h2>
            {title} <When>{when}</When>
          </h2>
          <div className="figures">
            <div>
              <div className="value">{value}</div>
              <div className="meta">{meta}</div>
            </div>
          </div>
          {say && <p className="say">{say}</p>}
        </div>
        <div className="plot">{chart}</div>
      </div>
      {onOpen && (
        <button ref={details} type="button" className="details" aria-haspopup="dialog">
          Details
        </button>
      )}
    </article>
  );
}

/** A big figure with its label, as in a chart card's head or the dialog. */
export function Figure({ value, label, small }: { value: ReactNode; label: ReactNode; small?: boolean }) {
  return (
    <div>
      <div className={small ? "value small" : "value"}>{value}</div>
      <div className="meta">{label}</div>
    </div>
  );
}

/** "No forecasts yet", and when they arrive. */
export const Empty = ({ title = "No forecasts yet", children }: { title?: ReactNode; children?: ReactNode }) => (
  <div className="empty">
    <b>{title}</b>
    {children}
  </div>
);

/** A caveat under a chart, in the warning colours. */
export const Note = ({ children }: { children: ReactNode }) => <p className="note">{children}</p>;
