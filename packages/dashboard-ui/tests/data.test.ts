import { afterEach, describe, expect, it, vi } from "vitest";
import { BlobMissingError, http, loadBlob, sidecar } from "../src/data.ts";
import * as s from "../src/schema.ts";

const Blob = s.object({ runs: s.array(s.string), synthetic: s.boolean });
const page = globalThis as Record<string, unknown>;

afterEach(() => {
  delete page.__TEST__;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("loadBlob", () => {
  it("reads window.__NAME__, as the Python kit embeds it", async () => {
    page.__TEST__ = { runs: ["a"], synthetic: false };
    await expect(loadBlob("TEST", Blob)).resolves.toBe(page.__TEST__);
  });

  it("says so when the page carries no data", async () => {
    await expect(loadBlob("TEST", Blob)).rejects.toBeInstanceOf(BlobMissingError);
    // The kit renders a template with null where the data will go.
    page.__TEST__ = null;
    await expect(loadBlob("TEST", Blob)).rejects.toThrow("TEST: this page carries no data");
  });

  it("rejects data that does not match its schema, naming the field", async () => {
    page.__TEST__ = { runs: [1], synthetic: false };
    await expect(loadBlob("TEST", Blob)).rejects.toThrow("TEST.runs[0]: expected string, got 1");
  });

  it('with onInvalid "warn", reports the mismatch and still returns the data', async () => {
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    page.__TEST__ = { runs: [1], synthetic: false };
    await expect(loadBlob("TEST", Blob, { onInvalid: "warn" })).resolves.toBe(page.__TEST__);
    expect(error).toHaveBeenCalledWith(expect.stringContaining("TEST.runs[0]: expected string, got 1"));
    // A missing blob is never papered over.
    delete page.__TEST__;
    await expect(loadBlob("TEST", Blob, { onInvalid: "warn" })).rejects.toBeInstanceOf(BlobMissingError);
  });

  it("reads the same blob from a JSON file beside the page, with no change to the caller", async () => {
    const fetch = vi.fn(async (url: string) => new Response(JSON.stringify({ runs: [url], synthetic: true })));
    vi.stubGlobal("fetch", fetch);
    await expect(loadBlob("TEST", Blob, { source: sidecar() })).resolves.toEqual({ runs: ["data/TEST.json"], synthetic: true });
    await loadBlob("TEST", Blob, { source: http((name) => `https://api.example/blobs/${name}`, { credentials: "include" }) });
    expect(fetch).toHaveBeenLastCalledWith("https://api.example/blobs/TEST", { credentials: "include" });
  });

  it("treats a 404 as no data and any other failure as an error", async () => {
    vi.stubGlobal("fetch", async () => new Response("", { status: 404 }));
    await expect(loadBlob("TEST", Blob, { source: sidecar() })).rejects.toBeInstanceOf(BlobMissingError);
    vi.stubGlobal("fetch", async () => new Response("", { status: 503 }));
    await expect(loadBlob("TEST", Blob, { source: sidecar() })).rejects.toThrow("TEST: data/TEST.json answered HTTP 503");
  });
});
