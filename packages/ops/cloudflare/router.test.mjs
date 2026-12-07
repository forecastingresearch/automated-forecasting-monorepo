// Unit and integration tests for router.js: node --test packages/ops/cloudflare/router.test.mjs
// No network and no Cloudflare account: Service Bindings and R2 buckets are fakes.
import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import { test } from "node:test";

if (!globalThis.crypto) globalThis.crypto = webcrypto; // Node 18

const { default: router, resolveTarget, SERVICE_BINDINGS } = await import("./router.js");
const { default: worker, HOST_DASHBOARDS } = await import("./worker.js");

const SHA = (char) => char.repeat(64);

class FakeService {
  constructor(name, respond) {
    this.name = name;
    this.requests = [];
    this.respond = respond || ((req) => new Response(`served-by:${this.name}:${new URL(req.url).pathname}`, { status: 200 }));
  }
  async fetch(request) {
    this.requests.push(request);
    return this.respond(request);
  }
}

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
  async get(key) {
    this.gets.push(key);
    if (!this.objects.has(key)) return null;
    const bytes = Buffer.from(this.objects.get(key));
    return { size: bytes.length, body: bytes, json: async () => JSON.parse(bytes.toString()) };
  }
}

function makeEnv() {
  return {
    FRI_AIRO: new FakeService("fri-airo"),
    FRI_RSI: new FakeService("fri-rsi"),
    FRI_EEAI: new FakeService("fri-eeai"),
  };
}

test("every known dashboard hostname maps to its dedicated Service Binding", () => {
  for (const [host, dashboard] of Object.entries(HOST_DASHBOARDS)) {
    const target = resolveTarget(new Request(`https://${host}/`));
    assert.deepEqual(target, { dashboard, bindingName: SERVICE_BINDINGS[dashboard] });
  }
  assert.deepEqual(SERVICE_BINDINGS, { airo: "FRI_AIRO", rsi: "FRI_RSI", eeai: "FRI_EEAI" });
});

test("known hostnames dispatch only to their own Service Binding, preserving method, URL and headers", async () => {
  const cases = [
    ["airo.forecastingresearch.org", "FRI_AIRO", "fri-airo"],
    ["AIRO.ForecastingResearch.ORG", "FRI_AIRO", "fri-airo"],
    ["rsi.forecastingresearch.org", "FRI_RSI", "fri-rsi"],
    ["eeai.forecastingresearch.org", "FRI_EEAI", "fri-eeai"],
  ];
  for (const [host, expectedBinding, expectedWorker] of cases) {
    const env = makeEnv();
    const request = new Request(`https://${host}/data/forecasts.csv?v=1`, {
      method: "GET",
      headers: {
        Range: "bytes=0-10",
        "If-None-Match": '"abc"',
        "Cf-Access-Jwt-Assertion": "jwt-token",
        Cookie: "CF_Authorization=cookie-token",
      },
    });
    const response = await router.fetch(request, env);
    assert.equal(response.status, 200);
    assert.equal(await response.text(), `served-by:${expectedWorker}:/data/forecasts.csv`);
    for (const [bindingName, service] of Object.entries(env)) {
      if (bindingName === expectedBinding) {
        assert.equal(service.requests.length, 1);
        const forwarded = service.requests[0];
        assert.equal(new URL(forwarded.url).hostname, host.toLowerCase());
        assert.equal(new URL(forwarded.url).search, "?v=1");
        assert.equal(forwarded.headers.get("Range"), "bytes=0-10");
        assert.equal(forwarded.headers.get("If-None-Match"), '"abc"');
        assert.equal(forwarded.headers.get("Cf-Access-Jwt-Assertion"), "jwt-token");
        assert.equal(forwarded.headers.get("Cookie"), "CF_Authorization=cookie-token");
      } else {
        assert.equal(service.requests.length, 0, `${bindingName} must not be called for ${host}`);
      }
    }
  }
});

test("unknown hostnames return 404 cleanly without calling any Service Binding", async () => {
  const unknownHosts = [
    "proxy-fallback.utility.example",
    "utility.example",
    "fri-router.example.workers.dev",
    "forecastingresearch.org",
    "www.forecastingresearch.org",
    "airo.forecastingresearch.org.attacker.test",
    "evil.example.com",
    "constructor",
    "__proto__",
    "toString",
  ];
  const env = makeEnv();
  for (const host of unknownHosts) {
    for (const method of ["GET", "HEAD", "POST"]) {
      const response = await router.fetch(new Request(`https://${host}/`, { method }), env);
      assert.equal(response.status, 404, `${method} ${host}`);
      assert.equal(response.headers.get("Cache-Control"), "no-store");
      assert.equal(response.headers.get("X-Content-Type-Options"), "nosniff");
      assert.equal(response.headers.get("Referrer-Policy"), "strict-origin-when-cross-origin");
      assert.equal(response.headers.get("X-Robots-Tag"), "noindex, nofollow");
    }
  }
  for (const service of Object.values(env)) {
    assert.equal(service.requests.length, 0);
  }
});

test("missing Service Binding fails closed with 500 and never falls back to another Worker", async () => {
  const env = makeEnv();
  delete env.FRI_EEAI;
  const response = await router.fetch(new Request("https://eeai.forecastingresearch.org/"), env);
  assert.equal(response.status, 500);
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  assert.equal(response.headers.get("X-Robots-Tag"), "noindex, nofollow");
  assert.equal(env.FRI_AIRO.requests.length, 0);
  assert.equal(env.FRI_RSI.requests.length, 0);
});

test("end-to-end with real worker.js preserves per-dashboard and separate-bucket isolation", async () => {
  const publicBucket = new FakeBucket();
  const privateBucket = new FakeBucket();
  for (const [dashboard, bucket, body, shaChar] of [
    ["airo", publicBucket, "<h1>AIRO</h1>", "a"],
    ["rsi", publicBucket, "<h1>RSI</h1>", "b"],
    ["eeai", privateBucket, "<h1>EEAI-PRIVATE</h1>", "c"],
  ]) {
    bucket.put(`${dashboard}/current.json`, {
      format: 2,
      dashboard,
      release: `${dashboard}-r1`,
      files: {
        "index.html": { sha256: SHA(shaChar), size: body.length, content_type: "text/html; charset=utf-8" },
      },
    });
    bucket.put(`blobs/${SHA(shaChar)}`, body);
  }

  const airoEnv = { DASHBOARD: "airo", REQUIRE_ACCESS: "false", FRI_SITES: publicBucket };
  const rsiEnv = { DASHBOARD: "rsi", REQUIRE_ACCESS: "false", FRI_SITES: publicBucket };
  const eeaiEnv = {
    DASHBOARD: "eeai",
    REQUIRE_ACCESS: "true",
    ACCESS_TEAM_DOMAIN: "fri-test.cloudflareaccess.com",
    ACCESS_AUD: "aud-eeai",
    PREVIEW_BEARER_TOKEN: "preview-secret",
    FRI_SITES: privateBucket,
  };
  const routerEnv = {
    FRI_AIRO: { fetch: (req) => worker.fetch(req, airoEnv) },
    FRI_RSI: { fetch: (req) => worker.fetch(req, rsiEnv) },
    FRI_EEAI: { fetch: (req) => worker.fetch(req, eeaiEnv) },
  };

  const airoResp = await router.fetch(new Request("https://airo.forecastingresearch.org/", { headers: { "Cache-Control": "no-cache" } }), routerEnv);
  assert.equal(airoResp.status, 200);
  assert.equal(await airoResp.text(), "<h1>AIRO</h1>");
  assert.equal(airoResp.headers.get("X-FRI-Release"), "airo-r1");

  const rsiResp = await router.fetch(new Request("https://rsi.forecastingresearch.org/", { headers: { "Cache-Control": "no-cache" } }), routerEnv);
  assert.equal(rsiResp.status, 200);
  assert.equal(await rsiResp.text(), "<h1>RSI</h1>");
  assert.equal(rsiResp.headers.get("X-FRI-Release"), "rsi-r1");

  // Anonymous EEAI request is rejected by fri-eeai; private bucket is never read.
  const eeaiAnon = await router.fetch(new Request("https://eeai.forecastingresearch.org/", { headers: { "Cache-Control": "no-cache" } }), routerEnv);
  assert.equal(eeaiAnon.status, 401);
  assert.equal(privateBucket.gets.length, 0);

  // Authenticated EEAI request is served from fri-sites-private with private Cache-Control.
  const eeaiAuth = await router.fetch(
    new Request("https://eeai.forecastingresearch.org/", {
      headers: { "Cache-Control": "no-cache", Authorization: "Bearer preview-secret" },
    }),
    routerEnv,
  );
  assert.equal(eeaiAuth.status, 200);
  assert.equal(await eeaiAuth.text(), "<h1>EEAI-PRIVATE</h1>");
  assert.equal(eeaiAuth.headers.get("Cache-Control"), "private, no-store");
  assert.ok(publicBucket.gets.every((k) => !k.startsWith("eeai/")));

  // Defense in depth: even if FRI_EEAI were misbound to fri-airo, worker.js refuses with 421.
  const misbound = await router.fetch(
    new Request("https://eeai.forecastingresearch.org/", { headers: { "Cache-Control": "no-cache" } }),
    { ...routerEnv, FRI_EEAI: routerEnv.FRI_AIRO },
  );
  assert.equal(misbound.status, 421);
});
