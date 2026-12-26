import { type RefusalWarning, RefusalWarnings } from "@fri/dashboard-ui";
import { useState } from "react";
import { Toggle } from "./atoms.tsx";
import { CapabilityPanel } from "./Capability.tsx";
import { ConditionalPanel } from "./Conditional.tsx";
import { type AiroData, DataProvider } from "./data.ts";
import { LiveDataBank } from "./DataBank.tsx";
import { Modal } from "./Definitions.tsx";
import { FaqPanel } from "./Faq.tsx";
import { LiveGraph2 } from "./Graph2.tsx";
import { TimelinePanel } from "./Timeline.tsx";

const TABS = ["forecasts", "capability", "conditional", "faq"] as const;
type Tab = (typeof TABS)[number];

// ?tab=capability / ?tab=conditional / ?tab=faq deep-link a tab (?tab=trust,
// the FAQ tab's name until 2026-09-08, still lands there).
function initialTab(): Tab {
  const raw = new URLSearchParams(typeof location !== "undefined" ? location.search : "").get("tab");
  const wanted = raw === "trust" ? "faq" : raw;
  return TABS.find((tab) => tab === wanted) ?? "forecasts";
}

export function App({ data }: { data: AiroData }) {
  const [modal, setModal] = useState(false);
  const [mainTab, setMainTab] = useState<Tab>(initialTab);
  const { TL, G2, DB, COND, CAP } = data;
  // The refused-model warnings of the run each tab's numbers come from: the tabs
  // can show different runs. The FAQ shows no run's forecasts.
  const warnings: Record<Tab, readonly RefusalWarning[] | undefined> = {
    forecasts: TL?.refusal_warnings,
    capability: CAP?.refusal_warnings,
    conditional: COND?.refusal_warnings,
    faq: undefined,
  };

  return (
    <DataProvider value={data}>
      {modal && <Modal onClose={() => setModal(false)} />}

      <header style={{ marginBottom: 20, display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 24, flexWrap: "wrap" }}>
        <div style={{ minWidth: 0, flex: "1 1 520px" }}>
          {/* The FRI lockup (web/img/fri-logo.svg: the site's own header mark,
              recoloured dark green for the stone ground). */}
          <a href="https://forecastingresearch.org" title="Forecasting Research Institute">
            <img className="brand-logo" src="web/img/fri-logo.svg" alt="Forecasting Research Institute" width="231" height="37" />
          </a>
          <h1 style={{ fontSize: "clamp(25px, 7.5vw, 33px)", marginTop: 8, marginBottom: 6 }}>AIRO (Automated AI Risk Outlook)</h1>
          <p style={{ color: "var(--ink-soft)", maxWidth: 760, margin: "0 0 10px" }}>
            Tracking the probability of catastrophic events at multiple horizons, as forecast by an ensemble of frontier LLMs. (Human panels are shown alongside when available.)
          </p>
          {/* The catastrophe definition is not typed here: it is hydrated from
              the question (the Definitions modal, Graph 1's title). A
              hand-typed copy in this header once read "≥ 10 million deaths"
              beside a question asking about 10% of humans alive, an
              eighty-fold error caught on 2026-08-17. */}
          <div style={{ fontSize: 13.5, color: "var(--ink-soft)" }}>
            <button className="linkbtn" onClick={() => setModal(true)}>
              Definitions &amp; methodology →
            </button>
          </div>
        </div>
        {/* The dataset itself, top right (2026-08-27; 2026-09-08: "include
            everything we can, even if it requires a .zip"). A static file
            built beside the page by `redlines build --views csv`
            (redlines/export.py) and published with it: forecasts.csv (every
            forecast from every model in every run, unconditional and
            conditional, one line each), rationales.csv (the model's written
            rationale and sources per call), the raw
            JSONL logs with every search and page read, the retired
            per-question archive, the question and condition sets, and a
            README. */}
        <div style={{ flexShrink: 0, display: "flex", flexDirection: "column", alignItems: "flex-end", gap: 6 }}>
          <a
            href="redlines-data.zip"
            download="airo-data.zip"
            title="everything: forecasts.csv, rationales.csv, the raw logs with every search and page read, the questions and conditions, a README"
            style={{
              display: "inline-flex",
              alignItems: "center",
              background: "var(--ink)",
              color: "white",
              textDecoration: "none",
              borderRadius: 12,
              padding: "11px 18px",
              marginTop: 6,
              boxShadow: "var(--shadow)",
              fontSize: 15.5,
              fontWeight: 700,
              letterSpacing: "0.01em",
            }}
          >
            ⤓ Download forecasts
          </a>
        </div>
      </header>

      {/* Four tabs, not one long scroll: the page leads with the forecast --
          the series over time first (Timeline.tsx), then the latest reading
          -- then what capability would do to it, the policy levers
          (Conditional.tsx; back on their own tab since 2026-09-16), and the
          FAQ (Faq.tsx; the calibration-and-skill story) behind a click. A
          panel whose blob the page does not carry is not drawn; on the built
          page all thirteen are present. */}
      <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap", marginBottom: 10, fontSize: 13, color: "var(--ink-soft)" }}>
        <span
          style={{ background: "var(--warn-bg)", border: "1px solid var(--warn-line)", borderRadius: 999, color: "var(--warn-ink)", fontWeight: 700, letterSpacing: "0.04em", padding: "3px 8px" }}
        >
          BETA!
        </span>
        <span>This dashboard is under active development.</span>
      </div>
      <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap", marginBottom: 20 }}>
        <Toggle
          options={[
            { key: "forecasts", label: "Forecasts" },
            { key: "capability", label: "Capability" },
            { key: "conditional", label: "Policy levers" },
            { key: "faq", label: "FAQ" },
          ]}
          value={mainTab}
          onChange={setMainTab}
        />
        <a
          href="https://forecastingresearch.org/pdf/airo-working-paper.pdf"
          target="_blank"
          rel="noopener"
          style={{
            display: "inline-flex",
            alignItems: "center",
            justifyContent: "center",
            minHeight: 44,
            padding: "0 16px",
            border: "1px solid var(--line)",
            borderRadius: 12,
            color: "var(--ink)",
            textDecoration: "none",
            fontWeight: 600,
          }}
        >
          Whitepaper
        </a>
      </div>

      <RefusalWarnings warnings={warnings[mainTab]} />

      {mainTab === "conditional" && <ConditionalPanel />}
      {/* The Capability tab is CapabilityPanel alone for launch. AxesPanel
          (Axes.tsx: forecasts conditional on lab revenue, the ECI and the AGI
          year, from LEAP's axes) is COMMENTED OUT (2026-09-08); its blob is
          still built and injected, and the cron keeps eliciting those
          conditions. Restoring it is `<AxesPanel />` after CapabilityPanel. */}
      {mainTab === "capability" && <CapabilityPanel onDefinitions={() => setModal(true)} />}

      {mainTab === "forecasts" && (
        <>
          {/* ---------- TIMELINE : the lead panel ---------- */}
          {TL ? <TimelinePanel /> : null}

          {/* ---------- STATISTICAL LIVES LOST : the expected-loss row
              (LossPanel, Timeline.tsx), under the headline and above the
              severity ladder it is folded from. On the page for the morning
              of 2026-09-10, then COMMENTED OUT the same day. The row is still
              in the blob and the component still ships, so restoring it is
              this line:
          {TL ? <LossPanel /> : null}
          */}

          {/* ---------- GRAPH 1 : the per-horizon chart (LiveGraph1,
              Graph1.tsx). COMMENTED OUT 2026-09-08: with every horizon a line
              on the Timeline above, it duplicated that panel. The blob is
              still built and injected, so restoring it is this line:
          {G1 ? <LiveGraph1 /> : null}
          */}

          {/* ---------- GRAPH 2 : the severity ladder (LiveGraph2,
              Graph2.tsx). Back on the page 2026-09-08 in Graph 1's place. ---------- */}
          {G2 ? <LiveGraph2 onDefinitions={() => setModal(true)} /> : null}

          {/* ---------- DATA BANK ---------- */}
          {DB ? <LiveDataBank /> : null}
        </>
      )}

      {/* ---------- FAQ (Faq.tsx): the questions, with Graphs 4, 5 and 6 inside their answers ---------- */}
      {mainTab === "faq" && (
        <div style={{ marginBottom: 24 }}>
          <FaqPanel onDefinitions={() => setModal(true)} />
        </div>
      )}

      {/* The maintainer line is the whole footer since 2026-09-08; since
          2026-09-10 it is the shared airo@ address, linked. The GitHub mark
          is an SVG with no text baseline, so a baseline-aligned flex row sits
          its bottom edge on the baseline and the icon rides high; the 4px
          nudge puts its centre on the text's cap height. */}
      <footer style={{ marginTop: 40, paddingTop: 14, borderTop: "1px solid var(--line-soft)", fontSize: 12.5, color: "var(--ink-faint)", display: "flex", alignItems: "baseline", gap: 12, flexWrap: "wrap" }}>
        <a
          href="https://github.com/forecastingresearch/automated-forecasting-monorepo/tree/main/dashboards/airo"
          target="_blank"
          rel="noopener noreferrer"
          aria-label="AIRO on GitHub"
          title="AIRO on GitHub"
          style={{ display: "inline-flex", color: "var(--ink-soft)", transform: "translateY(4px)" }}
        >
          <svg width="17" height="17" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
            <path d="M12 2C6.48 2 2 6.58 2 12.23c0 4.52 2.87 8.35 6.84 9.7.5.1.68-.22.68-.49 0-.24-.01-1.05-.01-1.91-2.78.62-3.37-1.21-3.37-1.21-.45-1.19-1.11-1.5-1.11-1.5-.91-.64.07-.63.07-.63 1.01.07 1.54 1.07 1.54 1.07.9 1.57 2.35 1.12 2.92.86.09-.67.35-1.12.64-1.38-2.22-.26-4.56-1.15-4.56-5.1 0-1.13.39-2.05 1.03-2.77-.1-.26-.45-1.32.1-2.75 0 0 .84-.28 2.75 1.06A9.33 9.33 0 0 1 12 6.84c.85 0 1.71.12 2.51.35 1.91-1.34 2.75-1.06 2.75-1.06.55 1.43.2 2.49.1 2.75.64.72 1.03 1.64 1.03 2.77 0 3.96-2.35 4.84-4.58 5.09.36.32.68.93.68 1.88 0 1.36-.01 2.45-.01 2.79 0 .27.18.59.69.49A10.24 10.24 0 0 0 22 12.23C22 6.58 17.52 2 12 2Z" />
          </svg>
        </a>
        <a href="mailto:airo@forecastingresearch.org">airo@forecastingresearch.org</a>
        <span>
          {"This dashboard was developed in a "}
          <a href="https://forecastingresearch.org/pdf/airo-working-paper.pdf" target="_blank" rel="noopener noreferrer">
            joint collaboration
          </a>
          {" between FRI and external researchers. Funding was provided by a grant from "}
          <a href="https://coefficientgiving.org/" target="_blank" rel="noopener noreferrer">
            Coefficient Giving
          </a>
          .
        </span>
      </footer>
    </DataProvider>
  );
}
