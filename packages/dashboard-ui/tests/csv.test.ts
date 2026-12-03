import { afterEach, describe, expect, it, vi } from "vitest";
import { csvText, saveFile } from "../src/csv.ts";

afterEach(() => vi.restoreAllMocks());

describe("csv", () => {
  it("quotes every field, doubles quotes, and leaves null and undefined empty", () => {
    expect(csvText([["run", "note", "p"], ["r1", 'said "no"\nthen left', 0], ["r2", null, undefined], ["r3", true, 12.5]])).toBe(
      '"run","note","p"\r\n"r1","said ""no""\nthen left","0"\r\n"r2","",""\r\n"r3","true","12.5"',
    );
  });

  it("hands the browser a named file", async () => {
    const blobs: Blob[] = [];
    URL.createObjectURL = vi.fn((blob: Blob) => (blobs.push(blob), "blob:made"));
    URL.revokeObjectURL = vi.fn();
    const clicked: HTMLAnchorElement[] = [];
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      clicked.push(this);
    });
    saveFile({ name: "forecasts.csv", text: '"a"' });
    expect(clicked[0]!.download).toBe("forecasts.csv");
    expect(clicked[0]!.href).toBe("blob:made");
    expect(blobs[0]!.type).toBe("text/csv;charset=utf-8");
    expect(await blobs[0]!.text()).toBe('"a"');
  });
});
