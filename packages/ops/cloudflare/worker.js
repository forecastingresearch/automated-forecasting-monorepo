/**
 * Cloudflare Worker serving verified static dashboard releases from R2.
 *
 * Storage layout inside the FRI_SITES R2 bucket:
 *   <dashboard>/current.json              -> active release manifest
 *   <dashboard>/releases/<release>.json   -> historical release manifests
 *   blobs/<sha256>                        -> content-addressed immutable files
 *
 * Security invariants:
 * - Only GET and HEAD are accepted.
 * - One Worker serves exactly one dashboard: the one named by env.DASHBOARD,
 *   which must be a known dashboard. The request hostname never selects the
 *   dashboard. A request for another dashboard's hostname is refused (421), so
 *   a custom domain attached to the wrong Worker serves nothing.
 * - Whether a dashboard is private is decided here, in code (PRIVATE_DASHBOARDS),
 *   not by configuration. A private dashboard always requires access, whatever
 *   env.REQUIRE_ACCESS says, and is never served with a public Cache-Control.
 *   env.REQUIRE_ACCESS === "true" can additionally protect a public dashboard;
 *   no setting can make a private one public.
 * - Access means a valid Cloudflare Access JWT (verified against
 *   env.ACCESS_TEAM_DOMAIN and env.ACCESS_AUD) or the operator preview bearer
 *   token if one is configured. If neither is configured, the Worker fails
 *   closed with 403.
 * - The active manifest must name the dashboard this Worker serves.
 * - Paths are resolved strictly against the active release manifest (no R2
 *   prefix traversal or arbitrary key lookup).
 */

import { adminsForDashboard } from "./admins.js";
import { renderStatsHtml } from "./stats_page.js";

export const HOST_DASHBOARDS = {
  "airo.forecastingresearch.org": "airo",
  "rsi.forecastingresearch.org": "rsi",
  "eeai.forecastingresearch.org": "eeai",
};

export const KNOWN_DASHBOARDS = new Set(["airo", "rsi", "eeai"]);
// Dashboards that must never be served without access. Keep in step with
// PRIVATE_DASHBOARDS in packages/ops/publish_r2.py.
export const PRIVATE_DASHBOARDS = new Set(["eeai"]);

const MANIFEST_CACHE_MS = 3000;
const JWKS_CACHE_MS = 5 * 60 * 1000;

const manifestCache = new Map();
const jwksCache = new Map();

function base64UrlToBytes(input) {
  const normalized = input.replace(/-/g, "+").replace(/_/g, "/");
  const pad = normalized.length % 4 ? "=".repeat(4 - (normalized.length % 4)) : "";
  const binary = atob(normalized + pad);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const enc = new TextEncoder();
  const ab = enc.encode(a);
  const bb = enc.encode(b);
  if (ab.length !== bb.length) return false;
  let diff = 0;
  for (let i = 0; i < ab.length; i += 1) {
    diff |= ab[i] ^ bb[i];
  }
  return diff === 0;
}

function getCookie(cookieHeader, name) {
  if (!cookieHeader) return null;
  for (const part of cookieHeader.split(";")) {
    const idx = part.indexOf("=");
    if (idx === -1) continue;
    const k = part.slice(0, idx).trim();
    if (k === name) return part.slice(idx + 1).trim();
  }
  return null;
}

async function getJwks(teamDomain) {
  const now = Date.now();
  const cached = jwksCache.get(teamDomain);
  if (cached && now - cached.at < JWKS_CACHE_MS) {
    return cached.keys;
  }
  const url = `https://${teamDomain}/cdn-cgi/access/certs`;
  const resp = await fetch(url, { cf: { cacheTtl: 300 } });
  if (!resp.ok) {
    throw new Error(`Failed to fetch Cloudflare Access JWKS (${resp.status})`);
  }
  const data = await resp.json();
  const keys = Array.isArray(data.keys) ? data.keys : [];
  jwksCache.set(teamDomain, { at: now, keys });
  return keys;
}

async function verifyAccessJwt(jwt, teamDomain, expectedAud) {
  const parts = jwt.split(".");
  if (parts.length !== 3) return { ok: false };
  let header;
  let payload;
  try {
    header = JSON.parse(new TextDecoder().decode(base64UrlToBytes(parts[0])));
    payload = JSON.parse(new TextDecoder().decode(base64UrlToBytes(parts[1])));
  } catch {
    return { ok: false };
  }
  if (header.alg !== "RS256" || !header.kid) return { ok: false };

  const nowSec = Math.floor(Date.now() / 1000);
  if (typeof payload.exp !== "number" || payload.exp <= nowSec) return { ok: false };
  if (typeof payload.nbf === "number" && payload.nbf > nowSec + 30) return { ok: false };

  const expectedIss = `https://${teamDomain}`;
  if (payload.iss !== expectedIss) return { ok: false };

  const aud = payload.aud;
  const audOk = Array.isArray(aud) ? aud.includes(expectedAud) : aud === expectedAud;
  if (!audOk) return { ok: false };

  const keys = await getJwks(teamDomain);
  const jwk = keys.find((k) => k.kid === header.kid);
  if (!jwk) return { ok: false };

  const cryptoKey = await crypto.subtle.importKey(
    "jwk",
    jwk,
    { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
    false,
    ["verify"],
  );
  const signingInput = new TextEncoder().encode(`${parts[0]}.${parts[1]}`);
  const signature = base64UrlToBytes(parts[2]);
  const valid = await crypto.subtle.verify("RSASSA-PKCS1-v1_5", cryptoKey, signature, signingInput);
  return valid ? { ok: true, payload } : { ok: false };
}

export function requiresAccess(dashboard, env) {
  if (PRIVATE_DASHBOARDS.has(dashboard)) return true;
  return String(env.REQUIRE_ACCESS || "").trim().toLowerCase() === "true";
}

async function checkAccess(request, env, dashboard) {
  if (!requiresAccess(dashboard, env)) {
    return { allowed: true, mode: "public" };
  }

  // Optional verifier / operator preview bearer token (Worker secret).
  const previewSecret = env.PREVIEW_BEARER_TOKEN || "";
  if (previewSecret) {
    const authHeader = request.headers.get("Authorization") || "";
    const headerToken = request.headers.get("X-Preview-Token") || "";
    const bearer = authHeader.startsWith("Bearer ") ? authHeader.slice(7).trim() : "";
    if ((bearer && timingSafeEqual(bearer, previewSecret)) ||
        (headerToken && timingSafeEqual(headerToken, previewSecret))) {
      return { allowed: true, mode: "preview-token" };
    }
  }

  const teamDomain = (env.ACCESS_TEAM_DOMAIN || "").trim().replace(/^https?:\/\//, "").replace(/\/+$/, "");
  const aud = (env.ACCESS_AUD || "").trim();
  if (!teamDomain || !aud) {
    return { allowed: false, status: 403, message: "Access policy not yet configured." };
  }

  const jwt =
    request.headers.get("Cf-Access-Jwt-Assertion") ||
    getCookie(request.headers.get("Cookie"), "CF_Authorization");
  if (!jwt) {
    return { allowed: false, status: 401, message: "Authentication required." };
  }

  try {
    const result = await verifyAccessJwt(jwt, teamDomain, aud);
    if (!result.ok) {
      return { allowed: false, status: 403, message: "Invalid access token." };
    }
    return { allowed: true, mode: "cf-access" };
  } catch {
    return { allowed: false, status: 403, message: "Access verification failed." };
  }
}

/**
 * Strict Cloudflare Access JWT + declarative per-dashboard admin allowlist check for /stats.
 *
 * Always fails closed (never bypassed by REQUIRE_ACCESS=false, PREVIEW_BEARER_TOKEN,
 * or non-identity service tokens without an email claim).
 */
export async function checkStatsAccess(request, env, dashboard) {
  const teamDomain = (env.ACCESS_TEAM_DOMAIN || "").trim().replace(/^https?:\/\//, "").replace(/\/+$/, "");
  const statsAud = (env.STATS_ACCESS_AUD || "").trim();
  if (!teamDomain || !statsAud) {
    return { allowed: false, status: 403, message: "Stats access not configured." };
  }

  const jwt =
    request.headers.get("Cf-Access-Jwt-Assertion") ||
    getCookie(request.headers.get("Cookie"), "CF_Authorization");
  if (!jwt) {
    return { allowed: false, status: 401, message: "Authentication required." };
  }

  let verified;
  try {
    verified = await verifyAccessJwt(jwt, teamDomain, statsAud);
  } catch {
    return { allowed: false, status: 403, message: "Access verification failed." };
  }
  if (!verified.ok) {
    return { allowed: false, status: 403, message: "Invalid access token." };
  }

  const rawEmail = verified.payload && typeof verified.payload.email === "string"
    ? verified.payload.email.trim().toLowerCase()
    : "";
  if (!rawEmail) {
    return { allowed: false, status: 403, message: "Admin email required." };
  }

  const admins = adminsForDashboard(dashboard, env.STATS_EXTRA_ADMINS || "");
  if (!admins.has(rawEmail)) {
    return { allowed: false, status: 403, message: `Admin access required for ${dashboard} /stats.` };
  }
  return { allowed: true, email: rawEmail };
}

/**
 * Return normalized subpath under /stats ("", "data.json", etc.), or null if not a /stats route.
 * Decodes and rejects traversal before matching so encoded/double-slash paths cannot bypass auth.
 */
export function matchStatsRoute(pathname) {
  let decoded;
  try {
    decoded = decodeURIComponent(pathname);
  } catch {
    return { invalid: true };
  }
  if (decoded.includes("\0") || decoded.includes("\\")) {
    return { invalid: true };
  }
  const parts = decoded.replace(/^\/+/, "").split("/").filter(Boolean);
  if (parts.some((p) => p === "." || p === "..")) {
    return { invalid: true };
  }
  if (parts.length === 0 || parts[0].toLowerCase() !== "stats") {
    return null;
  }
  return { subpath: parts.slice(1).join("/") };
}

/**
 * The dashboard this Worker serves, or the reason it serves nothing.
 * env.DASHBOARD is the only selector. A hostname that belongs to a dashboard
 * must belong to this one.
 */
export function resolveDashboard(request, env) {
  const dashboard = String(env.DASHBOARD || "").trim().toLowerCase();
  if (!KNOWN_DASHBOARDS.has(dashboard)) {
    return { error: "Dashboard not configured", status: 500 };
  }
  const host = new URL(request.url).hostname.toLowerCase();
  if (Object.prototype.hasOwnProperty.call(HOST_DASHBOARDS, host) && HOST_DASHBOARDS[host] !== dashboard) {
    return { error: "Misdirected Request", status: 421 };
  }
  return { dashboard };
}

/**
 * Parse a Range header against a known object size.
 * Returns null to serve the whole object (no header, another unit, several
 * ranges, or bad syntax, which RFC 9110 says to ignore), {unsatisfiable: true}
 * for 416, or {offset, length} for one satisfiable range.
 */
export function parseRange(header, size) {
  if (!header) return null;
  const match = /^bytes=(\d*)-(\d*)$/.exec(header.trim());
  if (!match) return null;
  const [, first, last] = match;
  if (first === "" && last === "") return null;
  if (first === "") {
    const suffix = Number(last);
    if (!Number.isSafeInteger(suffix)) return null;
    if (suffix === 0 || size === 0) return { unsatisfiable: true };
    const length = Math.min(suffix, size);
    return { offset: size - length, length };
  }
  const start = Number(first);
  if (!Number.isSafeInteger(start)) return null;
  let end = size - 1;
  if (last !== "") {
    const requested = Number(last);
    if (!Number.isSafeInteger(requested) || requested < start) return null;
    end = Math.min(requested, size - 1);
  }
  if (start >= size) return { unsatisfiable: true };
  return { offset: start, length: end - start + 1 };
}

export function normalizePath(pathname) {
  let decoded;
  try {
    decoded = decodeURIComponent(pathname);
  } catch {
    return null;
  }
  if (decoded.includes("\0") || decoded.includes("\\")) return null;
  const trimmed = decoded.replace(/^\/+/, "");
  const parts = trimmed.split("/").filter(Boolean);
  if (parts.some((p) => p === "." || p === "..")) return null;
  if (pathname.endsWith("/") || parts.length === 0) {
    return [...parts, "index.html"].join("/");
  }
  return parts.join("/");
}

async function loadManifest(bucket, dashboard, bypassCache) {
  const now = Date.now();
  const cached = manifestCache.get(dashboard);
  if (!bypassCache && cached && now - cached.at < MANIFEST_CACHE_MS) {
    return cached.manifest;
  }
  const obj = await bucket.get(`${dashboard}/current.json`);
  if (!obj) return null;
  const manifest = await obj.json();
  if (!manifest || typeof manifest !== "object" || !manifest.files || typeof manifest.files !== "object") {
    return null;
  }
  // A manifest published for another dashboard is never served from here.
  if (manifest.dashboard !== dashboard) {
    return null;
  }
  manifestCache.set(dashboard, { at: now, manifest });
  return manifest;
}

function cacheControlFor(relPath, isPrivate) {
  if (isPrivate) {
    return "private, no-store";
  }
  if (relPath === "index.html" || relPath.endsWith("/index.html") || relPath === "release.json") {
    return "public, max-age=0, must-revalidate";
  }
  if (relPath.endsWith(".csv") || relPath.endsWith(".zip") || relPath.endsWith(".json")) {
    return "public, max-age=300";
  }
  return "public, max-age=86400";
}

function applySecurityHeaders(headers, hostname, isPrivate) {
  headers.set("X-Content-Type-Options", "nosniff");
  headers.set("Referrer-Policy", "strict-origin-when-cross-origin");
  if (isPrivate || hostname.endsWith(".workers.dev")) {
    headers.set("X-Robots-Tag", "noindex, nofollow");
  }
}

export default {
  async fetch(request, env) {
    if (request.method !== "GET" && request.method !== "HEAD") {
      return new Response("Method Not Allowed", {
        status: 405,
        headers: { Allow: "GET, HEAD" },
      });
    }

    const url = new URL(request.url);
    const resolved = resolveDashboard(request, env);
    if (resolved.error) {
      const headers = new Headers({ "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store" });
      applySecurityHeaders(headers, url.hostname, true);
      return new Response(resolved.error, { status: resolved.status, headers });
    }
    const dashboard = resolved.dashboard;
    const isPrivate = requiresAccess(dashboard, env);

    const statsRoute = matchStatsRoute(url.pathname);
    if (statsRoute && statsRoute.invalid) {
      return new Response("Bad Request", { status: 400 });
    }
    if (statsRoute) {
      const statsAccess = await checkStatsAccess(request, env, dashboard);
      if (!statsAccess.allowed) {
        const headers = new Headers({
          "Content-Type": "text/plain; charset=utf-8",
          "Cache-Control": "private, no-store",
        });
        applySecurityHeaders(headers, url.hostname, true);
        return new Response(statsAccess.message, { status: statsAccess.status, headers });
      }
      if (statsRoute.subpath === "") {
        const html = renderStatsHtml(dashboard, statsAccess.email);
        const headers = new Headers({
          "Content-Type": "text/html; charset=utf-8",
          "Cache-Control": "private, no-store",
          "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'",
        });
        applySecurityHeaders(headers, url.hostname, true);
        return new Response(request.method === "HEAD" ? null : html, { status: 200, headers });
      }
      if (statsRoute.subpath === "data.json") {
        const obj = await env.FRI_SITES.get(`${dashboard}/stats.json`);
        if (!obj) {
          const headers = new Headers({
            "Content-Type": "application/json; charset=utf-8",
            "Cache-Control": "private, no-store",
          });
          applySecurityHeaders(headers, url.hostname, true);
          return new Response(JSON.stringify({ error: "Stats not yet published" }), { status: 404, headers });
        }
        const headers = new Headers({
          "Content-Type": "application/json; charset=utf-8",
          "Cache-Control": "private, no-store",
        });
        applySecurityHeaders(headers, url.hostname, true);
        return new Response(request.method === "HEAD" ? null : obj.body, { status: 200, headers });
      }
      const headers = new Headers({
        "Content-Type": "text/plain; charset=utf-8",
        "Cache-Control": "private, no-store",
      });
      applySecurityHeaders(headers, url.hostname, true);
      return new Response("Not Found", { status: 404, headers });
    }

    const access = await checkAccess(request, env, dashboard);
    if (!access.allowed) {
      const headers = new Headers({ "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "private, no-store" });
      applySecurityHeaders(headers, url.hostname, true);
      return new Response(access.message, { status: access.status, headers });
    }

    const relPath = normalizePath(url.pathname);
    if (!relPath) {
      return new Response("Bad Request", { status: 400 });
    }

    // Bypass in-isolate manifest cache for release.json checks and index loads
    // so deploy verification and rollbacks see the latest pointer immediately.
    const bypassCache =
      relPath === "release.json" ||
      relPath === "index.html" ||
      request.headers.get("Cache-Control") === "no-cache";
    const manifest = await loadManifest(env.FRI_SITES, dashboard, bypassCache);
    if (!manifest) {
      return new Response("No active publication", { status: 503 });
    }

    const files = manifest.files;
    const has = (key) => Object.prototype.hasOwnProperty.call(files, key);
    const entry = has(relPath) ? files[relPath] : undefined;
    const resolvedPath = relPath;
    if (!entry && !url.pathname.endsWith("/")) {
      const dirIndex = `${relPath}/index.html`;
      if (has(dirIndex)) {
        return Response.redirect(`${url.origin}${url.pathname}/${url.search}`, 301);
      }
    }
    if (!entry || typeof entry.sha256 !== "string" || !/^[0-9a-f]{64}$/.test(entry.sha256)) {
      return new Response("Not Found", { status: 404 });
    }

    const etag = `"${entry.sha256}"`;
    const ifNoneMatch = request.headers.get("If-None-Match");
    if (ifNoneMatch && (ifNoneMatch === etag || ifNoneMatch === `W/${etag}`)) {
      const headers = new Headers({
        ETag: etag,
        "Cache-Control": cacheControlFor(resolvedPath, isPrivate),
      });
      applySecurityHeaders(headers, url.hostname, isPrivate);
      return new Response(null, { status: 304, headers });
    }

    const blobKey = `blobs/${entry.sha256}`;
    if (request.method === "HEAD") {
      const headObj = await env.FRI_SITES.head(blobKey);
      if (!headObj) {
        return new Response("Publication blob missing", { status: 503 });
      }
      const headers = new Headers({
        "Content-Type": entry.content_type || "application/octet-stream",
        "Content-Length": String(headObj.size),
        "Accept-Ranges": "bytes",
        ETag: etag,
        "Cache-Control": cacheControlFor(resolvedPath, isPrivate),
        "X-FRI-Release": String(manifest.release || ""),
      });
      applySecurityHeaders(headers, url.hostname, isPrivate);
      return new Response(null, { status: 200, headers });
    }

    const baseHeaders = () => {
      const headers = new Headers({
        "Content-Type": entry.content_type || "application/octet-stream",
        "Accept-Ranges": "bytes",
        ETag: etag,
        "Cache-Control": cacheControlFor(resolvedPath, isPrivate),
        "X-FRI-Release": String(manifest.release || ""),
      });
      applySecurityHeaders(headers, url.hostname, isPrivate);
      return headers;
    };

    // The range is worked out here from the object's real size and passed to
    // R2 as an explicit offset and length, so the status, Content-Range and
    // Content-Length never depend on how R2 describes the range it returned
    // (a suffix request can come back as {suffix: N}).
    let range = null;
    const rangeHeader = request.headers.get("Range");
    const ifRange = request.headers.get("If-Range");
    if (rangeHeader && (!ifRange || ifRange === etag)) {
      let size = entry.size;
      if (!Number.isSafeInteger(size) || size < 0) {
        const headObj = await env.FRI_SITES.head(blobKey);
        if (!headObj) {
          return new Response("Publication blob missing", { status: 503 });
        }
        size = headObj.size;
      }
      range = parseRange(rangeHeader, size);
      if (range && range.unsatisfiable) {
        const headers = baseHeaders();
        headers.delete("Content-Type");
        headers.set("Content-Range", `bytes */${size}`);
        return new Response(null, { status: 416, headers });
      }
      if (range) range.size = size;
    }

    const obj = await env.FRI_SITES.get(
      blobKey,
      range ? { range: { offset: range.offset, length: range.length } } : undefined,
    );
    if (!obj) {
      return new Response("Publication blob missing", { status: 503 });
    }

    const headers = baseHeaders();
    let status = 200;
    if (range) {
      if (obj.size !== range.size) {
        // The blob is not the size the range was computed for; do not send a mislabelled part.
        return new Response("Publication blob does not match its manifest", { status: 503 });
      }
      const end = range.offset + range.length - 1;
      headers.set("Content-Range", `bytes ${range.offset}-${end}/${range.size}`);
      headers.set("Content-Length", String(range.length));
      status = 206;
    } else {
      headers.set("Content-Length", String(obj.size));
    }

    return new Response(obj.body, { status, headers });
  },
};
