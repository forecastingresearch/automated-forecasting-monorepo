import { type MouseEvent, type ReactNode, useEffect, useRef } from "react";
import { Download } from "./Download.tsx";
import type { FileContent } from "../csv.ts";
import { Down, Info, MenuIcon, Wordmark } from "./icons.tsx";
import { Menu } from "./Menu.tsx";
import { navigate, type Page, pathOf, type Route } from "./route.ts";
import { DASHBOARDS, dashboard, daysSince, formatDate, type RunFacts, type Site } from "./site.ts";

/** The top bar's Download: a file published beside the page, or one the page makes. */
export interface DownloadAction {
  /** The file's name, if it differs from the site's (an example file). */
  name?: string;
  href?: string;
  file?: () => FileContent;
  disabled?: boolean;
}

const PAGES: [Page, string][] = [
  ["forecasts", "Forecasts"],
  ["data", "Data"],
  ["about", "About"],
];

/** A link to a page of this dashboard: a real address, followed without a reload. */
export function PageLink({ href, children, ...rest }: { href: string; children: ReactNode; className?: string; "aria-current"?: "page" | undefined }) {
  function follow(event: MouseEvent<HTMLAnchorElement>) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    navigate(href);
    window.scrollTo?.(0, 0);
  }
  return (
    <a href={href} onClick={follow} {...rest}>
      {children}
    </a>
  );
}

const visible = (id: string) => DASHBOARDS.filter((d) => d.public || d.id === id);

/** The name a published file is saved under: the one the Download button shows. */
export const saveName = (site: Site, download: DownloadAction) => (download.href ? (download.name ?? site.download.name) : undefined);

/**
 * The frame every dashboard page sits in: top bar, title band with the
 * freshness line, view tabs, the page, the footer.
 */
export function Shell({
  site,
  facts,
  route,
  download,
  now = Date.now(),
  children,
}: {
  site: Site;
  facts: RunFacts;
  route: Route;
  download: DownloadAction;
  /** For the late-update check; tests pass a fixed time. */
  now?: number;
  children: ReactNode;
}) {
  const self = dashboard(site.id);
  // A shared link names a card (#history): the page draws after load, so scroll to it here.
  useEffect(() => {
    if (!location.hash) return;
    let id: string;
    try {
      id = decodeURIComponent(location.hash.slice(1));
    } catch {
      return;
    }
    document.getElementById(id)?.scrollIntoView?.();
  }, []);
  const viewIds = site.views.map((v) => v.id);
  const search = new URLSearchParams(route.params);
  search.delete("question");
  const query = search.toString() ? "?" + search.toString() : "";
  const nav = (
    <>
      {PAGES.slice(0, 2).map(([page, label]) => (
        <PageLink key={page} href={pathOf(page, undefined, viewIds)} aria-current={route.page === page ? "page" : undefined}>
          {label}
        </PageLink>
      ))}
      <Reports site={site} />
      <PageLink href="/about" aria-current={route.page === "about" ? "page" : undefined}>
        About
      </PageLink>
    </>
  );

  return (
    <div className="shell">
      <div className="topbar">
        <div className="in">
          <a className="brand" href="https://forecastingresearch.org" aria-label="Forecasting Research Institute">
            <Wordmark />
          </a>
          <span className="rule" aria-hidden="true" />
          <Menu
            className="picker"
            label="FRI dashboards"
            button={
              <>
                {self.acronym} <Down />
              </>
            }
          >
            <Dashboards current={site.id} />
          </Menu>
          <span className="project">{self.acronym}</span>
          <nav className="nav" aria-label="Pages">
            {nav}
          </nav>
          <Download className="primary" href={download.href} saveAs={saveName(site, download)} file={download.file} disabled={download.disabled}>
            Download
          </Download>
          <PhoneMenu site={site} route={route} />
        </div>
      </div>
      <header className="band">
        <div className="in">
          <h1>
            {self.title}
            {facts.example && <span className="flag">Example data</span>}
          </h1>
          <p className="description">{site.description}</p>
          <Freshness site={site} facts={facts} now={now} />
        </div>
      </header>
      {route.page === "forecasts" && site.views.length > 1 && (
        <nav className="views" aria-label="Views">
          <div className="in">
            {site.views.map((v) => (
              <PageLink key={v.id} href={pathOf("forecasts", v.id, viewIds) + query} aria-current={route.view === v.id ? "page" : undefined}>
                {v.label}
              </PageLink>
            ))}
          </div>
        </nav>
      )}
      <main className="page">
        <div className="in">{children}</div>
      </main>
      <footer className="foot">
        <div className="in">
          <b>FRI dashboards</b>
          {visible(site.id).map((d) => (
            <a key={d.id} href={d.origin + "/"} aria-current={d.id === site.id ? "page" : undefined}>
              {d.acronym}
            </a>
          ))}
          {site.contact && <a href={"mailto:" + site.contact}>{site.contact}</a>}
          {site.credit && <span>{site.credit}</span>}
          {site.licence && (
            <span>
              Licence: <a href={site.licence.href}>{site.licence.label}</a>
            </span>
          )}
          <a href={site.repository}>Code</a>
          <a href="/release.json">Release record</a>
        </div>
      </footer>
    </div>
  );
}

function Dashboards({ current }: { current: string }) {
  return (
    <>
      {visible(current).map((d) => (
        <a key={d.id} href={d.origin + "/"} aria-current={d.id === current ? "page" : undefined}>
          {d.acronym} <small>{d.title}</small>
        </a>
      ))}
    </>
  );
}

/** The companion documents: none, one by its own name, or a Reports menu. */
function Reports({ site }: { site: Site }) {
  const [first, ...rest] = site.reports;
  if (!first) return null;
  if (!rest.length) return <a href={first.href}>{first.label} ↗</a>;
  return (
    <Menu
      label="Reports"
      align="right"
      button={
        <>
          Reports <Down />
        </>
      }
    >
      {site.reports.map((r) => (
        <a key={r.href} href={r.href}>
          {r.label} <small>↗</small>
        </a>
      ))}
    </Menu>
  );
}

/** "Last run 20 Nov 2026 · Runs weekly, Friday · 4 models". */
function Freshness({ site, facts, now }: { site: Site; facts: RunFacts; now: number }) {
  const days = facts.lastRun ? daysSince(facts.lastRun, now) : 0;
  const late = facts.lastRun != null && !facts.example && site.cadenceDays != null && days > site.cadenceDays;
  const dot = (
    <span className="dot" aria-hidden="true">
      ·
    </span>
  );
  return (
    <p className="fresh">
      <b>{facts.lastRun ? "Last run " + formatDate(facts.lastRun) : facts.example ? "Example run" : "No run yet"}</b>
      {late && (
        <>
          {dot}
          <span>{days} days ago</span>
          <span className="flag">Update is late</span>
        </>
      )}
      {dot}
      <span>{site.cadence}</span>
      {facts.models.length > 0 && (
        <>
          {dot}
          <Menu
            className="models"
            kind="dialog"
            label="Models in the latest run"
            button={
              <>
                {`${facts.models.length} ${facts.models.length === 1 ? "model" : "models"}`}
                <Info />
              </>
            }
          >
            {facts.models.map((m) => (
              <div className="mrow" key={m.label}>
                <span>{m.label}</span>
                {m.detail && <span>{m.detail}</span>}
              </div>
            ))}
            <p>The models in the latest run.</p>
            <PageLink href="/about">How the models are chosen</PageLink>
          </Menu>
        </>
      )}
    </p>
  );
}

/** Under 760px the nav folds into a sheet. */
function PhoneMenu({ site, route }: { site: Site; route: Route }) {
  const sheet = useRef<HTMLDialogElement>(null);
  const close = () => sheet.current?.close();
  return (
    <>
      <button type="button" className="burger" aria-label="Menu" onClick={() => sheet.current?.showModal()}>
        <MenuIcon />
      </button>
      <dialog
        ref={sheet}
        className="sheet"
        aria-label="Menu"
        onClick={(event) => (event.target === event.currentTarget || (event.target as Element).closest("a,button")) && close()}
      >
        <button type="button" className="close">
          Close
        </button>
        <h4>Pages</h4>
        {PAGES.map(([page, label]) => (
          <PageLink key={page} href={pathOf(page)} aria-current={route.page === page ? "page" : undefined}>
            {label}
          </PageLink>
        ))}
        {site.reports.map((r) => (
          <a key={r.href} href={r.href}>
            {r.label} ↗
          </a>
        ))}
        <h4>Dashboards</h4>
        <Dashboards current={site.id} />
      </dialog>
    </>
  );
}
