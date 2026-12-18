// Unit tests for worker.js: node --test packages/ops/cloudflare/worker.test.mjs
// No network and no Cloudflare account: R2 and the Access JWKS endpoint are fakes.
import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { readFileSync } from "node:fs";
import { test } from "node:test";

if (!globalThis.crypto) globalThis.crypto = webcrypto; // Node 18

const { default: worker, parseRange, normalizePath, requiresAccess, PRIVATE_DASHBOARDS } = await import("./worker.js");
const { DASHBOARD_ADMINS } = await import("./admins.js");

const TEAM = "fri-test.cloudflareaccess.com";
const AUD = "aud-eeai-0123456789";
const SHA = (char) => char.repeat(64);
const BODY = "0123456789abcdefghij"; // 20 bytes

/** R2 bucket fake. Reports a suffix read the way R2 may: {suffix: N}, never offset/length. */
class FakeBucket {
  constructor() {
    this.objects = new Map();
    this.gets = [];
  }
  put(key, value) {
    this.objects.set(key, typeof value === "string" ? value : JSON.stringify(value));
  }
  async head(key) {
    if (!this.objects.has(key)) return null;
    return { size: Buffer.byteLength(this.objects.get(key)) };
  }
  async get(key, options) {
    this.gets.push({ key, options });
    if (!this.objects.has(key)) return null;
    const bytes = Buffer.from(this.objects.get(key));
    let body = bytes;
    let range;
    const asked = options && options.range;
    if (asked instanceof Headers) {
      throw new Error("the Worker must pass an explicit range, never the request headers");
    }
    if (asked) {
      if (typeof asked.suffix === "number") {
        body = bytes.subarray(bytes.length - asked.suffix);
        range = { suffix: asked.suffix };
      } else {
        body = bytes.subarray(asked.offset, asked.offset + asked.length);
        range = { offset: asked.offset, length: asked.length };
      }
    }
    return { size: bytes.length, range, body, json: async () => JSON.parse(bytes.toString()) };
  }
}

function manifest(dashboard, extra = {}) {
  return {
    format: 2,
    dashboard,
    release: `${dashboard}-r1`,
    files: {
      "index.html": { sha256: SHA("a"), size: BODY.length, content_type: "text/html; charset=utf-8" },
      "release.json": { sha256: SHA("b"), size: 2, content_type: "application/json; charset=utf-8" },
      "data/forecasts.csv": { sha256: SHA("c"), size: BODY.length, content_type: "text/csv; charset=utf-8" },
      "docs/index.html": { sha256: SHA("a"), size: BODY.length, content_type: "text/html; charset=utf-8" },
      ...extra,
    },
  };
}

/** One shared bucket holding every dashboard: the worst case for a misrouted Worker. */
function sharedBucket() {
  const bucket = new FakeBucket();
  for (const dashboard of ["airo", "rsi", "eeai"]) bucket.put(`${dashboard}/current.json`, manifest(dashboard));
  bucket.put(`blobs/${SHA("a")}`, BODY);
  bucket.put(`blobs/${SHA("b")}`, "{}");
  bucket.put(`blobs/${SHA("c")}`, BODY);
  return bucket;
}

// Unique host per request so the Worker's in-isolate manifest cache never serves another test's data.
const get = (env, url, headers = {}, method = "GET") =>
  worker.fetch(new Request(url, { method, headers: { "Cache-Control": "no-cache", ...headers } }), env);

const AIRO = { DASHBOARD: "airo", REQUIRE_ACCESS: "false" };
const EEAI = { DASHBOARD: "eeai", REQUIRE_ACCESS: "true", ACCESS_TEAM_DOMAIN: TEAM, ACCESS_AUD: AUD };

// ---- Access JWT helpers -------------------------------------------------

const b64url = (bytes) => Buffer.from(bytes).toString("base64url");
const keyPair = await crypto.subtle.generateKey(
  { name: "RSASSA-PKCS1-v1_5", modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: "SHA-256" },
  true,
  ["sign", "verify"],
);
const otherPair = await crypto.subtle.generateKey(
  { name: "RSASSA-PKCS1-v1_5", modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: "SHA-256" },
  true,
  ["sign", "verify"],
);
const publicJwk = { ...(await crypto.subtle.exportKey("jwk", keyPair.publicKey)), kid: "key-1", alg: "RS256", use: "sig" };

const realFetch = globalThis.fetch;
let jwksFetches = 0;
globalThis.fetch = async (input) => {
  const url = typeof input === "string" ? input : input.url;
  if (url === `https://${TEAM}/cdn-cgi/access/certs`) {
    jwksFetches += 1;
    return new Response(JSON.stringify({ keys: [publicJwk] }), { status: 200 });
  }
  throw new Error(`unexpected outbound fetch in a unit test: ${url}`);
};
test.after(() => {
  globalThis.fetch = realFetch;
});

async function jwt(claims = {}, { header = {}, key = keyPair.privateKey, signature } = {}) {
  const now = Math.floor(Date.now() / 1000);
  const head = b64url(JSON.stringify({ alg: "RS256", kid: "key-1", typ: "JWT", ...header }));
  const payload = b64url(JSON.stringify({ iss: `https://${TEAM}`, aud: [AUD], exp: now + 600, nbf: now - 10, ...claims }));
  const sig = signature ?? b64url(await crypto.subtle.sign("RSASSA-PKCS1-v1_5", key, new TextEncoder().encode(`${head}.${payload}`)));
  return `${head}.${payload}.${sig}`;
}

const assertNotServed = async (response, statuses) => {
  assert.ok(statuses.includes(response.status), `status ${response.status}`);
  const text = await response.text();
  assert.ok(!text.includes(BODY), "dashboard content must not be in a refused response");
  assert.ok(!/public/i.test(response.headers.get("Cache-Control") || ""), "a refusal is never publicly cacheable");
};

// ---- Blocking 1: a public Worker can never serve the private dashboard ----

test("eeai is private in code, whatever REQUIRE_ACCESS says", () => {
  assert.ok(PRIVATE_DASHBOARDS.has("eeai"));
  for (const value of [undefined, "", "false", "FALSE", "0", "no", "true"]) {
    assert.equal(requiresAccess("eeai", { REQUIRE_ACCESS: value }), true, `REQUIRE_ACCESS=${value}`);
  }
  assert.equal(requiresAccess("airo", {}), false);
  assert.equal(requiresAccess("airo", { REQUIRE_ACCESS: "true" }), true);
});

test("a public Worker refuses the EEAI hostname even though the shared bucket holds EEAI", async () => {
  const bucket = sharedBucket();
  for (const env of [AIRO, { DASHBOARD: "rsi" }]) {
    for (const path of ["/", "/release.json", "/data/forecasts.csv"]) {
      const response = await get({ ...env, FRI_SITES: bucket }, `https://eeai.forecastingresearch.org${path}`);
      await assertNotServed(response, [421]);
    }
  }
  assert.ok(!bucket.gets.some((g) => g.key.startsWith("eeai/")), "eeai/current.json must never be read by a public Worker");
});

test("a Worker refuses every other dashboard's hostname", async () => {
  const bucket = sharedBucket();
  const response = await get({ ...AIRO, FRI_SITES: bucket }, "https://rsi.forecastingresearch.org/");
  assert.equal(response.status, 421);
  const eeaiOnAiroHost = await get({ ...EEAI, FRI_SITES: bucket }, "https://airo.forecastingresearch.org/", {
    "Cf-Access-Jwt-Assertion": await jwt(),
  });
  assert.equal(eeaiOnAiroHost.status, 421, "private content is not served on a public hostname even to a signed-in user");
});

test("the hostname never selects the dashboard: an unknown host serves env.DASHBOARD only", async () => {
  const bucket = sharedBucket();
  const response = await get({ ...AIRO, FRI_SITES: bucket }, "https://fri-airo.example.workers.dev/release.json");
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("X-FRI-Release"), "airo-r1");
  assert.match(response.headers.get("X-Robots-Tag"), /noindex/);
});

test("a missing or unknown DASHBOARD serves nothing", async () => {
  const bucket = sharedBucket();
  for (const dashboard of [undefined, "", "eeai2", "../eeai", "blobs"]) {
    for (const host of ["eeai.forecastingresearch.org", "airo.forecastingresearch.org", "x.workers.dev"]) {
      const response = await get({ DASHBOARD: dashboard, FRI_SITES: bucket }, `https://${host}/`);
      await assertNotServed(response, [500]);
    }
  }
  assert.equal(bucket.gets.length, 0);
});

test("an EEAI Worker with REQUIRE_ACCESS unset, false or misspelt still requires access", async () => {
  for (const value of [undefined, "", "false", "False", "ture"]) {
    const env = { ...EEAI, REQUIRE_ACCESS: value, FRI_SITES: sharedBucket() };
    if (value === undefined) delete env.REQUIRE_ACCESS;
    for (const host of ["eeai.forecastingresearch.org", "fri-eeai.example.workers.dev"]) {
      const response = await get(env, `https://${host}/`);
      await assertNotServed(response, [401]);
      assert.match(response.headers.get("X-Robots-Tag"), /noindex/);
    }
  }
});

test("an EEAI Worker with no Access settings at all fails closed", async () => {
  const response = await get({ DASHBOARD: "eeai", FRI_SITES: sharedBucket() }, "https://eeai.forecastingresearch.org/", {
    "Cf-Access-Jwt-Assertion": await jwt(),
  });
  await assertNotServed(response, [403]);
});

test("EEAI content is never publicly cacheable, on any response that carries it", async () => {
  const env = { ...EEAI, REQUIRE_ACCESS: "false", FRI_SITES: sharedBucket() };
  const auth = { "Cf-Access-Jwt-Assertion": await jwt() };
  const responses = [
    await get(env, "https://eeai.forecastingresearch.org/", auth),
    await get(env, "https://eeai.forecastingresearch.org/data/forecasts.csv", auth),
    await get(env, "https://eeai.forecastingresearch.org/data/forecasts.csv", auth, "HEAD"),
    await get(env, "https://eeai.forecastingresearch.org/data/forecasts.csv", { ...auth, Range: "bytes=0-3" }),
    await get(env, "https://eeai.forecastingresearch.org/", { ...auth, "If-None-Match": `"${SHA("a")}"` }),
  ];
  assert.deepEqual(responses.map((r) => r.status), [200, 200, 200, 206, 304]);
  for (const response of responses) {
    assert.equal(response.headers.get("Cache-Control"), "private, no-store");
    assert.match(response.headers.get("X-Robots-Tag"), /noindex/);
  }
});

test("a manifest published for another dashboard is not served", async () => {
  const bucket = sharedBucket();
  bucket.put("airo/current.json", manifest("eeai")); // EEAI's manifest copied over AIRO's pointer
  const response = await get({ ...AIRO, FRI_SITES: bucket }, "https://airo.forecastingresearch.org/");
  await assertNotServed(response, [503]);
});

test("public dashboards are served without credentials and with public caching", async () => {
  const response = await get({ ...AIRO, FRI_SITES: sharedBucket() }, "https://airo.forecastingresearch.org/");
  assert.equal(response.status, 200);
  assert.equal(await response.text(), BODY);
  assert.equal(response.headers.get("Cache-Control"), "public, max-age=0, must-revalidate");
  assert.equal(response.headers.get("X-Robots-Tag"), null);
});

// ---- Access JWT verification ---------------------------------------------

const eeaiGet = async (headers) => get({ ...EEAI, FRI_SITES: sharedBucket() }, "https://eeai.forecastingresearch.org/", headers);

test("a valid Access JWT is accepted from the header or the cookie", async () => {
  const token = await jwt();
  const byHeader = await eeaiGet({ "Cf-Access-Jwt-Assertion": token });
  assert.equal(byHeader.status, 200);
  assert.equal(await byHeader.text(), BODY);
  const byCookie = await eeaiGet({ Cookie: `other=1; CF_Authorization=${token}` });
  assert.equal(byCookie.status, 200);
  const stringAud = await eeaiGet({ "Cf-Access-Jwt-Assertion": await jwt({ aud: AUD }) });
  assert.equal(stringAud.status, 200);
  assert.ok(jwksFetches >= 1);
});

test("expired, not-yet-valid, wrong-audience and wrong-issuer JWTs are rejected", async () => {
  const now = Math.floor(Date.now() / 1000);
  const bad = {
    expired: { exp: now - 1 },
    "no exp": { exp: undefined },
    "string exp": { exp: String(now + 600) },
    "not yet valid": { nbf: now + 3600 },
    "wrong audience": { aud: ["someone-else"] },
    "wrong audience string": { aud: "someone-else" },
    "no audience": { aud: undefined },
    "wrong issuer": { iss: "https://attacker.cloudflareaccess.com" },
    "issuer without scheme": { iss: TEAM },
  };
  for (const [name, claims] of Object.entries(bad)) {
    const response = await eeaiGet({ "Cf-Access-Jwt-Assertion": await jwt(claims) });
    await assertNotServed(response, [403]);
    assert.equal(response.status, 403, name);
  }
});

test("unsigned, tampered, wrong-key and malformed JWTs are rejected", async () => {
  const good = await jwt();
  const [head, payload, sig] = good.split(".");
  const now = Math.floor(Date.now() / 1000);
  const forgedPayload = b64url(JSON.stringify({ iss: `https://${TEAM}`, aud: [AUD], exp: now + 99999 }));
  const cases = {
    "alg none, empty signature": await jwt({}, { header: { alg: "none" }, signature: "" }),
    "alg none, copied signature": await jwt({}, { header: { alg: "none" }, signature: sig }),
    "HS256": await jwt({}, { header: { alg: "HS256" } }),
    "empty signature": `${head}.${payload}.`,
    "garbage signature": `${head}.${payload}.${b64url("not a signature")}`,
    "payload swapped under a valid signature": `${head}.${forgedPayload}.${sig}`,
    "signed by another key": await jwt({}, { key: otherPair.privateKey }),
    "unknown kid": await jwt({}, { header: { kid: "key-2" } }),
    "no kid": await jwt({}, { header: { kid: undefined } }),
    "two segments": `${head}.${payload}`,
    "four segments": `${good}.x`,
    "not base64": "!!!.???.***",
    "not a jwt": "hello",
  };
  for (const [name, token] of Object.entries(cases)) {
    const response = await eeaiGet({ "Cf-Access-Jwt-Assertion": token });
    await assertNotServed(response, [403]);
    assert.equal(response.status, 403, name);
  }
});

test("no credentials is 401; the preview token works only when configured and exact", async () => {
  await assertNotServed(await eeaiGet({}), [401]);
  await assertNotServed(await eeaiGet({ Authorization: "Bearer anything" }), [401]);
  const env = { ...EEAI, PREVIEW_BEARER_TOKEN: "s3cret-preview", FRI_SITES: sharedBucket() };
  const url = "https://eeai.forecastingresearch.org/";
  assert.equal((await get(env, url, { Authorization: "Bearer s3cret-preview" })).status, 200);
  assert.equal((await get(env, url, { "X-Preview-Token": "s3cret-preview" })).status, 200);
  await assertNotServed(await get(env, url, { Authorization: "Bearer s3cret-previeW" }), [401]);
  await assertNotServed(await get(env, url, { Authorization: "Bearer " }), [401]);
});

// ---- Methods, paths --------------------------------------------------------

test("only GET and HEAD are accepted", async () => {
  for (const method of ["POST", "PUT", "DELETE", "PATCH", "OPTIONS"]) {
    const response = await worker.fetch(new Request("https://airo.forecastingresearch.org/", { method }), { ...AIRO, FRI_SITES: sharedBucket() });
    assert.equal(response.status, 405);
    assert.equal(response.headers.get("Allow"), "GET, HEAD");
  }
});

test("path normalisation", () => {
  assert.equal(normalizePath("/"), "index.html");
  assert.equal(normalizePath("/docs/"), "docs/index.html");
  assert.equal(normalizePath("//data//forecasts.csv"), "data/forecasts.csv");
  assert.equal(normalizePath("/a%20b.csv"), "a b.csv");
  for (const bad of ["/../eeai/current.json", "/a/../b", "/./a", "/%2e%2e/eeai/current.json", "/a/%2E%2E/b", "/a%5cb", "/a\\b", "/a%00b", "/%E0%A4%A"]) {
    assert.equal(normalizePath(bad), null, bad);
  }
  // An encoded slash decodes to a separator; the result is still only ever a manifest key.
  assert.equal(normalizePath("/data%2Fforecasts.csv"), "data/forecasts.csv");
});

test("only paths in the manifest are served; bucket keys are not reachable", async () => {
  const bucket = sharedBucket();
  const env = { ...AIRO, FRI_SITES: bucket };
  const host = "https://airo.forecastingresearch.org";
  const statuses = {};
  for (const path of ["/current.json", "/airo/current.json", "/eeai/current.json", `/blobs/${SHA("a")}`, "/missing.html",
    "/constructor", "/__proto__", "/toString", "/%2e%2e/eeai/current.json", "/a%5c..%5cb"]) {
    statuses[path] = (await get(env, host + path)).status;
  }
  assert.deepEqual([...new Set(Object.values(statuses))].sort(), [400, 404], JSON.stringify(statuses));
  assert.equal(statuses["/constructor"], 404);
  assert.ok(bucket.gets.every((g) => g.key === "airo/current.json"), "no blob or foreign manifest was read");
});

test("a directory without a trailing slash redirects; a manifest entry with a bad digest is not served", async () => {
  const bucket = sharedBucket();
  bucket.put("airo/current.json", manifest("airo", { "evil.txt": { sha256: "../eeai/current.json", size: 1 } }));
  const env = { ...AIRO, FRI_SITES: bucket };
  const redirect = await get(env, "https://airo.forecastingresearch.org/docs?x=1");
  assert.equal(redirect.status, 301);
  assert.equal(redirect.headers.get("Location"), "https://airo.forecastingresearch.org/docs/?x=1");
  assert.equal((await get(env, "https://airo.forecastingresearch.org/evil.txt")).status, 404);
});

test("HEAD, ETag revalidation and a missing blob", async () => {
  const bucket = sharedBucket();
  const env = { ...AIRO, FRI_SITES: bucket };
  const url = "https://airo.forecastingresearch.org/data/forecasts.csv";
  const head = await get(env, url, {}, "HEAD");
  assert.equal(head.status, 200);
  assert.equal(head.headers.get("Content-Length"), String(BODY.length));
  assert.equal(head.headers.get("ETag"), `"${SHA("c")}"`);
  assert.equal(await head.text(), "");
  assert.equal((await get(env, url, { "If-None-Match": `"${SHA("c")}"` })).status, 304);
  assert.equal((await get(env, url, { "If-None-Match": `"${SHA("d")}"` })).status, 200);
  bucket.objects.delete(`blobs/${SHA("c")}`);
  assert.equal((await get(env, url)).status, 503);
  assert.equal((await get(env, url, {}, "HEAD")).status, 503);
});

// ---- Range requests (review item 10) ---------------------------------------

test("parseRange", () => {
  assert.deepEqual(parseRange("bytes=0-4", 20), { offset: 0, length: 5 });
  assert.deepEqual(parseRange("bytes=5-", 20), { offset: 5, length: 15 });
  assert.deepEqual(parseRange("bytes=-5", 20), { offset: 15, length: 5 });
  assert.deepEqual(parseRange("bytes=-500", 20), { offset: 0, length: 20 });
  assert.deepEqual(parseRange("bytes=10-999", 20), { offset: 10, length: 10 });
  assert.deepEqual(parseRange("bytes=19-19", 20), { offset: 19, length: 1 });
  assert.deepEqual(parseRange("bytes=20-", 20), { unsatisfiable: true });
  assert.deepEqual(parseRange("bytes=20-25", 20), { unsatisfiable: true });
  assert.deepEqual(parseRange("bytes=-0", 20), { unsatisfiable: true });
  assert.deepEqual(parseRange("bytes=0-", 0), { unsatisfiable: true });
  for (const ignored of [null, "", "bytes=", "bytes=-", "bytes=5-2", "bytes=0-1,5-6", "items=0-4", "bytes=a-b", "bytes=1.5-2", "bytes= 0-4", "bytes=99999999999999999999-"]) {
    assert.equal(parseRange(ignored, 20), null, String(ignored));
  }
});

test("range responses carry the right status, Content-Range, Content-Length and bytes", async () => {
  const env = { ...AIRO, FRI_SITES: sharedBucket() };
  const url = "https://airo.forecastingresearch.org/data/forecasts.csv";
  const cases = [
    ["bytes=0-4", "bytes 0-4/20", "01234"],
    ["bytes=15-", "bytes 15-19/20", "fghij"],
    ["bytes=-5", "bytes 15-19/20", "fghij"], // suffix: the case R2 may report as {suffix: 5}
    ["bytes=-500", "bytes 0-19/20", BODY],
    ["bytes=10-999", "bytes 10-19/20", "abcdefghij"],
  ];
  for (const [range, contentRange, body] of cases) {
    const response = await get(env, url, { Range: range });
    assert.equal(response.status, 206, range);
    assert.equal(response.headers.get("Content-Range"), contentRange, range);
    assert.equal(response.headers.get("Content-Length"), String(body.length), range);
    assert.equal(await response.text(), body, range);
  }
});

test("unsatisfiable ranges are 416 and ignorable ranges are a correct 200", async () => {
  const bucket = sharedBucket();
  const env = { ...AIRO, FRI_SITES: bucket };
  const url = "https://airo.forecastingresearch.org/data/forecasts.csv";
  for (const range of ["bytes=20-", "bytes=999-1000", "bytes=-0"]) {
    bucket.gets.length = 0;
    const response = await get(env, url, { Range: range });
    assert.equal(response.status, 416, range);
    assert.equal(response.headers.get("Content-Range"), "bytes */20");
    assert.equal(await response.text(), "");
    assert.ok(!bucket.gets.some((g) => g.key.startsWith("blobs/")), "no body is fetched for a 416");
  }
  for (const range of ["bytes=0-1,5-6", "items=0-4", "bytes=5-2", "nonsense"]) {
    const response = await get(env, url, { Range: range });
    assert.equal(response.status, 200, range);
    assert.equal(response.headers.get("Content-Range"), null);
    assert.equal(response.headers.get("Content-Length"), "20");
    assert.equal(await response.text(), BODY);
  }
});

test("If-Range, a manifest without sizes, and a blob that does not match its manifest", async () => {
  const bucket = sharedBucket();
  const env = { ...AIRO, FRI_SITES: bucket };
  const url = "https://airo.forecastingresearch.org/data/forecasts.csv";
  assert.equal((await get(env, url, { Range: "bytes=0-4", "If-Range": `"${SHA("c")}"` })).status, 206);
  const stale = await get(env, url, { Range: "bytes=0-4", "If-Range": `"${SHA("d")}"` });
  assert.equal(stale.status, 200);
  assert.equal(await stale.text(), BODY);

  // Older manifest without sizes: the size comes from R2, and the answer is still exact.
  bucket.put("airo/current.json", manifest("airo", { "data/forecasts.csv": { sha256: SHA("c") } }));
  const suffix = await get(env, url, { Range: "bytes=-5" });
  assert.equal(suffix.status, 206);
  assert.equal(suffix.headers.get("Content-Range"), "bytes 15-19/20");
  assert.equal(await suffix.text(), "fghij");

  // Manifest claims 40 bytes, blob holds 20: never label a part with the wrong total.
  bucket.put("airo/current.json", manifest("airo", { "data/forecasts.csv": { sha256: SHA("c"), size: 40 } }));
  assert.equal((await get(env, url, { Range: "bytes=-5" })).status, 503);
});

// ---- /stats admin auth, isolation, and UI tests -------------------------

const STATS_AUD = "aud-stats-9876543210";

test("cloudflare/admins.js stays identical to packages/ops/dashboard_admins.json", () => {
  const fromJson = JSON.parse(readFileSync(new URL("../dashboard_admins.json", import.meta.url), "utf8"));
  assert.deepEqual(DASHBOARD_ADMINS, fromJson);
});

test("/stats fails closed on public and private dashboards when unconfigured, unauthenticated, or wrong AUD", async () => {
  const bucket = sharedBucket();
  bucket.put("airo/stats.json", { dashboard: "airo", summary: { total_cost_usd: 123.45 } });
  bucket.put("eeai/stats.json", { dashboard: "eeai", summary: { total_cost_usd: 20.4 } });

  // Public dashboard without STATS_ACCESS_AUD configured -> 403 fail closed
  for (const path of ["/stats", "/stats/", "/stats/data.json", "/STATS", "/%73tats/data.json", "//stats/data.json"]) {
    const resp = await get({ ...AIRO, FRI_SITES: bucket }, `https://airo.forecastingresearch.org${path}`);
    assert.equal(resp.status, 403, `unconfigured ${path}`);
    assert.equal(resp.headers.get("Cache-Control"), "private, no-store");
    assert.equal(resp.headers.get("X-Robots-Tag"), "noindex, nofollow");
  }

  // Stats JSON is NEVER reachable at a public path
  assert.equal((await get({ ...AIRO, FRI_SITES: bucket }, "https://airo.forecastingresearch.org/stats.json")).status, 404);

  // Configured but missing JWT -> 401; PREVIEW_BEARER_TOKEN must NOT bypass /stats
  const eeaiEnv = {
    ...EEAI,
    STATS_ACCESS_AUD: STATS_AUD,
    PREVIEW_BEARER_TOKEN: "secret-preview-token",
    FRI_SITES: bucket,
  };
  assert.equal((await get(eeaiEnv, "https://eeai.forecastingresearch.org/stats")).status, 401);
  assert.equal(
    (await get(eeaiEnv, "https://eeai.forecastingresearch.org/stats/data.json", {
      Authorization: "Bearer secret-preview-token",
    })).status,
    401,
  );

  // Replaying main EEAI site JWT (wrong AUD) on /stats -> 403
  const siteToken = await jwt({ email: "nick@forecastingresearch.org" }); // aud: [AUD]
  assert.equal(
    (await get(eeaiEnv, "https://eeai.forecastingresearch.org/stats", { "Cf-Access-Jwt-Assertion": siteToken })).status,
    403,
  );

  // Service token JWT (valid STATS_AUD, no email claim) -> 403
  const svcToken = await jwt({ aud: [STATS_AUD], common_name: "svc-token" });
  assert.equal(
    (await get(eeaiEnv, "https://eeai.forecastingresearch.org/stats/data.json", { "Cf-Access-Jwt-Assertion": svcToken })).status,
    403,
  );
});

test("/stats enforces per-dashboard admin allowlist and serves HTML + JSON cleanly", async () => {
  const bucket = sharedBucket();
  bucket.put("eeai/stats.json", { dashboard: "eeai", summary: { total_cost_usd: 20.4 } });
  bucket.put("airo/stats.json", { dashboard: "airo", summary: { total_cost_usd: 54.82 } });
  const airoEnv = { ...AIRO, ACCESS_TEAM_DOMAIN: TEAM, STATS_ACCESS_AUD: STATS_AUD, FRI_SITES: bucket };
  const eeaiEnv = { ...EEAI, STATS_ACCESS_AUD: STATS_AUD, FRI_SITES: bucket };
  const rsiEnv = { DASHBOARD: "rsi", REQUIRE_ACCESS: "false", ACCESS_TEAM_DOMAIN: TEAM, STATS_ACCESS_AUD: STATS_AUD, FRI_SITES: bucket };

  // Non-admin @forecastingresearch.org -> 403 everywhere
  const nonAdmin = await jwt({ aud: [STATS_AUD], email: "someone-else@forecastingresearch.org" });
  assert.equal((await get(eeaiEnv, "https://eeai.forecastingresearch.org/stats", { "Cf-Access-Jwt-Assertion": nonAdmin })).status, 403);
  assert.equal((await get(airoEnv, "https://airo.forecastingresearch.org/stats/data.json", { "Cf-Access-Jwt-Assertion": nonAdmin })).status, 403);

  // Otto is allowed on EEAI /stats, rejected on AIRO and RSI /stats
  const otto = await jwt({ aud: [STATS_AUD], email: "Otto@ForecastingResearch.org" });
  const eeaiHtml = await get(eeaiEnv, "https://eeai.forecastingresearch.org/stats", { "Cf-Access-Jwt-Assertion": otto });
  assert.equal(eeaiHtml.status, 200);
  assert.match(eeaiHtml.headers.get("Content-Type"), /text\/html/);
  assert.equal(eeaiHtml.headers.get("Cache-Control"), "private, no-store");
  assert.equal(eeaiHtml.headers.get("X-Robots-Tag"), "noindex, nofollow");
  const htmlBody = await eeaiHtml.text();
  assert.match(htmlBody, /EEAI — Economic Effects of AI/);
  assert.match(htmlBody, /otto@forecastingresearch\.org/);

  const eeaiJson = await get(eeaiEnv, "https://eeai.forecastingresearch.org/stats/data.json", { "Cf-Access-Jwt-Assertion": otto });
  assert.equal(eeaiJson.status, 200);
  assert.equal(eeaiJson.headers.get("Cache-Control"), "private, no-store");
  assert.deepEqual(await eeaiJson.json(), { dashboard: "eeai", summary: { total_cost_usd: 20.4 } });

  assert.equal((await get(airoEnv, "https://airo.forecastingresearch.org/stats", { "Cf-Access-Jwt-Assertion": otto })).status, 403);
  assert.equal((await get(rsiEnv, "https://rsi.forecastingresearch.org/stats", { "Cf-Access-Jwt-Assertion": otto })).status, 403);

  // Simas is allowed on RSI /stats, rejected on AIRO and EEAI /stats
  const simas = await jwt({ aud: [STATS_AUD], email: "Simas@ForecastingResearch.org" });
  const rsiHtml = await get(rsiEnv, "https://rsi.forecastingresearch.org/stats", { "Cf-Access-Jwt-Assertion": simas });
  assert.equal(rsiHtml.status, 200);
  assert.match(await rsiHtml.text(), /simas@forecastingresearch\.org/);
  assert.equal((await get(airoEnv, "https://airo.forecastingresearch.org/stats", { "Cf-Access-Jwt-Assertion": simas })).status, 403);
  assert.equal((await get(eeaiEnv, "https://eeai.forecastingresearch.org/stats", { "Cf-Access-Jwt-Assertion": simas })).status, 403);

  // Core admins (Nick, Ezra) + private STATS_EXTRA_ADMINS secret allowed across all dashboards
  const extraAdmin = "extra-admin@example.com";
  const airoWithExtra = { ...airoEnv, STATS_EXTRA_ADMINS: extraAdmin };
  const eeaiWithExtra = { ...eeaiEnv, STATS_EXTRA_ADMINS: extraAdmin };
  const rsiWithExtra = { ...rsiEnv, STATS_EXTRA_ADMINS: extraAdmin };

  for (const email of ["nick@forecastingresearch.org", "ezra@forecastingresearch.org", extraAdmin]) {
    const tok = await jwt({ aud: [STATS_AUD], email });
    assert.equal((await get(airoWithExtra, "https://airo.forecastingresearch.org/stats/data.json", { Cookie: `CF_Authorization=${tok}` })).status, 200, email);
    assert.equal((await get(eeaiWithExtra, "https://eeai.forecastingresearch.org/stats/", { "Cf-Access-Jwt-Assertion": tok })).status, 200, email);
    // RSI has no stats.json yet -> 404 JSON after auth succeeds
    const rsiResp = await get(rsiWithExtra, "https://rsi.forecastingresearch.org/stats/data.json", { "Cf-Access-Jwt-Assertion": tok });
    assert.equal(rsiResp.status, 404, email);
    assert.equal((await get(airoWithExtra, "https://airo.forecastingresearch.org/stats/unknown", { "Cf-Access-Jwt-Assertion": tok })).status, 404);
  }
  // Extra admin is NOT allowed when STATS_EXTRA_ADMINS is unset
  const extraTok = await jwt({ aud: [STATS_AUD], email: extraAdmin });
  assert.equal((await get(airoEnv, "https://airo.forecastingresearch.org/stats", { "Cf-Access-Jwt-Assertion": extraTok })).status, 403);
});
