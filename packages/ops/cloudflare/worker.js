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
 * - Paths are resolved strictly against the active release manifest (no R2
 *   prefix traversal or arbitrary key lookup).
 * - When env.REQUIRE_ACCESS === "true" (e.g. EEAI), requests MUST present a
 *   valid Cloudflare Access JWT (verified against env.ACCESS_TEAM_DOMAIN and
 *   env.ACCESS_AUD) or an explicit operator preview bearer token if configured.
 *   If neither is configured, the Worker fails closed with 403.
 */

const HOST_DASHBOARDS = {
  "airo.forecastingresearch.org": "airo",
  "rsi.forecastingresearch.org": "rsi",
  "eeai.forecastingresearch.org": "eeai",
};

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
  if (parts.length !== 3) return false;
  let header;
  let payload;
  try {
    header = JSON.parse(new TextDecoder().decode(base64UrlToBytes(parts[0])));
    payload = JSON.parse(new TextDecoder().decode(base64UrlToBytes(parts[1])));
  } catch {
    return false;
  }
  if (header.alg !== "RS256" || !header.kid) return false;

  const nowSec = Math.floor(Date.now() / 1000);
  if (typeof payload.exp !== "number" || payload.exp <= nowSec) return false;
  if (typeof payload.nbf === "number" && payload.nbf > nowSec + 30) return false;

  const expectedIss = `https://${teamDomain}`;
  if (payload.iss !== expectedIss) return false;

  const aud = payload.aud;
  const audOk = Array.isArray(aud) ? aud.includes(expectedAud) : aud === expectedAud;
  if (!audOk) return false;

  const keys = await getJwks(teamDomain);
  const jwk = keys.find((k) => k.kid === header.kid);
  if (!jwk) return false;

  const cryptoKey = await crypto.subtle.importKey(
    "jwk",
    jwk,
    { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
    false,
    ["verify"],
  );
  const signingInput = new TextEncoder().encode(`${parts[0]}.${parts[1]}`);
  const signature = base64UrlToBytes(parts[2]);
  return crypto.subtle.verify("RSASSA-PKCS1-v1_5", cryptoKey, signature, signingInput);
}

async function checkAccess(request, env) {
  if (String(env.REQUIRE_ACCESS || "").toLowerCase() !== "true") {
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
    const valid = await verifyAccessJwt(jwt, teamDomain, aud);
    if (!valid) {
      return { allowed: false, status: 403, message: "Invalid access token." };
    }
    return { allowed: true, mode: "cf-access" };
  } catch {
    return { allowed: false, status: 403, message: "Access verification failed." };
  }
}

function resolveDashboard(request, env) {
  const host = new URL(request.url).hostname.toLowerCase();
  if (Object.prototype.hasOwnProperty.call(HOST_DASHBOARDS, host)) {
    return HOST_DASHBOARDS[host];
  }
  return (env.DASHBOARD || "").trim().toLowerCase();
}

function normalizePath(pathname) {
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
  if (!manifest || typeof manifest !== "object" || typeof manifest.files !== "object") {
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
    const isPrivate = String(env.REQUIRE_ACCESS || "").toLowerCase() === "true";

    const access = await checkAccess(request, env);
    if (!access.allowed) {
      const headers = new Headers({ "Content-Type": "text/plain; charset=utf-8" });
      applySecurityHeaders(headers, url.hostname, true);
      return new Response(access.message, { status: access.status, headers });
    }

    const dashboard = resolveDashboard(request, env);
    if (!dashboard) {
      return new Response("Dashboard not configured", { status: 404 });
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

    let entry = manifest.files[relPath];
    let resolvedPath = relPath;
    if (!entry && !url.pathname.endsWith("/")) {
      const dirIndex = `${relPath}/index.html`;
      if (manifest.files[dirIndex]) {
        return Response.redirect(`${url.origin}${url.pathname}/${url.search}`, 301);
      }
    }
    if (!entry || typeof entry.sha256 !== "string") {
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

    const hasRange = request.headers.has("Range");
    const obj = await env.FRI_SITES.get(blobKey, hasRange ? { range: request.headers } : undefined);
    if (!obj) {
      return new Response("Publication blob missing", { status: 503 });
    }

    const headers = new Headers({
      "Content-Type": entry.content_type || "application/octet-stream",
      "Accept-Ranges": "bytes",
      ETag: etag,
      "Cache-Control": cacheControlFor(resolvedPath, isPrivate),
      "X-FRI-Release": String(manifest.release || ""),
    });
    applySecurityHeaders(headers, url.hostname, isPrivate);

    let status = 200;
    if (hasRange && obj.range && typeof obj.range.offset === "number" && typeof obj.range.length === "number") {
      const start = obj.range.offset;
      const length = obj.range.length;
      const end = start + length - 1;
      headers.set("Content-Range", `bytes ${start}-${end}/${obj.size}`);
      headers.set("Content-Length", String(length));
      status = 206;
    } else {
      headers.set("Content-Length", String(obj.size));
    }

    return new Response(obj.body, { status, headers });
  },
};
