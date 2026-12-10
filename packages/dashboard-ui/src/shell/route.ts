// The page address. Each dashboard is one page that reads its address:
// /forecasts[/<view>], /data and /about, with view settings in the query.
// The servers serve index.html at these paths (PAGE_ROUTE in
// packages/ops/production.py and packages/ops/cloudflare/worker.js).
//
// Pages, views and the question dialog add a Back step; settings such as a
// horizon replace the address without one.
import { useSyncExternalStore } from "react";

export type Page = "forecasts" | "data" | "about";

export interface Route {
  page: Page;
  /** The Forecasts view; the first view when the address names none. */
  view: string;
  params: URLSearchParams;
}

const PATH = /^\/(?:forecasts(?:\/([a-z0-9-]+))?|(data|about))\/?$/;

/** Read an address. Anything else, such as a file:// preview, is the Forecasts page. */
export function parseRoute(href: string, views: string[]): Route {
  const url = new URL(href, "http://page.invalid");
  const match = PATH.exec(url.pathname);
  const page = (match?.[2] as Page | undefined) ?? "forecasts";
  const view = match?.[1] && views.includes(match[1]) ? match[1] : views[0]!;
  return { page, view, params: url.searchParams };
}

/** The path of a page or view. The default view has none of its own. */
export function pathOf(page: Page, view?: string, views: string[] = []): string {
  if (page !== "forecasts") return "/" + page;
  return view && view !== views[0] ? "/forecasts/" + view : "/forecasts";
}

// The address, kept here as well as in the browser, so a preview that cannot
// change its address (a file:// page) still moves between pages.
let current = typeof location === "undefined" ? "/" : location.pathname + location.search;
const listeners = new Set<() => void>();
const notify = () => listeners.forEach((listener) => listener());

if (typeof window !== "undefined") {
  window.addEventListener("popstate", () => {
    current = location.pathname + location.search;
    notify();
  });
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** The current route, re-read on every navigation and on Back. */
export function useRoute(views: string[]): Route {
  const href = useSyncExternalStore(subscribe, () => current);
  return parseRoute(href, views);
}

/** Go to an address: a Back step unless `replace`. */
export function navigate(href: string, { replace = false, dialog = false } = {}) {
  if (href === current) return;
  current = href;
  try {
    const state = dialog ? { dialog: true } : null;
    if (replace) history.replaceState(state, "", href);
    else history.pushState(state, "", href);
  } catch {
    // A file:// page may not change its address; the page still follows `current`.
  }
  notify();
}

/** The current address with one query parameter set, or removed when null. */
export function withParam(key: string, value: string | null, href = current): string {
  const url = new URL(href, "http://page.invalid");
  if (value == null) url.searchParams.delete(key);
  else url.searchParams.set(key, value);
  return url.pathname + url.search;
}

/** Change a view setting: the address changes, with no Back step. */
export function setParam(key: string, value: string | null) {
  navigate(withParam(key, value), { replace: true });
}

/** Read a view setting: its value if it is one of `allowed`, else the fallback. To leave the fallback out of the address, set it as null. */
export function param<K extends string>(params: URLSearchParams, key: string, allowed: readonly K[], fallback: K): K {
  const value = params.get(key) as K;
  return allowed.includes(value) ? value : fallback;
}

/** Open the question dialog: a Back step, so Back closes it. A step to another question inside it adds none. */
export function openQuestion(id: string) {
  const stepping = new URL(current, "http://page.invalid").searchParams.has("question");
  // A dialog that opened with the address has no Back step of its own, and a step keeps it so.
  navigate(withParam("question", id), { replace: stepping, dialog: !stepping || Boolean(globalThis.history?.state?.dialog) });
}

/** Close the question dialog: undo its Back step, or drop it from an address that opened with it. */
export function closeQuestion() {
  const closed = withParam("question", null);
  if (!globalThis.history?.state?.dialog) return navigate(closed, { replace: true });
  // The page closes the dialog now; Back's popstate arrives later with the same address.
  current = closed;
  notify();
  history.back();
}
