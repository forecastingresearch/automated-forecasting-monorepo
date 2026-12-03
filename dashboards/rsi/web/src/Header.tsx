import type { CSSProperties } from "react";
import type { Model } from "./model.ts";

const mono = "'DM Mono', ui-monospace, monospace";
const nav: CSSProperties = { fontFamily: mono, fontSize: 12, letterSpacing: "0.02em", textTransform: "uppercase", color: "#9C99FF" };

const LINKS = [
  ["FRI", "https://forecastingresearch.org/"],
  ["LEAP", "https://leap.forecastingresearch.org/"],
  ["AIRO", "https://airo.forecastingresearch.org/"],
  ["GitHub", "https://github.com/forecastingresearch/automated-forecasting-monorepo"],
] as const;

export const REPORT = "https://forecastingresearch.org/research/recursive-self-improvement";

export function updatedText(model: Model): string {
  if (model.latest?.date) return "Updated: " + model.latest.date;
  return model.synthetic ? "Example values" : "Awaiting the first Baseline run";
}

/** The dark band across the top, as FRI's design supplied it. */
export function Header({ model }: { model: Model }) {
  return (
    <header style={{ background: "#102B23", padding: "24px 40px 40px" }}>
      <div style={{ maxWidth: 1200, margin: "0 auto", display: "flex", flexDirection: "column", gap: 32 }}>
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: "12px 24px" }}>
          <div style={{ display: "flex", gap: 16, alignItems: "center" }}>
            <span style={{ fontFamily: mono, fontSize: 14, fontWeight: 500, letterSpacing: "0.02em", textTransform: "uppercase", color: "#FFFFFF", lineHeight: 1.1 }}>
              Forecasting Research Institute
            </span>
            <span id="example" hidden={!model.synthetic}>
              Synthetic preview
            </span>
          </div>
          <div style={{ display: "flex", gap: "12px 24px", flexWrap: "wrap", alignItems: "center" }}>
            {LINKS.map(([label, href]) => (
              <a key={label} href={href} style={nav}>
                {label}
              </a>
            ))}
          </div>
        </div>
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-end", flexWrap: "wrap", gap: 32 }}>
          <div style={{ display: "flex", flexDirection: "column", gap: 32, flex: "1 1 520px", minWidth: 0 }}>
            <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
              <h1 style={{ margin: 0, fontFamily: "'Lora', Georgia, serif", fontWeight: 400, fontSize: 44, lineHeight: 1.1, color: "#FFFFFF" }}>
                How close is recursive self-improvement?
              </h1>
              <div style={{ fontFamily: "'DM Sans', system-ui, sans-serif", fontWeight: 300, fontSize: 18, color: "#FFFFFF" }}>
                Forecasts by an ensemble of frontier LLMs
              </div>
            </div>
            <div id="updated">{updatedText(model)}</div>
          </div>
          <aside style={{ flex: "0 1 340px", boxSizing: "border-box", border: "1px solid #9C99FF", borderRadius: 10, padding: 24, display: "flex", flexDirection: "column", gap: 16 }}>
            <span style={{ fontFamily: mono, fontSize: 12, fontWeight: 500, letterSpacing: "0.02em", textTransform: "uppercase", color: "#9C99FF", lineHeight: 1.1 }}>
              Companion to the report
            </span>
            <a
              href={REPORT}
              style={{
                display: "inline-flex", alignItems: "center", justifyContent: "center", gap: 8, minHeight: 44, padding: "12px 20px",
                background: "#FFFFFF", color: "#102B23", borderRadius: 6, textDecoration: "none",
                fontFamily: "'DM Sans', system-ui, sans-serif", fontWeight: 500, fontSize: 16,
              }}
            >
              Read the report
              <svg aria-hidden="true" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5">
                <path d="M3 8h10M9 4l4 4-4 4"></path>
              </svg>
            </a>
          </aside>
        </div>
      </div>
    </header>
  );
}
