// Thin Cloudflare-for-SaaS router Worker for FRI forecasting dashboards.
//
// Cloudflare Worker Routes reject external custom hostnames (such as
// airo.forecastingresearch.org/*) when forecastingresearch.org is managed
// outside Cloudflare. Instead, Cloudflare for SaaS routes custom hostnames
// through FRI's utility zone, where a `*/*` route invokes this Worker.
//
// Isolation invariants:
// - This Worker holds NO R2 bucket bindings and NO Access secrets.
// - Each known dashboard hostname is forwarded unmodified via a Cloudflare
//   Service Binding to its dedicated dashboard Worker (`fri-airo`, `fri-rsi`,
//   `fri-eeai`), preserving 1-Worker-per-dashboard and separate-bucket
//   (`fri-sites` vs `fri-sites-private`) isolation enforced in worker.js.
// - Unknown hostnames (including the utility domain, fallback origin, and
//   arbitrary Host headers) return 404 with no-store/noindex headers.
// - Missing Service Bindings fail closed with 500 and never fall back to
//   another Worker.

import { HOST_DASHBOARDS } from "./worker.js";

export const SERVICE_BINDINGS = {
  airo: "FRI_AIRO",
  rsi: "FRI_RSI",
  eeai: "FRI_EEAI",
};

function refusalResponse(status, message) {
  return new Response(message, {
    status,
    headers: {
      "Content-Type": "text/plain; charset=utf-8",
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
      "Referrer-Policy": "strict-origin-when-cross-origin",
      "X-Robots-Tag": "noindex, nofollow",
    },
  });
}

/**
 * Resolve a request's hostname to its dashboard and Service Binding name,
 * or null if the hostname is not one of the known dashboard hostnames.
 */
export function resolveTarget(request) {
  const host = new URL(request.url).hostname.toLowerCase();
  if (!Object.prototype.hasOwnProperty.call(HOST_DASHBOARDS, host)) {
    return null;
  }
  const dashboard = HOST_DASHBOARDS[host];
  if (!Object.prototype.hasOwnProperty.call(SERVICE_BINDINGS, dashboard)) {
    return null;
  }
  return { dashboard, bindingName: SERVICE_BINDINGS[dashboard] };
}

export default {
  async fetch(request, env) {
    const target = resolveTarget(request);
    if (!target) {
      return refusalResponse(404, "Not Found");
    }
    const service = env && env[target.bindingName];
    if (!service || typeof service.fetch !== "function") {
      return refusalResponse(500, "Service binding not configured");
    }
    return service.fetch(request);
  },
};
