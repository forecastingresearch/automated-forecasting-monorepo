import { describe, expect, it } from "vitest";
import { buildModel, fmt, legacyAddress, ruleOf, settings, whenOf } from "../src/model.ts";
import { fixture, weightedFrom } from "./fixtures.ts";

// The latest run is of 2026: the near term is 2027 to 2030, the long term 2030 and 2050.
const model = buildModel(fixture("EEAI.synthetic"));
const question = (id: string) => model.blob.questions.find((q) => q.id === id)!;

describe("the page's settings", () => {
  it("default to conditional, long-term and the term's last year", () => {
    expect(settings(new URLSearchParams(), model.terms)).toEqual({ split: true, term: "long", year: "2050", history: new Set() });
  });

  it("are read from the address, without a year the term does not have", () => {
    const address = new URLSearchParams("shown=uncond&horizon=near&year=2028&history=headline,other");
    expect(settings(address, model.terms)).toEqual({ split: false, term: "near", year: "2028", history: new Set(["headline", "other"]) });
    expect(settings(new URLSearchParams("year=2028"), model.terms).year).toBe("2050");
  });
});

describe("an old link", () => {
  it.each([
    ["#split=0&term=near&horizon=2028&history=hero", "/forecasts?shown=uncond&horizon=near&year=2028&history=headline"],
    ["#split=1&term=long&horizon=2050", "/forecasts"],
    ["#split=1&term=long&horizon=2030&history=hero,grid", "/forecasts?year=2030&history=headline%2Cother"],
    // A year with no term picks the term, as the old page did.
    ["#horizon=2029", "/forecasts?horizon=near&year=2029"],
    ["#horizon=2050", "/forecasts"],
    // A year the term does not have is dropped.
    ["#term=long&horizon=2028", "/forecasts"],
  ])("%s goes to %s", (hash, address) => {
    expect(legacyAddress(hash, model.terms)).toBe(address);
  });

  it("is not seen in any other hash", () => {
    expect(legacyAddress("", model.terms)).toBeNull();
    expect(legacyAddress("#ai-progress", model.terms)).toBeNull();
  });
});

describe("a card's date", () => {
  it("is a five-year span for annualized growth, the beginning of a year, or the year", () => {
    expect(whenOf(question("gdp"), "2030")).toBe("2025 to 2030");
    expect(whenOf(question("lfpr"), "2030")).toBe("Beginning of 2030");
    expect(whenOf(question("ai_electricity"), "2030")).toBe("2030");
  });
});

describe("a value", () => {
  it("is written in its question's unit and decimals", () => {
    expect(fmt(question("gdp"), 2.6)).toBe("2.6%");
    expect(fmt(question("gdp"), 2.6, true)).toBe("2.6");
    expect(fmt(question("median_household_income"), 83781)).toBe("$83,781");
    expect(fmt(question("life_satisfaction"), 6.75)).toBe("6.75");
    expect(fmt(question("gdp"), null)).toBe("–");
  });
});

describe("the combining rule", () => {
  it("is read from each run's numbers: the median, the weighted mean, or a change between them", () => {
    const blob = fixture("EEAI.synthetic");
    expect(ruleOf(blob)).toEqual({ median: true });
    expect(ruleOf(weightedFrom(blob, 0))).toEqual({ median: false, change: undefined });
    expect(ruleOf(weightedFrom(blob, 1))).toEqual({ median: false, change: "2026-11-11" });
    expect(ruleOf(fixture("EEAI.empty"))).toEqual({ median: false });
  });
});
